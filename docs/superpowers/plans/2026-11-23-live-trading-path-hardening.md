# TITAN Live Paper Path Hardening Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use subagent-driven-development or executing-plans to implement this plan task-by-task. Steps use checkbox syntax for tracking.

**Goal:** Make every strategy-originated broker order pass through one deterministic, persistent, certified risk and execution path; disable unqualified sleeves; make data, dashboard telemetry, and operator controls truthful and fail-closed.

**Architecture:** The research/rebalance layer may create typed proposals only. The existing PaperTradingEngine, RiskGate, broker adapter, event store, portfolio projection, and reconciliation path remain the sole authority for broker-bound intents. Until a non-revoked execution certificate exists for an eligible strategy/version, all automated paths remain no-order. The dashboard starts as a packaged read-only client of authoritative state; no separate UI kill-switch state is introduced.

**Tech Stack:** Existing Python 3.14 packages, Rust 2024/PyO3 core, SQLite event store, pytest, Alpaca paper adapter, FastAPI dashboard.

## Global Constraints

- Research and advisory components cannot invoke broker, order, portfolio, risk-override, or secret-management capabilities.
- Treat external data and generated content as untrusted; validate provenance, freshness, schemas, bounds, and permissions at each boundary.
- Preserve absorbing negative results. EQ-009 is a terminal negative result; do not retune or reuse that hypothesis. Any new mechanism requires a distinct pre-registered hypothesis ID and admission review.
- Qualifying simulations use immutable venue cost models, quote-sided fills, fee minima, slippage impact, and cryptographic data manifests. Synthetic or bar-close constant-bps fills remain exploratory and cannot qualify.
- Kill-switch state is persistent and never auto-resets. Release requires the existing approved reconciliation and human-authorization gates.
- No real/live order, secret access, production state reset, data deletion, or dependency addition is part of this plan.
- Scope is the Alpaca paper-trading runtime only. No live broker adapter, live credential, live capital, or production deployment may be enabled by this work.
- Do not stop a process, disable an OS task/service, cancel orders, or mutate broker state as an automatic plan step. Any operational containment action requires explicit Operations/Risk Owner authorization; record the process/task evidence first.
- Preserve the existing event/evidence history. Do not move research into an archive repository or delete old sleeves before dependency and provenance review.
- Before changing behavior in each subsystem, satisfy all six AGENTS.md implementation gates for that subsystem: accepted specification, accepted ADR/decision, tests, measurable verification, rollback, and monitoring. Task 1 creates or updates the gate artifacts; no production behavior changes precede acceptance.

## Task 2 governance acceptance record

- **Approved:** 2026-11-24 by the user acting as both Architecture Council and Risk Owner (explicit approval: “approve as both”).
- **Scope:** Paper-only equity rebalance routing under accepted ADR-028 and the active Execution, TradeIntent, Broker, and Risk specifications. Preserve default-deny execution; no certificate issuance, live credentials, live orders, or real Alpaca paper submissions.
- **Verification:** Run only the explicitly approved fake-adapter suite: `python -m pytest tests/operations/test_daily_rebalance.py tests/operations/test_rebalance_execution_boundary.py tests/operations/test_live_paper_runner.py tests/architecture/test_strategy_no_direct_submit.py tests/test_execution_integrity.py tests/failure_matrix/test_broker_timeout_submit.py -q`. Do not substitute or broaden the command without separate authorization. **Observed 2026-11-25:** 64 passed, 1 `websockets.legacy` deprecation warning, 4.70s.
- **Execution contract details:** A missing or invalid certificate must append and durably persist a reason-coded rejection before `submit_intent` returns/raises; if persistence fails, the order remains blocked. Derive `client_order_id` deterministically from the canonical intent payload, deduplicate the same payload, reject conflicting payloads for an existing key, and never resend an `UNKNOWN` order before reconciliation.
- **Rollback:** Revert this branch’s Task 2 code and spec edits; keep automated submission disabled and do not reset event-store or risk state. Preserve all audit events. Any future re-arm requires broker reconciliation and separate human authorization.
- **Monitoring:** Emit durable reason-coded certificate rejections and use `execution.broker_truth_freshness_rejections`, `execution.paper_runner_preflight_rejections`, `execution.orders_unknown`, broker health, risk rejection, kill-switch, and reconciliation-drift telemetry. Alert on any provenance/preflight rejection, stale or unverified broker truth, unauthorized adapter attempt, unresolved `UNKNOWN` at recovery, critical reconciliation drift, or unavailable event-store state; all block routing. Freshness/preflight metrics are process-local until exported by deployment instrumentation.
- **Accountable owners:** Execution Platform owns implementation and verification; Architecture Council reviews the boundary; Risk Owner accepts safety behavior and rollback. The approving user is the approver for both Council and Risk Owner roles for this scoped task.
- **Formal spec acceptance:** `specifications/Execution.spec.md` and `specifications/TradeIntent.spec.md` record the P2a addendum approval, governing ADR-028, verification command, monitoring, and rollback. The reviewed change set includes the execution engine and broker types; daily-rebalance orchestration and its live/proposal-only runners; package-manifest verifier and manifest; operation metrics; Execution/TradeIntent specifications and paper-session runbook; and tests in `tests/operations/`, `tests/architecture/`, `tests/test_execution_integrity.py`, shared signing fixtures in `tests/conftest.py`, and affected certificate fixtures in recovery, adversarial, and E2E tests. `scripts/start_dashboard.py` had a pre-existing user edit and is excluded from this scope.
- **Per-intent authorization:** Multi-order cycles use `TITAN_EXEC_CERT_REFS` with one already-signed certificate object per `SYMBOL|SIDE`; the engine preflights the full proposal set without consuming nonces, records certificate failures durably, then re-verifies each order in `submit_intent`. Single-use nonces are atomically reserved and durably consumed at `OrderSubmitted` before adapter contact. Preflight prevents certificate-scope partial batches only. Risk, broker, and ambiguous outcomes after the first submission can still leave a partial rebalance and require reconciliation.
- **Release blocker:** the current certificate registry has no trusted revocation source. This scoped work does not authorize certificate-backed operation until that missing verification source is accepted and implemented.
- **Nonce recovery hardening:** a present certificate nonce must be a non-empty string, including when signature verification succeeds; malformed nonce values in durable `OrderSubmitted` events trip the persistent kill switch during recovery. The approved suite includes signed malformed-certificate and persisted-event regressions.

## Verified findings and corrections

1. scripts/run_live_paper_session.py creates an Alpaca paper TradingClient and calls DailyRebalanceOrchestrator/AlpacaBatchDispatcher. This path is separate from the PaperTradingEngine path and must be brought under the same authority boundary.
2. The Rust/PyO3 core is used by other execution paths; it is not globally unused. The specific daily rebalance path bypasses it.
3. EQ-009’s checked-in evidence bundle has verdict negative_result with failure_mode mechanism_failure. PEAD is not the default sleeve choice. Do not reopen EQ-009 by changing its lookback, proxy, timeframe, or parameters.
4. The tournament manager reports three sleeves (equities, crypto, options); India is a separate ledger. Crypto/options produce evaluation/candidate telemetry, not broker order submissions. Do not describe candidate orders as working orders.
5. Crypto’s outage fallback fabricates 30 hourly values, while the signal engine requires at least 53 bars and therefore returns neutral today. The fallback still falsifies data provenance and must be removed; this plan does not claim it currently creates BUY orders.
6. The live equity runner loads and passes the PIT earnings file. A missing file raises; an empty file reaches calculate_pead_factor’s implicit 63-bar proxy. The execution path must reject missing/empty PIT events rather than silently substituting the proxy.
7. The scheduler’s market-closed branch only logs before continuing. Earlier next_open logic usually defers a normal holiday, so this is a latent fail-open branch until clock-injected tests prove reachability; implement a hard gate regardless.
8. On 2026-11-23, a local Python process matching `schedule_alpaca_rebalance.py` (PID 3004) was running from 12:45:22 to 14:41:12 local time. Its command line lacked `--live`, so the script selected dry-run mode; it was stopped after explicit Operations/Risk approver authorization. The configured 10:30 ET window had not arrived, so there was no evidence it reached the rebalance call. No order cancellation or broker-state mutation was performed. A registered task named `TITAN_ReleaseAtRTH` was Ready, but its arguments did not match the rebalance/session runner. Revalidate before any future operational action.
9. `dashboard/server.py` exists locally but is excluded by the broad `dashboard/` ignore rule. The tracked `scripts/start_dashboard.py` imports that module, so a clean clone lacks the server. Generated `stitch_output` HTML is also ignored and contains unsupported win-rate/theta displays.
10. The local dashboard’s kill endpoint has no auth/CSRF check and only cancels open orders; its default server bind is loopback. Preserve loopback, remove the endpoint until it uses canonical persistent kill state, then add approved operator authorization. UI code also injects API fields through `innerHTML` and uses market value as the PnL percentage denominator.

## File map

| Work area | Files and responsibility |
|---|---|
| Execution authority | specifications/Execution.spec.md, TradeIntent.spec.md, Broker.spec.md, Risk.spec.md; docs/adr/ADR-017-multitimeframe-paper-runtime.md; docs/adr/ADR-028-execution-integrity-and-sizing.md; src/titan/operations/daily_rebalance.py; src/titan/execution/alpaca_batch.py; scripts/run_live_paper_session.py |
| Scheduler | scripts/schedule_alpaca_rebalance.py; tests/operations/test_daily_rebalance.py or a focused scheduler test module |
| Data and sleeve status | src/titan/research/pead_factor.py; scripts/run_tournament_dashboard.py; src/titan/tournament/crypto_sleeve.py, options_sleeve.py, india_sleeve.py, tournament_manager.py |
| Tests already present | tests/operations/test_daily_rebalance.py; tests/execution/test_alpaca_batch.py; tests/research/test_pead_factor.py; tests/tournament/test_tournament.py; tests/tournament/test_india_sleeve.py; tests/strategies/test_dashboard.py |
| Dashboard packaging and safety | .gitignore; scripts/start_dashboard.py; scripts/inject_live_bindings.py; dashboard/server.py (currently ignored local file; track only after review); curated dashboard assets, excluding generated fixtures |
| Operations and evidence | docs/runbooks/paper-session.md; TESTING_STANDARD.md; docs/reference/IMPLEMENTATION_PLAYBOOK.md; specifications/FAILURE_MATRIX.md |

## Task 0: Confirm containment and entrypoint inventory

**Files:** Read-only inspection of scripts/run_live_paper_session.py, scripts/schedule_alpaca_rebalance.py, scripts/paper_session.py, scripts/run_tournament_dashboard.py, src/titan/operations/daily_rebalance.py, and all task-scheduler/service/workflow definitions found by repository search.

- [ ] Identify every invocation that can reach TradingClient.submit_order or AlpacaBatchDispatcher.execute_rebalance; record call graph, environment mode, credentials source, and kill/certificate checks.
- [ ] Verify whether any OS scheduler or service is actually active. Do not treat the static dashboard message “task-798 active” as runtime evidence.
- [ ] For any active job, record process/task identity, owner, last/next run, and whether an order may already be in flight. Do not stop/disable it or cancel/reconcile orders without explicit Operations/Risk Owner authorization; preserve configuration and logs.
- [ ] Keep all automated submission disabled until Task 2’s acceptance tests pass and an eligible, non-revoked execution certificate is available.

**Exit evidence:** complete source-level entrypoint map; active-job inventory with owner and in-flight assessment; recorded credential-free test harness requirement for later contract tests. If a relevant job is active, implementation remains in an isolated worktree and no operational state is changed absent explicit authorization.

## Task 1: Ratify one execution authority and admission contract

**Files:** specifications/Execution.spec.md, TradeIntent.spec.md, Broker.spec.md, Risk.spec.md; ADR-017; ADR-028; paper-session runbook.

- [ ] Define the boundary: factor/sleeve code emits proposals; it cannot create broker orders or mutate portfolio state.
- [ ] Specify the one accepted path: proposal → typed TradeIntent with hypothesis/version/provenance → certificate validation → RiskGate → ApprovedOrderIntent → PaperTradingEngine → broker adapter → persisted acknowledgements/fills → portfolio projection → reconciliation.
- [ ] Specify stable client_order_id/idempotency semantics, Unknown/ambiguous submission handling, partial-fill deltas, restart replay, and reason-coded rejection.
- [ ] Record that no valid certificate means no broker call. EQ-009 and closed directional crypto hypotheses remain ineligible.
- [ ] Define metrics, alert thresholds, rollback, and recovery in the specification before code.
- [ ] For each affected subsystem, identify its accepted `.spec.md` and ADR. Extend/add a specification and propose a narrowly scoped ADR only where existing accepted records do not cover the change. The daily rebalance routing decision must explicitly state whether it is governed by ADR-028; do not use unrelated ADR-017 (multi-timeframe evaluation) as execution authority.
- [ ] Have Architecture Council and Risk Owner accept any required new/amended ADR and the subsystem specifications before behavior changes. ADR-028 is Accepted; ADR-017 is Draft and not needed unless multi-timeframe runtime enters scope.
- [ ] For Task 2, use the existing accepted ADR-028 and active `Execution.spec.md`, `TradeIntent.spec.md`, `Broker.spec.md`, and `Risk.spec.md` without changing their authority contract. If implementation requires a new contract or policy decision, stop and propose it for acceptance before proceeding.
- [ ] Define an accountable owner and acceptance record for every verification, rollback, and monitoring requirement. Identify the concrete local test commands and repository CI workflow; remote CI is a separate release gate if it cannot run from this worktree.
- [ ] Write failing contract tests proving an uncertified intent and a direct strategy/runner bypass never call the broker adapter.

Run: pytest tests/operations/test_daily_rebalance.py tests/execution/test_alpaca_batch.py -q

Expected before implementation: new contract tests fail because the current daily rebalancer uses its separate dispatcher.

## Task 2: Route the equity rebalance through the canonical engine

**Files:** src/titan/operations/daily_rebalance.py; src/titan/execution/alpaca_batch.py; src/titan/execution/engine.py; scripts/run_live_paper_session.py; specifications/Execution.spec.md; related execution tests.

**Gate precondition:** accepted execution specification and ADR decision, with verification, rollback, and monitoring recorded in Task 1.

- [ ] Add an integration test with a recording fake adapter: an unqualified or uncertified proposal produces a durable rejection/shadow record and zero adapter calls.
- [ ] Add engine-level tests proving missing/malformed certificates are durably reason-coded, and event-store failure still produces zero adapter calls.
- [ ] Add tests that validly admitted proposals invoke PaperTradingEngine.submit_intent, never call TradingClient from strategy/orchestration code, and carry deterministic client_order_id values.
- [ ] Add ambiguous-submit tests: timeout creates Unknown, reconciliation queries broker truth, and automatic resend is forbidden.
- [ ] Adapt the rebalance target weights to existing TradeIntent/ApprovedOrderIntent contracts; keep the rebalance service responsible for proposals only.
- [ ] Move broker submission into the existing broker adapter contract. Remove direct Alpaca submission from the runner/orchestrator path.
- [ ] Make event persistence precede broker action; update portfolio only from canonical fill events; reconcile broker positions, balances, open orders, and fills before restart recovery or re-arming.
- [ ] Keep execution disabled until a valid strategy certificate exists; do not issue a certificate from this plan.
- [ ] Run the focused tests and existing failure-matrix tests.

## Task 3: Make strategy inputs and sleeve state fail-closed and truthful

**Files:** src/titan/research/pead_factor.py; scripts/run_tournament_dashboard.py; src/titan/tournament/*.py; related research/tournament tests.

**Gate precondition:** accepted data-provenance and sleeve-state specifications plus ADR/decision coverage for each changed boundary; no behavior changes until these are accepted.

- [ ] Split the PIT event factor from the exploratory abnormal-jump proxy. The production/paper candidate path requires a non-empty, manifest-verified PIT event dataset. Missing, empty, stale, or digest-mismatched events yield a reason-coded no-intent; they never select the proxy implicitly.
- [ ] Keep proxy research explicitly marked exploratory and non-promotable. Add tests for None, empty, malformed, and valid PIT events.
- [ ] Remove the crypto linear-ramp fallback. Provider errors, insufficient bars, and wrong timeframe return no signal plus a failure reason. Keep the current directional EMA sleeve disabled unless a distinct hypothesis is admitted under the project’s research rules; resampling 1h to 4h does not reopen a closed hypothesis class.
- [ ] Disable options candidate generation until actual option-chain contracts, bid/ask, expiry, and required pricing inputs are present. Remove hardcoded SPY price, fixed credit, fixed expiry, and displayed win-rate/theta claims from active telemetry.
- [ ] Validate India ledger capital against its configured cap and broker/account truth. On malformed or over-cap state, halt and preserve the file for operator review; never silently reseed or overwrite it.
- [ ] Source tournament values, PnL, active orders, and position counts from authoritative state. Use explicit UNAVAILABLE/SHADOW_ONLY/DISABLED statuses where no source exists. Do not count candidate deltas as working orders.
- [ ] Keep sleeves disabled until a candidate has its own accepted preregistration, valid data/cost evidence, and authorized certificate. Do not pick PEAD because its wiring is further along.

Run: pytest tests/research/test_pead_factor.py tests/tournament/test_tournament.py tests/tournament/test_india_sleeve.py -q

Expected: invalid/missing inputs create no candidate/order; telemetry never reports fabricated positions, PnL, or live orders.

## Task 4: Harden the scheduler’s time and duplicate-run behavior

**Files:** scripts/schedule_alpaca_rebalance.py and scheduler tests.

**Gate precondition:** accepted scheduler/session-admission specification and ADR/decision, including clock freshness, idempotency, rollback, and monitoring.

- [ ] Inject a clock/calendar dependency so tests control local time, market status, next_open, early close, and API failure.
- [ ] After every wait, fetch and validate clock state again. If market is closed, the clock is stale/unavailable, or the session date is not tradable, record a skipped cycle and return to scheduling without calling the rebalancer.
- [ ] Add a deterministic cycle key and persisted/engine-level idempotency so process restart or repeated scheduler ticks cannot submit the same rebalance twice.
- [ ] Test normal open, weekend, exchange holiday, early close, closure after scheduling, stale clock, clock API timeout, and duplicate tick. Every non-open case must make zero adapter calls.

Run: pytest tests/operations/test_daily_rebalance.py -q

Expected: every closed/stale/error case is a reason-coded no-order result.

## Task 5: Make the dashboard reproducible and non-authoritative

**Files:** .gitignore; scripts/start_dashboard.py; scripts/inject_live_bindings.py; reviewed dashboard server/assets; tests/strategies/test_dashboard.py.

**Gate precondition:** Architecture Council and security/operations owner accept the dashboard authority and packaging decision, with a reviewed dashboard specification, threat boundary, rollback, and monitoring before behavior changes.

- [ ] Decide and document whether the local FastAPI dashboard is retained. If retained, put its reviewed source under version control and narrow dashboard/ ignore rules so generated assets remain ignored while required source is tracked.
- [ ] Verify from a clean clone that scripts/start_dashboard.py imports the intended server and serves its health page. Do not commit generated stitch_output fixture HTML as production telemetry.
- [ ] Make the dashboard read-only by default. Remove/disable its kill endpoint until it calls the canonical persistent kill-switch service. A kill command must latch, block new intents, cancel as policy allows, reconcile broker truth, and report unresolved exposure truthfully; release is a separate audited operation.
- [ ] Keep the bind at 127.0.0.1 by default. Before any remote bind, add identity authentication, authorization, CSRF/origin protections, and tests.
- [ ] Replace untrusted innerHTML interpolation with safe text/DOM construction. Test hostile symbols/order fields and ensure they render as text.
- [ ] Use actual average fill/entry price and current mark from the authoritative position source. Compute return percentage from cost basis, not market value; never show the same field as both fill and mark.
- [ ] Remove unsupported static win-rate, Sharpe, and theta claims or label fixtures visibly as demo-only and keep them out of live mode.
- [ ] Test clean-clone import, read-only routes, missing credentials, auth denial, kill-switch state display, XSS payloads, and accurate price/PnL fields.

Run: pytest tests/strategies/test_dashboard.py -q

Expected: dashboard tests pass without broker credentials and no mutating control is reachable without the canonical authorization path.

## Task 6: Integrated verification, rollback, and operational sign-off

**Files:** relevant tests, docs/runbooks/paper-session.md, TESTING_STANDARD.md, docs/reference/IMPLEMENTATION_PLAYBOOK.md, metrics/alerts.

- [ ] Run the complete relevant unit, contract, integration, replay, failure-matrix, and restart-recovery suites; run cargo test and the repository's `.github/workflows/ci.yml` checks where supported. Record any remote CI run separately; do not claim a remote check that was not executed.
- [ ] Use a deterministic fake broker for end-to-end tests. No production credentials or live orders. A real Alpaca paper session requires separate human approval after the code gates pass.
- [ ] Prove in a clean checkout that no strategy path outside the canonical adapter can submit; no negative/unqualified strategy reaches an adapter; every restart recovers or halts; duplicate/ambiguous submissions reconcile without resend; data failure produces no intent.
- [ ] Record the exact commit, test environment, dataset and manifest hashes, configuration, fake-broker transcript, and reconciliation outcome.
- [ ] Publish metrics for execution-mode state, rejected intent reason, data freshness/PIT digest state, scheduler skips/duplicates, broker submit timeout/Unknown, fill deltas, event-store health, reconciliation drift, and kill-switch state. Alert on any bypass attempt, closed-market run, missing/stale PIT data, persistent Unknown order, or reconciliation drift.
- [ ] Rollback means set the reviewed execution-enabled setting false, keep the kill switch latched if triggered, preserve the event store and India ledger, revert to a known artifact/configuration, then reconcile broker truth before re-enabling. Never delete events or reset state to make the dashboard look clean.
- [ ] Do not use an arbitrary 60-day paper duration as proof of alpha. Operational soak duration is set by Risk Owner; strategy admission separately requires preregistered, net-of-cost OOS evidence and an authorized certificate.

## Release gate

No strategy is enabled until all six implementation conditions are met, tests and remote CI are green, the selected strategy is not in an absorbing negative result, operational monitoring and rollback are verified, and Architecture Council plus Risk Owner sign off. Until then, TITAN may produce research/shadow proposals and read-only telemetry only.

## Out of scope

- Selecting PEAD, crypto, options, or India as the winning sleeve.
- Reopening EQ-009 or closed directional OHLCV/crypto hypotheses.
- Deleting or archiving strategy code, data, or negative-result evidence.
- Adding databases, agents, services, or dependencies.
- Live capital, live broker credentials, performance claims, or autonomous AI authority.
