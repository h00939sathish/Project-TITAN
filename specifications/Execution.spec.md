# Execution Specification

> **Owner:** Execution Platform
> **Status:** Active — P2a paper-rebalance addendum accepted; base Phase -1 contract retained
> **Last Review:** 2026-11-25
> **Supersedes:** None
> **Implemented in:** Phase C (core/src/ + platform/execution/)

## Purpose

Route approved order intents to broker adapters, manage the order lifecycle, enforce timeouts and retry budgets, and produce the event stream that portfolio and reconciliation consume.

## Boundary / Ownership

Owns: Approved order dispatch, adapter orchestration, timeout/retry policy, UNKNOWN state transitions.
Delegates to: Order state machine (state tracking), Broker adapter (external communication), Event store (persistence).
Called by: Risk gate (receives ApprovedOrderIntent), Reconciliation (query in-flight orders).

## Inputs

- `ApprovedOrderIntent` (from Risk gate), containing a valid, signed `ExecutionCertificateRef`
- Broker adapter responses (acknowledgement, fill, reject, timeout)
- Reconciliation queries
- Operator cancel/replace commands

## Outputs

- Order lifecycle events (via Order state machine)
- `OrderSubmitRejected` if the order cannot be submitted (adapter down, timeout)

## State machine

See `Order.spec.md` for the order state machine. Execution is the service that drives it.

Execution-specific states for the adapter submission:

```mermaid
stateDiagram-v2
  [*] --> VALIDATING: ApprovedOrderIntent received
  VALIDATING --> PERSISTING: Certificate verified & signed
  VALIDATING --> REJECTED: Certificate absent, forged, or expired (Unauthorized)
  PERSISTING --> SENDING: OrderSubmitted event persisted
  SENDING --> WAITING: adapter request sent
  SENDING --> STORE_FAILURE: event store unavailable
  WAITING --> ACKNOWLEDGED: adapter returns success
  WAITING --> UNKNOWN: timeout / ambiguous response
  WAITING --> REJECTED: adapter returns rejection
  STORE_FAILURE --> [*]: fail; no submit
```

## Dependencies

- Event store (persist OrderSubmitted before or atomically with adapter request)
- Order state machine (all state transitions)
- Broker adapter trait (defined in `Broker.spec.md`)
- Clock (timeout evaluation)

## Error taxonomy

| Error | Classification | Recovery |
|---|---|---|
| Event store unavailable before submit | Terminal for this order | Reject; do not send to adapter |
| Adapter timeout | Retryable (with idempotency) | Mark UNKNOWN; reconcile |
| Adapter ambiguous response | Operational | Mark UNKNOWN; reconcile |
| Adapter unreachable | Operational | Halt routing to adapter |
| Rate limit exceeded | Retryable | Backoff and retry |

## Metrics

| Metric | Type | Labels |
|---|---|---|
| `execution.intent_to_submit_duration` | Histogram | adapter |
| `execution.submit_to_ack_duration` | Histogram | adapter |
| `execution.orders_unknown` | Gauge | adapter |
| `execution.adapter_errors` | Counter | adapter, error_type |
| `execution.retries` | Counter | adapter |

## Configuration

| Key | Type | Default | Description |
|---|---|---|---|
| `execution.submit_timeout_ms` | integer | 5000 | Per-submit timeout (ms) |
| `execution.max_retries` | integer | 3 | Max retries for retryable errors |
| `execution.retry_backoff_base_ms` | integer | 200 | Exponential backoff base (ms) |

## Performance budget

- Intent → OrderSubmitted event persisted: p99 <100 μs
- See `PERFORMANCE_SPEC.md`.

## Failure behavior

See `FAILURE_MATRIX.md`:
- Broker timeout (submit) → UNKNOWN → reconcile
- Broker timeout (cancel) → UNKNOWN → reconcile
- Broker disconnect → halt routing to adapter

## Paper runner (P2a) health and failure behavior

- Dry-run mode is strictly non-executable: it evaluates and prints proposals and
  constructs neither a broker adapter nor a ``PaperTradingEngine``, so it never
  reaches ``submit_intent`` or ``adapter.place_order`` — even when a certificate
  reference is configured. Dry-run never labels proposals as authorized or
  submitted; it reports ``planned_orders`` only.
- Paper-execution mode constructs the adapter only through the canonical
  adapter factory (``_canonical_alpaca_adapter``, or an injected factory), and
  requires a non-empty durable ``state_path`` before any broker contact.
- Paper mode requires a checked-in, versioned daily-rebalance package manifest
  *before* adapter construction. The resolver verifies the manifest schema,
  strategy ID, canonical digest, every listed file hash, and repository-bounded
  paths. The manifest digest is provenance only; it does not authorize orders.
  The runner does not accept caller-injected digest strings. Any missing,
  malformed, changed, or wrong-strategy manifest fails closed before adapter
  construction with ``PROVENANCE_BLOCKER``. ``StrategyRegistration.version``
  is not a package digest.
- The execution certificate must contain the same lowercase SHA-256 package
  digest as ``TradeIntent.strategy_package_digest``. Missing, malformed, or
  mismatched digest is durably rejected as
  ``CERTIFICATE_PROVENANCE_MISMATCH`` before risk admission or adapter contact.
- Each proposed executable intent must carry its own signed certificate
  reference scoped to that intent. For a multi-order rebalance, the runner may
  load ``TITAN_EXEC_CERT_REFS`` as a JSON object keyed by ``SYMBOL|SIDE``;
  values are signed certificate objects. The legacy ``TITAN_EXEC_CERT_REF``
  supports a one-intent cycle. The engine validates the full proposal batch
  before the first submission, records the first invalid certificate durably,
  and submits none when preflight fails. This preflight is read-only: it does
  not consume nonces or authorize orders. ``submit_intent`` repeats signature,
  digest, scope, expiry, and nonce checks immediately before risk admission. A
  nonce-bearing certificate may reach at most one broker submission attempt.
  When present, a certificate nonce must be a non-empty string; any other
  value is invalid even when signed, and a malformed persisted certificate
  nonce in an ``OrderSubmitted`` event triggers the persistent kill switch
  during startup recovery. The nonce is reserved atomically and durably
  consumed in ``OrderSubmitted`` before adapter contact; a definite broker
  rejection or ambiguous response does not make that nonce reusable.
  Rejections before the durable submission event leave it unused.
- Batch certificate preflight prevents partial routing caused by an invalid or
  out-of-scope certificate. Risk rejection, broker rejection, timeout, or
  ambiguous outcome after submission begins can still leave an accepted
  prefix of the rebalance working. The orchestrator halts on the first
  exception or ambiguous outcome; it does not compensate or automatically
  resend. Reconcile broker truth before any later cycle.
- Paper mode requires an explicitly configured positive finite
  ``TITAN_BROKER_TRUTH_MAX_AGE_SECONDS`` value before adapter construction.
  After startup sync, the runner reconciles positions and cash and requires
  timezone-aware, non-future snapshot timestamps within that age limit. The
  engine rechecks this predicate on every submitted intent when the policy is
  configured. Missing, malformed, stale, or future timestamps fail closed.
  Current adapters timestamp snapshots when fetched; this proves the age of
  the observation, not vendor-native source-data age.
- Paper mode starts the engine with broker synchronization, then requires a
  non-blocking routing state and fresh, verified broker positions *and* cash
  after ``reconcile()``. Reconciliation runs before the persistent risk-state
  check so it can provide evidence while halted. Missing, stale, or unverified
  broker state, failed reconciliation, or a still-halted risk session stops the
  cycle before strategy evaluation. Risk state is never initialized or released
  automatically; an authorized operator must use the existing two-person gate.
- An instrument-registration failure propagates out of the runner; it is never
  swallowed, and teardown still runs.
- Rebalance cycle correlation IDs are deterministic UUIDs of
  account + strategy + trading date and remain identical across retries and
  restarts for that cycle; a new trading date is a new cycle.
- Strategy package provenance must be non-empty and verified before executable
  intent creation; missing or mismatched digests fail closed without contacting
  the engine or adapter.
- Admission counts are observed, never assumed. ``orders_authorized`` counts the
  proposals actually handed to the engine; ``orders_dispatched`` counts accepted
  results. An ambiguous outcome (``OrderResult.ambiguous``, e.g. a broker submit
  timeout) or an unexpected engine exception halts the cycle so no later
  proposal is sent into a possibly open position. A documented pre-admission
  rejection returned by the engine is recorded for that proposal. Any exception
  from ``submit_intent`` halts the cycle: its type alone cannot prove that no
  broker side effect occurred.
- ``engine.stop()`` runs in a ``finally`` path after any successful
  construction, including startup, data, registration, and routing failures.
- Rollback disables automated submission and preserves event-store/risk files.

## Paper rebalance integration (ADR-028; accepted 2026-11-24)

- Strategy and rebalance code may create `TradeIntent` proposals only. They must not import the broker SDK or call `submit_order`/`place_order` directly.
- A missing, malformed, invalid, expired, package-mismatched, nonce-replayed, scope-mismatched, revoked, revocation-unavailable, revocation-invalid, revocation-stale, or revocation-rolled-back execution certificate produces a durable `CertificateRejected` event with a reason code, correlation ID, strategy ID, instrument ID, and intent digest. Certificate material itself is never copied into the rejection event. The adapter is not called.
- If the rejection event cannot be persisted, submission fails closed and the adapter is not called.
- The caller supplies a deterministic rebalance cycle correlation ID. The execution engine derives `client_order_id` from that cycle ID and the canonical intent payload, persists the key and payload digest before adapter submission, and deduplicates the same key/payload across retries and restarts. A conflicting payload for an existing key is rejected durably. An `UNKNOWN` submission is reconciled by the same key and is never automatically resent.
- Automated execution remains disabled unless a valid, non-revoked certificate is already available. This integration does not issue certificates or authorize live orders.

## Certificate revocation contract (ADR-042; accepted 2026-12-01)

- **Signed `RevocationList` bundle:** Canonical JSON (`version: 1`) with strictly monotonic integer `sequence >= 1`, timezone-aware UTC `issued_at` and `expires_at`, selector arrays (`revoked_certificate_digests`, `revoked_nonces`, `revoked_content_digests`, `revoked_strategy_ids`), optional `reason`, and 64-byte hex Ed25519 `signature` over canonical JSON excluding `signature`. Strict schema checks reject booleans for ints, unknown keys, malformed hashes/nonces, and naive timestamps.
- **Dynamic reload & fail-closed reason codes:** Every `verify()` / `validate_intent_certificate()` dynamically reloads and re-verifies the revocation bundle without trusting stale in-memory caches, emitting durable `CertificateRejected` events and `execution.certificate_rejections{reason_code}` for `CERTIFICATE_REVOCED`, `CERTIFICATE_REVOCATION_UNAVAILABLE`, `CERTIFICATE_REVOCATION_INVALID`, `CERTIFICATE_REVOCATION_STALE`, and `CERTIFICATE_REVOCATION_ROLLBACK`.
- **Live runner preflight (`run_live_paper_session.py --live`):** Requires explicit `TITAN_EXEC_REVOCATION_PATH`, `TITAN_EXEC_REVOCATION_PUBKEY`, and positive finite float `TITAN_EXEC_REVOCATION_MAX_AGE_SECONDS`; validates bundle freshness and signature before broker adapter construction and increments `execution.paper_runner_preflight_rejections{reason_code}` on failure.
- **Anti-rollback watermark:** `PaperTradingEngine` restores the highest verified `sequence` from `.titan_state.db` (`RevocationWatermarkUpdated`) at `__init__` and `start()`, persists higher sequences prior to order admission, rejects `sequence < persisted_watermark`, and triggers the persistent kill switch (`revocation_watermark_replay_failed`) if stored watermark events are corrupt or malformed.

## Execution boundary enforcement (2026-12-04)

- **Single order authority:** only modules under `src/titan/execution/` may import a trading SDK (`alpaca.trading`, `ibapi`), call mutating broker methods (`place_order`, `submit_order`, `cancel_order*`, `replace_order_by_id`, `close_position*`, `exercise_options_position`, `placeOrder`, `cancelOrder`, `reqGlobalCancel`, `exerciseOptions`), or construct a live broker adapter. Everything else submits `TradeIntent` through `PaperTradingEngine`.
- **Read-only SDK allowlist:** `src/titan/execution/alpaca_adapter.py`, `src/titan/execution/ibkr_adapter.py`, `src/titan/data/tws_feed.py`, and `src/titan/operations/alpaca_eod_facts.py` may import trading SDKs for queries only; the static test forbids mutating calls outside `execution/`.
- **Static enforcement:** `tests/architecture/test_execution_boundary.py` scans `src/titan`, `scripts/`, and `dashboard/` at test time (and therefore in CI). Every order-capable script is inventoried with a classification (`canonical engine path`, `read-only broker query`, `simulation-only`, `test-only operator diagnostic`, `operator incident response`); an unclassified order-capable file fails the suite. Only `test-only` and `operator incident` files may call a broker directly.
- **Classified exceptions:** `scripts/ops_test_live.py` is a test-only TWS diagnostic and refuses to run without `TITAN_OPS_LIVE_CONFIRM=1` or `--yes-place-paper-orders`. `scripts/reconcile_and_cancel.py` is an operator incident-response tool that cancels/liquidates directly; it remains a documented exception pending an Architecture decision on an engine-mediated incident API. Neither exception grants strategy, research, dashboard, or AI code any order authority.
- **Defense in depth:** the static test is a merge-time control. The runtime gates (certificate, revocation, nonce, broker-truth freshness, adapter health, trading state, kill switch, instrument eligibility, circuit breaker, `RiskGate`) remain the authoritative fail-closed controls for every submission.
- **Verification:** `pytest tests/architecture/test_execution_boundary.py` plus `tests/test_execution_integrity.py`; evidence in `knowledge/certifications/2026-12-04-execution-boundary-inventory.md`.
- **Rollback:** revert the test and this subsection; no runtime behavior, state, or certificate material changes. Deployments are unaffected because no execution code changed.

## Rollback and monitoring

- Rollback reverts the Task 2 code/spec change, preserves event-store and risk-state files, and leaves automated submission disabled. Re-arming requires broker reconciliation and separate human authorization.
- Emit `execution.certificate_rejections` by reason code, `execution.broker_truth_freshness_rejections` by reason code, `execution.paper_runner_preflight_rejections` by reason code, `execution.orders_unknown`, adapter health/errors, kill-switch state, and reconciliation drift. Alert on any provenance/preflight rejection, any stale or unverifiable broker-truth rejection, any adapter call following certificate rejection, event-store write failure, unresolved `UNKNOWN` at recovery, or critical reconciliation drift; every condition blocks routing.
- Freshness and preflight counters are process-local through the current in-memory metrics registry. Production alert delivery requires the owning process to export/scrape these metrics; the runner's blocking exception remains the immediate fail-closed signal.

## P2a approval record

- **Scope accepted:** paper-only daily equity rebalance through the canonical `PaperTradingEngine -> RiskGate -> AlpacaAdapter` boundary, including package-manifest verification, certificate/package digest binding, broker-truth freshness checks, and offline proposal-only reporting where the old dispatcher was removed from the shared orchestrator.
- **Batch certificate semantics:** each order carries a separately scoped signed certificate reference; the read-only batch preflight does not consume a nonce, and per-order `submit_intent` verification remains authoritative. Single-use nonces are atomically reserved and durably consumed at the submission-attempt boundary. Partial execution after broker admission begins is possible and is handled by halt plus reconciliation.
- **Operational gating:** `ADR-042` was accepted on 2026-12-01 (`Architecture Council` and `Risk Owner`); certificate-backed paper execution still remains disarmed until production signed revocation bundle rotation, metric scraping/alerting, and valid human-signed strategy certificates are provisioned.
- **Authority:** the user recorded approval for both the Architecture Council and Risk Owner roles on 2026-11-24. This does not approve certificate issuance, risk-state initialization/release, live orders, or changes to the dashboard.
- **Governing decision:** accepted ADR-028. No new execution authority or certificate-issuance behavior is introduced.
- **Verification:** fake-adapter acceptance command is recorded in `docs/superpowers/plans/2026-11-23-live-trading-path-hardening.md`; all checks must pass before this paper path is considered ready for operator review.
- **Rollback:** disable automated submission, preserve event-store/risk files, revert the P2a code/spec changes, and reconcile broker truth before any separately authorized re-arm.

## Unified realtime gateway & provider switching (ADR-045; proposed 2026-12-03)

- **`RealtimeFeed` contract:** a `runtime_checkable` Protocol exposing `is_healthy(stale_after_s)`, `needs_recovery()`, `recover()`, `bars_advancing(since_ts)`, `latest_ts()`, `completed_bars(instr)`, `completed_ohlc(instr)`, `latest_completed_ohlc(instr)`, `latest_completed(instr)`, and `disconnect()`. `TWSRealtimeFeed` and `AlpacaRealtimeFeed` implement it structurally and remain the only shipped realtime providers.
- **Single construction point:** `build_execution_providers(...)` returns `(adapter, feed, compliance_policy, resolved_config)` and is the **only** runner-facing broker/feed/policy construction point: every runner (`paper_session`, `init_session`, `papertrade`, `run_live_paper_session`) obtains its adapter through it or through an injected `adapter_factory`/`feed_factory` seam passed to it — none constructs an adapter, feed, or `AlpacaComplianceGate` inline. Brokers: `simulated` (`SimulatedAdapter`), `alpaca` (`AlpacaAdapter`, paper endpoint only), `tws` (`IBKRPaperAdapter`, paper ports only, brought up via `authenticate()` + a `heartbeat().connected` check that fails closed as `TWS_PROVIDER_UNAVAILABLE`). Data providers: `replay` (static/approved cache, `feed=None`), `alpaca-iex` and `alpaca-sip` (`AlpacaRealtimeFeed`), `tws` (`TWSRealtimeFeed`).
- **Resolution matrix:** `--tws` -> (`tws`, `tws`); `--mode broker-paper` -> (`alpaca`, `alpaca-<--data-feed>`); simulation / paper-preflight -> (`simulated`, `replay`). Explicit `--broker` / `--data-provider` override the legacy aliases. Unknown names, empty instruments for a realtime provider, or construction failure raise before an engine or submission exists. Realtime construction never falls back silently to static data.
- **Policy boundary:** the factory attaches `AlpacaComplianceGate` only when `broker == "alpaca"`. The runner must call `validate_entry(symbol, side, shares, notional, current_equity, is_etb, order_type, time_in_force)` before `engine.submit_intent(...)`; a rejection is recorded and the intent is not submitted. `evaluate_alpaca_entry_compliance(...)` fails closed on any opening **entry** whose `intent.price` is missing, non-numeric, non-finite, or `<= 0` — it returns `(False, "REJECTED: missing or invalid order price for compliance check", True)` (tag `missing_price`) rather than coercing the notional to `Decimal("0")`, which would render the PDT and max-notional checks inert. Exits (`EXIT_LONG`, `EXIT_COVER`) short-circuit before the notional check and remain allowed with an absent price. Certificate, revocation, freshness, broker-truth, kill-switch, and risk-gate checks are unchanged and still run inside the engine.
- **Error taxonomy (fail closed):** `unknown_broker`, `unknown_data_provider`, `empty_instruments`, `provider_construction_failed`, `missing_credentials`. `--live-prices` adds `live_prices_uncovered` (no fresh bar for a symbol) and `live_prices_stale` (last bar older than the staleness budget); both abort the cycle instead of reusing cached prices.
- **Metrics:** `execution.feed_recovery_attempts` and `execution.compliance_policy_rejections{reason}` are emitted by the owning runner; they are process-local until export/scrape is wired.
- **Rollback:** revert the factory/protocol and `--live-prices` changes; legacy `--mode` / `--tws` branches remain. Event store, certificates, revocation state, and risk state are not modified by this change.

## TWS provider fail-closed (2026-12-04 remediation, Task 1)

- **Contract:** a requested TWS (IBKR) provider that cannot be brought up fails closed
  with the stable reason code `TWS_PROVIDER_UNAVAILABLE`; it never degrades to
  `SimulatedAdapter`, `AlpacaAdapter`, or `_synthetic_prices()`. As of the Task 3
  centralization, this guarantee is enforced inside `build_execution_providers(...)`'s
  default-adapter branch: when `adapter_factory is None` and the resolved broker is
  `tws`, the factory constructs `IBKRPaperAdapter()`, calls `authenticate()`, and only
  returns once `heartbeat().connected` is true. In `scripts/paper_session.py`,
  `_build_adapter(mode, use_tws=False/True)` is now a thin fail-closed wrapper that
  delegates to `build_execution_providers(...)` (broker `tws` when `use_tws`), so no
  runner constructs an adapter directly. `scripts/init_session.py` no longer imports
  `_build_adapter`; it calls `build_execution_providers(mode=args.mode,
  data_provider="replay", feed_factory=None)` directly, keeping its simulation/Alpaca
  behavior.
- **Detection:** the factory's default TWS branch constructs `IBKRPaperAdapter()` and
  calls `authenticate()`; any constructor/auth error — including an
  `authenticate()`-raised `AdapterError` — is re-raised as
  `AdapterError("TWS_PROVIDER_UNAVAILABLE: {exc}", "connection")` with the original error
  preserved on `__cause__` and the classification normalized to `connection`, and
  `heartbeat().connected == False` raises
  `AdapterError("TWS_PROVIDER_UNAVAILABLE: IBKR adapter heartbeat failed", "connection")`.
  For the non-intraday daily-data path, after `feed = TWSDataFeed()` the runner checks
  `_tws_data_feed_connected(feed)` (`feed._client.serverVersion() is not None`); an
  unconnected feed is treated as the same `TWS_PROVIDER_UNAVAILABLE` condition.
- **Halt posture:** because `build_execution_providers(...)` calls the adapter factory
  before any engine exists, `main()` catches the raised `AdapterError`, prints
  `FATAL: … TWS_PROVIDER_UNAVAILABLE`, and exits non-zero without constructing
  `PaperTradingEngine`; the disconnected-`TWSDataFeed` check exits before the engine too.
  A `StrategyRunner` built in the TWS posture (`tws=(provider_config.broker == "tws")`)
  halts with a `TWS_PROVIDER_UNAVAILABLE` `FATAL` on an empty `fetch_to_approved()` or a
  rejected/missing approved data file, rather than synthesizing prices.
- **Rollback:** revert the `scripts/paper_session.py` TWS branches and this section. No
  event store, certificate, revocation, or risk-state data is touched; live/broker-paper
  automation remains disarmed and no adapter call is introduced.
- **Verification:** `pytest tests/operations/test_paper_session_provider_fail_closed.py`;
  evidence in `knowledge/certifications/2026-12-04-task1-tws-fail-closed.md`.

## Provider construction centralization (2026-12-04 remediation, Task 3)

- **Contract:** `build_execution_providers(...)` is the single runner-facing
  broker/feed/policy construction point. No script constructs `SimulatedAdapter`,
  `AlpacaAdapter`, `IBKRPaperAdapter`, `create_broker_paper_adapter(...)`, an realtime
  feed, or `AlpacaComplianceGate` inline anymore; each either calls the factory or passes
  an `adapter_factory`/`feed_factory` seam into it. The TWS bring-up
  (`authenticate()` + `heartbeat().connected`) that used to live in the now-deleted
  `scripts/paper_session._connect_broker_adapter` was moved into the factory's
  default-adapter branch, so the `TWS_PROVIDER_UNAVAILABLE` fail-closed guarantee travels
  with the construction rather than depending on a runner to apply it.
- **Runner routing:** `scripts/paper_session.py` — `_build_adapter(mode, use_tws)` is a
  thin wrapper delegating to the factory (broker `tws` when `use_tws`, else resolved from
  `mode`/`--broker`); `main()` calls the factory once and no longer passes an
  `adapter_factory`. `scripts/init_session.py` — replaced the `paper_session._build_adapter`
  import with a direct `build_execution_providers(mode=args.mode, data_provider="replay",
  feed_factory=None)` call, preserving its fresh-store fail-closed checks.
  `scripts/papertrade.py` — `_build_engine()` constructs its Alpaca adapter through the
  factory via an `adapter_factory` seam and keeps the `APCA_API_KEY_ID`/
  `APCA_API_SECRET_KEY` env validation (`sys.exit(1)` on absence).
  `scripts/run_live_paper_session.py` — the executable rebalance path builds
  `(adapter, _, compliance_policy, _)` from the factory (broker `alpaca`, `data_provider="replay"`,
  `feed_factory=None`) with the two-arg `adapter_factory(api_key, secret_key)` test seam
  wrapped as `lambda _b: adapter_factory(api_key, secret_key)`, and passes
  `compliance_gate=compliance_policy` into `DailyRebalanceOrchestrator(...)`. `dry_run=True`
  stays fully non-executable: it never calls the factory, builds no adapter, and creates no engine.
- **Price fail-closed:** `evaluate_alpaca_entry_compliance(...)` rejects any opening entry
  with a missing/non-numeric/non-finite/`<= 0` `intent.price` instead of coercing the
  notional to zero (see the policy-boundary bullet above); exits still short-circuit to
  `EXIT_LONG`/`EXIT_COVER`.
- **Manifest impact:** `scripts/run_live_paper_session.py` is content-hashed inside
  `research/strategies/manifests/daily-rebalance.v1.json`; the edit required recomputing its
  `sha256` (LF-normalized bytes) and the `package_digest`
  (`sha256` of the canonical sorted-keys JSON of the manifest), verified by
  `resolve_daily_rebalance_package_digest()`.
- **Rollback:** restore the inline adapter/feed construction and `_connect_broker_adapter`
  in the four scripts, revert the factory default branch, revert this section, and restore
  the prior `daily-rebalance.v1.json` file hash and `package_digest`. ADR-045 remains
  **Status: Proposed**; no live or broker-paper automation is enabled by this change.
- **Verification:** `pytest tests/execution/test_provider_factory.py
  tests/operations/test_provider_gateway.py
  tests/operations/test_paper_session_provider_fail_closed.py
  tests/operations/test_live_paper_runner.py`; evidence recorded in
  `knowledge/certifications/2026-12-04-execution-boundary-inventory.md`.
