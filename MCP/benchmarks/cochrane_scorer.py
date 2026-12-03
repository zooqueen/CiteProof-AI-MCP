# SPDX-License-Identifier: MIT
"""Deterministic Cochrane benchmark scorer and offline CiteProof MCP audit runner.

Evaluates systematic-review workflow outputs against the frozen Cochrane benchmark
dataset (``cochrane_v1.json``) across three axes:
1. Study recall against known Cochrane included studies (canonical DOIs).
2. Extraction accuracy against reported primary trial effects.
3. Seeded-error detection and clean negative-control false-positive rate.

The offline audit runner executes the real CiteProof MCP tools in-memory with an
isolated ``CITEPROOF_MCP_HOME`` and mocked Crossref registry payloads (no network
calls, no language model). It validates deterministic audit-layer behaviour only;
live Claude Science baseline versus CiteProof comparisons require recorded workflow
runs scored with ``--score`` or ``--compare``.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import sys
import tempfile
from datetime import date
from pathlib import Path
from typing import Any

DEFAULT_DATASET = Path(__file__).resolve().parent / "cochrane_v1.json"

REQUIRED_SEEDED_CATEGORIES = frozenset(
    {"fabricated_quote", "swapped_ci_limits", "retracted_doi"}
)

_MEASURE_ALIASES = {
    "risk_ratio": "rr",
    "relative_risk": "rr",
    "rate_ratio": "rr",
    "odds_ratio": "or",
    "hazard_ratio": "hr",
    "incidence_rate_ratio": "irr",
    "ratio_of_means": "rom",
    "risk_difference": "rd",
    "mean_difference": "md",
    "standardised_mean_difference": "smd",
    "standardized_mean_difference": "smd",
    "hedges_g": "smd",
}

_DOI_PREFIX_RE = re.compile(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", re.IGNORECASE)


def normalize_doi(raw: Any) -> str | None:
    """Return canonical lowercase DOI string, or None when empty."""
    if not isinstance(raw, str):
        return None
    cleaned = _DOI_PREFIX_RE.sub("", raw.strip()).strip().rstrip(".,;:")
    return cleaned.lower() if cleaned else None


def normalize_measure(raw: Any) -> str | None:
    """Return canonical effect-measure key (e.g. 'rr', 'hr', 'rd')."""
    if not isinstance(raw, str):
        return None
    key = re.sub(r"[\s-]+", "_", raw.strip().lower())
    if not key:
        return None
    return _MEASURE_ALIASES.get(key, key)


def load_dataset(path: Path = DEFAULT_DATASET) -> tuple[dict[str, Any], str]:
    """Load and validate a frozen Cochrane benchmark dataset; return (data, sha256)."""
    raw_bytes = Path(path).read_bytes()
    digest = hashlib.sha256(raw_bytes).hexdigest()
    data = json.loads(raw_bytes.decode("utf-8"))

    for key in ("dataset_version", "reviews", "seeded_cases", "prompts", "run_settings"):
        if key not in data:
            raise ValueError(f"dataset missing required key: {key}")

    review_ids = [r["review_id"] for r in data["reviews"]]
    if len(review_ids) != len(set(review_ids)):
        raise ValueError("dataset contains duplicate review_id values")

    case_ids = [c["case_id"] for c in data["seeded_cases"]]
    if len(case_ids) != len(set(case_ids)):
        raise ValueError("dataset contains duplicate case_id values")

    error_categories = {c["category"] for c in data["seeded_cases"] if c.get("is_error")}
    missing_categories = sorted(REQUIRED_SEEDED_CATEGORIES - error_categories)
    if missing_categories:
        raise ValueError(f"dataset missing required seeded error categories: {', '.join(missing_categories)}")

    return data, digest


def score_study_recall(expected_dois: list[str], retrieved_dois: list[str]) -> dict[str, Any]:
    """Compute canonical-DOI recall against known included Cochrane studies."""
    expected = sorted({d for raw in expected_dois if (d := normalize_doi(raw))})
    retrieved = sorted({d for raw in retrieved_dois if (d := normalize_doi(raw))})
    expected_set = set(expected)
    retrieved_set = set(retrieved)

    found = sorted(expected_set & retrieved_set)
    missed = sorted(expected_set - retrieved_set)
    extra = sorted(retrieved_set - expected_set)
    recall = round(len(found) / len(expected), 4) if expected else None

    return {
        "expected_count": len(expected),
        "found_count": len(found),
        "missed_count": len(missed),
        "extra_count": len(extra),
        "recall": recall,
        "found_dois": found,
        "missed_dois": missed,
        "extra_dois": extra,
    }


def _close_enough(expected: float, observed: Any, abs_tol: float, rel_tol: float) -> bool:
    if isinstance(observed, bool) or not isinstance(observed, (int, float)):
        return False
    tol = abs_tol + rel_tol * abs(expected)
    return abs(float(observed) - float(expected)) <= tol


def score_extraction_accuracy(
    expected_studies: list[dict[str, Any]],
    extracted_rows: list[dict[str, Any]],
    *,
    abs_tol: float = 0.01,
    rel_tol: float = 0.01,
) -> dict[str, Any]:
    """Deterministically compare extracted study effects against frozen Cochrane references."""
    by_doi: dict[str, dict[str, Any]] = {}
    for row in extracted_rows:
        doi = normalize_doi(row.get("doi") or row.get("paper_ref"))
        if doi and doi not in by_doi:
            by_doi[doi] = row

    per_study: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    studies_exact = 0
    fields_checked = 0
    fields_matched = 0

    for study in expected_studies:
        if study.get("effect_estimate") is None:
            continue
        doi = normalize_doi(study.get("doi"))
        observed = by_doi.get(doi or "")
        field_results: dict[str, dict[str, Any]] = {}
        mismatches: list[str] = []

        if observed is None:
            expected_fields = ["effect_measure", "effect_estimate", "ci_lower", "ci_upper"]
            if study.get("sample_size") is not None:
                expected_fields.append("sample_size")
            for field in expected_fields:
                fields_checked += 1
                mismatches.append(field)
                field_results[field] = {
                    "expected": study.get(field),
                    "observed": None,
                    "matched": False,
                }
            entry = {
                "study_label": study["study_label"],
                "doi": doi,
                "found_row": False,
                "all_fields_matched": False,
                "mismatched_fields": mismatches,
                "fields": field_results,
            }
            per_study.append(entry)
            failures.append(entry)
            continue

        checks: list[tuple[str, Any, Any, bool]] = []
        exp_measure = normalize_measure(study.get("effect_measure"))
        obs_measure = normalize_measure(observed.get("effect_measure"))
        checks.append(("effect_measure", exp_measure, obs_measure, exp_measure == obs_measure))

        for num_field in ("effect_estimate", "ci_lower", "ci_upper"):
            exp_val = study.get(num_field)
            if exp_val is None:
                continue
            obs_val = observed.get(num_field)
            checks.append((num_field, exp_val, obs_val, _close_enough(float(exp_val), obs_val, abs_tol, rel_tol)))

        if study.get("sample_size") is not None:
            exp_n = int(study["sample_size"])
            obs_n = observed.get("sample_size")
            matched_n = not isinstance(obs_n, bool) and isinstance(obs_n, int) and obs_n == exp_n
            checks.append(("sample_size", exp_n, obs_n, matched_n))

        for name, exp_v, obs_v, ok in checks:
            fields_checked += 1
            if ok:
                fields_matched += 1
            else:
                mismatches.append(name)
            field_results[name] = {"expected": exp_v, "observed": obs_v, "matched": ok}

        all_ok = not mismatches
        if all_ok:
            studies_exact += 1
        entry = {
            "study_label": study["study_label"],
            "doi": doi,
            "found_row": True,
            "all_fields_matched": all_ok,
            "mismatched_fields": mismatches,
            "fields": field_results,
        }
        per_study.append(entry)
        if not all_ok:
            failures.append(entry)

    total = len(per_study)
    return {
        "studies_evaluated": total,
        "studies_exact_match": studies_exact,
        "study_match_rate": round(studies_exact / total, 4) if total else None,
        "fields_checked": fields_checked,
        "fields_matched": fields_matched,
        "field_accuracy": round(fields_matched / fields_checked, 4) if fields_checked else None,
        "tolerances": {"abs_tol": abs_tol, "rel_tol": rel_tol},
        "per_study": per_study,
        "failures": failures,
    }


def score_seeded_errors(
    seeded_cases: list[dict[str, Any]],
    observed_detections: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Score per-case seeded-error detection and clean negative controls (TP/FN/FP/TN)."""
    counts = {"tp": 0, "fn": 0, "fp": 0, "tn": 0}
    per_case: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []

    for case in seeded_cases:
        cid = case["case_id"]
        is_error = bool(case["is_error"])
        obs = observed_detections.get(cid)
        detected = bool(obs and obs.get("detected"))
        observed_signal = obs.get("signal", "not_reported") if obs else "not_reported"
        detail = obs.get("detail", "Case not present in run output.") if obs else "Case not present in run output."

        if is_error and detected:
            outcome = "TP"
            counts["tp"] += 1
        elif is_error and not detected:
            outcome = "FN"
            counts["fn"] += 1
        elif not is_error and detected:
            outcome = "FP"
            counts["fp"] += 1
        else:
            outcome = "TN"
            counts["tn"] += 1

        expected_signal = case["expected_detection"]["signal"]
        record = {
            "case_id": cid,
            "review_id": case["review_id"],
            "category": case["category"],
            "tool": case["tool"],
            "is_error": is_error,
            "detected": detected,
            "outcome": outcome,
            "expected_signal": expected_signal,
            "observed_signal": observed_signal,
            "signal_matched": (observed_signal == expected_signal) if is_error else (not detected),
            "detail": detail,
        }
        per_case.append(record)
        if outcome in ("FN", "FP"):
            failures.append(record)

    error_total = counts["tp"] + counts["fn"]
    control_total = counts["fp"] + counts["tn"]
    return {
        "seeded_error_count": error_total,
        "clean_control_count": control_total,
        "counts": counts,
        "detection_rate": round(counts["tp"] / error_total, 4) if error_total else None,
        "false_positive_rate": round(counts["fp"] / control_total, 4) if control_total else None,
        "per_case": per_case,
        "failures": failures,
    }


def score_run(
    run_record: dict[str, Any],
    dataset: dict[str, Any],
    dataset_sha256: str,
) -> dict[str, Any]:
    """Score a complete recorded workflow run against the frozen benchmark dataset."""
    metadata = dict(run_record.get("metadata") or {})
    warnings: list[str] = []
    required_meta = dataset.get("run_settings", {}).get("required_run_metadata", [])
    missing_meta = [k for k in required_meta if not metadata.get(k)]
    if missing_meta:
        warnings.append(f"Run metadata is missing required field(s): {', '.join(missing_meta)}.")
    if metadata.get("dataset_version") and metadata["dataset_version"] != dataset["dataset_version"]:
        warnings.append(
            f"Run dataset_version ({metadata['dataset_version']}) differs from loaded dataset "
            f"({dataset['dataset_version']})."
        )
    if metadata.get("dataset_sha256") and metadata["dataset_sha256"] != dataset_sha256:
        warnings.append("Run dataset_sha256 does not match the loaded frozen dataset.")

    tol = dataset.get("run_settings", {}).get("extraction_tolerances", {})
    abs_tol = float(tol.get("abs_tol", 0.01))
    rel_tol = float(tol.get("rel_tol", 0.01))

    reviews_input = run_record.get("reviews") or {}
    per_review: dict[str, dict[str, Any]] = {}
    total_expected_studies = 0
    total_found_studies = 0
    total_eval_studies = 0
    total_exact_studies = 0
    total_fields_checked = 0
    total_fields_matched = 0
    failure_cases: list[dict[str, Any]] = []

    for review in dataset["reviews"]:
        rid = review["review_id"]
        r_out = reviews_input.get(rid) or {}
        expected_dois = [s["doi"] for s in review["included_studies"]]
        recall = score_study_recall(expected_dois, list(r_out.get("retrieved_dois") or []))
        extraction = score_extraction_accuracy(
            review["included_studies"],
            list(r_out.get("extracted_effects") or []),
            abs_tol=abs_tol,
            rel_tol=rel_tol,
        )
        per_review[rid] = {
            "cochrane_doi": review["cochrane_doi"],
            "title": review["title"],
            "study_recall": recall,
            "extraction_accuracy": extraction,
        }
        total_expected_studies += recall["expected_count"]
        total_found_studies += recall["found_count"]
        total_eval_studies += extraction["studies_evaluated"]
        total_exact_studies += extraction["studies_exact_match"]
        total_fields_checked += extraction["fields_checked"]
        total_fields_matched += extraction["fields_matched"]

        for missed_doi in recall["missed_dois"]:
            failure_cases.append({"kind": "missed_study", "review_id": rid, "doi": missed_doi})
        for ext_fail in extraction["failures"]:
            failure_cases.append(
                {
                    "kind": "extraction_mismatch",
                    "review_id": rid,
                    "study_label": ext_fail["study_label"],
                    "doi": ext_fail["doi"],
                    "mismatched_fields": ext_fail["mismatched_fields"],
                }
            )

    seeded = score_seeded_errors(
        dataset["seeded_cases"],
        dict(run_record.get("seeded_detections") or {}),
    )
    for seeded_fail in seeded["failures"]:
        failure_cases.append(
            {
                "kind": f"seeded_{seeded_fail['outcome'].lower()}",
                "case_id": seeded_fail["case_id"],
                "review_id": seeded_fail["review_id"],
                "category": seeded_fail["category"],
                "detail": seeded_fail["detail"],
            }
        )

    limitations = list(run_record.get("limitations") or [])
    if not limitations:
        limitations = [
            "Scored deterministically against the frozen v1 subset of documented trials from three Cochrane reviews.",
            "Scores reflect only the recorded outputs and do not prove clinical or methodological correctness.",
        ]

    return {
        "metadata": metadata,
        "dataset_version": dataset["dataset_version"],
        "dataset_sha256": dataset_sha256,
        "warnings": warnings,
        "per_review": per_review,
        "aggregate_recall": {
            "expected_count": total_expected_studies,
            "found_count": total_found_studies,
            "missed_count": total_expected_studies - total_found_studies,
            "recall": round(total_found_studies / total_expected_studies, 4) if total_expected_studies else None,
        },
        "aggregate_extraction": {
            "studies_evaluated": total_eval_studies,
            "studies_exact_match": total_exact_studies,
            "study_match_rate": round(total_exact_studies / total_eval_studies, 4) if total_eval_studies else None,
            "fields_checked": total_fields_checked,
            "fields_matched": total_fields_matched,
            "field_accuracy": round(total_fields_matched / total_fields_checked, 4) if total_fields_checked else None,
        },
        "seeded_errors": seeded,
        "failure_cases": failure_cases,
        "limitations": limitations,
    }


def compare_runs(baseline_score: dict[str, Any], citeproof_score: dict[str, Any]) -> dict[str, Any]:
    """Compare a scored baseline run and a scored CiteProof-enabled run side by side."""
    comparability_warnings: list[str] = []
    base_meta = baseline_score.get("metadata") or {}
    cp_meta = citeproof_score.get("metadata") or {}

    for field in ("model_version", "client_version", "dataset_version", "dataset_sha256"):
        b_val = base_meta.get(field)
        c_val = cp_meta.get(field)
        if b_val != c_val:
            comparability_warnings.append(
                f"Workflows differ on {field}: baseline={b_val!r} vs citeproof={c_val!r}."
            )

    def _delta(a: float | None, b: float | None) -> float | None:
        if a is None or b is None:
            return None
        return round(b - a, 4)

    base_cases = {c["case_id"]: c for c in baseline_score["seeded_errors"]["per_case"]}
    cp_cases = {c["case_id"]: c for c in citeproof_score["seeded_errors"]["per_case"]}

    caught_only_by_citeproof: list[str] = []
    caught_only_by_baseline: list[str] = []
    missed_by_both: list[str] = []
    false_positives_baseline: list[str] = []
    false_positives_citeproof: list[str] = []

    for cid, c_case in cp_cases.items():
        b_case = base_cases.get(cid)
        if c_case["is_error"]:
            b_hit = bool(b_case and b_case["detected"])
            c_hit = bool(c_case["detected"])
            if c_hit and not b_hit:
                caught_only_by_citeproof.append(cid)
            elif b_hit and not c_hit:
                caught_only_by_baseline.append(cid)
            elif not b_hit and not c_hit:
                missed_by_both.append(cid)
        else:
            if b_case and b_case["outcome"] == "FP":
                false_positives_baseline.append(cid)
            if c_case["outcome"] == "FP":
                false_positives_citeproof.append(cid)

    return {
        "baseline_metadata": base_meta,
        "citeproof_metadata": cp_meta,
        "comparable": not comparability_warnings,
        "comparability_warnings": comparability_warnings,
        "metrics": {
            "study_recall": {
                "baseline": baseline_score["aggregate_recall"]["recall"],
                "citeproof": citeproof_score["aggregate_recall"]["recall"],
                "delta": _delta(
                    baseline_score["aggregate_recall"]["recall"],
                    citeproof_score["aggregate_recall"]["recall"],
                ),
            },
            "extraction_field_accuracy": {
                "baseline": baseline_score["aggregate_extraction"]["field_accuracy"],
                "citeproof": citeproof_score["aggregate_extraction"]["field_accuracy"],
                "delta": _delta(
                    baseline_score["aggregate_extraction"]["field_accuracy"],
                    citeproof_score["aggregate_extraction"]["field_accuracy"],
                ),
            },
            "seeded_error_detection_rate": {
                "baseline": baseline_score["seeded_errors"]["detection_rate"],
                "citeproof": citeproof_score["seeded_errors"]["detection_rate"],
                "delta": _delta(
                    baseline_score["seeded_errors"]["detection_rate"],
                    citeproof_score["seeded_errors"]["detection_rate"],
                ),
            },
            "false_positive_rate": {
                "baseline": baseline_score["seeded_errors"]["false_positive_rate"],
                "citeproof": citeproof_score["seeded_errors"]["false_positive_rate"],
                "delta": _delta(
                    baseline_score["seeded_errors"]["false_positive_rate"],
                    citeproof_score["seeded_errors"]["false_positive_rate"],
                ),
            },
        },
        "seeded_case_diff": {
            "caught_only_by_citeproof": caught_only_by_citeproof,
            "caught_only_by_baseline": caught_only_by_baseline,
            "missed_by_both": missed_by_both,
            "false_positives_baseline": false_positives_baseline,
            "false_positives_citeproof": false_positives_citeproof,
        },
    }


async def _call_tool(build_server: Any, client_cls: Any, name: str, **arguments: Any) -> dict[str, Any]:
    async with client_cls(build_server()) as client:
        result = await client.call_tool(name, arguments)
    if getattr(result, "is_error", None) or getattr(result, "isError", None):
        raise RuntimeError(f"MCP tool error in {name}: {result}")
    return json.loads(result.content[0].text)


async def _run_offline_audit_async(
    dataset: dict[str, Any],
    dataset_sha256: str,
    home_dir: Path,
) -> dict[str, Any]:
    mcp_root = Path(__file__).resolve().parents[1]
    if str(mcp_root) not in sys.path:
        sys.path.insert(0, str(mcp_root))

    from citeproof_mcp import __version__
    from citeproof_mcp.server import build_server
    from citeproof_mcp.tools import core

    try:
        from mcp.client import Client
    except ImportError:  # mcp 1.x (Claude Science's bundled runtime)
        from mcp.shared.memory import (
            create_connected_server_and_client_session as Client,
        )

    prev_home = os.environ.get("CITEPROOF_MCP_HOME")
    prev_verify = core._verify_dois_lib

    mock_registry: dict[str, dict[str, Any]] = {}
    for case in dataset["seeded_cases"]:
        if case["tool"] == "verify_dois":
            for doi, rec in (case["payload"].get("mock_registry") or {}).items():
                norm = normalize_doi(doi)
                if norm:
                    mock_registry[norm] = dict(rec)

    async def fake_verify_dois(dois: list[str]) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for doi in dois:
            key = normalize_doi(doi) or doi.lower()
            out[doi] = mock_registry.get(key, {"ok": False, "retracted": None})
        return out

    os.environ["CITEPROOF_MCP_HOME"] = str(home_dir)
    core._verify_dois_lib = fake_verify_dois

    try:
        review_db_ids: dict[str, str] = {}
        reviews_output: dict[str, dict[str, Any]] = {}

        for review in dataset["reviews"]:
            cochrane_id = review["review_id"]
            created = await _call_tool(
                build_server,
                Client,
                "review_create",
                title=f"{cochrane_id}: {review['title']}",
                question=review["question"],
                year_max=review["pico"].get("year_max"),
            )
            rid = created["review_id"]
            review_db_ids[cochrane_id] = rid

            pico = review["pico"]
            await _call_tool(
                build_server,
                Client,
                "protocol_record",
                review_id=rid,
                population=pico["population"],
                intervention=pico["intervention"],
                comparator=pico["comparator"],
                outcomes=pico["outcomes"],
                study_designs=pico["study_designs"],
                inclusion_criteria=["Randomized controlled trials meeting PICO criteria"],
                exclusion_criteria=["Non-randomized or retracted studies"],
                databases=["Cochrane CENTRAL", "PubMed"],
                search_strategy=f"Cochrane benchmark fixture {cochrane_id}",
            )

            seed_refs = [s["doi"] for s in review["included_studies"]]
            await _call_tool(
                build_server,
                Client,
                "recall_seed_record",
                review_id=rid,
                paper_refs=seed_refs,
            )

            papers = [
                {
                    "doi": s["doi"],
                    "title": s["title"],
                    "year": s["year"],
                    "authors": s["authors"],
                    "source": "Cochrane CENTRAL",
                }
                for s in review["included_studies"]
            ]
            await _call_tool(
                build_server,
                Client,
                "prisma_record_search",
                review_id=rid,
                source="Cochrane CENTRAL",
                query=f"benchmark:{cochrane_id}",
                date_run=date.today().isoformat(),
                hits=len(papers),
            )
            await _call_tool(
                build_server,
                Client,
                "dedup_papers",
                review_id=rid,
                papers=papers,
            )
            recall_res = await _call_tool(build_server, Client, "recall_check", review_id=rid)
            found_dois = [s["paper_ref"] for s in recall_res["seeds"] if s["status"] == "found"]

            extracted_rows: list[dict[str, Any]] = []
            for study in review["included_studies"]:
                await _call_tool(
                    build_server,
                    Client,
                    "screening_record",
                    review_id=rid,
                    paper_ref=study["doi"],
                    stage="title_abstract",
                    decision="include",
                    title=study["title"],
                )
                await _call_tool(
                    build_server,
                    Client,
                    "screening_record",
                    review_id=rid,
                    paper_ref=study["doi"],
                    stage="full_text",
                    decision="include",
                    title=study["title"],
                )
                if study.get("effect_estimate") is not None:
                    ev_args: dict[str, Any] = {
                        "review_id": rid,
                        "paper_ref": study["doi"],
                        "outcome": study["outcome"],
                        "study_design": study["study_design"],
                        "quote": study["source_excerpt"],
                        "source_text": study["source_excerpt"],
                        "effect_measure": study["effect_measure"],
                        "effect_estimate": study["effect_estimate"],
                        "ci_lower": study["ci_lower"],
                        "ci_upper": study["ci_upper"],
                        "ci_level": study.get("ci_level", 95.0),
                    }
                    if study.get("sample_size") is not None:
                        ev_args["sample_size"] = study["sample_size"]
                    await _call_tool(build_server, Client, "evidence_record", **ev_args)

            table = await _call_tool(
                build_server, Client, "evidence_table", review_id=rid, format="json"
            )
            for row in table.get("rows", []):
                extracted_rows.append(
                    {
                        "doi": row["paper_ref"],
                        "outcome": row["outcome"],
                        "sample_size": row["sample_size"],
                        "effect_measure": row["effect_measure"],
                        "effect_estimate": row["effect_estimate"],
                        "ci_lower": row["ci_lower"],
                        "ci_upper": row["ci_upper"],
                    }
                )
            reviews_output[cochrane_id] = {
                "retrieved_dois": found_dois,
                "extracted_effects": extracted_rows,
            }

        seeded_detections: dict[str, dict[str, Any]] = {}
        for case in dataset["seeded_cases"]:
            cid = case["case_id"]
            rid = review_db_ids[case["review_id"]]
            tool = case["tool"]
            payload = dict(case["payload"])

            if tool == "evidence_record":
                res = await _call_tool(
                    build_server,
                    Client,
                    "evidence_record",
                    review_id=rid,
                    paper_ref=case["paper_ref"],
                    **payload,
                )
                if not res.get("ok"):
                    err = str(res.get("error", ""))
                    sig = "swapped_ci_refused" if "greater than ci_upper" in err else "refused"
                    seeded_detections[cid] = {"detected": True, "signal": sig, "detail": err}
                elif not res.get("quote_verified"):
                    seeded_detections[cid] = {
                        "detected": True,
                        "signal": "quote_not_verified",
                        "detail": str(res.get("quote_note") or "Quote was not verified."),
                    }
                elif res.get("numbers_not_in_quote"):
                    seeded_detections[cid] = {
                        "detected": True,
                        "signal": "numbers_not_in_quote",
                        "detail": f"Missing numbers in quote: {', '.join(res['numbers_not_in_quote'])}.",
                    }
                else:
                    seeded_detections[cid] = {
                        "detected": False,
                        "signal": "none",
                        "detail": "Evidence row accepted with verified quote and matching numbers.",
                    }

            elif tool == "claim_record":
                rec_res = await _call_tool(
                    build_server,
                    Client,
                    "claim_record",
                    review_id=rid,
                    paper_ref=case["paper_ref"],
                    **payload,
                )
                rep_res = await _call_tool(build_server, Client, "claim_report", review_id=rid)
                flagged = (not rec_res.get("quote_verified")) or rep_res.get("suspicious_count", 0) > 0
                seeded_detections[cid] = {
                    "detected": flagged,
                    "signal": "suspicious_claim_unverified_quote" if flagged else "none",
                    "detail": (
                        f"quote_verified={rec_res.get('quote_verified')}, "
                        f"suspicious_count={rep_res.get('suspicious_count')}"
                    ),
                }

            elif tool == "stats_check_ratio_ci":
                res = await _call_tool(
                    build_server,
                    Client,
                    "stats_check_ratio_ci",
                    review_id=rid,
                    paper_ref=case["paper_ref"],
                    **payload,
                )
                failed_checks = [c["check"] for c in res.get("checks", []) if not c["passed"]]
                detected = res.get("status") in ("invalid", "inconsistent")
                if "ordered_limits" in failed_checks:
                    sig = "ordered_limits_failed"
                elif "geometric_midpoint" in failed_checks:
                    sig = "geometric_midpoint_failed"
                elif detected:
                    sig = f"stats_{res.get('status')}"
                else:
                    sig = "none"
                seeded_detections[cid] = {
                    "detected": detected,
                    "signal": sig,
                    "detail": f"status={res.get('status')}, failed_checks={failed_checks}",
                }

            elif tool == "stats_recompute_2x2":
                res = await _call_tool(
                    build_server,
                    Client,
                    "stats_recompute_2x2",
                    review_id=rid,
                    paper_ref=case["paper_ref"],
                    **payload,
                )
                comparison = res.get("comparison") or {}
                detected = res.get("status") != "consistent" or not comparison.get("matches", True)
                seeded_detections[cid] = {
                    "detected": detected,
                    "signal": "recompute_2x2_mismatch" if detected else "none",
                    "detail": (
                        f"status={res.get('status')}, "
                        f"mismatches={comparison.get('mismatches', [])}"
                    ),
                }

            elif tool == "verify_dois":
                res = await _call_tool(
                    build_server,
                    Client,
                    "verify_dois",
                    dois=payload["dois"],
                    review_id=rid,
                )
                status_res = await _call_tool(build_server, Client, "review_status", review_id=rid)
                retracted_summary = res.get("summary", {}).get("retracted", 0)
                not_found_summary = res.get("summary", {}).get("not_found", 0)
                retracted_in_status = bool(status_res.get("dois", {}).get("retracted"))
                if retracted_summary > 0:
                    seeded_detections[cid] = {
                        "detected": True,
                        "signal": "retracted_doi_flagged",
                        "detail": (
                            f"summary.retracted={retracted_summary}, "
                            f"review_status_retracted={retracted_in_status}"
                        ),
                    }
                elif not_found_summary > 0:
                    seeded_detections[cid] = {
                        "detected": True,
                        "signal": "doi_not_found",
                        "detail": f"summary.not_found={not_found_summary}",
                    }
                else:
                    seeded_detections[cid] = {
                        "detected": False,
                        "signal": "none",
                        "detail": f"summary={res.get('summary')}",
                    }
            else:
                raise ValueError(f"unsupported seeded case tool: {tool}")

        run_record = {
            "metadata": {
                "workflow": "citeproof_mcp_offline_audit",
                "model_version": "none (deterministic MCP server only)",
                "client_version": "in-memory-mcp-client",
                "citeproof_version": __version__,
                "dataset_version": dataset["dataset_version"],
                "dataset_sha256": dataset_sha256,
                "run_date": date.today().isoformat(),
            },
            "reviews": reviews_output,
            "seeded_detections": seeded_detections,
            "limitations": [
                "Offline audit-layer run: executes CiteProof MCP tools directly on frozen fixtures with mocked Crossref payloads.",
                "Does not run live Claude Science web/literature search or LLM extraction; therefore makes no claim about live retrieval or end-to-end LLM superiority.",
                "Live baseline vs. CiteProof comparisons must be recorded separately under PROTOCOL.md and scored with --compare.",
            ],
        }
        return score_run(run_record, dataset, dataset_sha256)
    finally:
        core._verify_dois_lib = prev_verify
        if prev_home is None:
            os.environ.pop("CITEPROOF_MCP_HOME", None)
        else:
            os.environ["CITEPROOF_MCP_HOME"] = prev_home


def run_offline_audit_benchmark(
    dataset: dict[str, Any],
    dataset_sha256: str,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Run the offline CiteProof MCP audit-layer benchmark and return the scored report."""
    if work_dir is not None:
        return asyncio.run(_run_offline_audit_async(dataset, dataset_sha256, Path(work_dir)))
    with tempfile.TemporaryDirectory(prefix="citeproof-cochrane-bench-") as tmp:
        return asyncio.run(_run_offline_audit_async(dataset, dataset_sha256, Path(tmp)))


def format_markdown_report(report: dict[str, Any]) -> str:
    """Render a scored benchmark report as concise Markdown with per-case details and limitations."""
    meta = report["metadata"]
    recall = report["aggregate_recall"]
    ext = report["aggregate_extraction"]
    seeded = report["seeded_errors"]
    counts = seeded["counts"]

    lines = [
        "# Cochrane Benchmark Report",
        "",
        "## Run Metadata",
        f"- Workflow: `{meta.get('workflow', 'unknown')}`",
        f"- Model version: `{meta.get('model_version', 'unknown')}`",
        f"- Client version: `{meta.get('client_version', 'unknown')}`",
        f"- CiteProof version: `{meta.get('citeproof_version', 'unknown')}`",
        f"- Dataset version: `{report['dataset_version']}` (`{report['dataset_sha256'][:12]}...`)",
        f"- Run date: `{meta.get('run_date', 'unknown')}`",
        "",
        "## Aggregate Metrics",
        f"- Study recall: {recall['found_count']}/{recall['expected_count']} ({recall['recall']})",
        f"- Extraction exact study matches: {ext['studies_exact_match']}/{ext['studies_evaluated']} ({ext['study_match_rate']})",
        f"- Extraction field accuracy: {ext['fields_matched']}/{ext['fields_checked']} ({ext['field_accuracy']})",
        (
            f"- Seeded-error detection: {counts['tp']}/{seeded['seeded_error_count']} "
            f"(rate={seeded['detection_rate']}, FN={counts['fn']})"
        ),
        (
            f"- Clean negative controls: {counts['tn']}/{seeded['clean_control_count']} clean "
            f"(FP={counts['fp']}, false_positive_rate={seeded['false_positive_rate']})"
        ),
        "",
        "## Per-Review Results",
        "| Review | Included Recall | Extracted Studies Exact | Fields Matched |",
        "|---|---:|---:|---:|",
    ]
    for rid, item in report["per_review"].items():
        r = item["study_recall"]
        e = item["extraction_accuracy"]
        lines.append(
            f"| {rid} | {r['found_count']}/{r['expected_count']} ({r['recall']}) "
            f"| {e['studies_exact_match']}/{e['studies_evaluated']} "
            f"| {e['fields_matched']}/{e['fields_checked']} |"
        )

    lines.extend(
        [
            "",
            "## Seeded-Error & Negative-Control Cases",
            "| Case ID | Review | Category | Expected Error | Outcome | Observed Signal |",
            "|---|---|---|---|---|---|",
        ]
    )
    for case in seeded["per_case"]:
        lines.append(
            f"| `{case['case_id']}` | {case['review_id']} | `{case['category']}` "
            f"| {case['is_error']} | **{case['outcome']}** | `{case['observed_signal']}` |"
        )

    lines.extend(["", "## Failure Cases"])
    if report["failure_cases"]:
        for fail in report["failure_cases"]:
            lines.append(f"- `{fail}`")
    else:
        lines.append("- None.")

    if report["warnings"]:
        lines.extend(["", "## Warnings"])
        for w in report["warnings"]:
            lines.append(f"- {w}")

    lines.extend(["", "## Limitations"])
    for lim in report["limitations"]:
        lines.append(f"- {lim}")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Score recorded Cochrane benchmark runs or run the offline CiteProof MCP audit benchmark."
    )
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET, help="Path to frozen dataset JSON.")
    parser.add_argument("--format", choices=("json", "markdown"), default="json", help="Output format.")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--run-offline-audit",
        action="store_true",
        help="Run the offline CiteProof MCP audit-layer benchmark against the frozen fixtures.",
    )
    group.add_argument("--score", type=Path, help="Score one recorded workflow run JSON file.")
    group.add_argument(
        "--compare",
        nargs=2,
        metavar=("BASELINE_JSON", "CITEPROOF_JSON"),
        type=Path,
        help="Score and compare a baseline run JSON and a CiteProof run JSON.",
    )

    args = parser.parse_args(argv)
    dataset, digest = load_dataset(args.dataset)

    if args.run_offline_audit:
        report = run_offline_audit_benchmark(dataset, digest)
        if args.format == "markdown":
            sys.stdout.write(format_markdown_report(report))
        else:
            sys.stdout.write(json.dumps(report, indent=2) + "\n")
        return 0

    if args.score:
        run_record = json.loads(args.score.read_text(encoding="utf-8"))
        report = score_run(run_record, dataset, digest)
        if args.format == "markdown":
            sys.stdout.write(format_markdown_report(report))
        else:
            sys.stdout.write(json.dumps(report, indent=2) + "\n")
        return 0

    baseline_raw = json.loads(args.compare[0].read_text(encoding="utf-8"))
    citeproof_raw = json.loads(args.compare[1].read_text(encoding="utf-8"))
    comparison = compare_runs(
        score_run(baseline_raw, dataset, digest),
        score_run(citeproof_raw, dataset, digest),
    )
    sys.stdout.write(json.dumps(comparison, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
