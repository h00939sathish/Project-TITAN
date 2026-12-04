# Execution boundary inventory — 2026-12-04

Remediation Task 2 (P0): prove and enforce the canonical order boundary.
Owner: Implementation orchestrator (Qoder). Status: evidence for Architecture review.

Canonical production path:

    TradeIntent -> PaperTradingEngine.submit_intent() -> RiskGate -> BrokerAdapter.place_order()

Enforcement: `tests/architecture/test_execution_boundary.py` (7 tests). The test scans
`src/titan`, `scripts/`, and `dashboard/` with AST analysis on every pytest run, so CI
(`pytest tests/`) blocks new boundary bypasses.

## Source (`src/titan`) mutating broker calls

All mutating broker calls in production source are inside `src/titan/execution/`:

| File | Line | Call |
|---|---|---|
| `src/titan/execution/engine.py` | 2122 | `self.adapter.place_order(approved)` — the single canonical order dispatch |
| `src/titan/execution/alpaca_adapter.py` | 340 | `client.replace_order_by_id(...)` |
| `src/titan/execution/alpaca_adapter.py` | 358 | `client.cancel_order_by_id(...)` |
| `src/titan/execution/fincept_adapter.py` | 158 | `self._fn.trading.place_order(...)` |
| `src/titan/execution/fincept_adapter.py` | 194 | `self._fn.trading.cancel_order(...)` |
| `src/titan/execution/ibkr_adapter.py` | 291 | `self._client.placeOrder(...)` |
| `src/titan/execution/ibkr_adapter.py` | 381, 383 | `self._client.cancelOrder(...)` |
| `src/titan/execution/simulated_adapter.py` | 79, 141 | `self.submit_order(...)`, `self.cancel_order(...)` (in-process simulation) |

## Source trading-SDK imports (allowlist)

| File | Lines | Purpose |
|---|---|---|
| `src/titan/execution/alpaca_adapter.py` | 9-12 | Alpaca paper adapter (order authority) |
| `src/titan/execution/ibkr_adapter.py` | 13-16 | IBKR paper adapter (order authority) |
| `src/titan/data/tws_feed.py` | 8-10 | read-only IBKR market data |
| `src/titan/operations/alpaca_eod_facts.py` | 124-125 | read-only Alpaca order queries (function-local imports) |

`alpaca.data.*` imports (`data/alpaca_feed.py`, `data/alpaca_realtime_feed.py`) are the
market-data SDK, not the trading SDK; they cannot place orders.

## Scripts

Classification is frozen in `SCRIPT_INVENTORY` in the test. Any order-capable script not
listed here fails the suite; only test-only and operator-incident files may call a
broker directly.

| Script | Classification | Evidence |
|---|---|---|
| `paper_session.py` | canonical engine path | builds adapter + `PaperTradingEngine` (836, 710); known P0 defect: TWS→`SimulatedAdapter` fallback at 320-343 (Task 1, lease-blocked) |
| `init_session.py` | canonical engine path | imports `_build_adapter` from `paper_session` |
| `papertrade.py` | canonical engine path (disarmed) | `AlpacaAdapter` (72) + engine (78); `submit_intent` (144, 166) rejects unsigned `certificate_ref="backtest-cert"` |
| `run_live_paper_session.py` | canonical engine path | `PaperTradingEngine` (535); ADR-042 preflight before adapter construction |
| `backtest_smoke.py` | simulation-only | `BacktestAdapter`; no broker SDK |
| `backtest_multitimeframe.py` | simulation-only | `BacktestAdapter`; no broker SDK |
| `daily_telegram_report.py` | read-only broker query | constructs `IBKRPaperAdapter` (~111) for `positions`/`holdings` only |
| `hourly_council_telegram_daemon.py` | read-only broker query | Alpaca reads only |
| `inspect_alpaca_account.py` | read-only broker query | Alpaca reads only |
| `run_eod_debate.py` | read-only broker query | reads state/reports |
| `run_tournament_dashboard.py` | read-only broker query | reads state/reports |
| `schedule_alpaca_rebalance.py` | read-only broker query | `get_clock` only |
| `ibkr_check_connection.py` | read-only broker query | `ibapi` data connection check |
| `pull_tws_daily.py` | read-only broker query | `ibapi` historical data |
| `pull_tws_history.py` | read-only broker query | `ibapi` historical data |
| `ops_test_live.py` | test-only operator diagnostic | direct `adapter.place_order` at 99 and 149; now refuses to run without `TITAN_OPS_LIVE_CONFIRM=1` or `--yes-place-paper-orders` |
| `reconcile_and_cancel.py` | operator incident response (documented exception) | `client.cancel_order` (63), `client.submit_order` (150); dry-run default, writes incident evidence; pending Architecture decision on an engine-mediated incident API |

## Dashboard

`dashboard/server.py` is read-only: `_alpaca_telemetry()` calls only `get_account`,
`get_all_positions`, `get_clock`, `get_orders`. Mutating call/adapter/engine construction
in `dashboard/` fails the suite; `/api/control/kill` remains 403/405 per existing tests.

## Runtime backstop (unchanged)

The static test is defense-in-depth. Every submission still passes certificate
validation, nonce reservation, revocation checks, broker-truth freshness, adapter
health, trading state, kill switch, instrument eligibility, circuit breaker, and
`RiskGate` before any adapter call (see `specifications/Execution.spec.md`). The two
engine spy tests assert zero adapter submissions for an uncertified intent and for a
certified intent on a fresh fail-closed (`Halted`) engine.

## Verification observed

- `pytest tests/architecture/test_execution_boundary.py -q` → 7 passed.
- `pytest tests/architecture tests/execution -q` → 55 passed (baseline before change: 48 passed).
- `pytest tests/ -q` → 1723 passed, 16 skipped (exit 0).
- `python scripts/check_adr_gate.py` → passed, 41 ADR files.

## Concurrency note

`scripts/paper_session.py` (Task 1 P0 fix) and `scripts/eod_report_watcher.py` are
leased by another live session (`s-20261204-320fa8`); they were read and classified but
not modified. `scripts/eod_report_watcher.py` shows a concurrent modification in
`git status` that is not part of this commit.
