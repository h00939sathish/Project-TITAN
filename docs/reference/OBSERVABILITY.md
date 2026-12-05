# Observability

> **Owner:** Reliability Engineering
> **Status:** Active — v1.2
> **Last Review:** 2026-12-05
> **Decision Authority:** Reliability Owner; Risk Owner for trading safety alerts
> **Depends On:** [SYSTEM_CONTRACTS.md](SYSTEM_CONTRACTS.md), [EXECUTION_SPEC.md](EXECUTION_SPEC.md), [RISK_POLICY.md](RISK_POLICY.md), [monitoring.md](../runbooks/monitoring.md)
> **Supersedes:** v1.1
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
| Adapter unhealthy | `execution.adapter_health == 0.0` for any tracked broker tag (set by the provider seam in `PaperTradingEngine` on auth, heartbeat, disconnect, and stop) | Warning | Suspend new submissions, confirm the latch, re-authenticate before release |
| Compliance policy rejection | `execution.compliance_policy_rejections > 0` | Warning | Review rejected intents and the policy version; never relax the policy to obtain a fill |
| Feed recovery churn | `execution.feed_recovery_attempts > 0` | Informational | Inspect provider feed health; escalate on repeat recovery inside one session |
| Runner preflight blocked | `execution.paper_runner_preflight_rejections > 0` | Critical (page) | Treat the cycle as not run; resolve the reason code before re-triggering |

## Out-of-process export and alert delivery

Registry state is process-local, so every runner must hand its evidence to durable storage
before it exits. Three components make that happen (full procedure, scrape configuration, and
the per-rule ownership matrix are in [monitoring.md](../runbooks/monitoring.md)):

- `src/titan/operations/export.py` — `PrometheusExporter` binds `127.0.0.1` by default
  (`PROMETHEUS_HOST` overrides; port from `--metrics-port`, `TITAN_PROMETHEUS_PORT`, or
  `PROMETHEUS_PORT`) and serves `/metrics` plus `/health`. `export_prometheus_file` and
  `export_metrics_snapshot` write `.prom` and `.json` snapshots atomically to
  `logs/metrics/` (`TITAN_METRICS_DIR`), preserving tag keys such as `reason`, `reason_code`,
  `provider`, and `broker`.
- `src/titan/operations/alerts.py` — `evaluate_operational_alerts` applies `ALERT_RULES` and
  returns `OperationalAlert` records that carry `owner`, `runbook`, `severity`,
  `timestamp_utc`, and `correlation_id`; `dispatch_operational_alerts` appends them to
  `logs/alerts/alerts-YYYYMMDD.jsonl` and, only when configured, POSTs an envelope to a
  loopback webhook (`TITAN_ALERT_WEBHOOK_URL`, with non-loopback targets requiring an explicit
  `TITAN_ALERT_ALLOW_REMOTE_WEBHOOK`).
- `src/titan/operations/observability.py` — `flush_runner_observability(context=...)` is the
  single call the runners make: snapshot first, then evaluate and dispatch. It counts any
  delivery problem through `operations.alert_delivery_failures{channel,reason}` and never
  raises.

`scripts/paper_session.py` flushes on session start, on any change in a safety signal, on
cadence, and on shutdown (exporter stopped cleanly). `scripts/run_live_paper_session.py`
flushes after every rebalance including preflight and runtime failures, so
`execution.paper_runner_preflight_rejections`, `data.pit_provenance_rejections`, and
`execution.broker_truth_freshness_rejections` survive a short-lived process exit.
`scripts/schedule_alpaca_rebalance.py` flushes after each tick with the skip/duplicate/
execution metrics.

Delivery failure never changes trading state: observability has no broker, order, risk-override,
or kill-switch authority, and a fail-closed halt stays halted when the alert channel is down.
`ALERT_RULES` coverage today omits `SCHEDULER_CLOCK_UNAVAILABLE`, `SCHEDULER_CLOCK_STALE`, and
`SCHEDULER_LEDGER_CORRUPT` (metric-only visibility), and `closed_market_run` is coded WARNING
while this table's policy text says Critical — both gaps are tracked in
[monitoring.md](../runbooks/monitoring.md#known-coverage-gaps) pending Risk Owner ratification.

## Incident response

Detect → classify → contain → preserve evidence → reconcile → communicate → recover → learn. When economic truth is uncertain, halt new routing and follow [RISK_POLICY.md](RISK_POLICY.md). The incident record includes timeline, affected scope, configuration/release digests, decisions, broker snapshots, mitigations, owner, root cause, and corrective actions. A severity-one/two incident updates the relevant runbook, test, dashboard/alert, ADR, and handbook document before closure.

## Retention and review

Retain audit and decision telemetry with the corresponding event-retention policy; aggregate high-volume metrics after their diagnostic window; protect trace/log access through `SECURITY.md`. Conduct weekly operational review of alerts/SLOs and quarterly dashboard/runbook drills, including a broker disconnect and reconciliation discrepancy.

