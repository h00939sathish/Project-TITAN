"""Operational alert rules and evaluation for TITAN paper/live hardening."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

from titan.operations._metrics_integration import get_registry
from titan.operations.metrics import MetricValue, MetricsRegistry


CLOSED_MARKET_REASON_CODES: tuple[str, ...] = (
    "SCHEDULER_MARKET_CLOSED",
    "SCHEDULER_HOLIDAY_CLOSED",
    "SCHEDULER_EARLY_CLOSE_CLOSED",
    "SCHEDULER_WINDOW_EXPIRED",
)


@dataclass(frozen=True)
class OperationalAlert:
    """Structured operational alert emitted by rule evaluation."""

    rule_id: str
    severity: str
    metric: str
    value: float
    threshold: float
    message: str
    containment_action: str


ALERT_RULES: dict[str, dict[str, Any]] = {
    "bypass_attempt": {
        "severity": "CRITICAL",
        "metrics": (
            "blocked_orders_total",
            "dashboard.blocked_control_attempts",
            "execution.certificate_rejections",
        ),
        "threshold": 0.0,
        "containment_action": "Halt execution, preserve audit trail, and investigate unauthorized bypass or control attempt.",
    },
    "closed_market_run": {
        "severity": "WARNING",
        "metrics": ("scheduler.cycle_skips",),
        "reason_codes": CLOSED_MARKET_REASON_CODES,
        "threshold": 0.0,
        "containment_action": "Verify scheduler session calendar and confirm no orders were submitted while market was closed.",
    },
    "pit_or_freshness_failure": {
        "severity": "CRITICAL",
        "metrics": (
            "data.pit_provenance_rejections",
            "execution.broker_truth_freshness_rejections",
            "data.pit_digest_valid",
        ),
        "threshold": 0.0,
        "containment_action": "Block order routing until PIT manifest digest and broker-truth snapshots are verified fresh.",
    },
    "persistent_unknown_order": {
        "severity": "CRITICAL",
        "metrics": ("orders_unknown",),
        "threshold": 0.0,
        "containment_action": "Keep kill switch latched, query broker by client_order_id, and never resend ambiguous orders.",
    },
    "reconciliation_drift": {
        "severity": "CRITICAL",
        "metrics": ("drift_count_critical", "drift_count_warning"),
        "threshold": 0.0,
        "containment_action": "Keep execution halted on critical drift and reconcile broker positions and cash before release.",
    },
    "event_store_unhealthy": {
        "severity": "CRITICAL",
        "metrics": ("event_store.errors", "event_store.health"),
        "threshold": 0.0,
        "containment_action": "Fail closed immediately, preserve existing event store database, and inspect persistence errors.",
    },
    "kill_switch_latched": {
        "severity": "CRITICAL",
        "metrics": ("kill_switch_triggered", "risk.kill_switch_state"),
        "threshold": 0.0,
        "containment_action": "Maintain Triggered/Halted state until two-person release authorization and clean reconciliation pass.",
    },
}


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
) -> list[OperationalAlert]:
    """Evaluate all operational alert rules against a MetricsRegistry snapshot."""
    reg = registry if registry is not None else get_registry()
    grouped = _group_by_name(reg.snapshot_metrics())
    alerts: list[OperationalAlert] = []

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
        alerts.append(
            OperationalAlert(
                rule_id="bypass_attempt",
                severity="CRITICAL",
                metric=metric_name,
                value=val,
                threshold=0.0,
                message=f"Bypass or gate block detected on {metric_name}={val}",
                containment_action=ALERT_RULES["bypass_attempt"]["containment_action"],
            )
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
        alerts.append(
            OperationalAlert(
                rule_id="closed_market_run",
                severity="WARNING",
                metric="scheduler.cycle_skips",
                value=float(peak_skip.value),
                threshold=0.0,
                message=f"Scheduler skipped closed-market cycle ({reason}={peak_skip.value})",
                containment_action=ALERT_RULES["closed_market_run"]["containment_action"],
            )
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
        alerts.append(
            OperationalAlert(
                rule_id="pit_or_freshness_failure",
                severity="CRITICAL",
                metric=metric_name,
                value=val,
                threshold=0.0,
                message=f"PIT provenance or broker freshness failure on {metric_name}={val}",
                containment_action=ALERT_RULES["pit_or_freshness_failure"]["containment_action"],
            )
        )
    elif pit_active:
        digest_values = grouped.get("data.pit_digest_valid")
        digest_val = min(mv.value for mv in digest_values) if digest_values else 0.0
        if digest_val == 0.0:
            alerts.append(
                OperationalAlert(
                    rule_id="pit_or_freshness_failure",
                    severity="CRITICAL",
                    metric="data.pit_digest_valid",
                    value=float(digest_val),
                    threshold=1.0,
                    message="PIT mode is active but data.pit_digest_valid is invalid or missing (0.0)",
                    containment_action=ALERT_RULES["pit_or_freshness_failure"]["containment_action"],
                )
            )

    # 4. persistent_unknown_order
    unknown_hit = _first_positive(grouped, ("orders_unknown",))
    if unknown_hit is not None:
        metric_name, val = unknown_hit
        alerts.append(
            OperationalAlert(
                rule_id="persistent_unknown_order",
                severity="CRITICAL",
                metric=metric_name,
                value=val,
                threshold=0.0,
                message=f"Order entered Unknown state ({metric_name}={val})",
                containment_action=ALERT_RULES["persistent_unknown_order"]["containment_action"],
            )
        )

    # 5. reconciliation_drift
    crit_hit = _first_positive(grouped, ("drift_count_critical",))
    if crit_hit is not None:
        metric_name, val = crit_hit
        alerts.append(
            OperationalAlert(
                rule_id="reconciliation_drift",
                severity="CRITICAL",
                metric=metric_name,
                value=val,
                threshold=0.0,
                message=f"Critical reconciliation drift detected ({metric_name}={val})",
                containment_action=ALERT_RULES["reconciliation_drift"]["containment_action"],
            )
        )
    else:
        warn_hit = _first_positive(grouped, ("drift_count_warning",))
        if warn_hit is not None:
            metric_name, val = warn_hit
            alerts.append(
                OperationalAlert(
                    rule_id="reconciliation_drift",
                    severity="WARNING",
                    metric=metric_name,
                    value=val,
                    threshold=0.0,
                    message=f"Warning reconciliation drift detected ({metric_name}={val})",
                    containment_action=ALERT_RULES["reconciliation_drift"]["containment_action"],
                )
            )

    # 6. event_store_unhealthy
    store_err_hit = _first_positive(grouped, ("event_store.errors",))
    if store_err_hit is not None:
        metric_name, val = store_err_hit
        alerts.append(
            OperationalAlert(
                rule_id="event_store_unhealthy",
                severity="CRITICAL",
                metric=metric_name,
                value=val,
                threshold=0.0,
                message=f"Event store persistence error recorded ({metric_name}={val})",
                containment_action=ALERT_RULES["event_store_unhealthy"]["containment_action"],
            )
        )
    elif "event_store.health" in grouped:
        health_val = min(mv.value for mv in grouped["event_store.health"])
        if health_val == 0.0:
            alerts.append(
                OperationalAlert(
                    rule_id="event_store_unhealthy",
                    severity="CRITICAL",
                    metric="event_store.health",
                    value=float(health_val),
                    threshold=1.0,
                    message="Event store health gauge reported degraded/unhealthy (0.0)",
                    containment_action=ALERT_RULES["event_store_unhealthy"]["containment_action"],
                )
            )

    # 7. kill_switch_latched
    ks_trigger_hit = _first_positive(grouped, ("kill_switch_triggered",))
    if ks_trigger_hit is not None:
        metric_name, val = ks_trigger_hit
        alerts.append(
            OperationalAlert(
                rule_id="kill_switch_latched",
                severity="CRITICAL",
                metric=metric_name,
                value=val,
                threshold=0.0,
                message=f"Kill switch trigger counter is non-zero ({metric_name}={val})",
                containment_action=ALERT_RULES["kill_switch_latched"]["containment_action"],
            )
        )
    elif "risk.kill_switch_state" in grouped:
        ks_state = max(mv.value for mv in grouped["risk.kill_switch_state"])
        if ks_state >= 2.0:
            alerts.append(
                OperationalAlert(
                    rule_id="kill_switch_latched",
                    severity="CRITICAL",
                    metric="risk.kill_switch_state",
                    value=float(ks_state),
                    threshold=2.0,
                    message=f"Kill switch state gauge is Triggered/Halted ({ks_state})",
                    containment_action=ALERT_RULES["kill_switch_latched"]["containment_action"],
                )
            )

    return alerts
