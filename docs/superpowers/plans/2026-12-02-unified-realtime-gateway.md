# Unified Realtime Paper-Trading Gateway & Provider-Switching Plan

> **Date:** 2026-12-02
> **Status:** Planned — ready for Second Brain multi-agent execution
> **Depends On:** `AGENTS.md`, `OPERATING_PRINCIPLES.md`, `ARCHITECTURE.md`, `specifications/Execution.spec.md`, `ADR-019`, `ADR-028`, `ADR-039`, `ADR-040`, `ADR-042`, `ADR-043`
> **Prerequisites Already Completed:**
> - `scripts/run_eod_report.sh` & `scripts/eod_report_watcher.py` (`--if-live`, `--wait`, `--watch`) + EOD auto-trigger in `paper_session.py` (`broker-paper` and `--tws`) and `schedule_alpaca_rebalance.py --live`
> - `src/titan/data/alpaca_realtime_feed.py` (`AlpacaRealtimeFeed` using `DataFeed.IEX` + `StockDataStream` + `FeedHealthSnapshot` compatibility) wired into `scripts/paper_session.py --mode broker-paper --intraday`

## Goal

Turn TITAN's paper-trading runners into **one single gateway with switchable providers** (`--broker` and `--data-provider`) without creating a monolithic god-object (`ARCHITECTURE.md` / Fincept anti-pattern), while ensuring every provider path shares the same deterministic `PaperTradingEngine` gates, `AlpacaComplianceGate` policy (when using Alpaca), `FeedHealthSnapshot` health/recovery contract, and EOD reporting pipeline.

## Constraints (Non-Negotiable)

1. **Implementation Gate (`AGENTS.md`):** Specification (`specifications/Execution.spec.md` addendum) and Proposed ADR (`docs/adr/ADR-045-unified-realtime-gateway.md`) must be authored and verified via `scripts/check_adr_gate.py` before deterministic execution code ships.
2. **No Certificate / Risk Bypass:** AI/agents must never self-issue `PromotionCertificate`s, weaken `PaperTradingEngine.validate_intent_certificate`, or auto-reset `KillSwitchState`.
3. **Fail-Closed Market Data & Broker Boundaries:** Missing credentials, stalled WebSocket streams, unsupported `SIP` subscriptions, or stale broker truth must fail closed (`feed_ok=False` / `FeedHealthSnapshot` unhealthy).
4. **Backward Compatibility:** Existing CLI flags (`--tws`, `--mode broker-paper`, `--live-data`, `--intraday`, `--data-feed`) must continue to work as aliases mapped onto the unified provider factory.

---

## Architecture Overview

| Slot | Flag / Interface | Supported Providers |
|---|---|---|
| **Data Provider** | `--data-provider` (`RealtimeFeed` protocol) | `replay` (CSV/ApprovedDataSource), `alpaca-iex` (`AlpacaRealtimeFeed`), `alpaca-sip` (`AlpacaRealtimeFeed`), `tws` (`TWSRealtimeFeed` / `TWSDataFeed`) |
| **Broker Provider** | `--broker` (`BrokerAdapter` contract) | `simulated` (`SimulatedAdapter`), `alpaca` (`AlpacaAdapter`), `tws` (`IBKRPaperAdapter`) |
| **Broker Policy Hook** | Auto-selected by `--broker` | `AlpacaComplianceGate` when `broker == "alpaca"`; no-op otherwise |
| **Strategy / Portfolio** | `--strategy` / `--qualification-db` | Registry strategy (`StrategyBridge`), `QualifiedStrategyPool`, or optional `--shadow` |

All combinations flow through one path:
`RealtimeFeed / DataSource -> Strategy -> Broker Policy Hook -> PaperTradingEngine (Cert/Revocation -> Freshness -> AdapterHealth -> KillSwitch -> CircuitBreaker -> Rust RiskGate -> EventStore) -> BrokerAdapter -> Reconcile -> EOD Report`

---

## Task Breakdown (Second Brain Cards)

### Task 1 (`claude`) — Implementation Gate: Spec Addendum & Proposed ADR-045
- **Files:** `specifications/Execution.spec.md`, `docs/adr/ADR-045-unified-realtime-gateway.md`
- **Deliverables:**
  1. Add a "Unified Realtime Gateway & Provider Switching" section to `specifications/Execution.spec.md` specifying the `RealtimeFeed` contract, `(--broker, --data-provider)` resolution matrix, `AlpacaComplianceGate` policy boundary, error taxonomy, metrics (`execution.feed_recovery_attempts`, `execution.compliance_policy_rejections`), and rollback procedure.
  2. Create `docs/adr/ADR-045-unified-realtime-gateway.md` (`Status: Proposed` pending Council / Risk Owner ratification) with required governance headers (`Status`, `Date`, `Owners`).
- **Verification:** `.venv/Scripts/python.exe scripts/check_adr_gate.py`

### Task 2A (`opencode`, depends on Task 1) — `RealtimeFeed` Protocol & `provider_factory.py`
- **Files:** `src/titan/data/realtime_protocol.py`, `src/titan/execution/provider_factory.py`, `tests/execution/test_provider_factory.py`
- **Deliverables:**
  1. Define `@runtime_checkable class RealtimeFeed(Protocol)` matching `TWSRealtimeFeed`, `AlpacaRealtimeFeed`, and `FeedHealthSnapshot`.
  2. Implement `build_execution_providers(...)` in `src/titan/execution/provider_factory.py` returning `(adapter, feed, compliance_policy, resolved_config)`:
     - Maps legacy `--tws` / `--mode` flags cleanly onto `(broker, data_provider)`.
     - Attaches `AlpacaComplianceGate` whenever `broker == "alpaca"`.
     - Rejects invalid or paper-unsafe combinations fail-closed.
  3. Add offline unit/contract tests in `tests/execution/test_provider_factory.py` verifying `isinstance(TWSRealtimeFeed/AlpacaRealtimeFeed, RealtimeFeed)` and every provider matrix combination.
- **Verification:** `.venv/Scripts/python.exe -m pytest tests/execution/test_provider_factory.py tests/data/test_alpaca_realtime_feed.py -v`

### Task 2B (`claude`, depends on Task 2A) — Wire Unified Provider Switching into `paper_session.py` & `eod_report_watcher.py`
- **Files:** `scripts/paper_session.py`, `scripts/eod_report_watcher.py`, `tests/operations/test_provider_gateway.py`
- **Deliverables:**
  1. Add `--broker {simulated,alpaca,tws}` and `--data-provider {replay,alpaca-iex,alpaca-sip,tws}` to `scripts/paper_session.py` (with `session_config.json` defaults in `_merge_config`), delegating adapter/feed/policy construction to `provider_factory.py`.
  2. Enforce `compliance_policy.validate_entry(...)` on `TradeIntent`s before `engine.submit_intent(intent)` when `broker == "alpaca"` (accounting for equity, notional, side, and `TITAN_ETB_SYMBOLS`).
  3. Update `is_live_paper_command()` in `scripts/eod_report_watcher.py` to recognize `--broker alpaca` and `--broker tws`.
  4. Write offline integration tests in `tests/operations/test_provider_gateway.py`.
- **Verification:** `.venv/Scripts/python.exe -m pytest tests/operations/test_provider_gateway.py tests/operations/test_eod_report_watcher.py tests/operations/test_schedule_rebalance.py -v`

### Task 2C (`codex`, depends on Task 1) — Optional Live `IEX` Price Refresh for `run_live_paper_session.py` & Runbook Updates
- **Files:** `scripts/run_live_paper_session.py`, `tests/operations/test_live_paper_runner.py`, `docs/runbooks/paper-session.md`
- **Deliverables:**
  1. Add an opt-in `live_prices: bool = False` / `--live-prices` path to `run_live_paper_session.py` using `AlpacaDataFeed` (`DataFeed.IEX`) for current prices while preserving default static-cache + `daily-rebalance.v1.json` manifest verification (and documenting manifest/PIT earnings refresh requirements honestly).
  2. Update `docs/runbooks/paper-session.md` with `--broker` / `--data-provider` examples, `titan_eod.bat` `--if-live` guidance, and `ADR-042` certificate provisioning checklist.
- **Verification:** `.venv/Scripts/python.exe -m pytest tests/operations/test_live_paper_runner.py tests/risk/test_alpaca_compliance.py -q`

### Task 3 (`codex`, depends on Task 2A, Task 2B, Task 2C) — Adversarial Verification & Sign-Off Report
- **Files:** *(read-only verification)*
- **Deliverables:**
  1. Run full targeted test suite across `tests/data/test_alpaca_realtime_feed.py`, `tests/execution/test_provider_factory.py`, `tests/operations/test_provider_gateway.py`, `tests/operations/test_eod_report_watcher.py`, `tests/operations/test_schedule_rebalance.py`, `tests/operations/test_live_paper_runner.py`, `tests/risk/test_alpaca_compliance.py`, `tests/architecture/test_strategy_no_direct_submit.py`.
  2. Run `.venv/Scripts/python.exe scripts/check_adr_gate.py`.
  3. Verify `Execution.spec.md` / `ADR-045` parity and record claims + test evidence in Second Brain.

---

## Operator Steps Outside Agent Scope (Human-Only per `AGENTS.md`)

Once the code tasks above finish, to place real Alpaca Paper orders from the unified gateway (rather than running stream/dry-run/fail-closed mode):
1. Ratify `ADR-045` (and `ADR-042` prerequisites) as Risk Owner / Architecture Council.
2. Provision `TITAN_EXEC_REVOCATION_PATH`, `TITAN_EXEC_REVOCATION_PUBKEY`, `TITAN_EXEC_REVOCATION_MAX_AGE_SECONDS` (via `scripts/revoke_certificate.py`), `TITAN_BROKER_TRUTH_MAX_AGE_SECONDS`, and human-signed `TITAN_EXEC_CERT_REF` / `TITAN_EXEC_CERT_REFS`.
3. Update `C:\Users\h0093\.hermes\scripts\titan_eod.bat` to pass `--if-live` to `scripts\run_eod_report.sh` so the `TITAN EOD Report` scheduled task only runs when a live paper session is active.
