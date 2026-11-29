# Sleeve Telemetry & Data Provenance Specification

> **Owner:** Research Platform & Operations Telemetry
> **Status:** Accepted (2026-11-28) — Architecture Council and Risk Owner ("approve as both"); ADR-039 accepted
> **Date:** 2026-11-28
> **Depends on:** ADR-0001, ADR-0004, ADR-0005, ADR-0006, ADR-019, ADR-026, ADR-028, ADR-029, ADR-032, `specifications/Execution.spec.md`, `specifications/Governance.spec.md`
> **Boundary:** Signal provenance validation and read-only sleeve/tournament telemetry only. Does not issue promotion certificates, execute orders, or reopen closed negative hypotheses (`EQ-009`, `CRYPTO-001`..`003`, retired FX OHLCV rules).

## Purpose

Ensure every equity rebalance signal and multi-sleeve telemetry report fails closed when point-in-time (PIT) data, market chains, or ledger state are missing, corrupted, unverified, wrong-timeframe, stale, or over-cap, preventing exploratory proxies, synthetic price ramps, hardcoded options spreads, or overwritten virtual ledgers from entering production/paper pipelines or tournament displays.

## Boundary / Ownership

- **Owns:**
  - Separation between strict PIT event scoring (`pead_factor.py`) and explicitly exploratory proxy helpers.
  - Pre-scoring PIT manifest checksum verification, schema/non-empty validation, and date-coverage/staleness checks in `DailyRebalanceOrchestrator` / `run_live_paper_session.py`.
  - Fail-closed status/reason reporting and default-disabled gating across `CryptoSleeveEngine`, `OptionsSleeveEngine`, `IndiaSleeveEngine`, `TournamentManager`, and `run_tournament_dashboard.py`.
- **Delegates to:**
  - `PaperTradingEngine` (`specifications/Execution.spec.md`) for order certification, risk gating, broker truth freshness, and order/position authority.
  - `EquitiesUniverseManifest` / `load_pit_earnings_events` for raw data loading.
- **Boundary rule:** Tournament and factor modules never import broker SDKs (`TradingClient`) or submit orders, and candidate deltas are never reported as active broker orders.

## Inputs

- US equities price matrix `prices_df` and PIT earnings dataset `events_df` paired with `us_sp50_earnings_pit_v1.json` (containing SHA-256 checksums, `coverage_from`, `coverage_to`, `universe`).
- Crypto bar series map `{symbol: pd.Series}` tagged with declared timeframe metadata (`Timeframe` enum or explicit bar duration) and provider fetch status.
- Options chain / market snapshot containing verified underlying price, explicit contract quotes (bid/ask/strike/expiration/delta/pricing timestamp), and open options positions.
- India virtual ledger file (`.titan_india_state.json`) and configured capital cap (`allocated_capital_inr`, default `100_000.0`).
- Authoritative broker account, equity, positions, open orders, and realized/unrealized PnL snapshots where connected.

## Outputs

- **Equities PIT evaluation:** Either validated cross-sectional factor scores derived solely from non-empty, manifest-verified PIT events, or a reason-coded no-intent rejection (`RebalanceSummary` with `compliance_approved=False`, `planned_orders=()`, `orders_authorized=0`, `orders_dispatched=0`, non-empty `rejection_reasons`).
- **Tournament & sleeve telemetry (`SleeveTelemetry`, `IndiaSleeveTelemetry`):** Explicit governed status (`DISABLED`, `SHADOW_ONLY`, `UNAVAILABLE`, `HALTED`, or `ACTIVE` only when backed by an eligible non-negative strategy and authoritative broker/ledger state), `failure_reason` code/message when degraded, and authoritative counts (`None` / `0` when absent — never target budgets or candidate counts).

## Commands

- `calculate_pead_factor(prices, events_df, ...)`: strict PIT scoring entrypoint. Requires non-empty `events_df` with required columns and causal overlap with `prices`; raises `PitDataProvenanceError` (`ValueError` subclass) on missing/empty/malformed inputs.
- `calculate_exploratory_pead_proxy(prices, ...)`: explicitly exploratory (`can_qualify=False`), non-promotable abnormal-jump proxy for offline backtest studies only.
- `verify_pit_earnings_provenance(manifest, events_path, events_df, *, prices_df=None, evaluation_date=None, max_stale_trading_days=...)`: verifies file SHA-256 digest against manifest `checksums`, required columns, non-empty rows, and date coverage freshness.
- `CryptoSleeveEngine.evaluate_sleeve(...)`: returns `status`, `failure_reason`, and empty `delta_orders` whenever disabled by policy, provider fetch failed, timeframe != declared `4h`, or bars `< slow_window + 5`.
- `OptionsSleeveEngine.evaluate_sleeve(...)`: returns `status="DISABLED"` and `candidate_spread=None` unless `enabled=True` AND verified option-chain quotes (`bid`, `ask`, `expiry`, pricing model inputs) are supplied.
- `IndiaSleeveEngine.evaluate_sleeve(...)`: validates JSON syntax, schema types, non-negative quantities/prices, and capital cap without ever overwriting/reseeding the state file on corruption or over-cap breach.

## Events

- Structured rejection / telemetry status fields and counter emissions (`data.pit_provenance_rejections`, `sleeve.telemetry_state_transitions`, `sleeve.ledger_validation_failures`).

## State machine

```mermaid
stateDiagram-v2
    [*] --> DISABLED: Default / unpromoted / absorbing negative
    DISABLED --> SHADOW_ONLY: Approved shadow ADR (e.g. ADR-032 CRYPTO-004)
    DISABLED --> UNAVAILABLE: Authoritative broker/feed snapshot missing
    UNAVAILABLE --> HALTED: Ledger corrupt, over-cap, or checksum mismatch
    DISABLED --> ACTIVE: Accepted preregistration + OOS evidence + non-revoked cert
    ACTIVE --> HALTED: PIT missing/empty/stale or critical drift
    HALTED --> DISABLED: Operator inspection & explicit recovery
```

Strict invariants:
- No transition into `ACTIVE` occurs without an accepted strategy approval and non-revoked promotion certificate (`ADR-028`).
- `EQ-009` (`mechanism_failure`) and `CRYPTO-001`..`003` remain permanently barred from `ACTIVE`.
- On malformed or over-cap `.titan_india_state.json`, `IndiaSleeveEngine` transitions to `HALTED` and preserves the file byte-for-byte on disk.

## Dependencies

- `src/titan/data/equities_universe.py`, `src/titan/data/freshness.py`, `src/titan/data/calendar.py`
- `src/titan/research/pead_factor.py`, `src/titan/research/equities_event_screen_009.py`
- `src/titan/operations/daily_rebalance.py`, `src/titan/operations/_metrics_integration.py`
- `src/titan/tournament/{crypto_sleeve.py,options_sleeve.py,india_sleeve.py,tournament_manager.py}`
- `scripts/{run_live_paper_session.py,run_alpaca_shadow_session.py,run_tournament_dashboard.py}`

## Error taxonomy

| Error / Reason Code | Class | System Behavior | Recovery |
|---|---|---|---|
| `PIT_EVENTS_MISSING` | Data-Quality | No-intent `RebalanceSummary`; zero engine/adapter calls | Restore valid PIT dataset & rerun |
| `PIT_EVENTS_EMPTY` | Data-Quality | No-intent `RebalanceSummary`; never fall back to proxy | Supply non-empty PIT events |
| `PIT_EVENTS_MALFORMED` | Data-Quality | Reject schema violation before factor calculation | Fix upstream ETL / schema |
| `PIT_DIGEST_MISMATCH` | Security/Provenance | Fail closed before adapter/engine admission | Re-verify manifest & parquet bytes |
| `PIT_DATA_STALE` | Data-Quality | Reject stale coverage relative to evaluation window | Refresh PIT dataset & manifest |
| `CRYPTO_PROVIDER_ERROR` | Data-Quality | Return `UNAVAILABLE` / empty orders; no linear ramp | Restore historical feed |
| `CRYPTO_TIMEFRAME_MISMATCH` | Data-Quality | Reject non-4h series; never treat `1h` bars as `4h` | Request exact `4h` series |
| `CRYPTO_SLEEVE_DISABLED` | Policy | Return `DISABLED` / zero orders (`ADR-029`, `ADR-032`) | Separate admitted hypothesis ADR |
| `OPTIONS_CHAIN_MISSING` | Data-Quality | Return `DISABLED` / `candidate_spread=None`; zero fake strikes | Wire live option chain quotes |
| `INDIA_LEDGER_MALFORMED` | Persistence | Halt telemetry; preserve file on disk; never overwrite | Manual operator ledger inspection |
| `INDIA_LEDGER_OVER_CAP` | Risk/Accounting | Halt telemetry; preserve file on disk; flag cap breach | Operator reconciliation / adjustment |

## Metrics

- `data.pit_provenance_rejections{reason_code}` (Counter): increments on every PIT missing/empty/malformed/digest-mismatch/stale rejection.
- `sleeve.telemetry_failures{sleeve,reason_code}` (Counter): increments on crypto feed/timeframe error, options missing-chain disablement, or India ledger halt.
- `tournament.sleeve_status{sleeve,status}` (Gauge/structured tag): tracks authoritative state (`DISABLED`, `SHADOW_ONLY`, `UNAVAILABLE`, `HALTED`, `ACTIVE`).

## Configuration

- `DAILY_REBALANCE_ALLOW_EXPLORATORY_PROXY`: forbidden in paper/production (`False`, non-overridable in `run_live_paper_session.py` and `DailyRebalanceOrchestrator`).
- `TITAN_PIT_MAX_STALE_TRADING_DAYS`: optional positive integer bound for wall-clock staleness enforcement in live/paper sessions.
- `CryptoSleeveEngine.enabled`: `bool = False` (default disabled under absorbing directional closure).
- `OptionsSleeveEngine.enabled`: `bool = False` (default disabled until option-chain quote contract is satisfied).
- `IndiaSleeveEngine.allocated_capital_inr`: `float = 100_000.0` (strict ceiling on ledger cost-basis / equity initialization; default fail-closed if missing without explicit initialization flag).

## Performance budget

- Validation checks (`SHA-256` over ~1–5 MB parquet, JSON parse, bar count/timeframe validation) execute once per cycle/poll in `< 50 ms`, well within `PERFORMANCE_SPEC.md` paper orchestration budgets.

## Failure behavior

- Aligned with `specifications/FAILURE_MATRIX.md`: stale/missing/corrupted market data or config/ledger failures never synthesize fake prices, never substitute exploratory proxies, never emit broker intents, and preserve forensic files on disk.

## Verification & Rollback

- **Verification:** Run focused suite `pytest tests/research/test_pead_factor.py tests/tournament/test_tournament.py tests/tournament/test_india_sleeve.py -q` plus affected rebalance/runner/backtest suites (`tests/operations/test_daily_rebalance.py`, `tests/operations/test_live_paper_runner.py`, `tests/backtest/test_factor_simulator_alpaca.py`) and regenerate `research/strategies/manifests/daily-rebalance.v1.json` hashes if `pead_factor.py` / `daily_rebalance.py` / `run_live_paper_session.py` change.
- **Rollback:** Revert Task 3 code changes while keeping all automated execution disabled (`ADR-028`), preserving `.titan_india_state.json`, event stores, and negative-result evidence bundles.
