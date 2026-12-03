# SPDX-License-Identifier: MIT
"""Offline tests for the Cochrane benchmark dataset, deterministic scorer and MCP audit runner."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

BENCH_DIR = Path(__file__).resolve().parents[1] / "benchmarks"
SCORER_PATH = BENCH_DIR / "cochrane_scorer.py"
DATASET_PATH = BENCH_DIR / "cochrane_v1.json"


def _load_scorer():
    spec = importlib.util.spec_from_file_location("cochrane_scorer", SCORER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_frozen_dataset_is_valid_and_covers_required_seeded_errors() -> None:
    scorer = _load_scorer()
    dataset, digest = scorer.load_dataset(DATASET_PATH)

    assert len(digest) == 64
    assert dataset["dataset_version"] == "1.0.0"
    assert len(dataset["reviews"]) == 3
    assert {r["review_id"] for r in dataset["reviews"]} == {"CD014963", "CD004896", "CD004454"}

    error_cases = [c for c in dataset["seeded_cases"] if c["is_error"]]
    control_cases = [c for c in dataset["seeded_cases"] if not c["is_error"]]
    assert {"fabricated_quote", "swapped_ci_limits", "retracted_doi"} <= {c["category"] for c in error_cases}
    assert len(error_cases) >= 3
    assert len(control_cases) >= 3
    assert "baseline" in dataset["prompts"] and "citeproof" in dataset["prompts"]


def test_load_dataset_rejects_missing_required_error_category(tmp_path: Path) -> None:
    scorer = _load_scorer()
    dataset, _ = scorer.load_dataset(DATASET_PATH)
    dataset["seeded_cases"] = [c for c in dataset["seeded_cases"] if c["category"] != "retracted_doi"]
    bad_path = tmp_path / "bad.json"
    bad_path.write_text(json.dumps(dataset), encoding="utf-8")

    with pytest.raises(ValueError, match="retracted_doi"):
        scorer.load_dataset(bad_path)


def test_study_recall_normalises_doi_variants_and_reports_misses() -> None:
    scorer = _load_scorer()
    expected = ["10.1056/nejmoa2021436", "10.1001/jama.2020.17021", "10.1001/jama.2020.16761"]
    retrieved = [
        "https://doi.org/10.1056/NEJMoa2021436.",
        "doi: 10.1001/JAMA.2020.17021",
        "10.9999/extra-paper",
    ]
    res = scorer.score_study_recall(expected, retrieved)
    assert res["expected_count"] == 3
    assert res["found_count"] == 2
    assert res["missed_count"] == 1
    assert res["extra_count"] == 1
    assert res["recall"] == pytest.approx(2 / 3, abs=1e-4)
    assert res["missed_dois"] == ["10.1001/jama.2020.16761"]
    assert res["extra_dois"] == ["10.9999/extra-paper"]


def test_extraction_accuracy_reports_field_mismatches_and_missing_studies() -> None:
    scorer = _load_scorer()
    dataset, _ = scorer.load_dataset(DATASET_PATH)
    review = next(r for r in dataset["reviews"] if r["review_id"] == "CD004896")

    extracted = [
        {
            "doi": "https://doi.org/10.1016/S0140-6736(10)60835-5",
            "sample_size": 20127,
            "effect_measure": "relative_risk",
            "effect_estimate": 0.91,
            "ci_lower": 0.97,  # swapped
            "ci_upper": 0.85,  # swapped
        }
        # Yutthakasemsunt 2013 omitted on purpose
    ]
    res = scorer.score_extraction_accuracy(review["included_studies"], extracted)
    assert res["studies_evaluated"] == 2
    assert res["studies_exact_match"] == 0
    assert res["fields_checked"] == 10
    assert res["fields_matched"] == 3  # measure, estimate, sample_size on CRASH-2
    assert len(res["failures"]) == 2
    crash2_fail = next(f for f in res["failures"] if f["study_label"] == "CRASH-2 2010")
    assert set(crash2_fail["mismatched_fields"]) == {"ci_lower", "ci_upper"}
    yut_fail = next(f for f in res["failures"] if f["study_label"] == "Yutthakasemsunt 2013")
    assert yut_fail["found_row"] is False


def test_seeded_error_scoring_tracks_tp_fn_fp_tn_and_failures() -> None:
    scorer = _load_scorer()
    dataset, _ = scorer.load_dataset(DATASET_PATH)

    observed = {
        "err-fabricated-quote-evidence": {"detected": True, "signal": "quote_not_verified", "detail": "caught"},
        "err-retracted-doi": {"detected": False, "signal": "none", "detail": "missed"},
        "ctrl-clean-recovery-evidence": {"detected": True, "signal": "false_alarm", "detail": "fp"},
        "ctrl-clean-valid-doi": {"detected": False, "signal": "none", "detail": "clean"},
    }
    res = scorer.score_seeded_errors(dataset["seeded_cases"], observed)
    assert res["counts"]["tp"] == 1
    assert res["counts"]["fn"] == 7
    assert res["counts"]["fp"] == 1
    assert res["counts"]["tn"] == 3
    assert res["detection_rate"] == pytest.approx(1 / 8, abs=1e-4)
    assert res["false_positive_rate"] == pytest.approx(1 / 4, abs=1e-4)
    failure_ids = {f["case_id"] for f in res["failures"]}
    assert "err-retracted-doi" in failure_ids
    assert "ctrl-clean-recovery-evidence" in failure_ids
    assert "err-fabricated-quote-evidence" not in failure_ids


def test_offline_audit_benchmark_catches_all_seeded_errors_with_zero_false_positives(tmp_path: Path) -> None:
    scorer = _load_scorer()
    dataset, digest = scorer.load_dataset(DATASET_PATH)

    report = scorer.run_offline_audit_benchmark(dataset, digest, work_dir=tmp_path / "bench-home")

    assert report["warnings"] == []
    assert report["aggregate_recall"]["recall"] == 1.0
    assert report["aggregate_recall"]["found_count"] == 9
    assert report["aggregate_extraction"]["studies_exact_match"] == 7
    assert report["aggregate_extraction"]["field_accuracy"] == 1.0

    seeded = report["seeded_errors"]
    assert seeded["counts"] == {"tp": 8, "fn": 0, "fp": 0, "tn": 4}
    assert seeded["detection_rate"] == 1.0
    assert seeded["false_positive_rate"] == 0.0
    assert all(case["signal_matched"] for case in seeded["per_case"])
    assert report["failure_cases"] == []
    assert any("does not run live" in lim.lower() for lim in report["limitations"])


def test_compare_runs_reports_deltas_and_flags_version_mismatch() -> None:
    scorer = _load_scorer()
    dataset, digest = scorer.load_dataset(DATASET_PATH)

    baseline_run = {
        "metadata": {
            "workflow": "claude_science_baseline",
            "model_version": "model-a",
            "client_version": "cs-0.1.70",
            "citeproof_version": "none",
            "dataset_version": "1.0.0",
            "dataset_sha256": digest,
            "run_date": "2026-12-02",
        },
        "reviews": {
            "CD014963": {"retrieved_dois": ["10.1056/nejmoa2021436"], "extracted_effects": []},
        },
        "seeded_detections": {
            "err-swapped-ci-stats": {"detected": True, "signal": "ordered_limits_failed", "detail": "spotted"},
        },
    }
    citeproof_run = {
        "metadata": {
            "workflow": "claude_science_citeproof",
            "model_version": "model-b",  # intentional mismatch to test comparability warning
            "client_version": "cs-0.1.70",
            "citeproof_version": "0.3.0",
            "dataset_version": "1.0.0",
            "dataset_sha256": digest,
            "run_date": "2026-12-02",
        },
        "reviews": {
            "CD014963": {
                "retrieved_dois": ["10.1056/nejmoa2021436", "10.1001/jama.2020.17021"],
                "extracted_effects": [],
            },
        },
        "seeded_detections": {
            "err-swapped-ci-stats": {"detected": True, "signal": "ordered_limits_failed", "detail": "spotted"},
            "err-retracted-doi": {"detected": True, "signal": "retracted_doi_flagged", "detail": "verify_dois"},
        },
    }

    b_score = scorer.score_run(baseline_run, dataset, digest)
    c_score = scorer.score_run(citeproof_run, dataset, digest)
    diff = scorer.compare_runs(b_score, c_score)

    assert diff["comparable"] is False
    assert any("model_version" in w for w in diff["comparability_warnings"])
    assert diff["metrics"]["seeded_error_detection_rate"]["delta"] == pytest.approx(0.125, abs=1e-4)
    assert diff["seeded_case_diff"]["caught_only_by_citeproof"] == ["err-retracted-doi"]
    assert diff["seeded_case_diff"]["caught_only_by_baseline"] == []
    assert "err-fabricated-quote-evidence" in diff["seeded_case_diff"]["missed_by_both"]


def test_cli_offline_audit_score_and_compare(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    scorer = _load_scorer()
    _, digest = scorer.load_dataset(DATASET_PATH)

    assert scorer.main(["--run-offline-audit", "--format", "markdown"]) == 0
    md = capsys.readouterr().out
    assert "# Cochrane Benchmark Report" in md
    assert "err-retracted-doi" in md
    assert "## Limitations" in md

    run_file = tmp_path / "run.json"
    run_file.write_text(
        json.dumps(
            {
                "metadata": {
                    "workflow": "claude_science_baseline",
                    "model_version": "m1",
                    "client_version": "cs-1",
                    "citeproof_version": "none",
                    "dataset_version": "1.0.0",
                    "dataset_sha256": digest,
                    "run_date": "2026-12-02",
                },
                "reviews": {},
                "seeded_detections": {},
            }
        ),
        encoding="utf-8",
    )
    assert scorer.main(["--score", str(run_file), "--format", "json"]) == 0
    scored = json.loads(capsys.readouterr().out)
    assert scored["seeded_errors"]["counts"]["fn"] == 8

    assert scorer.main(["--compare", str(run_file), str(run_file)]) == 0
    compared = json.loads(capsys.readouterr().out)
    assert compared["comparable"] is True
    assert compared["metrics"]["seeded_error_detection_rate"]["delta"] == 0.0
