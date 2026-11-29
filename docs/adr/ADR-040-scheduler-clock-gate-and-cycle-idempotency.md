# ADR-040: Fail-Closed Scheduler Session Validation and Persistent Cycle Idempotency

- **Status:** Accepted (2026-11-28) — Architecture Council and Risk Owner ("approve as both")
- **Date:** 2026-11-28
- **Owners:** Operations Platform, Execution Reliability, Architecture Council, Risk Owner
- **Decision scope:** `scripts/schedule_alpaca_rebalance.py` clock/calendar admission, post-wait revalidation, dependency injection, and persistent cycle-level duplicate suppression
- **Supersedes / superseded by:** Complements ADR-020, ADR-028, and ADR-039; changes no order admission or certificate rules

---

## Context

Task 0 and Task 4 analysis of `scripts/schedule_alpaca_rebalance.py` revealed four structural gaps:

1. **Latent fail-open market-closed path (`scripts/schedule_alpaca_rebalance.py:84-87`):** When the trigger window arrives and `not clock.is_open`, the scheduler prints a `WARNING` and proceeds directly into `run_live_paper_rebalance(dry_run=dry_run)`.
2. **No post-wait clock revalidation or staleness / early-close gate:** Sleeping in `time.sleep` intervals can cross into an exchange closure, early-close cutoff (`13:00 ET` on e.g. `2026-11-27` / `2026-12-24` in `src/titan/data/calendar.py`), or clock API outage; clock timestamps are never checked for timezone awareness or staleness against wall-clock time.
3. **No scheduler-level cycle idempotency:** Re-running or restarting the daemon within the 5-minute catch-up window (`total_seconds() <= 300`) re-triggers `run_live_paper_rebalance` for the same trading day instead of skipping once the cycle has completed.
4. **Tight coupling to live `TradingClient` and `time.sleep`:** The scheduler constructs `TradingClient` directly and runs an un-injectable `while True:` loop, blocking deterministic offline testing of closed/holiday/early-close/stale/timeout/duplicate scenarios.

---

## Evidence

- `scripts/schedule_alpaca_rebalance.py:27-99` (inline `TradingClient`, `WARNING` fail-open branch on `not clock.is_open`, no cycle ledger, un-injectable `time.sleep`).
- `src/titan/data/calendar.py:63-101` (`is_trading_day`, `is_early_close`, `next_trading_day`).
- `docs/superpowers/plans/2026-11-23-live-trading-path-hardening.md` (Findings 7–8 and Task 4).
- `specifications/Scheduler.spec.md`.

---

## Decision

1. **Inject Clock, Calendar, Sleep, Wall-Clock & Runner Dependencies:**
   - Extract testable single-step helper `run_scheduler_cycle(...) -> SchedulerCycleResult` accepting explicit `clock_provider`, `wall_clock`, `calendar`, `sleep_fn`, `rebalance_fn`, and `state_path`, with production defaults only used when omitted cleanly.
2. **Enforce Hard Pre-Dispatch & Post-Wait Revalidation Gate:**
   - Verify clock fetch success (`SCHEDULER_CLOCK_UNAVAILABLE` on exception/malformed clock), timezone awareness and bounded wall-clock freshness (`abs((wall_now - clock.timestamp).total_seconds()) <= max_clock_age_seconds`, else `SCHEDULER_CLOCK_STALE`), US calendar trading day (`SCHEDULER_HOLIDAY_CLOSED`), RTH open window (`09:30–16:00 ET`, or `09:30–13:00 ET` on `is_early_close` dates -> `SCHEDULER_EARLY_CLOSE_CLOSED`), and `bool(clock.is_open)` (`SCHEDULER_MARKET_CLOSED`).
   - Whenever a cycle waits (`sleep_fn`), **always re-fetch and re-validate clock + calendar again immediately before triggering `rebalance_fn`**; never execute across a stale pre-wait decision.
3. **Persistent Deterministic Cycle Key & Fail-Closed Ledger:**
   - Derive `cycle_key = str(uuid5(NAMESPACE_URL, f"{account_id}:{strategy_id}:{trading_date}"))` matching `DailyRebalanceOrchestrator`.
   - Persist completed cycle keys in `.titan_scheduler_state.json` (or configured `state_path`) atomically without silently resetting corrupted JSON (corrupted ledger fails closed).
   - Repeated scheduler ticks or restarts seeing a recorded completed `cycle_key` for `trading_date` emit `SCHEDULER_DUPLICATE_CYCLE`, increment `scheduler.cycle_duplicates`, and skip without calling `run_live_paper_rebalance`.

---

## Alternatives and Trade-offs

- **Rely solely on `PaperTradingEngine`'s `client_order_id` deduplication without scheduler cycle persistence:** Rejected because duplicate scheduler ticks would still instantiate adapters, run factor pipelines, hit broker reconciliation/clock APIs, and re-check already-consumed single-use certificates unnecessarily.
- **Trust broker `clock.is_open` alone without `titan.data.calendar` cross-check:** Rejected because stale/sandbox broker clocks or early-close cutoffs must also be independently gated by deterministic repo calendar rules (`ADR-019` defense in depth).

---

## Consequences

- **Positive:** Closed markets, holidays, early closes, clock timeouts, stale clocks, and duplicate daily restarts produce deterministic zero-call skips with clear audit reason codes.
- **Negative / Operational:** Operators must inspect or explicitly clear a corrupted scheduler state file if disk corruption occurs, rather than expecting automatic silent state recreation; tests cover corrupted ledger preservation.

---

## Validation and Operations

- **Tests:** `tests/operations/test_schedule_rebalance.py` (or focused scheduler suite) + `tests/operations/test_daily_rebalance.py`, covering: normal RTH open execution, post-wait closure abort, weekend, exchange holiday, early close (`2026-11-27` / `2026-12-24` after `13:00 ET`), stale clock, clock API timeout, duplicate tick, process restart over persisted state, and corrupted ledger fail-closed preservation.
- **Monitoring:** `scheduler.cycle_skips{reason_code}`, `scheduler.cycle_duplicates{account_id}`, `scheduler.cycle_executions{mode,outcome}`.
- **Rollback:** Revert Task 4 changes cleanly (`--live` remains disabled by default); preserve `.titan_scheduler_state.json` and event-store logs.

---

## Approval

Accepted on 2026-11-28 by the user acting as both **Architecture Council** and **Risk Owner** ("approve as both"). Preserves default `dry_run=True` unless `--live` is passed explicitly and adds no broker order authority outside `PaperTradingEngine`.
