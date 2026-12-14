# Paper Session Runbook

> **Purpose:** Operate a paper trading session with multi-timeframe evaluation.
> No real capital is at risk.

## Prerequisites

- Python 3.14+ with titan package installed
- For SimulatedAdapter: no broker credentials required
- For IBKR paper: TWS or IB Gateway running with paper account configured (port 7497 or 8874)

## Starting a session

`scripts/paper_session.py` runs in one of three provider postures. The posture is
chosen by the flags below and determines what happens if the requested provider
cannot be reached:

- **SIMULATION** (`--mode simulation`, default): `SimulatedAdapter` with synthetic or
  approved static data. No broker contact; a soft fallback to synthetic prices is
  allowed by design.
- **BROKER_PAPER** (`--mode broker-paper`, resolves to Alpaca): a real Alpaca paper
  account via `create_broker_paper_adapter()`. Fails closed (non-zero exit) on auth or
  credential failure; never drops to simulation.
- **TWS_PAPER** (`--tws` / `--broker tws`, resolves to IBKR): a real IBKR paper account
  via `IBKRPaperAdapter`. **Fails closed with `TWS_PROVIDER_UNAVAILABLE`** and exits
  non-zero if the adapter constructor, `authenticate()`, or `heartbeat()` cannot bring
  up a live session, or if the non-intraday `TWSDataFeed` handshake never completes
  (`serverVersion()` stays `None`). It never falls back to `SimulatedAdapter`,
  `AlpacaAdapter`, or synthetic prices.

### Simulated (no broker)

```bash
python scripts/paper_session.py
```

### IBKR paper

```bash
python scripts/paper_session.py --tws
```

TWS_PAPER fails closed: if TWS/IB Gateway is down, on the wrong port, or the IBKR
session cannot authenticate, the run logs `FATAL: … TWS_PROVIDER_UNAVAILABLE` and
exits non-zero before any engine is built. No `SimulatedAdapter`, `AlpacaAdapter`, or
`_synthetic_prices()` fallback is attempted. Restore the TWS connection and re-run.

### Alpaca paper (realtime IEX streaming)

```bash
python scripts/paper_session.py --mode broker-paper --intraday --data-feed iex --instruments SPY,QQQ
```

Uses `AlpacaRealtimeFeed` (`StockDataStream` on `DataFeed.IEX` by default, with REST historical warmup and `FeedHealthSnapshot` stall/recovery gating). Order routing still fails closed unless `TITAN_EXEC_CERT_REF` (or pool certificates) provides a valid signed execution certificate.

## Multi-timeframe monitoring

Each strategy declares its trigger timeframe. When a bar closes on timeframe T,
only strategies triggered by T evaluate. Monitor per-timeframe metrics:

- `evaluations.<timeframe>` — bars evaluated per timeframe
- `proposals.<timeframe>` — proposals created per timeframe
- `accepted.<timeframe>` — intents accepted per timeframe
- `lag.<timeframe>` — event lag per timeframe

Expected: every subscribed timeframe receives evaluations during regular
session hours. Zero evaluations in an expected session triggers an alert.

## Kill switch drill

1. Trigger kill switch:
```python
from titan._core import RiskConfig, RiskGate
gate = RiskGate(RiskConfig(...))
gate.trigger_kill_switch()
```
2. Verify routing blocked: `gate.evaluate(intent)` returns rejected.
3. Release: `gate.release_initiated()` → `gate.release_completed()`
4. Verify routing resumes.

## Reconciliation drill

1. Apply fills to PortfolioEngine.
2. Create BrokerPosition with intentional drift.
3. Run ReconciliationEngine.compare() — verify drift detected.

## Reconciliation readiness gate

Before enabling a paper strategy, record a successful reconciliation whose position and cash snapshots come from the configured adapter. A missing or failed snapshot is a HALTED condition; do not replace it with portfolio state.

## Canonical Alpaca equity rebalance runner

The `scripts/run_live_paper_session.py` command is dry-run by default. Paper
submission is selected only with `--live`; it still requires a valid, existing
signed execution certificate and never issues or repairs one.

Before paper mode constructs an adapter, it verifies the checked-in
`daily-rebalance.v1.json` package manifest against the runner, rebalance
orchestrator, factor, data-universe, PIT-event, and compliance source files. A
missing or changed file blocks the run. The certificate's content digest must
match the verified package digest.

For a multi-order rebalance, configure `TITAN_EXEC_CERT_REFS` as a JSON object
keyed by `SYMBOL|SIDE` (for example, `AAPL|BUY`) with one already-signed
certificate object per proposal. Each certificate must bind the exact strategy,
package digest, instrument, side, account, and quantity bound. The older
`TITAN_EXEC_CERT_REF` variable is for a one-intent cycle. The engine preflights
all proposal certificates before dispatch, does not consume their nonces during
preflight, and verifies each one again during `submit_intent`. A nonce is
atomically reserved and durably consumed at the `OrderSubmitted` boundary
before adapter contact. A rejected preflight sends no orders. After submissions
begin, risk or broker failures can still leave a partial batch; the runner halts
and requires reconciliation.

Certificate nonces must be non-empty strings when present. Startup recovery
triggers the persistent kill switch if an `OrderSubmitted` event contains a
malformed nonce; it never treats malformed nonce state as unused.

The current promotion-certificate registry has no trusted revocation source.
Do not arm or operate certificate-backed execution until a revocation source
and its verification contract are accepted and implemented.

Set `TITAN_BROKER_TRUTH_MAX_AGE_SECONDS` to an explicit positive finite number.
The runner synchronizes and reconciles positions and cash, then blocks strategy
evaluation if either snapshot is missing, malformed, future-dated, stale, or
unverified. Current adapter timestamps record retrieval time, so this is an
observation-age bound and does not establish vendor-native source-data age.

Risk state remains HALTED unless it has already been initialized through the
existing authorized two-person process. The runner never initializes or
releases it automatically. Review
`execution.certificate_rejections`,
`execution.broker_truth_freshness_rejections`, and
`execution.paper_runner_preflight_rejections`; the current registry is
process-local, so the session flushes these signals to durable artifacts on the way out and
can serve them over loopback HTTP — see
[monitoring.md](monitoring.md#durable-snapshots). Any such rejection blocks routing.

### Unified provider switching & live prices (ADR-045, proposed)

Provider construction now has one entry point,
`build_execution_providers(...)` in `src/titan/execution/provider_factory.py`,
returning `(adapter, feed, compliance_policy, resolved_config)`:

| Broker | Data provider | Adapter | Feed | Alpaca policy |
|---|---|---|---|---|
| `simulated` | `replay` | `SimulatedAdapter` | none (static cache) | no |
| `alpaca` | `alpaca-iex` / `alpaca-sip` | `AlpacaAdapter` (paper only) | `AlpacaRealtimeFeed` | yes |
| `tws` | `tws` | `IBKRPaperAdapter` (paper ports) | `TWSRealtimeFeed` | no |

`scripts/paper_session.py` still exposes the legacy aliases, which resolve onto
that matrix:

```bash
# --tws -> (broker=tws, data_provider=tws)
python scripts/paper_session.py --tws --intraday --instruments SPY,QQQ
# --mode broker-paper -> (broker=alpaca, data_provider=alpaca-<--data-feed>)
python scripts/paper_session.py --mode broker-paper --intraday --data-feed iex
python scripts/paper_session.py --mode broker-paper --intraday --data-feed sip
# simulation / paper-preflight -> (broker=simulated, data_provider=replay)
python scripts/paper_session.py --mode simulation
```

Explicit `--broker` / `--data-provider` CLI flags, and enforcing
`AlpacaComplianceGate.validate_entry(...)` inside `paper_session.py`, are the
P2B card (`t-20261202-24be0f`); until that lands, `paper_session.py` keeps the
legacy aliases above and the daily-rebalance orchestrator remains the only
path that calls the compliance gate.

An unknown broker/provider, an empty instrument list for a realtime provider,
or a construction failure stops the run before an engine exists. There is no
silent fallback from a realtime feed to static data. A TWS (IBKR) provider that
cannot be brought up raises the stable `TWS_PROVIDER_UNAVAILABLE` reason code and
halts; under the TWS posture `StrategyRunner` also refuses to synthesize prices when a
live fetch or approved data file returns nothing. See `specifications/Execution.spec.md`
and `knowledge/certifications/2026-12-04-task1-tws-fail-closed.md`.

`scripts/run_live_paper_session.py --live-prices` is an opt-in IEX refresh of
the current valuation prices only. Cached bar history and the verified PIT
earnings manifest remain authoritative. It never implies `--live` and never
enables submission. If any symbol has no IEX bar or the last bar is older than
900 s, the cycle aborts with `live_prices_uncovered` / `live_prices_stale`
instead of reusing cached prices. Omit the flag to keep the offline static-cache
path (default).

### Scheduled EOD report gating

`C:\Users\h0093\.hermes\scripts\titan_eod.bat` should pass `--if-live` to
`scripts\run_eod_report.sh` so the `TITAN EOD Report` task only runs when a
live paper session is actually active; without it, the report can run against a
stale session directory.

### ADR-042 certificate provisioning checklist (before `--live`)

1. `TITAN_EXEC_REVOCATION_PATH`, `TITAN_EXEC_REVOCATION_PUBKEY`, and a positive
   `TITAN_EXEC_REVOCATION_MAX_AGE_SECONDS` are set; the signed list verifies.
2. `TITAN_BROKER_TRUTH_MAX_AGE_SECONDS` is an explicit positive finite number.
3. `TITAN_STATE_PATH` points at a durable, already-initialized non-halted state.
4. Human-signed `TITAN_EXEC_CERT_REF` (single intent) or `TITAN_EXEC_CERT_REFS`
   (`SYMBOL|SIDE` map) certificates bind the regenerated package digest.
5. `scripts/check_adr_gate.py` passes and the targeted runner tests are green.

## Certified golden paper path (fake broker, zero credentials)

`tests/operations/test_golden_paper_path.py` is the reproducible certification of the
canonical order path — real `PaperTradingEngine`, `RiskGate`, `EventStore`,
`DailyRebalanceOrchestrator`, and `run_live_paper_rebalance` — driven against a
deterministic in-memory `BrokerAdapter` instead of a live broker.

```bash
.\.venv\Scripts\python.exe -m pytest tests/operations/test_golden_paper_path.py -q
```

**Scope of the certification.** It proves deterministic execution and runner plumbing
only: `can_qualify=False`, the release gate stays `HOLD`, `EQ-009` stays
`negative_result`, and zero strategy in `src/titan/strategies/registrations.py` is
`QUALIFIED`. The certificates, manifests, revocation bundles, and strategy package are
synthetic test fixtures written under `tmp_path`; a green run is never evidence of alpha,
promotion eligibility, or broker connectivity.

**Zero-credential guarantee.** Every engine in the suite is built through
`build_execution_providers(...)` with an `adapter_factory`, which bypasses all
`APCA_API_KEY_ID` / `APCA_API_SECRET_KEY` / `APCA_API_BASE_URL` paths. `scripts.run_live_paper_session.load_dotenv`
is monkeypatched to a no-op and all `APCA_*` / `TITAN_*` variables are cleared, so the
suite passes from a clean checkout with no `.env` present. The repository's live state
files (`.titan_state.db`, `.titan_state.json`, `.titan_scheduler_state.json`) are
SHA-256 compared before and after each test and must be byte-identical.

| Outcome | What a green run certifies |
|---|---|
| 1 accepted + full fill | compliance gate → engine → risk gate → `place_order()`, with `OrderSubmitted`/`OrderFilled` durably recorded and a `client_order_id` derived deterministically from the cycle key |
| 2 broker rejection | ledger, position, and cash unchanged; no phantom event |
| 3 partial then full | completion discovered through `poll_fills()` / `tick()`, never assumed |
| 4 disconnect | `heartbeat().connected == False` blocks routing fail-closed before the adapter; only a reconnect plus an authorized kill-switch release resumes routing |
| 5 duplicate submission | suppressed by `client_order_id` with zero second `place_order()`; a conflicting payload for the same key is durably rejected |
| 6 timeout / `UNKNOWN` | order parked in `OrderState.Unknown`, kill switch latched, `orders_unknown` incremented, never blindly resent, resolved from broker truth by idempotency key |
| 7 external cancel | discovered via `poll_fills()` / `reconcile()` with no phantom fill and no blind resend |

The suite additionally certifies restart recovery (portfolio, certificate nonces, and the
revocation watermark reloaded from the durable store), that corrupt, empty, or
malformed-nonce state enters or remains `HALTED` with zero routing, that critical
reconciliation drift halts routing while preserving the durable state and the broker
snapshots,
that certificate/revocation/broker-truth/PIT-provenance failures each yield zero intents
and zero adapter calls, and that `run_live_paper_rebalance(dry_run=True)` builds zero
adapters and zero engines even with certificates configured.

**Operator use after an incident.** Re-run the suite at the pinned commit before any
re-enablement to separate an execution-plumbing regression from a vendor/data fault. It
is a plumbing gate, not a substitute for reconciliation against real broker truth; the
two-person arming and release procedures above still apply, and a green suite never
justifies `--live`.

## Scheduler daemon operations (`ADR-040`)

`scripts/schedule_alpaca_rebalance.py` runs in dry-run mode by default (`dry_run=True`).
Live paper submission is selected only with `--live` (plus `--hour`, `--minute`,
`--account-id`, and `--state-path` / `TITAN_SCHEDULER_STATE_PATH`, defaulting to
`.titan_scheduler_state.json`).

1. **Fail-closed pre-dispatch & post-wait revalidation:** Before dispatching a
   cycle—and again immediately after any wait (`sleep_fn`)—`run_scheduler_cycle(...)`
   validates clock availability, timezone awareness, bounded clock age, US trading
   calendar (`titan.data.calendar`), RTH window (`09:30–16:00 ET`, or `09:30–13:00 ET`
   on early-close dates), and `clock.is_open`.
2. **Fail-closed `SCHEDULER_*` reason codes:** Any failed gate skips dispatch with
   zero rebalance calls and emits `scheduler.cycle_skips` tagged with:
   - `SCHEDULER_CLOCK_UNAVAILABLE` — broker clock request failed or malformed
   - `SCHEDULER_CLOCK_STALE` — clock timestamp missing timezone or older than `max_clock_age_seconds`
   - `SCHEDULER_HOLIDAY_CLOSED` — non-trading day / exchange holiday
   - `SCHEDULER_EARLY_CLOSE_CLOSED` — past `13:00 ET` on an early-close session
   - `SCHEDULER_MARKET_CLOSED` — outside RTH or `clock.is_open` is false
   - `SCHEDULER_WINDOW_EXPIRED` — target execution window elapsed
   - `SCHEDULER_DUPLICATE_CYCLE` — deterministic `cycle_key` already completed for `trading_date` (also increments `scheduler.cycle_duplicates`)
   - `SCHEDULER_LEDGER_CORRUPT` — `.titan_scheduler_state.json` failed JSON/schema validation
3. **Corrupt-ledger preservation:** If `.titan_scheduler_state.json` is corrupted,
   the scheduler fails closed (`SCHEDULER_LEDGER_CORRUPT`). **NEVER** delete or
   silently reset `.titan_scheduler_state.json`; preserve the file for forensic
   inspection and explicit operator recovery.

## Read-only operator dashboard operations (`ADR-041`)

Start the local operator dashboard with:

```bash
python scripts/start_dashboard.py
```

- **Loopback & remote bind guard:** `scripts/start_dashboard.py` binds to
  `127.0.0.1:8082` by default (`dashboard/server.py` defaults to `127.0.0.1:8000`
  when invoked directly). Any non-loopback `--host` bind refuses to start unless
  a non-empty `TITAN_DASHBOARD_AUTH_TOKEN` is configured (`Host` / `Origin` and
  bearer-token checks enforced).
- **Strict read-only authority:** All `/api/control/*` routes are disabled and
  return HTTP `403` (`READ_ONLY_DISABLED`), incrementing
  `dashboard.blocked_control_attempts`. The dashboard never instantiates
  `TradingClient.cancel_orders()` or triggers/releases the kill switch; use the
  canonical `PaperTradingEngine` / CLI path instead.
- **Fail-closed telemetry:** Missing or unreadable `.titan_state.db` / metrics
  files report `"kill_switch": "UNKNOWN"` (never `"RELEASED"`). Missing bar CSVs
  for `/api/bars/{symbol}` return `[]` with zero synthetic bar fallback, and
  unavailable realized PnL reports `null`/`None` (`pnl_pct` is computed from
  `cost_basis`).

## Fail-closed PIT & sleeve checks (`ADR-039`)

- **Strict PIT vs. exploratory proxy separation:** `calculate_pead_factor(...)`
  validates non-empty PIT event frames and manifest SHA-256 digests (`daily-rebalance.v1.json`,
  `us_sp50_earnings_pit_v1.json`). Any mismatch or missing/stale PIT data raises
  `PitDataProvenanceError`, increments `data.pit_provenance_rejections`, and
  returns zero intents (`compliance_approved=False`). Exploratory 63-bar proxies
  live exclusively in `calculate_exploratory_pead_proxy(...)` and never qualify
  for routing. `EQ-009` remains closed (`negative_result`).
- **Sleeve telemetry honesty:** `CryptoSleeveEngine` and `OptionsSleeveEngine`
  default to `enabled=False` (`status="DISABLED"`), emit `sleeve.telemetry_failures`
  on missing/mismatched feeds (`CRYPTO_PROVIDER_ERROR`, `CRYPTO_INSUFFICIENT_BARS`,
  `CRYPTO_TIMEFRAME_MISMATCH`) or missing option quotes without synthesizing bars
  or spreads. Tournament scoreboards report `DISABLED`, `SHADOW_ONLY`,
  `UNAVAILABLE`, or `HALTED` truthfully.
- **India virtual ledger (`.titan_india_state.json`):** JSON syntax, schema,
  non-negative quantities/prices, and `allocated_capital_inr` cap are validated
  before evaluation. Missing, corrupt, or over-cap state halts evaluation
  (`status="HALTED"`) and **preserves `.titan_india_state.json` untouched**—never
  overwrite or reseed it.

## Operational Metrics & Alert Thresholds

Monitor the following Task 6 signals (rule semantics in
[`docs/reference/OBSERVABILITY.md`](../reference/OBSERVABILITY.md), delivery and ownership in
[monitoring.md](monitoring.md)):

- `execution.mode_state` — active mode (`DRY_RUN` vs `LIVE_PAPER` vs `HALTED`)
- `intents_rejected` / `blocked_orders_total` / `execution.certificate_rejections` — risk, governance, and certificate rejections
- `data.pit_provenance_rejections` / `data.pit_digest_valid` / `execution.broker_truth_freshness_rejections` — PIT manifest validity and broker-truth observation freshness
- `scheduler.cycle_skips` / `scheduler.cycle_duplicates` — scheduler gate skips (by `reason_code`) and duplicate-cycle suppressions
- `orders_unknown` — unresolved/ambiguous broker order submissions
- `execution.fill_delta_bps` / `fill_price_basis_fallbacks` — fill slippage vs. decision/expected price and fallback basis usage
- `event_store.health` / `event_store.errors` — durable SQLite event-store availability and write/read errors
- `drift_count_warning` / `drift_count_critical` / `last_reconciliation_age_seconds` — position/cash reconciliation drift and recency
- `risk.kill_switch_state` / `kill_switch_triggered` — persistent kill-switch latch state and trigger events
- `execution.adapter_health` (per `broker` tag) — provider seam health on startup/auth, heartbeat, disconnect, and stop
- `execution.compliance_policy_rejections` (per `reason`) / `execution.feed_recovery_attempts` (per `provider`) — compliance-gate rejections and feed reconnect attempts
- `dashboard.blocked_control_attempts` — rejected `/api/control/*` mutation attempts

### How these signals leave the process

The registry is in-process; the session now pushes its contents out on its own (full matrix and
configuration: [monitoring.md](monitoring.md)):

```bash
python scripts/paper_session.py --mode simulation --metrics-port 9411
curl -s http://127.0.0.1:9411/metrics | grep -E "^(risk.kill_switch_state|execution.adapter_health)"
curl -s http://127.0.0.1:9411/health
```

- The exporter binds `127.0.0.1` only, starts solely when `--metrics-port` (or
  `TITAN_PROMETHEUS_PORT` / `PROMETHEUS_PORT`) is set, and is stopped in the session teardown.
  A port clash degrades to file snapshots and never halts or resumes trading.
- Each flush writes `logs/metrics/metrics-<UTC>.prom` + `.json` atomically and appends fired
  rules to `logs/alerts/alerts-<YYYYMMDD>.jsonl`; redirect both with `TITAN_METRICS_DIR` /
  `TITAN_ALERT_DIR`.
- Flushes happen at session start, whenever a safety signal moves, every 300 s
  (`OBSERVABILITY_INTERVAL_SECONDS`), and at shutdown. Every record carries the session's
  `correlation_id` (`paper-session-<UTC>`).
- Optional local webhook: `TITAN_ALERT_WEBHOOK_URL` (loopback unless
  `TITAN_ALERT_ALLOW_REMOTE_WEBHOOK` is set). Delivery failures are counted through
  `operations.alert_delivery_failures{channel,reason}` and never alter a fail-closed halt.

`run_live_paper_rebalance()` and `run_scheduler_cycle()` flush the same way when they exit or
fail, so a short-lived rebalance still leaves its preflight and freshness rejections on disk.

**Mandatory alert triggers (page / contain immediately):**

- **Bypass attempt:** `dashboard.blocked_control_attempts > 0`, `execution.certificate_rejections > 0`, or uncertified/blocked order attempt (`blocked_orders_total` spike).
- **Closed-market run:** `scheduler.cycle_skips` on `SCHEDULER_MARKET_CLOSED`, `SCHEDULER_HOLIDAY_CLOSED`, `SCHEDULER_EARLY_CLOSE_CLOSED`, `SCHEDULER_CLOCK_UNAVAILABLE`, `SCHEDULER_CLOCK_STALE`, or `SCHEDULER_LEDGER_CORRUPT`, or any execution attempt outside valid RTH.
- **Missing/stale PIT data:** `data.pit_digest_valid == 0`, `data.pit_provenance_rejections > 0`, or `execution.broker_truth_freshness_rejections > 0`.
- **Persistent Unknown order:** `orders_unknown > 0` persisting across reconciliation checks without terminal broker resolution.
- **Reconciliation drift:** `drift_count_critical > 0` (auto-halts routing; immediate page) or `drift_count_warning > 0` / stale `last_reconciliation_age_seconds`.
- **Event-store failure:** `event_store.health == 0` or `event_store.errors > 0`.

## Rollback Procedure (Task 6)

If an operational defect, safety alert, or unexpected execution state occurs:

1. Set reviewed `execution_enabled` / `--live` automation to `false` (default dry-run).
2. Keep the kill switch latched if triggered (`HALTED`).
3. Preserve `.titan_state.db`, `.titan_india_state.json`, and `.titan_scheduler_state.json` (NEVER delete events or reset state to make the dashboard look clean).
4. Revert code/artifact to a known verified commit/manifest digest.
5. Reconcile against broker truth before any authorized two-person re-enablement.

## Restarting a session

```bash
python scripts/paper_session.py
```

Expected output after warmup:
```
System state: ACTIVE
```

If drift is detected, the system starts in HALTED. Investigate drift before releasing.

## Certificate revocation provisioning (ADR-042)

Mandatory for all `--live` paper-session runs. The revocation source must be deployed
and verified before the engine will accept certificates.

### Environment variables

| Variable | Required for --live | Description |
|---|---|---|
| `TITAN_EXEC_REVOCATION_PATH` | Yes | Path to the signed `RevocationList` JSON file |
| `TITAN_EXEC_REVOCATION_PUBKEY` | Yes | Ed25519 public key (32-byte raw hex) matching the signing key |
| `TITAN_EXEC_REVOCATION_MAX_AGE_SECONDS` | Yes | Maximum age (seconds) the revocation list may be before staleness kills routing |
| `TITAN_REQUIRE_CERT_REVOCATION` | Optional | Set to `1` / `true` to force revocation checks even without `PaperConfig.require_revocation_source` |

### Issuing or rotating a signed revocation list

Use `scripts/revoke_certificate.py` for all issuance and rotation:

```bash
# Initial issuance — creates a new signed list (empty, no entries revoked yet)
python scripts/revoke_certificate.py \
    --private-key-hex <32-byte-priv-hex> \
    --out-file /path/to/revocations.json \
    --expires-at 2026-12-01T00:00:00Z

# Rotate — extend expiry without adding revoked entries (monotonic sequence enforced)
python scripts/revoke_certificate.py \
    --private-key-hex <32-byte-priv-hex> \
    --out-file /path/to/revocations.json \
    --expires-at 2026-12-08T00:00:00Z \
    --public-key-hex <32-byte-pub-hex>

# Revoke a specific certificate by digest
python scripts/revoke_certificate.py \
    --private-key-hex <32-byte-priv-hex> \
    --out-file /path/to/revocations.json \
    --expires-at 2026-12-08T00:00:00Z \
    --revoke-cert-digest <sha256-hex> \
    --reason "compromised strategy key" \
    --public-key-hex <32-byte-pub-hex>
```

The script writes atomically via `tempfile + os.replace`. If `--out-file` already
exists, the new `--sequence` must be strictly greater than the current value
(anti-rollback). Omit `--sequence` to auto-increment.

### Anti-rollback watermark

The engine persists a durable `RevocationWatermarkUpdated` event each time a valid
list with a higher sequence is consumed. On restart it replays these events to restore
`_revocation_high_water_seq`. If the on-disk file presents a sequence lower than the
watermark, `CERTIFICATE_REVOCATION_ROLLBACK` blocks all intent routing. If replay of
watermark events fails (corrupt payload), the engine sets its kill switch to
`CERTIFICATE_REVOCATION_INVALID`. **Never delete or truncate `.titan_state.db`** to
reset the watermark; issue a fresh signed list with a higher sequence instead.

### Staleness enforcement

The engine rejects lists where `expires_at` is in the past (reason code
`CERTIFICATE_REVOCATION_STALE`). Rotate the list before expiry. Set
`TITAN_EXEC_REVOCATION_MAX_AGE_SECONDS` to a value that gives adequate rotation
lead-time for your deployment cadence (recommended: 3600–86400 s).

## Session end

- Close all Python processes.
- Preserve and archive `.titan_state.db`, `.titan_india_state.json`, and `.titan_scheduler_state.json` for audit (never delete event stores or state ledgers to clear UI state).

## Incident response

If unexpected behavior occurs:
1. Halt: trigger kill switch.
2. Collect logs and state.
3. Document in knowledge/incidents/.
