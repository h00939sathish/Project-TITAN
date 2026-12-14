# Rebalance Scheduler & Session Admission Specification

> **Owner:** Operations Platform & Execution Reliability
> **Status:** Accepted (2026-11-28) — Architecture Council and Risk Owner ("approve as both"); ADR-040 accepted
> **Date:** 2026-11-28
> **Depends on:** ADR-0001, ADR-0004, ADR-020, ADR-028, ADR-039, `specifications/Execution.spec.md`, `specifications/FAILURE_MATRIX.md`
> **Boundary:** Automated timing, market-session admission, clock freshness, and cycle-level duplicate prevention for daily equities rebalance invocations. Holds no broker submission authority, does not construct orders, and delegates all execution admission to `run_live_paper_rebalance` -> `PaperTradingEngine`.

## Purpose

Prevent `scripts/schedule_alpaca_rebalance.py` from invoking the rebalance runner when the US equities market is closed, on exchange holidays, past early-close cutoffs, when the broker/system clock is stale or unavailable, or multiple times for the same trading-date cycle across repeated ticks or process restarts.

## Boundary / Ownership

- **Owns:**
  - Wait-loop scheduling and pre-dispatch session validation.
  - Clock & calendar dependency injection (`clock_provider`, `calendar`, `wall_clock`, `sleep_fn`, `rebalance_fn`, `state_path`).
  - Fresh post-wait clock revalidation immediately prior to calling the rebalance runner.
  - Persistent cycle-key idempotency (`scheduler_cycle_state` SQLite/JSON ledger keyed by deterministic `(account_id, strategy_id, trading_date)` UUID).
- **Delegates to:**
  - `titan.data.calendar` (`is_trading_day`, `is_early_close`, `next_trading_day`) for holiday and early-close rules.
  - `scripts/run_live_paper_session.py` (`run_live_paper_rebalance`) and `PaperTradingEngine` for package provenance, certificates, RiskGate, and order idempotency.

## Inputs

- Target Eastern Time trigger window (`target_hour_et`, `target_minute_et`, default `10:30 ET`, and configurable max post-target catchup window `trigger_window_seconds`, default `300s`).
- Broker clock snapshot (`timestamp` timezone-aware `datetime`, `is_open: bool`, `next_open: datetime`) from an injected `clock_provider` or Alpaca `TradingClient.get_clock()`.
- Wall-clock reference UTC `datetime` and `max_clock_age_seconds` (positive finite, default `60.0s`).
- US equities calendar (`is_trading_day`, `is_early_close`, `next_trading_day`) with NYSE regular hours `09:30–16:00 ET` and early close at `13:00 ET`.
- Persistent scheduler state path (`TITAN_SCHEDULER_STATE_PATH` or `.titan_scheduler_state.json`) and mode (`dry_run: bool = True` by default).

## Outputs

- Structured `SchedulerCycleResult`:
  - `executed: bool`
  - `skipped: bool`
  - `reason_code: str` (`"EXECUTED"`, `"WAITING"`, `"SCHEDULER_MARKET_CLOSED"`, `"SCHEDULER_HOLIDAY_CLOSED"`, `"SCHEDULER_EARLY_CLOSE_CLOSED"`, `"SCHEDULER_WINDOW_EXPIRED"`, `"SCHEDULER_CLOCK_STALE"`, `"SCHEDULER_CLOCK_UNAVAILABLE"`, `"SCHEDULER_DUPLICATE_CYCLE"`)
  - `cycle_key: str` (deterministic UUID5 of `f"{account_id}:{strategy_id}:{trading_date}"`)
  - `trading_date: str` (`YYYY-MM-DD` ET session date)
  - `next_target_et: Optional[datetime]`
  - `summary: Optional[RebalanceSummary]`

## Commands

- `run_scheduler_cycle(...) -> SchedulerCycleResult`: evaluates clock + calendar + duplicate cycle state for one step; sleeps at most one interval if waiting; **re-fetches and re-validates clock immediately after any wait** before triggering `rebalance_fn`; records durable completion/in-flight state cleanly on non-ambiguous skip/success.
- `wait_and_execute_rebalance(...)`: CLI daemon loop calling `run_scheduler_cycle` up to `max_cycles` (unbounded in daemon mode). When `dry_run=False` and `enable_eod_debate=True`, each tick also calls `maybe_run_eod_debate_after_close(...)` so live paper sessions automatically run the full EOD report pipeline (`scripts/daily_telegram_report.py` `--label EOD` subprocess + `scripts.run_eod_debate.main([trading_date, "--send-telegram"])`, matching `scripts/run_eod_report.sh`) once per trading date after close (`16:05 ET` regular / `13:05 ET` early close, configurable via `eod_delay_minutes`) under a distinct `{strategy_id}:eod-debate` ledger key, recording failures as `halted_on_error` without interrupting the daemon.
- `maybe_run_eod_debate_after_close(...) -> EodDebateResult`: post-close advisory trigger gated by `dry_run=False`, `enable_eod_debate=True`, clock freshness, trading calendar, market close (`is_open=False` and `now_et >= close_et + eod_delay_minutes`), and atomic ledger cycle-key idempotency (`run_scheduler_cycle` contracts remain unchanged).
- `scripts/run_eod_report.sh` / `scripts/eod_report_watcher.py`: supports immediate execution (`[YYYY-MM-DD]`), `--if-live`, `--wait`, and `--watch` modes that detect active live paper sessions (`schedule_alpaca_rebalance.py --live`, `run_live_paper_session.py --live`, `paper_session.py --mode broker-paper` or `--tws`) and trigger once per US trading date after market close (`close_et + delay_minutes`), sharing ledger idempotency in `.titan_scheduler_state.json`.

## Events

- Telemetry counter emissions (`scheduler.cycle_skips`, `scheduler.cycle_duplicates`, `scheduler.cycle_executions`).

## State machine

```mermaid
stateDiagram-v2
    [*] --> FetchingClock: Tick / post-wait wake
    FetchingClock --> SkippedClosed: Clock timeout/API error/stale/weekend/holiday/early-close closed
    FetchingClock --> Waiting: Before target ET window
    Waiting --> RevalidatingClock: Sleep finishes
    RevalidatingClock --> SkippedClosed: Any post-wait closed/stale/holiday check fails
    RevalidatingClock --> CheckingCycleKey: Valid open RTH session in trigger window
    FetchingClock --> CheckingCycleKey: Already in trigger window & RTH open
    CheckingCycleKey --> SkippedDuplicate: cycle_key already recorded completed for session date
    CheckingCycleKey --> ExecutingRebalance: Record cycle_key in-flight & invoke run_live_paper_rebalance
    ExecutingRebalance --> CompletedCycle: Persist cycle_key completed
    ExecutingRebalance --> FailedCycle: Persist cycle_key failed (no auto-retry storm)
```

Strict invariants:
- No wait path ever executes `run_live_paper_rebalance` without a **fresh post-wait clock & calendar validation**.
- Every non-open, holiday, weekend, past-early-close, stale-clock, clock-API-timeout, or duplicate-cycle case exits cleanly with `executed=False`, `skipped=True`, zero adapter/runner calls, and an explicit `reason_code`.
- Duplicate scheduler ticks or daemon restarts for the same `(account_id, strategy_id, trading_date)` never call `run_live_paper_rebalance` twice after a cycle has been recorded completed (even if within `trigger_window_seconds`).

## Dependencies

- `scripts/schedule_alpaca_rebalance.py`
- `scripts/run_live_paper_session.py` (`run_live_paper_rebalance`)
- `scripts/run_eod_debate.py` (optional post-close advisory hook when `dry_run=False`)
- `scripts/daily_telegram_report.py` & `scripts/run_eod_report.sh` / `scripts/eod_report_watcher.py` (post-close EOD paper & debate report)
- `src/titan/data/calendar.py` (`is_trading_day`, `is_early_close`, `next_trading_day`)
- `src/titan/operations/_metrics_integration.py`

## Error taxonomy

| Reason Code | Trigger | Behavior | Recovery |
|---|---|---|---|
| `SCHEDULER_CLOCK_UNAVAILABLE` | `get_clock()` raises exception, returns `None`, or missing fields | Skip cycle cleanly; zero rebalance calls | Retry after backoff |
| `SCHEDULER_CLOCK_STALE` | Broker clock naive, in future > skew bound, or `\|wall_now - clock.timestamp\| > max_clock_age_seconds` | Skip cycle cleanly; zero rebalance calls | Wait for fresh synchronized clock |
| `SCHEDULER_HOLIDAY_CLOSED` | Weekend or `not is_trading_day(et_date)` | Skip cycle; target next trading day | Wait for next trading session |
| `SCHEDULER_EARLY_CLOSE_CLOSED` | `is_early_close(et_date)` and (`now_et >= 13:00 ET` or target window `>= 13:00 ET`) | Skip cycle; target next trading day | Wait for next trading session |
| `SCHEDULER_MARKET_CLOSED` | `not clock.is_open` or outside `09:30–16:00 ET` RTH window | Hard fail closed; NEVER log-and-continue | Wait for RTH open |
| `SCHEDULER_WINDOW_EXPIRED` | `now_et` exceeded trigger window for today's session | Advance target to next trading day | Wait for next trading session |
| `SCHEDULER_DUPLICATE_CYCLE` | `cycle_key` already recorded as completed in scheduler ledger | Skip cycle; zero rebalance/adapter calls | Next trading date starts fresh cycle |

## Metrics

- `scheduler.cycle_skips{reason_code}` (Counter): increments whenever a scheduler evaluation skips (`SCHEDULER_MARKET_CLOSED`, `SCHEDULER_HOLIDAY_CLOSED`, `SCHEDULER_EARLY_CLOSE_CLOSED`, `SCHEDULER_CLOCK_STALE`, `SCHEDULER_CLOCK_UNAVAILABLE`, `SCHEDULER_WINDOW_EXPIRED`).
- `scheduler.cycle_duplicates{account_id}` (Counter): increments on duplicate-tick / restart suppression (`SCHEDULER_DUPLICATE_CYCLE`).
- `scheduler.cycle_executions{mode,outcome}` (Counter): increments on runner invocation outcomes.

## Configuration

- `target_hour_et: int = 10`, `target_minute_et: int = 30` (validated `0..23`, `0..59`)
- `max_clock_age_seconds: float = 60.0` (must be finite and `> 0`)
- `trigger_window_seconds: float = 300.0` (must be finite and `> 0`)
- `TITAN_SCHEDULER_STATE_PATH` (default `.titan_scheduler_state.json`, durable cycle ledger path)
- `dry_run: bool = True` (`--live` required for non-dry-run mode)
- `enable_eod_debate: bool = True` (`--no-eod-debate` disables post-close EOD debate hook), `eod_delay_minutes: int = 5` (`--eod-delay-minutes`, non-negative integer)

## Performance budget

- Single scheduler evaluation tick (`clock + calendar + atomic JSON ledger read/write`) runs in `< 10 ms`, trivial relative to daily scheduling cadence.

## Failure behavior

- Every closed/holiday/early-close/stale/timeout/duplicate check fails closed without calling `run_live_paper_rebalance` or creating any broker adapter. Corrupted scheduler state file must fail closed (halt/skip with explicit error, preserving state file bytes cleanly without silent reset).

## Verification & Rollback

- **Verification:** Inject deterministic `clock_provider`, `calendar`, `wall_clock`, `sleep_fn`, and fake `rebalance_fn` in `tests/operations/test_schedule_rebalance.py` (and/or `test_daily_rebalance.py`) covering normal RTH open, post-wait transition to closed/holiday, weekend, exchange holiday, early close (`13:00 ET`), clock API timeout/exception, stale/naive clock, expired window, duplicate tick, process restart over persisted ledger, and corrupted ledger fail-closed preservation — plus `pytest tests/operations/test_daily_rebalance.py -q`.
- **Rollback:** Revert `scripts/schedule_alpaca_rebalance.py` changes, stop any scheduled task/daemon (`--live` disabled), preserve `.titan_scheduler_state.json` and event-store logs for inspection.
