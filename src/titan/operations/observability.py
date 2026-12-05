"""Runner-side observability delivery: durable metric snapshots plus alert spool.

A runner process can be short-lived (a preflight rejection exits within seconds), so
signals that only live in an in-process registry are lost. This module gives every
runner one call that pushes the current safety signals out of process before exit.

Delivery failures are contained and counted: observability must never mask, release,
or otherwise alter a fail-closed routing halt.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Optional

from . import _metrics_integration as metrics
from ._metrics_integration import get_registry
from .alerts import dispatch_operational_alerts
from .export import export_metrics_snapshot

if TYPE_CHECKING:
    from .metrics import MetricsRegistry


def flush_runner_observability(
    *,
    context: str,
    registry: Optional["MetricsRegistry"] = None,
    correlation_id: Optional[str] = None,
    directory: str | None = None,
    alert_directory: str | None = None,
    webhook_url: str | None = None,
) -> dict[str, Any]:
    """Export a snapshot pair, then spool the alerts evaluated from the same registry.

    Never raises. The returned report is diagnostic only; ``snapshot`` is empty when the
    export failed and ``dispatch["spool_failed"]`` is true when the spool failed.
    """
    active_registry = registry if registry is not None else get_registry()
    report: dict[str, Any] = {"context": context, "snapshot": {}, "dispatch": {}}
    try:
        report["snapshot"] = export_metrics_snapshot(
            active_registry, directory=directory
        )
    except Exception as exc:  # noqa: BLE001 - observability must not break the runner
        metrics.alert_delivery_failures.inc(
            tags={"channel": "snapshot", "reason": type(exc).__name__}
        )
        report["snapshot_error"] = type(exc).__name__
    try:
        report["dispatch"] = dispatch_operational_alerts(
            registry=active_registry,
            directory=alert_directory,
            webhook_url=webhook_url,
            correlation_id=correlation_id,
            context=context,
        )
    except Exception as exc:  # noqa: BLE001 - delivery failure is counted, not raised
        metrics.alert_delivery_failures.inc(
            tags={"channel": "dispatch", "reason": type(exc).__name__}
        )
        report["dispatch_error"] = type(exc).__name__
    return report
