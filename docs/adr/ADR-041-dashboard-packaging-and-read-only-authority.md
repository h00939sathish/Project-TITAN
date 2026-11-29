# ADR-041: Dashboard Reproducible Packaging, Read-Only Authority, and Telemetry Hardening

- **Status:** Accepted (2026-11-29) — Architecture Council and Risk Owner ("approve as both")
- **Date:** 2026-11-28 (Accepted 2026-11-29)
- **Owners:** Operations Platform, Security Engineering, Architecture Council, Risk Owner
- **Decision scope:** `.gitignore` packaging of `dashboard/`, `scripts/start_dashboard.py`, `dashboard/server.py`, `dashboard/titan-monitor.js`, `dashboard/src/App.tsx`, `scripts/inject_live_bindings.py`, and `tests/strategies/test_dashboard.py`
- **Supersedes / superseded by:** Complements ADR-0004, ADR-019, ADR-020, ADR-028, ADR-039, and ADR-040; grants zero execution or kill-switch release authority

---

## Context

Task 0 and Task 5 forensic inspection (`docs/superpowers/plans/2026-11-23-live-trading-path-hardening.md`, Findings 9–10) identified six packaging, authority, truthfulness, and security defects in the local operator dashboard:

1. **Broken clean-clone packaging (`.gitignore:25-26,43`, `scripts/start_dashboard.py`):** `.gitignore` ignores the entire `dashboard/` directory (and globally ignores `package.json` / `package-lock.json`), while the tracked `scripts/start_dashboard.py` imports `dashboard.server.run` and `tests/strategies/test_dashboard.py` skips via `pytest.importorskip("dashboard.server")`. A clean clone therefore lacks the dashboard server entirely.
2. **Unauthenticated direct-broker kill endpoint (`dashboard/server.py:391-405`):** `POST /api/control/kill` has no authentication or CSRF/Origin guard and calls `TradingClient.cancel_orders()` directly, bypassing `PaperTradingEngine.trigger_kill_switch()`, writing no durable `KillSwitchTriggered` event, leaving `RiskGate` un-halted, and skipping reconciliation.
3. **Generated Stitch fixture served as primary UI (`dashboard/server.py:381-389`, `scripts/inject_live_bindings.py:118-165`):** `serve_spa()` prioritizes `dashboard/stitch_output/titan_desktop_screen.html`, which embeds hardcoded fake equity/win-rate fixtures, wires `POST /api/control/kill`, injects unescaped telemetry into `innerHTML`, sets entry price equal to current mark price, and divides `pnlPct` by `market_value` instead of `cost_basis`.
4. **Fail-open and synthetic telemetry (`dashboard/server.py:159,218,355-370`, `dashboard/titan-monitor.js:18-62,405-456`, `dashboard/src/App.tsx:141-144,191`):**
   - `_build_engine()` defaults `"kill_switch": m.get("kill_switch", "RELEASED")` when metrics are missing.
   - `_build_bars()` generates synthetic OHLC bars when CSV files are absent.
   - `_build_portfolio()` hardcodes `"realized_pnl": 0.0` for Alpaca live snapshots instead of reporting unknown/unavailable.
   - `titan-monitor.js` silently substitutes `DEMO` metrics (Sharpe `1.98`, Win `61.4%`) and `synthBars()` on API failures, while `App.tsx` generates `Math.random()` sparkline arrays and has an `entries.indexOf([k, p])` object-identity bug.
5. **DOM XSS sinks (`dashboard/titan-monitor.js:204,226,268,286,300,318`):** Symbol, strategy, lifecycle, activity, and log strings are interpolated directly into `.innerHTML`.
6. **Non-loopback protection absent (`dashboard/server.py:479-492`):** Accepting `--host 0.0.0.0` exposes telemetry without an authentication or origin boundary.

---

## Evidence

- `dashboard/server.py:142-220,355-405,479-492`
- `dashboard/titan-monitor.js:18-63,204-325,405-460`
- `dashboard/src/App.tsx:141-144,187-192`
- `scripts/inject_live_bindings.py:105-189`
- `.gitignore:24-26,42-46`
- `docs/superpowers/plans/2026-11-23-live-trading-path-hardening.md` (Findings 9–10 and Task 5)
- `specifications/Dashboard.spec.md`

---

## Decision

1. **Retain and Package Curated Dashboard Source Cleanly:**
   - Retain `dashboard/server.py`, `dashboard/__init__.py`, `dashboard/TITAN-Monitor.html`, `dashboard/titan-monitor.{js,css}`, and the React source (`dashboard/index.html`, `dashboard/package.json`, `dashboard/package-lock.json`, `dashboard/tsconfig.json`, `dashboard/vite.config.ts`, `dashboard/src/**`).
   - Narrow `.gitignore` so curated source is tracked while generated build/fixture outputs remain ignored (`dashboard/dist/`, `dashboard/node_modules/`, `dashboard/stitch_output/`, `dashboard/__pycache__/`, `.dashboard_*.log`).
   - Remove `dashboard/stitch_output/*` serving from `serve_spa()`, remove `/stitch` and `/stitch/screenshot` routes, and serve curated `dashboard/TITAN-Monitor.html` (`+ /titan-monitor.js`, `/titan-monitor.css`) cleanly whenever `dashboard/dist/index.html` is absent.
   - Contain `scripts/inject_live_bindings.py` so it cannot overwrite `dashboard/dist/index.html` or inject unauthenticated `/api/control/kill`, `innerHTML`, or false-price bindings.
2. **Enforce Strict Read-Only Authority:**
   - Remove/disable `POST /api/control/kill` (`405`/`403` JSON error + `dashboard.blocked_control_attempts` metric); never instantiate `TradingClient.cancel_orders()` from `dashboard/server.py`.
   - Defer any UI control action to a separate future accepted ADR that routes exclusively through canonical `PaperTradingEngine` + operator identity/CSRF protections.
3. **Fail-Closed & Truthful Telemetry Everywhere:**
   - Derive `"kill_switch"` authoritatively from `.titan_state.db` (`RiskStateSnapshot` / `KillSwitchTriggered` / `KillSwitchReleased`) and `metrics-*.json`, defaulting to `"UNKNOWN"` when missing (never `"RELEASED"`). In both `titan-monitor.js` (`renderRisk`) and `App.tsx` (`KillSwitchBadge`), render `"UNKNOWN"` distinctly and never as `"RELEASED"` or `✓ SAFE`.
   - Return `[]` from `_build_bars()` when the exact symbol CSV is absent (remove both synthetic bar generation and cross-symbol `spy_15m.csv` fallback, and sanitize `symbol` against path traversal); remove `synthBars()` / silent `DEMO` fallback in `titan-monitor.js` and `Math.random()` sparkline synthesis in `App.tsx`, and fix the `entries.indexOf([k, p])` palette lookup bug.
   - Report `"realized_pnl": None` when Alpaca snapshot lacks realized PnL (with null-safe rendering in `App.tsx`); expose distinct `avg_entry_price`, `cost_basis`, and `current_price`, and compute `pnl_pct` against `cost_basis`.
4. **Loopback Default & XSS Elimination:**
   - Keep `127.0.0.1` default bind (`scripts/start_dashboard.py` port `8082`, `dashboard/server.py` port `8000`); reject non-loopback `--host` unless `TITAN_DASHBOARD_AUTH_TOKEN` is configured (`hmac.compare_digest` + `Origin`/`Host` checks).
   - Replace all dynamic `.innerHTML` telemetry rendering in `titan-monitor.js` with `document.createElement` + `textContent`.

---

## Alternatives and Trade-offs

- **Delete `dashboard/` completely and rely solely on CLI output:** Rejected because an operator read-only monitor backed by `.titan_state.db` and `metrics-*.json` has genuine diagnostic value once packaged reproducibly and stripped of mutating/fake paths.
- **Keep `POST /api/control/kill` behind a static header like `X-Requested-With`:** Rejected because a static header is neither authentication nor canonical kill-switch authority (`ADR-028`), and `TradingClient.cancel_orders()` leaves `PaperTradingEngine` and `RiskGate` un-halted.

---

## Consequences

- **Positive:** Clean checkouts can launch and test the dashboard without skipping; zero unauthenticated broker cancellation paths remain in UI code; operators never see synthetic bars, `Math.random()` equity curves, or `"RELEASED"` defaults on a dead engine; DOM XSS sinks are eliminated.
- **Negative / Migration:** Operators can no longer click a browser kill button until a separately governed control endpoint is built (CLI/canonical `PaperTradingEngine` remains the kill path). Clean clones without pre-built `dashboard/dist/` fall back cleanly to `dashboard/TITAN-Monitor.html` or JSON API status unless `npm run build` is executed.

---

## Validation and Operations

- **Tests:** Expand and run `pytest tests/strategies/test_dashboard.py -q` covering clean import, read-only `403`/`405` rejection on `/api/control/kill`, zero `TradingClient` calls without creds, fail-closed `kill_switch != "RELEASED"` on empty state, empty `/api/bars/{symbol}` on missing data, non-loopback startup rejection without token, `cost_basis` / `realized_pnl` accuracy, and XSS/DOM safety checks.
- **Monitoring:** `dashboard.requests_total`, `dashboard.telemetry_errors`, `dashboard.blocked_control_attempts`.
- **Rollback:** Revert Task 5 edits while keeping `POST /api/control/kill` disabled and automated execution off (`ADR-028`).
