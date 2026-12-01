# ADR-043: Governed Daily Alpha Research, Shadow Tournament, and EOD Multi-Model Debate

- **Status:** Proposed (2026-12-01) — Pending Architecture Council, Research Platform, and Risk Owner acceptance
- **Date:** 2026-12-01
- **Owners:** Architecture Council, Research Platform, Risk Owner
- **Decision scope:** `src/titan/research/trial_ledger.py`, `src/titan/operations/alpaca_eod_facts.py`, `src/titan/research/eod_debate.py`, `src/titan/research/strategy_grader.py`, `scripts/run_eod_debate.py`, `scripts/run_eod_report.sh`
- **Supersedes / superseded by:** Complements ADR-028, ADR-031, ADR-033, ADR-037, and ADR-042

## Context

Project TITAN's research queue (`research/queue.toml`) is stalled on `EXP-00033` (absorbing negative result), `scripts/hourly_council_telegram_daemon.py` outputs hardcoded static model strings, and `scripts/run_eod_report.sh` reports IBKR logs without an Alpaca Paper EOD review. Enabling daily strategy discovery and multi-model EOD deliberation requires preventing OOS data snooping, preserving AI advisory boundaries, and disallowing fabricated model opinions.

## Decision

1. **Bounded Daily Research Budget:** Allow at most `2` new preregistered hypotheses per UTC trading day (`research/trial_ledger.jsonl`). Reject closed OHLCV directional families (`EXP-00016`..`00027`, `CRYPTO-001`..`003`, `EQ-009`, `EXP-00033`). Apply Bonferroni/FDR haircut across cumulative trials.
2. **Shadow-First Admission:** Canonical backtest survivors enter `ShadowDeployer` + `TournamentManager` telemetry immediately. Real Alpaca Paper routing remains gated on `ADR-042` acceptance and human-signed `PromotionCertificate`s.
3. **Fail-Honest EOD Multi-Model Debate:** Collect deterministic Alpaca Paper fills, positions, and shadow trades post-close (16:05 ET), invoke every configured model seat, and mark status `INCOMPLETE` if any seat is unavailable.
4. **Deterministic Grading:** Grade strategies deterministically (`KEEP`, `WATCH`, `RETIRE`, `PROMOTE_CANDIDATE`) from realized/shadow net Sharpe, slippage drift vs `AlpacaEquityCostModel`, and drawdown.

## Validation and Operations

- **Tests:** Unit and integration tests in `tests/research/test_trial_ledger.py`, `tests/operations/test_alpaca_eod_facts.py`, `tests/research/test_eod_debate.py`, and `tests/research/test_strategy_grader.py`; governance check via `.venv/Scripts/python.exe scripts/check_adr_gate.py`.
- **Monitoring:** Alert on `eod_debate.incomplete_runs`, `trial_ledger.daily_cap_rejected`, and `strategy_grader.retired_count`.
- **Rollback:** Disable `scripts/run_eod_debate.py` invocation in `scripts/run_eod_report.sh`; retain `research/trial_ledger.jsonl` and `research/eod_reports/` append-only logs untouched.
