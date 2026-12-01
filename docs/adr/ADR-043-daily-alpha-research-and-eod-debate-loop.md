# ADR-043: Governed Daily Alpha Research, Shadow Tournament, and EOD Multi-Model Debate

- **Status:** Accepted (2026-12-01) — Architecture Council, Research Platform, and Risk Owner ("approve as both")
- **Date:** 2026-12-01
- **Owners:** Architecture Council, Research Platform, Risk Owner
- **Decision scope:** `src/titan/research/trial_ledger.py`, `src/titan/operations/alpaca_eod_facts.py`, `src/titan/research/eod_debate.py`, `src/titan/research/second_brain_debate.py`, `src/titan/research/strategy_grader.py`, `scripts/run_eod_debate.py`, `scripts/run_eod_report.sh`
- **Supersedes / superseded by:** Complements ADR-028, ADR-031, ADR-033, ADR-037, and ADR-042

## Context

Project TITAN's research queue (`research/queue.toml`) is stalled on `EXP-00033` (absorbing negative result), `scripts/hourly_council_telegram_daemon.py` outputs hardcoded static model strings, and `scripts/run_eod_report.sh` reports IBKR logs without an Alpaca Paper EOD review. Enabling daily strategy discovery and multi-model EOD deliberation requires preventing OOS data snooping, preserving AI advisory boundaries, and disallowing fabricated model opinions.

## Evidence

- `research/queue.toml` and `docs/adr/ADR-037-nightly-research-queue.md`: prior directional OHLCV families (`EXP-00016`..`00027`, `CRYPTO-001`..`003`, `EQ-009`, `EXP-00033`) terminated in absorbing `negative_result` states and must not be re-mined post-hoc.
- `scripts/hourly_council_telegram_daemon.py` and `scripts/run_eod_report.sh`: existing reporting lacked live Alpaca Paper EOD telemetry and previously hardcoded placeholder seat text instead of live seat execution or explicit `INCOMPLETE` degradation.
- `src/titan/backtest/alpaca_equity_costs.py`: defines `AlpacaEquityCostModel.standard_retail()` (`1.00 bps` half-spread + `0.50 bps` slippage = `1.50 bps` baseline) and `AlpacaEquityCostModel.stressed_adverse()` (`3.00 bps` half-spread + `1.50 bps` slippage = `4.50 bps` stressed ceiling).
- Evidence grade: unit/integration coverage in `tests/research/` and `tests/operations/` verifies deterministic ledger caps, fact collection, fail-honest debate fallback, Second Brain `debate_loop` / `deliberation` bridge (`src/titan/research/second_brain_debate.py`), and grading rules; unresolved uncertainty remains on live multi-provider LLM seat availability/quotas until each seat CLI is healthy in Second Brain.

## Decision

1. **Bounded Daily Research Budget:** Allow at most `2` new preregistered hypotheses per UTC trading day (`research/trial_ledger.jsonl`) with atomic reservation records on `admit()` so daily caps and duplicate guards hold before outcomes are recorded. Reject closed OHLCV directional families (`EXP-00016`..`00027`, `CRYPTO-001`..`003`, `EQ-009`, `EXP-00033`). Apply Bonferroni/FDR haircut across cumulative outcome trials.
2. **Shadow-First Admission:** Canonical backtest survivors enter `ShadowDeployer` + `TournamentManager` telemetry immediately. Real Alpaca Paper routing remains gated on `ADR-042` acceptance and human-signed `PromotionCertificate`s.
3. **Fail-Honest EOD Multi-Model Debate:** Collect deterministic Alpaca Paper fills, positions, and shadow trades post-close (16:05 ET), invoke configured model seats via `src/titan/research/second_brain_debate.py` (`run_second_brain_eod_debate`) bridging to Second Brain's `debate_loop` / `deliberation` room (or `MultiModelDebateRunner` under `--backend unavailable`), and mark status `INCOMPLETE` if any seat or vault is unavailable, busy, or returns invalid/empty output.
4. **Deterministic Grading:** Grade strategies deterministically (`KEEP`, `WATCH`, `RETIRE`, `PROMOTE_CANDIDATE`) from realized/shadow net Sharpe, drawdown, soak duration/trade count, and slippage drift anchored to `AlpacaEquityCostModel` defaults (`1.50 bps` baseline = `half_spread_bps + slippage_bps`, `<= 3.00 bps` required for `PROMOTE_CANDIDATE`, `3.01..4.50 bps` demoted to `WATCH`, and `> 4.50 bps` stressed ceiling triggering `RETIRE`).

## Alternatives and trade-offs

- **Unbounded daily hypothesis generation:** Rejected because repeated post-hoc parameter sweeps inflate multiple-testing false discovery rates and violate `ADR-031` / `ADR-033`.
- **Single-model EOD summary or silent fallback text when a seat fails:** Rejected because substituting hardcoded or fallback opinions masks model outages; marking `INCOMPLETE` preserves operational honesty at the cost of partial transcripts when an endpoint is down.
- **Allowing LLM debate seats to approve or size capital directly:** Rejected per `ADR-028` and `OPERATING_PRINCIPLES.md`; deterministic rules and human-signed certificates retain exclusive promotion authority.

## Consequences

- **Positive:** Prevents daily trial budget bypasses, isolates EOD fact telemetry from broker order-submission paths, and surfaces missing debate seats and slippage drift deterministically.
- **Negative / Migration:** Daily research throughput is capped at `2` hypotheses per UTC day, and EOD runs emit `INCOMPLETE` whenever any Second Brain seat/vault is unavailable or `--backend unavailable` is selected in `scripts/run_eod_debate.py` (`TITAN_DEBATE_SEATS`).

## Validation and operations

- **Tests:** Unit and integration tests in `tests/research/test_trial_ledger.py`, `tests/operations/test_alpaca_eod_facts.py`, `tests/research/test_eod_debate.py`, `tests/research/test_second_brain_debate.py`, and `tests/research/test_strategy_grader.py`; governance check via `.venv/Scripts/python.exe scripts/check_adr_gate.py`.
- **Monitoring:** Track and alert on `research.trial_ledger.admitted`, `research.trial_ledger.rejected` (tagged by `reason_code`), `eod_debate.runs{status}` (`COMPLETE` vs `INCOMPLETE`), and `strategy_grader.grades{grade}` (`RETIRE` / `PROMOTE_CANDIDATE`).
- **Rollback:** Disable `scripts/run_eod_debate.py` invocation in `scripts/run_eod_report.sh`; retain `research/trial_ledger.jsonl` and `research/eod_reports/` append-only logs untouched.

## Approval

Accepted on 2026-12-01 by the user acting as **Architecture Council**, **Research Platform**, and **Risk Owner** ("approve as both"). Does not authorize self-issued `PromotionCertificate`s, bypass `ADR-042` / `RiskGate` controls, reopen closed OHLCV hypotheses, or enable live multi-model seat credentials until adapters and PIT hypothesis data are configured.
