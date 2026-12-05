# Monitoring Runbook

> **Purpose:** How TITAN execution safety signals leave the process and reach an operator:
> Prometheus export, durable metric snapshots, and the alert spool/webhook.
> **Scope:** Non-production paper operation. Nothing in this runbook grants capital authority.
> **Owner:** Reliability Engineering (delivery); owner roles per rule are listed in the
> [alert ownership matrix](#alert-ownership-matrix).
> **Status:** Active — v1.0
> **Last Review:** 2026-12-05
> **Decision Authority:** Reliability Owner; Risk Owner for safety-rule semantics
> **Depends On:** [OBSERVABILITY.md](../reference/OBSERVABILITY.md),
> [paper-session.md](paper-session.md), [incident.md](incident.md)
> **Review Frequency:** Per alert-delivery change; quarterly otherwise

## What is wired where

| Component | What it emits | Where it goes |
|---|---|---|
| `src/titan/operations/_metrics_integration.py` | Single definition of every counter/gauge, including `execution.feed_recovery_attempts`, `execution.compliance_policy_rejections`, `operations.alerts_dispatched`, `operations.alert_delivery_failures` | Shared module-level `MetricsRegistry` |
| `src/titan/execution/engine.py` | `execution.adapter_health{broker="<Adapter>"}` gauge on startup/auth, heartbeat checks, and disconnect/stop | Same registry |
| `src/titan/operations/export.py` | `PrometheusExporter` (`/metrics`, `/health`) and atomic `export_prometheus_file` / `export_metrics_snapshot` | Loopback HTTP plus `logs/metrics/` |
| `src/titan/operations/alerts.py` | `ALERT_RULES` (11 rules) → `evaluate_operational_alerts` → `dispatch_operational_alerts` | `logs/alerts/alerts-YYYYMMDD.jsonl` and optional local webhook |
| `src/titan/operations/observability.py` | `flush_runner_observability(context=...)`: snapshot, then evaluate + dispatch | Both artifact roots above |
| `scripts/paper_session.py` | Session-start, safety-signal-change, periodic, and session-stopped flushes; exporter only when a port is requested | `logs/` + `127.0.0.1:<port>` |
| `scripts/run_live_paper_session.py` | One flush per rebalance attempt: `dry_run_/paper_` + `completed`/`failed`, plus preflight-failure metric records | `logs/` |
| `scripts/schedule_alpaca_rebalance.py` | One flush per scheduler tick: `scheduler_skipped` / `scheduler_executed` / `scheduler_failed` | `logs/` |

The point of the runner flushes is that a short-lived process can fail and still leave the
evidence behind: `execution.paper_runner_preflight_rejections`,
`data.pit_provenance_rejections`, and `execution.broker_truth_freshness_rejections` rows are
on disk before the interpreter exits.

## Export configuration

### Loopback HTTP endpoint

`scripts/paper_session.py --metrics-port <port>` (or `TITAN_PROMETHEUS_PORT`, or the
legacy `PROMETHEUS_PORT`) binds `PrometheusExporter`; without a port nothing is bound and
the file snapshots still happen. `--metrics-port` and `TITAN_PROMETHEUS_PORT` take
precedence over `PROMETHEUS_PORT`.

| Setting | Value |
|---|---|
| Bind host | `127.0.0.1` by default; override with `PROMETHEUS_HOST` |
| Endpoints | `GET /metrics` (Prometheus text exposition), `GET /health` (`OK`) |
| Lifecycle | Started after broker authentication and dashboard bring-up; stopped by the session tail and by `atexit` |
| Failure mode | A busy port or bind error logs a warning and degrades to file snapshots; the session continues |

A busy or unreachable port is never a reason to halt trading, and never a reason to keep
trading either: it only costs remote visibility.

### Durable snapshots

`export_metrics_snapshot(registry, directory=None, stem=None)` writes two files atomically
(temp file + `os.fsync` + `os.replace`), so a reader never sees a half-written snapshot:

| Artifact | Path |
|---|---|
| Prometheus text | `logs/metrics/metrics-<YYYYMMDDTHHMMSSZ>.prom` |
| JSON snapshot | `logs/metrics/metrics-<YYYYMMDDTHHMMSSZ>.json` |

Override the directory with `TITAN_METRICS_DIR`. The JSON document is
`{"schema_version": 1, "generated_at_utc": ..., "metrics": [{"name", "value", "tags",
"timestamp", "type"}, ...]}`. Tags are preserved verbatim, so `reason`, `reason_code`,
`provider`, `broker`, and `channel` label keys survive into both formats.

The paper session flushes on a safety-signal change first and on cadence second
(`OBSERVABILITY_INTERVAL_SECONDS`, 300 s). `--metrics-interval` controls only the separate
legacy session-stats JSON dump, not these snapshots. Snapshots accumulate one pair per flush
and are git-ignored; prune `logs/metrics/` when it outgrows your diagnostic window.

## Alert configuration

`dispatch_operational_alerts(registry=None, *, directory=None, webhook_url=None, sink=None,
correlation_id=None, context=None)` returns a report with `alert_count`, `spool_path`,
`records_written`, `spool_failed`, `webhook_delivered`, `webhook_failures`,
`webhook_refusal`, `sink_delivered`, and `sink_failures`.

1. **Durable spool** — `logs/alerts/alerts-YYYYMMDD.jsonl`, one JSON object per alert,
   appended (never rewritten). Override with `TITAN_ALERT_DIR`.
2. **Optional webhook** — `webhook_url` argument or `TITAN_ALERT_WEBHOOK_URL`. The target is
   restricted to loopback unless `TITAN_ALERT_ALLOW_REMOTE_WEBHOOK` is set explicitly; a
   refused target is reported as `webhook_refusal="webhook_target_not_loopback"` and counted.
   The payload is an envelope: `{"generated_at_utc", "context", "correlation_id",
   "alert_count", "alerts": [ ... ]}`.
3. **Optional sink** — any callable receiving each alert dict, used by tests and local hooks.

Delivery is counted with `operations.alerts_dispatched{channel="spool"|"webhook"|"sink"}` and
`operations.alert_delivery_failures{channel,reason}`.

### Delivery failure cannot change routing state

`flush_runner_observability` catches every snapshot and dispatch exception, counts it as a
delivery failure, and returns; it never raises into a runner. It does not call the risk gate,
the kill switch, or the order path. A session that halts fail-closed still halts when the
alert channel is down — the spool simply records what the halt was for. The reverse is also
true and is the reason this runbook exists: a halting session that exits before its log
flush is otherwise invisible.

## Alert ownership matrix

Conditions describe what `evaluate_operational_alerts` matches today. "Not seen again" means
the next flushed snapshot for the same `correlation_id`.

| Rule | Severity | Metric condition | Owner | Runbook | Containment action | Recovery evidence |
|---|---|---|---|---|---|---|
| `bypass_attempt` | CRITICAL | `blocked_orders_total`, `dashboard.blocked_control_attempts`, or `execution.certificate_rejections` > 0 | Risk Owner | [incident.md](incident.md) | Halt execution, preserve audit trail, and investigate unauthorized bypass or control attempt. | New snapshot shows the counters unchanged, plus a reviewed caller/authorization record explaining the earlier increase |
| `closed_market_run` | WARNING | `scheduler.cycle_skips` > 0 with `reason_code` in `SCHEDULER_MARKET_CLOSED`, `SCHEDULER_HOLIDAY_CLOSED`, `SCHEDULER_EARLY_CLOSE_CLOSED`, `SCHEDULER_WINDOW_EXPIRED` | Trading Operations | this runbook | Verify scheduler session calendar and confirm no orders were submitted while market was closed. | Broker order report shows zero orders in the window; ledger shows one execution per cycle |
| `pit_or_freshness_failure` | CRITICAL | `data.pit_provenance_rejections` or `execution.broker_truth_freshness_rejections` > 0, or `data.pit_digest_valid == 0` | Data Engineering | this runbook | Block order routing until PIT manifest digest and broker-truth snapshots are verified fresh. | Manifest SHA-256 verifies and a fresh broker-truth snapshot lands inside the staleness budget |
| `persistent_unknown_order` | CRITICAL | `orders_unknown` > 0 | Trading Operations | [incident.md](incident.md) | Keep kill switch latched, query broker by client_order_id, and never resend ambiguous orders. | Broker query resolves each `client_order_id` to a terminal state; `orders_unknown` stops increasing |
| `reconciliation_drift` | CRITICAL (`WARNING` for warning-only drift) | `drift_count_critical` > 0, else `drift_count_warning` > 0 | Trading Operations | [paper-session.md](paper-session.md) | Keep execution halted on critical drift and reconcile broker positions and cash before release. | Reconciliation reports `InSync` in a post-fix snapshot |
| `event_store_unhealthy` | CRITICAL | `event_store.errors` > 0, or `event_store.health == 0` | Reliability Engineering | [incident.md](incident.md) | Fail closed immediately, preserve existing event store database, and inspect persistence errors. | Event store health `1.0`, errors flat, and the database file unmodified (hash matches) |
| `kill_switch_latched` | CRITICAL | `kill_switch_triggered` > 0, or `risk.kill_switch_state >= 2.0` | Risk Owner | [incident.md](incident.md) | Maintain Triggered/Halted state until two-person release authorization and clean reconciliation pass. | Authorized release accepted **and** the causal condition is gone; a release that re-triggers is not recovery |
| `adapter_unhealthy` | WARNING | `execution.adapter_health == 0.0` for any tracked broker tag | Trading Operations | this runbook | Suspend new submissions, confirm the kill switch is latched, and re-authenticate the broker session before release. | `execution.adapter_health{broker=...} 1.0` after re-auth plus a heartbeat pass |
| `compliance_policy_rejection` | WARNING | `execution.compliance_policy_rejections` > 0 | Risk Owner | this runbook | Review the rejected intents and the compliance policy version; do not relax the policy to obtain a fill. | Rejections flat across a session, with the rejected `reason` values explained |
| `feed_recovery_churn` | INFO | `execution.feed_recovery_attempts` > 0 | Data Engineering | this runbook | Inspect provider feed health and reconnect history; escalate if recovery repeats within one session. | Bars advance without further recovery attempts in the same session |
| `runner_preflight_blocked` | CRITICAL | `execution.paper_runner_preflight_rejections` > 0 | Trading Operations | this runbook | Treat the cycle as not run: resolve the preflight reason code, then re-trigger only after state and certificates verify. | The same runner context completes with no new preflight rejections |

Every rule carries `owner`, `runbook`, `severity`, `threshold`, `timestamp_utc`, and
`correlation_id` in the spool record, so an operator can page a named role straight from the
JSONL line.

### Alerts that are not incidents

- `adapter_unhealthy` inside a `session_stopped` context is expected: `engine.stop()` zeroes
  the gauge before the final flush. Act on it only when the context is not a planned stop.
- `feed_recovery_churn` is INFO by design — one reconnect on a flaky provider is normal; the
  escalation trigger is repetition inside one session.
- `kill_switch_latched` on a simulation session with no approved PIT data (state `2.0`) is the
  fail-closed posture working, not a fault.

## Known coverage gaps

Recorded here so the matrix and `docs/reference/OBSERVABILITY.md` are not read as broader than
the code:

1. `closed_market_run` matches four reason codes. `SCHEDULER_CLOCK_UNAVAILABLE`,
   `SCHEDULER_CLOCK_STALE`, and `SCHEDULER_LEDGER_CORRUPT` are emitted by
   `scripts/schedule_alpaca_rebalance.py` into `scheduler.cycle_skips` but currently alert only
   through the metric, not a rule.
2. `docs/reference/OBSERVABILITY.md` describes closed-market/invalid-scheduler paging as
   Critical; the rule severity in code is WARNING. The rule text is authoritative until the
   Risk Owner ratifies a change.

## Non-production verification evidence

All runs below used `SimulatedAdapter` with zero broker credentials and artifacts redirected
outside the repository.

Live session, `paper_session.py --mode simulation --broker simulated --metrics-port 9422`
(correlation id `paper-session-20261205T100307Z`):

| Timestamp (UTC) | Context | Fired rule | Detail |
|---|---|---|---|
| 2026-12-05T10:03:07.129595 | `session_started:simulated/replay` | `kill_switch_latched` | `risk.kill_switch_state = 2.0`, owner Risk Owner |
| 2026-12-05T10:03:12.160103 | `safety_signal_change` | `kill_switch_latched` | same signal, event-driven re-flush |
| 2026-12-05T10:03:21.196281 | `session_stopped` | `kill_switch_latched`, `adapter_unhealthy` | `execution.adapter_health{broker="SimulatedAdapter"}` moved 1.0 → 0.0 on stop |

`GET http://127.0.0.1:9422/metrics` before the stop returned
`risk.kill_switch_state 2.0`, `execution.adapter_health{broker="SimulatedAdapter"} 1.0`,
`operations.alerts_dispatched{channel="spool"} 2.0`; `GET /health` returned `OK`. Three
snapshot pairs were written (`metrics-20261205T100307Z`, `...T100312Z`, `...T100321Z`).

Webhook delivery, same runner with `TITAN_ALERT_WEBHOOK_URL=http://127.0.0.1:9433/alerts`
(correlation id `paper-session-20261205T100343Z`): three `POST` envelopes received at
10:03:43.497015, 10:03:48.532770, and 10:03:55.557615 UTC, carrying 1, 1, and 2 alerts.

Test evidence: `tests/operations/test_observability_wiring.py` covers centralized metrics,
loopback-defaulted export, atomic snapshots, rule metadata, spool + local receiver delivery,
delivery-failure containment, fail-closed routing preservation, engine adapter-health
transitions, and the five failure injections (certificate rejection, `UNKNOWN` order,
critical drift, stale broker truth, feed recovery) plus the kill-switch transition.

## Operator procedures

Check a running session:

```bash
curl -s http://127.0.0.1:9411/metrics | grep -E "^(risk.kill_switch_state|execution.adapter_health|orders_unknown|drift_count_critical)"
curl -s http://127.0.0.1:9411/health
```

Read the most recent durable state after an exit:

```bash
ls -t logs/metrics/*.json | head -1
tail -n 5 logs/alerts/alerts-$(date -u +%Y%m%d).jsonl
```

Trace one session end to end (the id is stamped at session start and reused on every flush):

```bash
grep -o '"correlation_id": "[^"]*"' logs/alerts/alerts-$(date -u +%Y%m%d).jsonl | sort -u
```

Exercise the delivery path without touching a broker:

```bash
python -m pytest tests/operations/test_observability_wiring.py -q
```

## Adding or changing a rule

1. Add the rule to `ALERT_RULES` with `severity`, `owner`, `runbook`, `metrics`, `threshold`,
   and a `containment_action` that is one plain sentence (it is spooled as JSON text).
2. Extend `evaluate_operational_alerts` with the matching condition and update this matrix in
   the same change.
3. Prove it in `tests/operations/test_operational_alerts.py` (fires, does not fire on a healthy
   registry) and in `tests/operations/test_observability_wiring.py` (spool record carries
   `timestamp_utc` and `correlation_id`).
4. If the signal is new, register it centrally in `_metrics_integration.py` — not inside a
   runner — so the exporter and the rule read the same object.
