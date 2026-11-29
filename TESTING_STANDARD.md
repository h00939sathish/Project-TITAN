# Testing Standard

> **Owner:** Quality and Reliability Engineering
> **Status:** Active — v1.2
> **Last Review:** 2026-11-29
> **Decision Authority:** Quality Owner; Risk Owner for live gates
> **Depends On:** [specifications/Execution.spec.md](specifications/Execution.spec.md), [specifications/Risk.spec.md](specifications/Risk.spec.md), [specifications/TradeIntent.spec.md](specifications/TradeIntent.spec.md), [AGENTS.md](AGENTS.md)
> **Supersedes:** v1.1
> **Review Frequency:** Per test-policy change; quarterly otherwise

## Rule

No feature is production-ready because it has a passing happy path. Its test evidence must match the harm it could cause. In particular, risk, order, broker, persistence, and reconciliation changes require failure, recovery, and replay evidence. This is designed against the gaps identified in `../RELIABILITY_COMPARISON.md` and `../FAILURE_ANALYSIS.md`.

## Test layers

| Layer | Proves | Required examples |
|---|---|---|
| Unit | deterministic local invariants | sizing limits, state transitions, message validation |
| Integration | boundary contracts | event persistence, adapter translation, risk-to-execution gate |
| Universe & Data Contract | point-in-time integrity & survivorship control | PIT constituent selection, SHA-256 hash validation, corporate actions |
| Replay/regression | historical behavior remains explainable | fills, corrections, duplicate messages, state rebuild |
| Canonical Simulation | strategy logic under realistic venue frictions | commissions, bid-ask spread, slippage impact, borrow fees |
| Walk-forward/Monte Carlo | robustness beyond fitted history | out-of-sample periods, parameter perturbation, drawdown distribution |
| Paper trading | real external interaction without capital | broker acknowledgements, timing, reconnection, reconciliation |
| Chaos/recovery | safe degradation | disconnect, restart, stale data, store outage, duplicate delivery |
| Performance | SLO and capacity compliance | p95/p99 gate latency, throughput, memory under representative load |

## Required invariants

Test that rejected intents never reach a broker adapter; duplicate submission cannot create duplicate orders; kill switch blocks routing and cannot silently reset; an unresolved reconciliation discrepancy prevents live operation; a restart restores state or halts; simulations fail closed on unverified data digests; promotion gates reject uncertified exploratory evidence; schema changes retain declared compatibility; and every event can be correlated to its decision and configuration version.

## Quality gates

Unit and integration tests run on every change. Contract, replay, simulation, and migration tests run for affected domains. A release candidate runs a pinned regression suite and records environment, inputs, artifacts, and baselines. Risk/execution releases require paper-session evidence, chaos/recovery evidence, and human sign-off. Coverage is a floor, not proof: require meaningful branch coverage for safety decisions and a reviewed exception for generated/adapted code; never use a percentage to excuse untested paths.

## Test data and determinism

Use licensed, versioned fixtures; redact account and personal data; freeze clocks, random seeds, and configuration. Tests must not call live brokers or use production credentials. Golden event streams include normal, partial-fill, reject, disconnect, correction, and restart paths. Performance results compare the same workload and hardware class to a recorded baseline.

## Task 6 acceptance requirements

Before enabling any paper or live strategy path, the following acceptance checks must pass and be recorded:

1. **Clean-checkout contract verification:** Verify in a clean checkout that no strategy or script path outside the canonical `PaperTradingEngine` adapter boundary can submit orders; unqualified or absorbing negative-result strategies (including `EQ-009` and closed directional crypto/options rules) never reach a broker adapter; every restart recovers persisted state or fails closed to `HALTED` (including malformed certificate nonces and missing/corrupt state); duplicate or ambiguous (`UNKNOWN`) submissions reconcile against broker truth without blind resend; and PIT provenance, manifest SHA-256, or broker-truth freshness failures produce zero intents (`compliance_approved=False`).
2. **Deterministic fake-broker end-to-end acceptance:** End-to-end runner, rebalance, and reconciliation suites must run against a deterministic fake broker with **zero production credentials and zero live orders**. A real Alpaca paper session requires separate human approval after all code gates pass.
3. **Scheduler & dashboard security and XSS tests (`ADR-040`, `ADR-041`):**
   - Scheduler acceptance tests verify clock availability/staleness, US exchange holidays, early closes (`13:00 ET`), post-wait clock revalidation, deterministic cycle-key duplicate suppression, process restart idempotency, and corrupted `.titan_scheduler_state.json` fail-closed preservation.
   - Dashboard acceptance tests verify clean-clone import via `scripts/start_dashboard.py`, strict read-only `/api/control/*` `403` rejection, loopback bind defaults and non-loopback `TITAN_DASHBOARD_AUTH_TOKEN` + `Host`/`Origin` enforcement, fail-closed `UNKNOWN` kill-switch state and empty `[]` bars on missing data, `cost_basis` / `realized_pnl` accuracy, and DOM XSS sanitization (hostile symbol and order strings rendered safely as text without `.innerHTML`).
4. **Operational soak vs. statistical alpha separation:** Operational paper soak duration is set by the Risk Owner and **never serves as statistical proof of alpha** (an arbitrary 60-day paper soak does not validate a strategy). Strategy admission separately requires preregistered, net-of-cost out-of-sample (OOS) evidence and a valid, authorized signed execution certificate.

