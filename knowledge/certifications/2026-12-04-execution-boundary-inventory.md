# Execution boundary inventory — 2026-12-04

Remediation Task 2 (P0): prove and enforce the canonical order boundary.
Owner: Implementation orchestrator (Qoder). Status: evidence for Architecture review.

Canonical production path:

    TradeIntent -> PaperTradingEngine.submit_intent() -> RiskGate -> BrokerAdapter.place_order()

Enforcement: `tests/architecture/test_execution_boundary.py` (12 tests). The test scans
`src/titan`, `scripts/`, and `dashboard/` with AST analysis on every pytest run, so CI
(`pytest tests/`) blocks new boundary bypasses. Runtime tests additionally prove that
CANDIDATE / FAILED / absorbing `negative_result` research rows never load into
`QualifiedStrategyPool` (and never reach a broker adapter), that no registration carries a
baked-in `qualified_variants`, and that an uncertified `EQ-009` intent is refused before any
adapter contact even on an armed, started engine.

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
| `paper_session.py` | canonical engine path | builds its adapter only through `build_execution_providers(...)`; after Task 3 `_build_adapter` is a thin wrapper delegating to the factory and the former `_connect_broker_adapter` (and the inline `SimulatedAdapter`/`AlpacaAdapter`/`create_broker_paper_adapter` imports) are gone — the runner constructs no adapter directly. TWS/broker provider failure fails closed with `TWS_PROVIDER_UNAVAILABLE` (now enforced in the factory default branch), with no silent `SimulatedAdapter`/`AlpacaAdapter`/synthetic-price fallback, and `evaluate_alpaca_entry_compliance` fails closed on a missing/invalid entry price. Covered by `tests/operations/test_paper_session_provider_fail_closed.py` and `tests/operations/test_provider_gateway.py`. |
| `init_session.py` | canonical engine path | after Task 3 no longer imports `_build_adapter`; calls `build_execution_providers(mode=..., data_provider="replay", feed_factory=None)` directly (fresh-store fail-closed checks unchanged) |
| `papertrade.py` | canonical engine path (disarmed) | after Task 3 builds its Alpaca adapter through `build_execution_providers(...)` via an `adapter_factory` seam (the `AlpacaAdapter(...)` literal lives only inside that seam) and keeps `APCA_API_KEY_ID`/`APCA_API_SECRET_KEY` env validation; `submit_intent` rejects unsigned `certificate_ref="backtest-cert"` |
| `run_live_paper_session.py` | canonical engine path | after Task 3 builds `(adapter, _, compliance_policy, _)` via `build_execution_providers(broker="alpaca", data_provider="replay", feed_factory=None, adapter_factory=...)` and passes `compliance_gate=compliance_policy` into `DailyRebalanceOrchestrator(...)`; `dry_run=True` never calls the factory (zero adapter, zero engine); ADR-042 preflight before adapter construction |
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
`RiskGate` before any adapter call (see `specifications/Execution.spec.md`). Engine spy tests
assert zero adapter submissions for an uncertified intent, for a certified intent on a fresh
fail-closed (`Halted`) engine, for an uncertified `EQ-009` intent on an armed/started engine,
and for a `QualifiedStrategyPool` loaded only with CANDIDATE/FAILED/negative-result rows (the
same ids load and fire once a row is QUALIFIED, so the block is proven to be the status gate).

## Verification observed (Task 2 closure)

- `pytest tests/architecture/test_execution_boundary.py -q` → 12 passed (was 7; +5 strategy-qualification / negative-result regressions).
- `pytest tests/architecture tests/execution -q` → 60 passed (baseline before change: 48 passed).
- `pytest tests/architecture/ tests/execution/ tests/operations/test_paper_session_provider_fail_closed.py tests/operations/test_live_paper_runner.py tests/test_execution_integrity.py -q` → 142 passed.
- `python scripts/check_adr_gate.py` → passed, 41 ADR files.
- `git diff --check` → clean.

## Verification observed (Task 3 closure — provider construction centralization)

- `pytest tests/execution/test_provider_factory.py tests/operations/test_provider_gateway.py tests/operations/test_paper_session_provider_fail_closed.py tests/operations/test_live_paper_runner.py -q` → 97 passed (RED first: the TWS-auth, alias-routing, delegation-once, dry-run-never-calls-factory, adapter+compliance-gate-through-factory, and 11-case entry-price-fail-closed tests were observed failing, then GREEN).
- Full set `pytest tests/execution/ tests/operations/test_provider_gateway.py tests/operations/test_paper_session_provider_fail_closed.py tests/operations/test_live_paper_runner.py tests/operations/test_schedule_rebalance.py tests/data/test_alpaca_realtime_feed.py tests/risk/test_alpaca_compliance.py tests/architecture/ tests/cli/ tests/test_execution_integrity.py -q` → 232 passed.
- `build_execution_providers(...)` is now the only runner-facing broker/feed/policy construction point: the factory default TWS branch authenticates and heartbeat-checks before returning (fail-closed `TWS_PROVIDER_UNAVAILABLE`, `__cause__` preserved); `scripts/init_session.py` / `scripts/papertrade.py` / `scripts/run_live_paper_session.py` and `paper_session._build_adapter` all route through it; `evaluate_alpaca_entry_compliance` fails closed on a missing/invalid/non-finite/`<= 0` entry price (tag `missing_price`) while exits stay allowed.
- `scripts/run_live_paper_session.py` manifest re-hash: per-file `sha256` → `4550e638b400793b3dc0fa945643847ac6af6deb2515dd212992a24fb752c930`, `package_digest` → `c08d018f94d0de2847527bcf7a84c777d0b6b9d362a96ebdcecea96b25d27cfd`; `resolve_daily_rebalance_package_digest()` returns `c08d018f…` (matches). `run_live_paper_session.py` and `daily-rebalance.v1.json` carry `attr/text eol=lf`.
- `python scripts/check_adr_gate.py` → passed, 41 ADR files; **ADR-045 remains Status: Proposed** and no live/broker-paper automation is enabled.
- `git diff --check` → clean (only informational CRLF→LF normalization notices from `.gitattributes`).
