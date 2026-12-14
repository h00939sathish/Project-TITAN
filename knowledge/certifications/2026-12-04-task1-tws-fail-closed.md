# Task 1 — TWS/broker provider fail-closed — 2026-12-04

Remediation Task 1 (P0): stop `scripts/paper_session.py` from falling back to
simulation / synthetic prices when a requested TWS (IBKR) provider cannot come up.
Owner: Implementation orchestrator (Qoder). Status: evidence for Architecture review.

Second Brain session: `s-20261204-cef232` (leased `scripts/paper_session.py`,
`scripts/init_session.py`, `specifications/Execution.spec.md`,
`specifications/FAILURE_MATRIX.md`, `docs/runbooks/paper-session.md`,
`tests/operations/test_paper_session_provider_fail_closed.py`,
`knowledge/certifications/2026-12-04-task1-tws-fail-closed.md`).

## Contract proven

Stable reason code `TWS_PROVIDER_UNAVAILABLE` for every TWS unavailability posture.
A TWS failure never degrades to `SimulatedAdapter`, `AlpacaAdapter`, or
`_synthetic_prices()`, and never constructs a `PaperTradingEngine`.

| Posture | Trigger | Observed behavior |
|---|---|---|
| `_build_adapter(mode, use_tws=True)` | heartbeat `connected == False` | raises `AdapterError("TWS_PROVIDER_UNAVAILABLE: IBKR adapter heartbeat failed", "connection")`; `SimulatedAdapter` 0 calls |
| `_build_adapter(mode, use_tws=True)` | constructor / `authenticate()` raises | raises `AdapterError("TWS_PROVIDER_UNAVAILABLE: …", "connection")` with `__cause__` set to the original error; `SimulatedAdapter` 0 calls |
| `_build_adapter("broker-paper", use_tws=True)` | any TWS failure | raises `TWS_PROVIDER_UNAVAILABLE`; `create_broker_paper_adapter` 0 calls; `SimulatedAdapter` 0 calls |
| `main(["--tws"])` / `main(["--broker","tws","--data-provider","replay"])` | TWS provider failure | prints `FATAL: … TWS_PROVIDER_UNAVAILABLE`, exits non-zero; `SimulatedAdapter` 0, `PaperTradingEngine` 0 |
| `main(["--broker","tws","--data-provider","replay"])` | adapter connects but `TWSDataFeed` handshake leaves `serverVersion()` None | prints `FATAL: … TWS_PROVIDER_UNAVAILABLE`, exits non-zero; `PaperTradingEngine` 0 |
| `StrategyRunner(..., tws=True)` | empty `fetch_to_approved()` | prints `FATAL: TWS_PROVIDER_UNAVAILABLE …`, exits non-zero; `_synthetic_prices` 0 calls |
| `_build_adapter("simulation", use_tws=False)` | regression guard | returns `SimulatedAdapter` (unchanged, keeps `init_session.py` compatibility) |

## Code changes (scripts/paper_session.py)

- `_build_adapter`: `use_tws` now delegates to `_connect_broker_adapter("tws")` and
  returns only a connected `IBKRPaperAdapter` or raises — the old
  "falling back to SimulatedAdapter" / "using SimulatedAdapter" branches are gone.
- `_connect_broker_adapter("tws")`: any constructor/`authenticate()` exception —
  including an `authenticate()`-raised `AdapterError` (e.g. the TWS authentication
  timeout) — is re-raised as `AdapterError("TWS_PROVIDER_UNAVAILABLE: {exc}",
  "connection") from exc`, with the classification normalized to `connection` and the
  original error kept on `__cause__`; heartbeat loss raises `AdapterError(
  "TWS_PROVIDER_UNAVAILABLE: IBKR adapter heartbeat failed", "connection")`.
- New helper `_tws_data_feed_connected(feed)` reads `feed._client.serverVersion()`.
- `StrategyRunner`: new `tws` kwarg; `_fetch_live_data` fails closed on an empty fetch
  under the TWS posture, and `_load_approved_data` fail-closed conditions extended with
  `or self._tws`.
- `main()`: gate after `feed = TWSDataFeed()` on `_tws_data_feed_connected`, and thread
  `tws=(provider_config.broker == "tws")` into `StrategyRunner`.

`scripts/init_session.py` unchanged — it calls `_build_adapter(args.mode, use_tws=False)`,
a path whose behavior is preserved.

Docs/specs updated: `specifications/Execution.spec.md` (new "TWS provider fail-closed"
section), `specifications/FAILURE_MATRIX.md` (new row), and
`docs/runbooks/paper-session.md` (SIMULATION / BROKER_PAPER / TWS_PAPER postures and the
`TWS_PROVIDER_UNAVAILABLE` halt).

## RED evidence (before fix)

Command: `.\.venv\Scripts\python.exe -m pytest tests/operations/test_paper_session_provider_fail_closed.py -q`

Output (tail):

    8 failed, 1 passed, 1 warning in 1.72s

The 1 pass is the `(f)` regression guard (`_build_adapter("simulation", use_tws=False)`
→ `SimulatedAdapter`). Every fail-closed assertion failed against the old fallback code:
`_build_adapter` returned `SimulatedAdapter` instead of raising; `main()` on TWS failure
constructed a `PaperTradingEngine` and reached `engine.register_instrument`, and the
disconnected-`TWSDataFeed` case likewise built an engine.

## GREEN evidence (after fix)

Command: `.\.venv\Scripts\python.exe -m pytest tests/operations/test_paper_session_provider_fail_closed.py -q`

Output (tail):

    10 passed, 1 warning in 0.34s

## Full verification

- `.\.venv\Scripts\python.exe -m pytest tests/operations/test_paper_session_provider_fail_closed.py tests/operations/test_provider_gateway.py tests/operations/test_live_paper_runner.py tests/architecture/test_execution_boundary.py tests/execution/test_provider_factory.py tests/test_execution_integrity.py -q` → `115 passed, 1 warning`.
- `.\.venv\Scripts\python.exe scripts/check_adr_gate.py` → `[ADR GATE PASSED] All 41 ADR files adhere to governance header standards.`
- `git diff --check` → clean (only a pre-existing `core.autocrlf` CRLF→LF normalization
  notice for `scripts/paper_session.py`; no whitespace or conflict-marker findings, exit 0).
- Line-ending audit: edited docs are LF-only and consistent; `scripts/paper_session.py`
  remains internally consistent CRLF (1414 CRLF, 0 LF-only).

## Commits

Task 1 ships as two local, unpushed commits on `feat/alpaca-backtest-and-core-fees`:

- Base commit (parent): `d3a6f11d42873f541e9d61b493a6513fff5b2a03`.
- `72e184fe815fb48c3dfd5d9539054bf17342c2d3` — `fix(execution): fail closed on broker
  provider failure`: the Task-1 change (`_build_adapter` → `_connect_broker_adapter("tws")`
  delegation, TWS `StrategyRunner` posture, `main()` data-feed gate, docs/specs, tests).
- Follow-up correction commit (this evidence file) — `fix(execution): normalize TWS
  authenticate errors under TWS_PROVIDER_UNAVAILABLE`: removes the
  `except AdapterError: raise` pass-through so an `authenticate()`-raised `AdapterError`
  (the TWS auth-timeout path) also carries the stable code with classification
  `connection`; adds test `(g)` and aligns `specifications/Execution.spec.md`. Its own
  SHA is recorded in the operator completion report (a certification cannot embed its own
  commit hash).

## Scope compliance

Only Task-1 allowed files changed. No forbidden paths touched: `core/`,
`src/titan/execution/{engine,simulated_adapter,alpaca_adapter,ibkr_adapter,provider_factory}.py`,
`scripts/run_live_paper_session.py`, `scripts/eod_report_watcher.py`, `research/`,
`.titan_state.db`, `.titan_scheduler_state.json`, `tests/conftest.py` are all unmodified.
`docs/superpowers/plans/2026-12-04-titan-remediation-and-release-readiness.md` remains
untracked and is NOT committed. No live or broker-paper automation was enabled.

## Rollback

Revert this commit. Only `scripts/paper_session.py` runtime behavior and the three
docs/spec files plus the new test are affected. No event-store, certificate, revocation,
or risk-state data changed; no adapter call introduced. TWS/broker automation remains
disarmed.
