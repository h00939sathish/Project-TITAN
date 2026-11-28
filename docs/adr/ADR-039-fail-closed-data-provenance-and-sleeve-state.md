# ADR-039: Fail-Closed Data Provenance Separation and Truthful Sleeve State

- **Status:** Accepted (2026-11-28) — Architecture Council and Risk Owner ("approve as both")
- **Date:** 2026-11-28
- **Owners:** Architecture Council, Risk Owner, Research Platform, Operations Platform
- **Decision scope:** Factor PIT provenance vs exploratory proxy separation (`pead_factor.py`, `daily_rebalance.py`, `run_live_paper_session.py`), tournament/sleeve telemetry honesty (`crypto_sleeve.py`, `options_sleeve.py`, `india_sleeve.py`, `tournament_manager.py`, `run_tournament_dashboard.py`), and ledger integrity
- **Supersedes / superseded by:** Complements ADR-0001, ADR-0005, ADR-026, ADR-028, ADR-029, ADR-030, and ADR-032; changes no certificate or live-execution authority

---

## Context

Task 0–1 forensic inspection (recorded in `docs/superpowers/plans/2026-11-23-live-trading-path-hardening.md`) identified five truthfulness and fail-closed gaps outside the `PaperTradingEngine` core:

1. **Implicit proxy fallback in equities factor scoring (`src/titan/research/pead_factor.py:40-123`):** `calculate_pead_factor` falls back to a 63-bar abnormal-jump return proxy whenever `events_df` is `None` or empty. In addition, `scripts/run_live_paper_session.py` loads `us_sp50_earnings_events_v1.parquet` without verifying the SHA-256 checksum inside `us_sp50_earnings_pit_v1.json` or validating non-empty/non-stale PIT event coverage, even while `EQ-009` itself carries an absorbing `negative_result` verdict (`mechanism_failure`).
2. **Synthetic price fabrication and timeframe mismatch in Crypto (`scripts/run_tournament_dashboard.py:31-54`, `src/titan/tournament/crypto_sleeve.py`):** `fetch_crypto_bars` requests `TimeFrame.Hour` (`1h`) bars despite claiming `4h`, and on API errors fabricates `[60000.0 + i * 100 for i in range(30)]`. Directional OHLCV crypto rules remain closed (`ADR-029`, `ADR-032`).
3. **Hardcoded fake pricing in Options (`src/titan/tournament/options_sleeve.py:50-111`):** `OptionsSleeveEngine` synthesizes `BULL_PUT_SPREAD` candidates using fallback `spy_price=580.0` (or `588.0`), hardcoded expiry `"2026-12-18"`, and constant credit `$0.85/share` without option chains, bid/ask quotes, or pricing inputs.
4. **Silent overwrite of corrupted/over-cap India ledger (`src/titan/tournament/india_sleeve.py:84-105`):** On JSON parse or I/O errors, `load_or_init_state()` silently overwrites `.titan_india_state.json` with a hardcoded ₹497,936 seed despite `allocated_capital_inr = 100_000.0` (`~5x` over cap).
5. **Fabricated active tournament telemetry (`src/titan/tournament/tournament_manager.py`, `scripts/run_tournament_dashboard.py:103-134`):** All sleeves report `status="ACTIVE (...)"`, target budgets masquerade as `current_value_usd`, candidate rebalance deltas are counted as `active_orders_count`, and hardcoded values (`orders_count=13`, `total_fees=15.94`, `"Daemon task task-798 is active"`) are printed cleanly regardless of runtime state.

---

## Evidence

- `docs/superpowers/plans/2026-11-23-live-trading-path-hardening.md` (Findings 3–6 and Task 3)
- `research/equities/results/EQ-009-evidence-bundle.json` (`verdict="negative_result"`, `failure_mode="mechanism_failure"`)
- `research/equities/manifests/us_sp50_earnings_pit_v1.json` & `us_sp50_earnings_events_v1.parquet` (`coverage_to="2024-12-31"`, `sha256="e1729f293666cba6b6ed4e4cdf07981b94e0606f5ce15d6ffc7d98b456ffd052"`)
- `specifications/SleeveTelemetryAndDataProvenance.spec.md`

---

## Decision

1. **Strict PIT vs Exploratory Proxy Separation (`pead_factor.py`):**
   - Split the 63-bar abnormal-return proxy out into an explicitly non-qualifying helper `calculate_exploratory_pead_proxy(...)`.
   - Enforce fail-closed PIT input validation in `calculate_pead_factor(...)` (`events_df` must be non-empty with valid required columns and matched observations; raises `PitDataProvenanceError` otherwise).
   - Enforce manifest SHA-256 verification and PIT non-empty/coverage validation in `DailyRebalanceOrchestrator` and `run_live_paper_session.py`, returning a reason-coded no-intent `RebalanceSummary` (`compliance_approved=False`, zero intents submitted) on any failure.
   - Keep `EQ-009` closed; neither candidate generation nor pipeline wiring implies promotion or live eligibility.
2. **Crypto Sleeve Fail-Closed Boundary (`crypto_sleeve.py`, `run_tournament_dashboard.py`):**
   - Delete synthetic linear-ramp bar generation completely.
   - Provider failures, empty/short series, or timeframe mismatch (`!= 4h`) produce empty `delta_orders`, empty `target_weights`, and explicit failure reason codes (`CRYPTO_PROVIDER_ERROR`, `CRYPTO_INSUFFICIENT_BARS`, `CRYPTO_TIMEFRAME_MISMATCH`).
   - Default `CryptoSleeveEngine.enabled = False` (`status="DISABLED"`) unless explicitly authorized under a non-reopened hypothesis and certificate; `1h` bars never substitute for `4h`.
3. **Options Sleeve Disablement (`options_sleeve.py`):**
   - Default `OptionsSleeveEngine.enabled = False` (`status="DISABLED"`, `candidate_spread=None`).
   - Refuse candidate construction when option-chain contract quotes (`bid`, `ask`, `expiration_date`, verified underlying mark) are absent; remove hardcoded `SPY=580.0/588.0`, constant `$0.85` credit, and unverified win-rate/theta displays.
4. **India Virtual Ledger Integrity (`india_sleeve.py`):**
   - Validate ledger JSON syntax, schema, non-negative quantities/prices, and capital cap (`allocated_capital_inr`) strictly before evaluation.
   - On missing/corrupt/over-cap state, halt evaluation cleanly (`status="HALTED"`, error message + file path preserved), NEVER overwriting or reseeding `.titan_india_state.json`; remove the ₹497,936 hardcoded fallback seed.
5. **Authoritative Tournament Scoreboard (`tournament_manager.py`, `run_tournament_dashboard.py`):**
   - Populate positions, active orders, values, fees, and unrealized PnL only from authoritative broker/ledger inputs (or explicit `UNAVAILABLE` / `SHADOW_ONLY` / `DISABLED` status).
   - Candidate rebalance deltas must never increment `active_orders_count`. Remove hardcoded `13 orders`, `$15.94 fees`, and `"Daemon task task-798 is active"`.

---

## Alternatives and Trade-offs

- **Keep `events_df=None` proxy fallback with a log warning:** Rejected because silent proxy substitution in the rebalance pipeline broke reproducibility and could route live/paper rebalance orders without true PIT events.
- **Keep `CryptoSleeveEngine` / `OptionsSleeveEngine` active in shadow telemetry:** Rejected because neither directional OHLCV crypto (`CRYPTO-001`..`003`) nor synthetic fixed-credit SPY spreads have valid OOS evidence or verified market feeds; displaying `ACTIVE` or counting candidate orders misleads operators.
- **Auto-reset `.titan_india_state.json` on JSON corruption:** Rejected because silently overwriting corrupt or over-cap state destroys forensic evidence and creates phantom INR balances (`₹497k` vs `₹100k` cap).

---

## Consequences

- **Positive:** Eliminates silent synthetic data/price fallbacks, prevents unverified PIT proxies in rebalance execution, protects `.titan_india_state.json` from destructive overwrites, and ensures tournament dashboards report truthful state (`DISABLED` / `SHADOW_ONLY` / `UNAVAILABLE` / `HALTED`).
- **Negative / Migration:** Existing tests in `tests/operations/test_daily_rebalance.py`, `tests/operations/test_live_paper_runner.py`, `tests/research/test_pead_factor.py`, `tests/backtest/test_factor_simulator_alpaca.py`, and `tests/tournament/test_{tournament,india_sleeve}.py` that previously relied on `events_df=None`, linear crypto ramps, or hardcoded options defaults must be updated to supply verified fixtures or invoke explicit exploratory helpers; touching `pead_factor.py` also requires refreshing `research/strategies/manifests/daily-rebalance.v1.json`.

---

## Validation and Operations

- **Tests:** Update and run `tests/research/test_pead_factor.py`, `tests/tournament/test_tournament.py`, `tests/tournament/test_india_sleeve.py`, plus `tests/operations/test_daily_rebalance.py`, `tests/operations/test_live_paper_runner.py`, `tests/backtest/test_factor_simulator_alpaca.py`, and `scripts/check_adr_gate.py`.
- **Monitoring:** Emit `data.pit_provenance_rejections`, `sleeve.telemetry_failures`, and `tournament.sleeve_status`. Alert on any PIT mismatch/empty event, India ledger corruption/cap breach, or unexpected active transition.
- **Rollback:** Revert Task 3 commits while keeping execution certificates disabled (`ADR-028`) and preserving all event stores, manifests, and `.titan_india_state.json`.

---

## Approval

Accepted on 2026-11-28 by the user acting as both **Architecture Council** and **Risk Owner** ("approve as both"). Does not authorize certificate issuance, reopen `EQ-009` / `CRYPTO-001`..`003`, or enable automated paper/live orders.
