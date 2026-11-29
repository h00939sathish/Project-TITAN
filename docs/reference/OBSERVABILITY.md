# Observability

> **Owner:** Reliability Engineering
> **Status:** Active — v1.1
> **Last Review:** 2026-11-29
> **Decision Authority:** Reliability Owner; Risk Owner for trading safety alerts
> **Depends On:** [SYSTEM_CONTRACTS.md](SYSTEM_CONTRACTS.md), [EXECUTION_SPEC.md](EXECUTION_SPEC.md), [RISK_POLICY.md](RISK_POLICY.md)
> **Supersedes:** v1.0
> **Review Frequency:** Per production incident; quarterly otherwise

## Objective

Operators must be able to answer what happened, where, why, how much it affects, and what safe action to take—without reconstructing truth from scattered logs. Observability is part of the execution path design, responding to the operational gaps catalogued in `../RELIABILITY_COMPARISON.md` and `../FAILURE_ANALYSIS.md`.

## Telemetry contract

Structured logs, metrics, and traces carry `service`, `environment`, release/config/strategy digests, `correlation_id`, `causation_id`, `account_scope` (masked), and message/order ids where permitted. Logs record state transitions and decision reasons; metrics measure rates, latency, saturation, and outcomes; traces connect ingress through risk, execution, adapter, persistence, and reconciliation. Never emit secrets, raw credentials, or sensitive prompt content.

## Required signals and dashboards

| Domain | Signals | Dashboard question |
|---|---|---|
| Market data & PIT | `data.pit_digest_valid`, `data.pit_provenance_rejections`, `execution.broker_truth_freshness_rejections`, `sleeve.telemetry_failures`, age, gaps, ingest lag | Is PIT/broker input current, digest-verified, and trustworthy? |
| Risk | `risk.kill_switch_state`, `kill_switch_triggered`, `intents_evaluated`, `intents_rejected`, `blocked_orders_total`, `execution.certificate_rejections`, decision latency, limit headroom | Is deterministic protection and certificate gating working? |
| Execution | `execution.mode_state`, `orders_submitted`, `orders_filled`, `orders_rejected`, `orders_unknown`, `execution.fill_delta_bps`, `fill_price_basis_fallbacks`, `order_latency_seconds` | Are orders progressing safely without unverified mode or fill drift? |
| Scheduler (`ADR-040`) | `scheduler.cycle_skips`, `scheduler.cycle_duplicates`, `scheduler.cycle_executions` | Are scheduled cycles executing only inside valid RTH/calendar windows once per cycle? |
| Broker | connectivity, auth refresh, API/rate-limit errors, snapshot lag | Can the adapter establish truth? |
| Reconciliation | `drift_count_warning`, `drift_count_critical`, `last_reconciliation_age_seconds`, completion duration | Do internal and broker records agree? |
| Platform & Event Store | `event_store.health`, `event_store.errors`, `system_state`, event lag, queue depth, CPU/memory, deployment version | Can the platform and durable event store operate safely? |
| Dashboard (`ADR-041`) | `dashboard.requests_total`, `dashboard.telemetry_errors`, `dashboard.blocked_control_attempts` | Is read-only telemetry serving accurately and blocking unauthorized mutations? |
| AI | tool denials, schema failure, source coverage, cost/latency | Is advisory automation bounded? |

## SLOs and alert policy

Each production service publishes availability, latency, correctness, and freshness SLOs with an owner, measurement window, error budget, and safe degradation. Capacity and quality alerts create tickets before the error budget is exhausted. Alerts name impact, current state, correlation/runbook link, owner, and first containment action; alert volume is reviewed for actionability.

### Mandatory safety alert rules (`src/titan/operations/alerts.py`)

| Alert rule | Trigger signals / condition | Severity | Immediate operator action |
|---|---|---|---|
| Bypass / unauthorized control attempt | `dashboard.blocked_control_attempts > 0`, `execution.certificate_rejections > 0`, or uncertified/blocked order attempt (`blocked_orders_total`) | Critical (page) | Verify `execution.mode_state`, inspect source/caller, keep kill switch / read-only boundary enforced |
| Closed-market or invalid scheduler run | `scheduler.cycle_skips` on `SCHEDULER_MARKET_CLOSED`, `SCHEDULER_HOLIDAY_CLOSED`, `SCHEDULER_EARLY_CLOSE_CLOSED`, `SCHEDULER_CLOCK_UNAVAILABLE`, `SCHEDULER_CLOCK_STALE`, or `SCHEDULER_LEDGER_CORRUPT` (or execution outside valid RTH) | Critical (page) | Confirm zero orders dispatched, inspect clock/calendar and `.titan_scheduler_state.json` without resetting it |
| Missing or stale PIT / broker-truth data | `data.pit_digest_valid == 0`, `data.pit_provenance_rejections > 0`, or `execution.broker_truth_freshness_rejections > 0` | Critical (page) | Verify fail-closed zero-intent outcome, validate manifest SHA-256 and data/snapshot freshness |
| Persistent `Unknown` order / fill anomaly | `orders_unknown > 0` unresolved across reconciliation (or elevated `execution.fill_delta_bps` / `fill_price_basis_fallbacks`) | Critical (page) | Halt new submissions, reconcile broker open/fill state before any retry — never blind-resend |
| Critical reconciliation drift, kill-switch latch, or event-store failure | `drift_count_critical > 0`, `risk.kill_switch_state` latched (`HALTED`/`TRIGGERED`), or `event_store.health == 0` / `event_store.errors > 0` | Critical (page) | Keep kill switch latched, preserve `.titan_state.db`, `.titan_india_state.json`, and `.titan_scheduler_state.json`, follow [incident.md](../runbooks/incident.md) |

## Incident response

Detect → classify → contain → preserve evidence → reconcile → communicate → recover → learn. When economic truth is uncertain, halt new routing and follow [RISK_POLICY.md](RISK_POLICY.md). The incident record includes timeline, affected scope, configuration/release digests, decisions, broker snapshots, mitigations, owner, root cause, and corrective actions. A severity-one/two incident updates the relevant runbook, test, dashboard/alert, ADR, and handbook document before closure.

## Retention and review

Retain audit and decision telemetry with the corresponding event-retention policy; aggregate high-volume metrics after their diagnostic window; protect trace/log access through `SECURITY.md`. Conduct weekly operational review of alerts/SLOs and quarterly dashboard/runbook drills, including a broker disconnect and reconciliation discrepancy.

