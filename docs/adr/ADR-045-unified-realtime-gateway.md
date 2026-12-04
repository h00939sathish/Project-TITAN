# ADR-045: Unified Realtime Gateway and Provider Switching

- **Status:** Proposed (pending Architecture Council / Risk Owner ratification)
- **Date:** 2026-12-03
- **Owners:** Architecture Council, Execution Platform, Risk Owner
- **Decision scope:** `src/titan/data/realtime_protocol.py`, `src/titan/execution/provider_factory.py`, `scripts/paper_session.py`, `scripts/run_live_paper_session.py`, `scripts/eod_report_watcher.py`
- **Supersedes / superseded by:** Complements ADR-019, ADR-028, ADR-039, ADR-040, ADR-042, ADR-043, ADR-044

## Context

Paper-trading runners grew independent construction paths: `paper_session.py`
selects adapters and feeds with ad-hoc `--mode` / `--tws` / `--intraday`
branches, while `run_live_paper_session.py` hardcodes the Alpaca paper adapter
and a static price cache. `TWSRealtimeFeed` and `AlpacaRealtimeFeed` already
share the same health/recovery primitives and satisfy `FeedHealthSnapshot`,
but no declared interface binds them, so a third provider can be added without
a compile-time or test-time contract. `AlpacaComplianceGate` exists but is
attached only inside the daily-rebalance orchestrator, which lets other
Alpaca broker paths bypass FINRA PDT, ETB-short, and surveillance policy.

## Decision

1. **Declare `RealtimeFeed` as a `runtime_checkable` Protocol** covering
   `is_healthy`, `needs_recovery`, `recover`, `bars_advancing`, `latest_ts`,
   `completed_bars`, `completed_ohlc`, `latest_completed_ohlc`,
   `latest_completed`, and `disconnect`. Both `TWSRealtimeFeed` and
   `AlpacaRealtimeFeed` are structural implementations; no inheritance change.
2. **One construction point:** `build_execution_providers(...)` returns
   `(adapter, feed, compliance_policy, resolved_config)` for every
   `(--broker, --data-provider)` pair. Supported brokers are `simulated`,
   `alpaca`, `tws`; supported data providers are `replay`, `alpaca-iex`,
   `alpaca-sip`, `tws`.
3. **Legacy flags remain aliases:** `--tws` resolves to `broker=tws,
   data_provider=tws`; `--mode broker-paper` resolves to `broker=alpaca` with
   the existing `--data-feed` value selecting `alpaca-iex` / `alpaca-sip`;
   simulation and paper-preflight resolve to `broker=simulated, data_provider=replay`.
4. **Policy hook is automatic:** whenever the resolved broker is `alpaca`, the
   factory returns an `AlpacaComplianceGate`; the runner must call
   `validate_entry(...)` before `engine.submit_intent(...)`. No other broker
   receives the Alpaca policy.
5. **Fail closed:** unknown broker/provider names, empty instrument lists for a
   realtime provider, missing credentials, and any construction error raise
   before an engine is built or an order can be submitted. There is no silent
   fallback from a realtime provider to static data.
6. **Optional live prices:** `run_live_paper_session.py --live-prices` refreshes
   only the current valuation prices through `AlpacaDataFeed` (`DataFeed.IEX`)
   while cached bar history and the PIT earnings manifest remain authoritative.
   `--live-prices` never implies `--live` and never enables submission; in
   paper mode an uncovered or stale refresh raises rather than reusing cached
   prices silently.

## Consequences

- A new provider is added once in the factory and exercised by one contract
  suite instead of editing each runner.
- Alpaca policy rejection becomes a shared, observable boundary rather than an
  orchestrator-local behavior.
- `--live-prices` can fail the paper cycle on a data outage; that is intended
  fail-closed behavior, and operators keep the default static-cache path.
- No execution certificate, risk-gate, kill-switch, or broker-truth behavior is
  changed by this ADR.

## Validation and Operations

- **Tests:** `tests/execution/test_provider_factory.py`,
  `tests/data/test_alpaca_realtime_feed.py`,
  `tests/operations/test_live_paper_runner.py`, `tests/risk/test_alpaca_compliance.py`,
  plus `.venv/Scripts/python.exe scripts/check_adr_gate.py`.
- **Metrics:** `execution.feed_recovery_attempts` (feed recoveries attempted)
  and `execution.compliance_policy_rejections` (Alpaca policy rejections by
  reason). Both remain process-local until the owning runner exports them.
- **Rollback:** revert the factory/protocol wiring and the `--live-prices`
  path; legacy `--mode` / `--tws` branches remain the authoritative fallback.
  Event stores, certificates, and risk state are untouched.
