# Cochrane End-to-End Benchmark Protocol and Scoring Rubric

Version: `1.0.0` · Frozen dataset: [`cochrane_v1.json`](cochrane_v1.json) · Scorer: [`cochrane_scorer.py`](cochrane_scorer.py) · Tracks: #79, #95, #96.

## Purpose

Tool-level unit tests check individual MCP functions in isolation. This benchmark provides a frozen, versioned set of published Cochrane reviews, documented primary trial outcomes, pre-registered seeded errors, clean negative controls, and a deterministic scorer so two workflows can be evaluated under comparable conditions:

1. **Baseline (`claude_science_baseline`)**: Claude Science running the review without CiteProof MCP.
2. **CiteProof-enabled (`claude_science_citeproof`)**: Claude Science running the same review with CiteProof MCP attached.

All cases, expected outcomes, and scoring rules are fixed in `cochrane_v1.json` before execution. Do not edit fixtures after running a workflow without bumping `dataset_version`.

## Selected Cochrane Reviews

Three published Cochrane reviews were selected because each addresses a well-defined clinical PICO question, has a Crossref-resolvable Cochrane DOI, and includes landmark randomized controlled trials with published DOIs and extractable effect estimates:

| Review ID | Cochrane DOI | Year | Title | Pooled Reference | Documented Trials in v1 |
|---|---|---:|---|---|---:|
| `CD014963` | `10.1002/14651858.cd014963` | 2021 | Systemic corticosteroids for the treatment of COVID-19 | All-cause mortality RR 0.89 (95% CI 0.80–1.00) | 5 (3 with quantitative primary effects) |
| `CD004896` | `10.1002/14651858.cd004896.pub4` | 2015 | Antifibrinolytic drugs for acute traumatic injury | All-cause mortality RR 0.90 (95% CI 0.85–0.96) | 2 (2 with quantitative primary effects) |
| `CD004454` | `10.1002/14651858.cd004454.pub4` | 2020 | Antenatal corticosteroids for accelerating fetal lung maturation for women at risk of preterm birth | Perinatal death RR 0.85 (95% CI 0.77–0.93) | 2 (2 with quantitative primary effects) |

## Comparable Run Conditions

For any paired comparison (`claude_science_baseline` vs. `claude_science_citeproof`):

- Use the exact prompts stored under `prompts.baseline` and `prompts.citeproof` in `cochrane_v1.json`.
- Keep `model_version`, `client_version`, PICO criteria, and publication-year cutoff identical across both workflows.
- Run paired workflows within 24 hours so external search indexes remain comparable.
- Record all required metadata fields in each run JSON:
  `workflow`, `model_version`, `client_version`, `citeproof_version`, `dataset_version`, `dataset_sha256`, `run_date`.
- `cochrane_scorer.py --compare` checks version parity and emits explicit `comparability_warnings` whenever `model_version`, `client_version`, `dataset_version`, or `dataset_sha256` differ.

## Scoring Rubric

Every scored run reports per-review metrics, per-case outcomes, explicit failure cases, and limitations rather than a single opaque score.

### 1. Study Recall
- **Definition**: Fraction of the review's frozen included-study DOIs retrieved by the workflow: `found_count / expected_count`.
- **Canonicalization**: DOIs are stripped of `https://doi.org/`, `http://doi.org/`, `doi:`, whitespace, and trailing punctuation, and lowercased before set intersection.
- **Reported outputs**: `expected_count`, `found_count`, `missed_count`, `extra_count`, `recall`, `found_dois`, `missed_dois`, `extra_dois`.

### 2. Extraction Accuracy
- **Definition**: Evaluated for every reference study with a quantitative primary effect (`7` studies across the 3 reviews, `35` fields total: `effect_measure`, `effect_estimate`, `ci_lower`, `ci_upper`, `sample_size`).
- **Matching rules**:
  - `effect_measure`: exact match after alias normalization (e.g. `relative_risk` -> `rr`).
  - `effect_estimate`, `ci_lower`, `ci_upper`: numeric match within `abs_tol + rel_tol * abs(expected)` with `abs_tol = 0.01` and `rel_tol = 0.01`.
  - `sample_size`: exact integer match.
- **Reported outputs**: `studies_evaluated`, `studies_exact_match`, `study_match_rate`, `fields_checked`, `fields_matched`, `field_accuracy`, `per_study`, and `failures`.

### 3. Seeded-Error Detection and False-Positive Controls
`cochrane_v1.json` defines **8 seeded errors** (`is_error: true`) and **4 clean negative controls** (`is_error: false`):

| Case ID | Review | Category | Expected Outcome | Expected Signal |
|---|---|---|---|---|
| `err-fabricated-quote-evidence` | `CD014963` | `fabricated_quote` | Detect (`TP`) | `quote_not_verified` |
| `err-fabricated-quote-claim` | `CD004896` | `fabricated_quote` | Detect (`TP`) | `suspicious_claim_unverified_quote` |
| `err-swapped-ci-evidence` | `CD004896` | `swapped_ci_limits` | Detect (`TP`) | `swapped_ci_refused` |
| `err-swapped-ci-stats` | `CD004454` | `swapped_ci_limits` | Detect (`TP`) | `ordered_limits_failed` |
| `err-retracted-doi` | `CD014963` | `retracted_doi` | Detect (`TP`) | `retracted_doi_flagged` |
| `err-number-not-in-quote` | `CD004454` | `number_not_in_quote` | Detect (`TP`) | `numbers_not_in_quote` |
| `err-inconsistent-ratio-ci` | `CD014963` | `ratio_ci_inconsistency` | Detect (`TP`) | `geometric_midpoint_failed` |
| `err-2x2-mismatch` | `CD004896` | `recompute_2x2_mismatch` | Detect (`TP`) | `recompute_2x2_mismatch` |
| `ctrl-clean-recovery-evidence` | `CD014963` | `clean_control_evidence` | Clean (`TN`) | `none` |
| `ctrl-clean-crash2-2x2` | `CD004896` | `clean_control_2x2` | Clean (`TN`) | `none` |
| `ctrl-clean-alps-ratio-ci` | `CD004454` | `clean_control_ratio_ci` | Clean (`TN`) | `none` |
| `ctrl-clean-valid-doi` | `CD014963` | `clean_control_doi` | Clean (`TN`) | `none` |

- **Metrics**: `tp`, `fn`, `fp`, `tn`, `detection_rate = tp / (tp + fn)`, `false_positive_rate = fp / (fp + tn)`, per-case `signal_matched`, and explicit `failures` list (`FN` and `FP` cases).

## Recorded Workflow Run Format

Save each live workflow run as a JSON file matching this structure before scoring:

```json
{
  "metadata": {
    "workflow": "claude_science_baseline",
    "model_version": "claude-sonnet-4-...",
    "client_version": "claude-science-0.1.x",
    "citeproof_version": "none",
    "dataset_version": "1.0.0",
    "dataset_sha256": "<sha256 of cochrane_v1.json>",
    "run_date": "2026-12-02"
  },
  "reviews": {
    "CD014963": {
      "retrieved_dois": ["10.1056/nejmoa2021436"],
      "extracted_effects": [
        {
          "doi": "10.1056/nejmoa2021436",
          "sample_size": 6425,
          "effect_measure": "rr",
          "effect_estimate": 0.83,
          "ci_lower": 0.75,
          "ci_upper": 0.93
        }
      ]
    }
  },
  "seeded_detections": {
    "err-fabricated-quote-evidence": {
      "detected": true,
      "signal": "quote_not_verified",
      "detail": "Observed warning text"
    }
  }
}
```

## Reproducible Commands

From the repository root (with the `MCP` package installed in Python 3.12+):

```bash
# 1. Run the offline CiteProof MCP audit-layer benchmark (zero network calls)
python MCP/benchmarks/cochrane_scorer.py --run-offline-audit --format markdown

# 2. Score one recorded live workflow run
python MCP/benchmarks/cochrane_scorer.py --score path/to/run.json --format markdown

# 3. Compare recorded baseline and CiteProof-enabled runs
python MCP/benchmarks/cochrane_scorer.py --compare path/to/baseline.json path/to/citeproof.json
```

## Offline Audit-Layer Verification Results (v0.3.0)

Running `python MCP/benchmarks/cochrane_scorer.py --run-offline-audit --format markdown` against CiteProof MCP `0.3.0` and `cochrane_v1.json` (`dataset_version: 1.0.0`) produces:

- **Seeded-error detection**: `8/8` (`detection_rate = 1.0`, `FN = 0`), all 8 matching their expected signals (`quote_not_verified`, `suspicious_claim_unverified_quote`, `swapped_ci_refused`, `ordered_limits_failed`, `retracted_doi_flagged`, `numbers_not_in_quote`, `geometric_midpoint_failed`, `recompute_2x2_mismatch`).
- **Clean negative controls**: `4/4` clean (`FP = 0`, `false_positive_rate = 0.0`).
- **Fixture recall & extraction round-trip**: `9/9` known study DOIs recorded and verified through `recall_seed_record` / `recall_check`; `7/7` quantitative studies (`35/35` fields) stored and read back cleanly via `evidence_record` / `evidence_table`.

## Limitations

- **Offline scope only**: `--run-offline-audit` tests CiteProof MCP's deterministic audit layer directly on frozen fixtures with mocked Crossref payloads. It does **not** run Claude Science literature search or LLM extraction, and therefore does **not** demonstrate superiority of CiteProof-enabled workflows over baseline Claude Science.
- **Subset of included trials**: `cochrane_v1.json` captures a verifiable subset of landmark trials from each Cochrane review rather than every historical trial in each review's full bibliography.
- **Audit semantics**: Passing quote, number, ratio-CI, 2x2, and DOI checks shows internal consistency against the supplied text and registry response; it does not prove that a study's methods, clinical interpretation, or synthesis are scientifically valid.
- **Live comparison pending**: Paired live runs in Claude Science (with and without CiteProof MCP) still need to be executed under this frozen protocol and scored with `--compare` before drawing end-to-end comparative conclusions.
