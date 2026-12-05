"""Operational alert rules and evaluation for TITAN paper/live hardening."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlparse

from titan.operations._metrics_integration import (
    alert_delivery_failures,
    alerts_dispatched,
    get_registry,
)
from titan.operations.metrics import MetricValue, MetricsRegistry


CLOSED_MARKET_REASON_CODES: tuple[str, ...] = (
    "SCHEDULER_MARKET_CLOSED",
    "SCHEDULER_HOLIDAY_CLOSED",
    "SCHEDULER_EARLY_CLOSE_CLOSED",
    "SCHEDULER_WINDOW_EXPIRED",
)

_MONITORING_RUNBOOK = "docs/runbooks/monitoring.md"
_INCIDENT_RUNBOOK = "docs/runbooks/incident.md"
_PAPER_RUNBOOK = "docs/runbooks/paper-session.md"


@dataclass(frozen=True)
class OperationalAlert:
    """Structured operational alert emitted by rule evaluation.

    ``owner``, ``runbook``, ``timestamp_utc`` and ``correlation_id`` are optional so
    previously constructed alerts remain valid; evaluation and dispatch populate them.
    """

    rule_id: str
    severity: str
    metric: str
    value: float
    threshold: float
    message: str
    containment_action: str
    owner: str = ""
    runbook: str = ""
    timestamp_utc: str = ""
    correlation_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "event": "operational_alert",
            "rule_id": self.rule_id,
            "severity": self.severity,
            "metric": self.metric,
            "value": self.value,
            "threshold": self.threshold,
            "message": self.message,
            "containment_action": self.containment_action,
            "owner": self.owner,
            "runbook": self.runbook,
            "timestamp_utc": self.timestamp_utc,
            "correlation_id": self.correlation_id,
        }


ALERT_RULES: dict[str, dict[str, Any]] = {
    "bypass_attempt": {
        "severity": "CRITICAL",
        "owner": "Risk Owner",
        "runbook": _INCIDENT_RUNBOOK,
        "metrics": (
            "blocked_orders_total",
            "dashboard.blocked_control_attempts",
            "execution.certificate_rejections",
        ),
        "threshold": 0.0,
        "containment_action": (
            "Halt execution, preserve audit trail, and investigate unauthorized bypass or control "
            "attempt."
        ),
    },
    "closed_market_run": {
        "severity": "WARNING",
        "owner": "Trading Operations",
        "runbook": _MONITORING_RUNBOOK,
        "metrics": ("scheduler.cycle_skips",),
        "reason_codes": CLOSED_MARKET_REASON_CODES,
        "threshold": 0.0,
        "containment_action": (
            "Verify scheduler session calendar and confirm no orders were submitted while market "
            "was closed."
        ),
    },
    "pit_or_freshness_failure": {
        "severity": "CRITICAL",
        "owner": "Data Engineering",
        "runbook": _MONITORING_RUNBOOK,
        "metrics": (
            "data.pit_provenance_rejections",
            "execution.broker_truth_freshness_rejections",
            "data.pit_digest_valid",
        ),
        "threshold": 0.0,
        "containment_action": (
            "Block order routing until PIT manifest digest and broker-truth snapshots are "
            "verified fresh."
        ),
    },
    "persistent_unknown_order": {
        "severity": "CRITICAL",
        "owner": "Trading Operations",
        "runbook": _INCIDENT_RUNBOOK,
        "metrics": ("orders_unknown",),
        "threshold": 0.0,
        "containment_action": (
            "Keep kill switch latched, query broker by client_order_id, and never resend "
            "ambiguous orders."
        ),
    },
    "reconciliation_drift": {
        "severity": "CRITICAL",
        "owner": "Trading Operations",
        "runbook": _PAPER_RUNBOOK,
        "metrics": (
            "drift_count_critical",
            "drift_count_warning",
        ),
        "threshold": 0.0,
        "containment_action": (
            "Keep execution halted on critical drift and reconcile broker positions and cash "
            "before release."
        ),
    },
    "event_store_unhealthy": {
        "severity": "CRITICAL",
        "owner": "Reliability Engineering",
        "runbook": _INCIDENT_RUNBOOK,
        "metrics": (
            "event_store.errors",
            "event_store.health",
        ),
        "threshold": 0.0,
        "containment_action": (
            "Fail closed immediately, preserve existing event store database, and inspect "
            "persistence errors."
        ),
    },
    "kill_switch_latched": {
        "severity": "CRITICAL",
        "owner": "Risk Owner",
        "runbook": _INCIDENT_RUNBOOK,
        "metrics": (
            "kill_switch_triggered",
            "risk.kill_switch_state",
        ),
        "threshold": 0.0,
        "containment_action": (
            "Maintain Triggered/Halted state until two-person release authorization and clean "
            "reconciliation pass."
        ),
    },
    "adapter_unhealthy": {
        "severity": "WARNING",
        "owner": "Trading Operations",
        "runbook": _MONITORING_RUNBOOK,
        "metrics": ("execution.adapter_health",),
        "threshold": 1.0,
        "containment_action": (
            "Suspend new submissions, confirm the kill switch is latched, and re-authenticate the "
            "broker session before release."
        ),
    },
    "compliance_policy_rejection": {
        "severity": "WARNING",
        "owner": "Risk Owner",
        "runbook": _MONITORING_RUNBOOK,
        "metrics": ("execution.compliance_policy_rejections",),
        "threshold": 0.0,
        "containment_action": (
            "Review the rejected intents and the compliance policy version; do not relax the "
            "policy to obtain a fill."
        ),
    },
    "feed_recovery_churn": {
        "severity": "INFO",
        "owner": "Data Engineering",
        "runbook": _MONITORING_RUNBOOK,
        "metrics": ("execution.feed_recovery_attempts",),
        "threshold": 0.0,
        "containment_action": (
            "Inspect provider feed health and reconnect history; escalate if recovery repeats "
            "within one session."
        ),
    },
    "runner_preflight_blocked": {
        "severity": "CRITICAL",
        "owner": "Trading Operations",
        "runbook": _MONITORING_RUNBOOK,
        "metrics": ("execution.paper_runner_preflight_rejections",),
        "threshold": 0.0,
        "containment_action": (
            "Treat the cycle as not run: resolve the preflight reason code, then re-trigger only "
            "after state and certificates verify."
        ),
    },
}
def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_correlation_id() -> str:
    return f"alert-{uuid.uuid4().hex[:16]}"


def _group_by_name(metrics: list[MetricValue]) -> dict[str, list[MetricValue]]:
    grouped: dict[str, list[MetricValue]] = {}
    for mv in metrics:
        grouped.setdefault(mv.name, []).append(mv)
    return grouped


def _first_positive(
    grouped: dict[str, list[MetricValue]], names: tuple[str, ...]
) -> tuple[str, float] | None:
    for name in names:
        values = grouped.get(name)
        if not values:
            continue
        peak = max(mv.value for mv in values)
        if peak > 0.0:
            return name, float(peak)
    return None


def evaluate_operational_alerts(
    registry: Optional[MetricsRegistry] = None,
    *,
    pit_active: bool = False,
    correlation_id: Optional[str] = None,
) -> list[OperationalAlert]:
    """Evaluate all operational alert rules against a MetricsRegistry snapshot.

    Every alert is stamped with a UTC observation time and a correlation id so the same
    evaluation can be traced through the durable spool and any webhook delivery.
    """
    reg = registry if registry is not None else get_registry()
    grouped = _group_by_name(reg.snapshot_metrics())
    alerts: list[OperationalAlert] = []
    stamp = _utc_now_iso()
    trace_id = correlation_id or _new_correlation_id()

    def emit(
        rule_id: str,
        metric: str,
        value: float,
        threshold: float,
        message: str,
        *,
        severity: Optional[str] = None,
    ) -> None:
        rule = ALERT_RULES[rule_id]
        alerts.append(
            OperationalAlert(
                rule_id=rule_id,
                severity=severity or rule["severity"],
                metric=metric,
                value=value,
                threshold=threshold,
                message=message,
                containment_action=rule["containment_action"],
                owner=rule.get("owner", ""),
                runbook=rule.get("runbook", ""),
                timestamp_utc=stamp,
                correlation_id=trace_id,
            )
        )

    # 1. bypass_attempt
    bypass_hit = _first_positive(
        grouped,
        (
            "blocked_orders_total",
            "dashboard.blocked_control_attempts",
            "execution.certificate_rejections",
        ),
    )
    if bypass_hit is not None:
        metric_name, val = bypass_hit
        emit(
            "bypass_attempt",
            metric_name,
            val,
            0.0,
            f"Bypass or gate block detected on {metric_name}={val}",
        )

    # 2. closed_market_run
    closed_skips = [
        mv
        for mv in grouped.get("scheduler.cycle_skips", ())
        if mv.tags.get("reason_code") in CLOSED_MARKET_REASON_CODES and mv.value > 0.0
    ]
    if closed_skips:
        peak_skip = max(closed_skips, key=lambda mv: mv.value)
        reason = peak_skip.tags.get("reason_code", "UNKNOWN")
        emit(
            "closed_market_run",
            "scheduler.cycle_skips",
            float(peak_skip.value),
            0.0,
            f"Scheduler skipped closed-market cycle ({reason}={peak_skip.value})",
        )

    # 3. pit_or_freshness_failure
    pit_hit = _first_positive(
        grouped,
        (
            "data.pit_provenance_rejections",
            "execution.broker_truth_freshness_rejections",
        ),
    )
    if pit_hit is not None:
        metric_name, val = pit_hit
        emit(
            "pit_or_freshness_failure",
            metric_name,
            val,
            0.0,
            f"PIT provenance or broker freshness failure on {metric_name}={val}",
        )
    elif pit_active:
        digest_values = grouped.get("data.pit_digest_valid")
        digest_val = min(mv.value for mv in digest_values) if digest_values else 0.0
        if digest_val == 0.0:
            emit(
                "pit_or_freshness_failure",
                "data.pit_digest_valid",
                float(digest_val),
                1.0,
                "PIT mode is active but data.pit_digest_valid is invalid or missing (0.0)",
            )

    # 4. persistent_unknown_order
    unknown_hit = _first_positive(grouped, ("orders_unknown",))
    if unknown_hit is not None:
        metric_name, val = unknown_hit
        emit(
            "persistent_unknown_order",
            metric_name,
            val,
            0.0,
            f"Order entered Unknown state ({metric_name}={val})",
        )

    # 5. reconciliation_drift
    crit_hit = _first_positive(grouped, ("drift_count_critical",))
    if crit_hit is not None:
        metric_name, val = crit_hit
        emit(
            "reconciliation_drift",
            metric_name,
            val,
            0.0,
            f"Critical reconciliation drift detected ({metric_name}={val})",
        )
    else:
        warn_hit = _first_positive(grouped, ("drift_count_warning",))
        if warn_hit is not None:
            metric_name, val = warn_hit
            emit(
                "reconciliation_drift",
                metric_name,
                val,
                0.0,
                f"Warning reconciliation drift detected ({metric_name}={val})",
                severity="WARNING",
            )

    # 6. event_store_unhealthy
    store_err_hit = _first_positive(grouped, ("event_store.errors",))
    if store_err_hit is not None:
        metric_name, val = store_err_hit
        emit(
            "event_store_unhealthy",
            metric_name,
            val,
            0.0,
            f"Event store persistence error recorded ({metric_name}={val})",
        )
    elif "event_store.health" in grouped:
        health_val = min(mv.value for mv in grouped["event_store.health"])
        if health_val == 0.0:
            emit(
                "event_store_unhealthy",
                "event_store.health",
                float(health_val),
                1.0,
                "Event store health gauge reported degraded/unhealthy (0.0)",
            )

    # 7. kill_switch_latched
    ks_trigger_hit = _first_positive(grouped, ("kill_switch_triggered",))
    if ks_trigger_hit is not None:
        metric_name, val = ks_trigger_hit
        emit(
            "kill_switch_latched",
            metric_name,
            val,
            0.0,
            f"Kill switch trigger counter is non-zero ({metric_name}={val})",
        )
    elif "risk.kill_switch_state" in grouped:
        ks_state = max(mv.value for mv in grouped["risk.kill_switch_state"])
        if ks_state >= 2.0:
            emit(
                "kill_switch_latched",
                "risk.kill_switch_state",
                float(ks_state),
                2.0,
                f"Kill switch state gauge is Triggered/Halted ({ks_state})",
            )

    # 8. adapter_unhealthy — only when the provider seam actually tracks the gauge.
    if "execution.adapter_health" in grouped:
        adapter_val = min(mv.value for mv in grouped["execution.adapter_health"])
        if adapter_val == 0.0:
            emit(
                "adapter_unhealthy",
                "execution.adapter_health",
                float(adapter_val),
                1.0,
                "Broker adapter health gauge reported disconnected/unverified (0.0)",
            )

    # 9. compliance_policy_rejection
    compliance_hit = _first_positive(grouped, ("execution.compliance_policy_rejections",))
    if compliance_hit is not None:
        metric_name, val = compliance_hit
        emit(
            "compliance_policy_rejection",
            metric_name,
            val,
            0.0,
            f"Provider compliance policy rejected an intent ({metric_name}={val})",
        )

    # 10. feed_recovery_churn
    feed_hit = _first_positive(grouped, ("execution.feed_recovery_attempts",))
    if feed_hit is not None:
        metric_name, val = feed_hit
        emit(
            "feed_recovery_churn",
            metric_name,
            val,
            0.0,
            f"Realtime feed recovery attempted ({metric_name}={val})",
        )

    # 11. runner_preflight_blocked
    preflight_hit = _first_positive(grouped, ("execution.paper_runner_preflight_rejections",))
    if preflight_hit is not None:
        metric_name, val = preflight_hit
        codes = sorted(
            {
                mv.tags.get("reason_code", "UNKNOWN")
                for mv in grouped.get(metric_name, ())
                if mv.value > 0.0
            }
        )
        emit(
            "runner_preflight_blocked",
            metric_name,
            val,
            0.0,
            "Paper runner preflight blocked cycle (" + ", ".join(codes) + ")",
        )

    return alerts


def resolve_alert_dir() -> Path:
    """Directory for the durable alert spool (``TITAN_ALERT_DIR``)."""
    configured = os.environ.get("TITAN_ALERT_DIR", "").strip()
    return Path(configured) if configured else Path("logs") / "alerts"


def _is_loopback_host(host: str) -> bool:
    try:
        first = host.split("%", 1)[0].strip("[]").lower()
    except AttributeError:
        return False
    if first in ("localhost", ""):
        return True
    if first.startswith("127."):
        return True
    return first in ("::1", "0:0:0:0:0:0:0:1")


def _env_truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def _spool_path(directory: Path) -> Path:
    return directory / f"alerts-{datetime.now(timezone.utc).strftime('%Y%m%d')}.jsonl"


def _write_spool(directory: Path, payloads: list[dict[str, Any]]) -> tuple[str, int]:
    """Append alert records as JSON lines; returns (path, records_written)."""
    directory.mkdir(parents=True, exist_ok=True)
    target = _spool_path(directory)
    with open(target, "a", encoding="utf-8", newline="\n") as handle:
        for payload in payloads:
            handle.write(json.dumps(payload, sort_keys=True) + "\n")
    return str(target), len(payloads)


def _post_webhook(url: str, body: dict[str, Any], timeout: float) -> None:
    request = urllib.request.Request(
        url,
        data=json.dumps(body, sort_keys=True).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "titan-operations/1"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        code = getattr(response, "status", 200)
    if not 200 <= int(code) < 300:
        raise urllib.error.HTTPError(url, int(code), "non-2xx alert delivery", None, None)


def dispatch_operational_alerts(
    registry: Optional[MetricsRegistry] = None,
    *,
    alerts: Optional[list[OperationalAlert]] = None,
    directory: str | os.PathLike[str] | None = None,
    webhook_url: Optional[str] = None,
    sink: Optional[Callable[[dict[str, Any]], None]] = None,
    correlation_id: Optional[str] = None,
    context: Optional[str] = None,
    pit_active: bool = False,
    timeout_seconds: float = 3.0,
) -> dict[str, Any]:
    """Evaluate, spool, and deliver operational alerts out of process.

    The durable JSONL spool is written before any network attempt, so a dead receiver
    cannot lose the evidence. Every delivery problem is counted and reported; this
    function never raises and never changes risk, routing, or kill-switch state.
    """
    resolved = (
        list(alerts)
        if alerts is not None
        else list(
            evaluate_operational_alerts(
                registry, pit_active=pit_active, correlation_id=correlation_id
            )
        )
    )
    trace_id = correlation_id or (resolved[0].correlation_id if resolved else _new_correlation_id())

    payloads: list[dict[str, Any]] = []
    for alert in resolved:
        payload = alert.to_dict()
        if context:
            payload["context"] = context
        payload["source"] = "titan-operations"
        payloads.append(payload)

    report: dict[str, Any] = {
        "correlation_id": trace_id,
        "alert_count": len(payloads),
        "spool_path": None,
        "records_written": 0,
        "spool_failed": False,
        "webhook_delivered": 0,
        "webhook_failures": 0,
        "webhook_refusal": None,
        "sink_delivered": 0,
        "sink_failures": 0,
    }

    if not payloads:
        return report

    target_dir = Path(directory) if directory else resolve_alert_dir()
    try:
        report["spool_path"], report["records_written"] = _write_spool(target_dir, payloads)
    except Exception as exc:  # noqa: BLE001 - spool failure must not break the caller
        alert_delivery_failures.inc(tags={"channel": "spool", "reason": type(exc).__name__})
        report["spool_failed"] = True

    try:
        alerts_dispatched.inc(float(len(payloads)), tags={"channel": "spool"})
    except Exception:  # pragma: no cover - counter bookkeeping cannot fail meaningfully
        pass

    resolved_url = webhook_url or os.environ.get("TITAN_ALERT_WEBHOOK_URL", "").strip()
    if resolved_url:
        if not _is_loopback_host(urlparse(resolved_url).hostname or "") and (
            not _env_truthy("TITAN_ALERT_ALLOW_REMOTE_WEBHOOK")
        ):
            report["webhook_refusal"] = "webhook_target_not_loopback"
            report["webhook_failures"] = 1
            alert_delivery_failures.inc(
                tags={"channel": "webhook", "reason": "webhook_target_not_loopback"}
            )
        else:
            try:
                _post_webhook(
                    resolved_url,
                    {
                        "generated_at_utc": _utc_now_iso(),
                        "correlation_id": trace_id,
                        "context": context,
                        "alert_count": len(payloads),
                        "alerts": payloads,
                    },
                    timeout_seconds,
                )
                report["webhook_delivered"] = 1
                alerts_dispatched.inc(1.0, tags={"channel": "webhook"})
            except Exception as exc:  # noqa: BLE001 - never let delivery break fail-closed state
                alert_delivery_failures.inc(
                    tags={"channel": "webhook", "reason": type(exc).__name__}
                )
                report["webhook_failures"] = 1

    if sink is not None:
        delivered = 0
        for payload in payloads:
            try:
                sink(payload)
                delivered += 1
            except Exception as exc:  # noqa: BLE001 - sink contract is best-effort
                alert_delivery_failures.inc(
                    tags={"channel": "sink", "reason": type(exc).__name__}
                )
                report["sink_failures"] += 1
        report["sink_delivered"] = delivered
        if delivered:
            alerts_dispatched.inc(float(delivered), tags={"channel": "sink"})

    return report
