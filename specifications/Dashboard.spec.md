# Dashboard Packaging & Read-Only Operator Telemetry Specification

> **Owner:** Operations Platform & Security Engineering
> **Status:** Accepted (2026-11-29) — Architecture Council & Risk Owner ("approve as both"; `ADR-041`)
> **Date:** 2026-11-28 (Accepted 2026-11-29)
> **Depends on:** ADR-0001, ADR-0004, ADR-019, ADR-020, ADR-028, ADR-039, ADR-040, `specifications/Execution.spec.md`, `specifications/Risk.spec.md`, `specifications/FAILURE_MATRIX.md`
> **Boundary:** Local read-only visualization and telemetry server (`dashboard/server.py`, `scripts/start_dashboard.py`, curated UI assets). Holds zero broker submission/cancellation authority, zero `PaperTradingEngine` control authority, and zero live credential mutability.

## Purpose

Make the TITAN operator dashboard reproducible from a clean repository clone, strictly read-only, fail-closed on missing state, truthful on market bars and portfolio/research accounting, and hardened against unauthenticated remote access and DOM XSS.

## Boundary / Ownership

- **Owns:**
  - Read-only HTTP/SSE telemetry API (`/api/snapshot`, `/api/events`, `/api/bars/{symbol}`, `/api/alpaca`, `/api/india`, `/`) and static UI asset serving.
  - Authoritative state reading from `.titan_state.db` (`EventStore`), `metrics-*.json`, `titan-*.log`, optional read-only Alpaca account snapshots, and `IndiaSleeveEngine.evaluate_sleeve()`.
  - Source packaging rules in `.gitignore` so reviewed dashboard source and launcher scripts work on a clean checkout without committing build outputs or Stitch fixture artifacts.
  - Loopback bind validation (`127.0.0.1` default) and DOM-safe rendering (`textContent` / React JSX escaping; zero `innerHTML` interpolation of telemetry fields).
- **Delegates to:**
  - `PaperTradingEngine` / `RiskGate` / CLI (`titan risk ...`) for kill-switch activation, order cancellation, reconciliation, and release authorization.
  - `IndiaSleeveEngine` and `research/equities`/`tournament` modules for governed sleeve telemetry.
- **Boundary rule:** Dashboard routes never import or invoke `TradingClient.cancel_orders()`, `TradingClient.submit_order()`, or alter `.titan_state.db` / `.titan_india_state.json`. Mutating operator endpoints remain absent/blocked (`405`/`403`) until a separate accepted control ADR wires authenticated, CSRF-protected commands to canonical `PaperTradingEngine`.

## Inputs

- Local `.titan_state.db` (`EventStore` snapshots: `PortfolioState`, `RiskStateSnapshot`, `KillSwitchTriggered`).
- Local `metrics-*.json` and `titan-*.log` telemetry files.
- Optional Alpaca paper read-only account/position/order queries (only when credentials exist; never required for server boot or tests).
- Local bar CSVs under `research/intraday_backtests/` (when present) and `research_data/titan_research.db` (if present, labeled as legacy research DB).
- Bind config (`host: str = "127.0.0.1"`, `port: int`, optional `TITAN_DASHBOARD_AUTH_TOKEN` when explicitly opting into non-loopback binds).

## Outputs

- Read-only JSON snapshots and `text/event-stream` SSE deltas reflecting authoritative portfolio, engine, strategy, manifest, research, and log state.
- Explicit `None` / `"UNAVAILABLE"` / `"UNKNOWN"` values when telemetry sources are missing — never synthetic bars, fabricated `0.0` realized PnL when unknown, or fail-open `"RELEASED"` kill-switch defaults.
- Structured rejection (`403` / `405`) for any disallowed control call (e.g. legacy `POST /api/control/kill`).

## Commands

- `create_app() -> FastAPI`: builds the read-only FastAPI app with loopback/auth middleware (when configured) and read-only telemetry endpoints.
- `run(host: str = "127.0.0.1", port: int = 8000) -> None`: validates that `host` is a loopback address (`127.0.0.1`, `::1`, `localhost`) unless `TITAN_DASHBOARD_AUTH_TOKEN` is configured; starts `uvicorn`.
- `scripts/start_dashboard.py`: CLI entrypoint invoking `dashboard.server.run(host="127.0.0.1", port=8082)`.

## Events

- Telemetry emissions: `dashboard.requests_total`, `dashboard.telemetry_errors`, and `dashboard.blocked_control_attempts`.

## State machine

```mermaid
stateDiagram-v2
    [*] --> Booting: Validate host & auth config
    Booting --> StartupRejected: Non-loopback host without auth token
    Booting --> ServingReadOnly: Loopback bind or authenticated remote bind
    ServingReadOnly --> TelemetryDegraded: Missing DB/metrics/bars/Alpaca creds (fail-closed values)
    TelemetryDegraded --> ServingReadOnly: Authoritative snapshot restored
    ServingReadOnly --> ControlBlocked: Legacy /api/control/* request -> 403/405 + metric
    ControlBlocked --> ServingReadOnly: Zero broker/state mutation
```

Strict invariants:
- `POST /api/control/kill` (and any other order/kill mutating route) must NEVER call `TradingClient.cancel_orders()` or mutate broker/engine state; requests return `403`/`405` and increment `dashboard.blocked_control_attempts`.
- Missing `metrics-*.json` and missing `.titan_state.db` risk state (`RiskStateSnapshot` / `KillSwitchTriggered` / `KillSwitchReleased`) must NEVER yield `"kill_switch": "RELEASED"`; default fail-closed status is `"UNKNOWN"` (or authoritative `"TRIGGERED"` / `"HALTED"` from `.titan_state.db`). Both `titan-monitor.js` and `App.tsx` must render `"UNKNOWN"` distinctly and never display `"RELEASED"` or `SAFE` unless explicitly verified.
- Missing market-bar CSVs must NEVER synthesize fake OHLC bars or fall back across symbols (no `spy_15m.csv` substitution); `/api/bars/{symbol}` validates safe symbol characters and returns `[]` when `{symbol}_15m.csv` is absent.
- `serve_spa()` must NEVER serve `dashboard/stitch_output/*` fixtures (and legacy `/stitch` / `/stitch/screenshot` routes are removed/disabled); when `dashboard/dist/index.html` is absent on a clean checkout, `serve_spa()` and static routes cleanly serve `dashboard/TITAN-Monitor.html`, `titan-monitor.js`, and `titan-monitor.css`.
- `scripts/inject_live_bindings.py` must NEVER mutate `dashboard/dist/index.html` or re-inject `/api/control/kill`, `innerHTML`, or equal entry/mark price scripts.
- `titan-monitor.js` and `dashboard/src/**` must NEVER interpolate telemetry/log/symbol strings via `innerHTML` and must NEVER fabricate `Math.random()` sparklines or auto-switch to `DEMO` / `synthBars()` on live API errors; `App.tsx` handles `realized_pnl: null` safely and indexes position palette colors deterministically.
- Portfolio position outputs must preserve distinct `avg_entry_price`, `cost_basis`, and `current_price`, compute `pnl_pct` against `cost_basis` (never `market_value`), and emit `realized_pnl: None` when the broker feed does not supply realized PnL.

## Dependencies

- `dashboard/__init__.py`, `dashboard/server.py`, `dashboard/TITAN-Monitor.html`, `dashboard/titan-monitor.js`, `dashboard/titan-monitor.css`
- `dashboard/package.json`, `dashboard/package-lock.json`, `dashboard/index.html`, `dashboard/tsconfig.json`, `dashboard/vite.config.ts`, `dashboard/src/**`
- `scripts/start_dashboard.py`, `.gitignore`
- `src/titan/operations/_metrics_integration.py`
- `src/titan/tournament/india_sleeve.py` (`IndiaSleeveEngine` for `/api/india`)

## Error taxonomy

| Error / Condition | Class | System Behavior | Recovery |
|---|---|---|---|
| Non-loopback host without `TITAN_DASHBOARD_AUTH_TOKEN` | Security / Config | Raise `ValueError` / refuse server startup | Bind `127.0.0.1` or set non-empty auth token |
| `POST /api/control/kill` or mutating control request | Security / Authority | Return `405` or `403` JSON error; zero broker calls; increment metric | Use canonical `PaperTradingEngine` / CLI governance flow |
| Missing `.titan_state.db` and `metrics-*.json` | Telemetry / Fail-Closed | Report `"kill_switch": "UNKNOWN"`, empty portfolio/strategies | Start engine / emit authoritative `EventStore` state |
| Missing/unreadable bar CSV (`_build_bars`) | Data-Quality | Return `[]` (no synthetic candles) | Provide verified market bar feed/CSV |
| Missing/failing Alpaca credentials | Telemetry Degradation | Return `{}` for `/api/alpaca`, fall back to local `.titan_state.db` read-only view | Provide paper API creds or use local state |
| Untrusted HTML chars in symbol/order/log telemetry | Security (XSS) | Render strictly as text (`textContent` / React escaping); zero `innerHTML` sink | N/A — enforced by code & tests |

## Metrics

- `dashboard.requests_total{route,status}` (Counter): tracks read-only HTTP API requests.
- `dashboard.telemetry_errors{source}` (Counter): increments when `.titan_state.db`, `metrics-*.json`, Alpaca telemetry, or bar reads degrade.
- `dashboard.blocked_control_attempts{route}` (Counter): increments on any rejected control request (such as `/api/control/kill`).

## Configuration

- `host: str = "127.0.0.1"` (`scripts/start_dashboard.py` binds `127.0.0.1:8082`; `dashboard/server.py` defaults `127.0.0.1:8000`).
- `TITAN_DASHBOARD_AUTH_TOKEN: Optional[str]` — required (non-empty) before allowing any non-loopback `host`, checked with `hmac.compare_digest` on `Authorization: Bearer ...` and paired with strict `Origin`/`Host` validation.
- `.gitignore` policy: track `dashboard/` source files (`*.py`, `*.html`, `*.js`, `*.css`, `*.ts`, `*.tsx`, `package.json`, `package-lock.json`); ignore only generated/transient artifacts (`dashboard/dist/`, `dashboard/node_modules/`, `dashboard/stitch_output/`, `dashboard/__pycache__/`, `.dashboard_*.log`).

## Performance budget

- Snapshot & bar endpoints respond in `< 100 ms` locally using read-only SQLite / bounded tail reads (`<= 200` bars, `<= 500` recent log lines), within `PERFORMANCE_SPEC.md` UI telemetry budgets.

## Failure behavior

- Aligned with `specifications/FAILURE_MATRIX.md`: missing credentials, corrupt telemetry files, unavailable broker snapshots, or blocked control attempts never crash read-only snapshot routes, never fabricate prices or `"RELEASED"` safety status, and never invoke broker cancellation/order APIs.

## Verification & Rollback

- **Verification:** Run `pytest tests/strategies/test_dashboard.py -q` covering: clean-checkout import of `dashboard.server` and `scripts.start_dashboard`, read-only rejection (`403`/`405`) of `POST /api/control/kill` with zero `TradingClient` calls, fail-closed `"kill_switch"` when `metrics-*.json` and `.titan_state.db` are absent, empty `/api/bars/{symbol}` when CSV is missing (no synthetic bars), `realized_pnl` / `cost_basis` / `avg_entry_price` accuracy, non-loopback bind rejection without token + auth check when configured, and XSS payload non-execution / absence of `innerHTML` telemetry interpolation in `titan-monitor.js` and `App.tsx`.
- **Rollback:** Revert Task 5 dashboard changes and `.gitignore` narrowing while keeping automated execution disabled (`ADR-028`) and leaving `POST /api/control/kill` disabled/absent.
