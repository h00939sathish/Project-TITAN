# Daily Alpha Research & EOD Debate Loop Specification

> **Owner:** Research Platform & Operations Reliability
> **Status:** Proposed (2026-12-01) — Pending ADR-043 acceptance
> **Date:** 2026-12-01
> **Depends on:** ADR-028, ADR-031, ADR-033, ADR-037, ADR-042, ADR-043
> **Boundary:** Offline daily trial budgeting, post-close Alpaca Paper/Shadow fact aggregation, advisory multi-model deliberation, and deterministic strategy grading. Holds zero broker order-submission authority.

## Boundary / Ownership

- **Owns:** `DailyTrialLedger`, `AlpacaEodFactCollector`, `MultiModelDebateRunner`, `StrategyGrader`.
- **Never Touches:** `PaperTradingEngine.submit_intent`, `RiskGate` limits, `PromotionCertificateRegistry` signing keys, or `research/protocol_WF_v2_PRE_FROZEN.md`.

## State Machine & Contracts

- **Trial Admission:** `ADMITTED` | `REJECTED_DAILY_CAP` | `REJECTED_EXCLUDED_FAMILY` | `REJECTED_DUPLICATE_ID`
- **Debate Status:** `COMPLETE` (all configured seats returned valid structured JSON within timeout) | `INCOMPLETE` (one or more seats errored/timed out; missing seats recorded explicitly)
- **Strategy Grade:** `KEEP` | `WATCH` | `RETIRE` | `PROMOTE_CANDIDATE`

## Metrics, Verification, Rollback

- **Metrics:** `research.trial_ledger.admitted`, `research.trial_ledger.rejected`, `eod_debate.status{COMPLETE|INCOMPLETE}`, `strategy_grader.grade{KEEP|WATCH|RETIRE|PROMOTE_CANDIDATE}`.
- **Verification:** Run `.venv/Scripts/python.exe -m pytest tests/research/test_trial_ledger.py tests/operations/test_alpaca_eod_facts.py tests/research/test_eod_debate.py tests/research/test_strategy_grader.py -v` and `.venv/Scripts/python.exe scripts/check_adr_gate.py`.
- **Rollback:** Revert `scripts/run_eod_report.sh` to invoke `scripts/daily_telegram_report.py` only; keep ledger and report archives intact.
