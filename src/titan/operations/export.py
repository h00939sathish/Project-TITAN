"""Prometheus export and HTTP server for TITAN operational metrics."""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .metrics import MetricsRegistry

DEFAULT_BIND_HOST = "127.0.0.1"
SNAPSHOT_SCHEMA_VERSION = 1


def resolve_prometheus_host() -> str:
    """Bind host for the exporter; loopback unless an operator opts out."""
    return os.environ.get("PROMETHEUS_HOST", "").strip() or DEFAULT_BIND_HOST


def resolve_metrics_dir() -> Path:
    """Directory for out-of-process metric snapshots (``TITAN_METRICS_DIR``)."""
    configured = os.environ.get("TITAN_METRICS_DIR", "").strip()
    return Path(configured) if configured else Path("logs") / "metrics"


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def _atomic_write(path: Path, content: str) -> str:
    """Write ``content`` via a temp file in the same directory, then rename into place."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()
    return str(path)


def _snapshot_payload(registry: MetricsRegistry) -> str:
    metrics = [
        {
            "name": mv.name,
            "type": mv.metric_type,
            "value": mv.value,
            "tags": dict(mv.tags),
            "timestamp": mv.timestamp or _utc_stamp(),
        }
        for mv in registry.snapshot_metrics()
    ]
    return json.dumps(
        {
            "schema_version": SNAPSHOT_SCHEMA_VERSION,
            "generated_at_utc": _utc_stamp(),
            "metrics": metrics,
        },
        indent=2,
        sort_keys=True,
    )


def export_prometheus_file(
    registry: MetricsRegistry,
    path: str | os.PathLike[str] | None = None,
    *,
    directory: str | os.PathLike[str] | None = None,
    stem: str | None = None,
) -> str:
    """Atomically write the Prometheus exposition body; returns the file path."""
    if path is not None:
        target = Path(path)
    else:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        target = Path(directory) if directory else resolve_metrics_dir()
        target = target / f"{stem or 'metrics'}-{stamp}.prom"
    return _atomic_write(target, format_prometheus_text(registry))


def export_metrics_snapshot(
    registry: MetricsRegistry,
    *,
    directory: str | os.PathLike[str] | None = None,
    stem: str | None = None,
) -> dict[str, str]:
    """Persist ``.prom`` + ``.json`` snapshots so signals outlive the process.

    Never raises: a failed export is counted and reported as an empty mapping so an
    observability problem cannot break the path that emits the signals.
    """
    base = Path(directory) if directory else resolve_metrics_dir()
    name = stem if stem else f"metrics-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
    try:
        prom_path = _atomic_write(base / f"{name}.prom", format_prometheus_text(registry))
        json_path = _atomic_write(base / f"{name}.json", _snapshot_payload(registry))
        return {"prometheus": prom_path, "json": json_path}
    except Exception as exc:  # noqa: BLE001 - observability must never break the runner
        from . import _metrics_integration as metrics

        metrics.export_snapshot_failures.inc(tags={"reason": type(exc).__name__})
        return {}


def format_prometheus_text(registry: MetricsRegistry) -> str:
    """Format all metrics in the registry into Prometheus exposition text format."""
    lines: list[str] = []
    seen_headers: set[str] = set()

    for mv in registry.snapshot_metrics():
        base_name = mv.name
        # Strip sum/count suffix if part of histogram for base help/type header
        metric_type = mv.metric_type or "gauge"

        if base_name not in seen_headers:
            lines.append(f"# HELP {base_name} TITAN operational metric: {base_name}")
            lines.append(f"# TYPE {base_name} {metric_type}")
            seen_headers.add(base_name)

        if mv.tags:
            tag_str = ",".join(f'{k}="{v}"' for k, v in sorted(mv.tags.items()))
            lines.append(f"{mv.name}{{{tag_str}}} {mv.value}")
        else:
            lines.append(f"{mv.name} {mv.value}")

    # Process Histograms if present
    for h_name, hist in registry.get_histograms().items():
        if h_name not in seen_headers:
            lines.append(f"# HELP {h_name} Distribution histogram for {h_name}")
            lines.append(f"# TYPE {h_name} histogram")
            seen_headers.add(h_name)

        for le, count in hist.bucket_counts.items():
            le_str = "+Inf" if le == float("inf") else str(le)
            lines.append(f'{h_name}_bucket{{le="{le_str}"}} {count}')
        lines.append(f"{h_name}_sum {hist.sum}")
        lines.append(f"{h_name}_count {hist.count}")

    lines.append("")  # Trailing newline required by Prometheus text format
    return "\n".join(lines)


class _MetricsHTTPHandler(BaseHTTPRequestHandler):
    registry: MetricsRegistry | None = None

    def do_GET(self) -> None:
        if self.path in ("/metrics", "/metrics/"):
            if self.registry:
                content = format_prometheus_text(self.registry).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
            else:
                self.send_error(500, "Registry uninitialized")
        elif self.path in ("/health", "/healthz"):
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"OK")
        else:
            self.send_error(404, "Not Found")

    def log_message(self, format: str, *args: Any) -> None:
        """Suppress default HTTP server access logs to keep stdout clean."""
        pass


class PrometheusExporter:
    """HTTP Exporter serving TITAN metrics at /metrics in standard Prometheus text format."""

    def __init__(self, registry: MetricsRegistry):
        self._registry = registry
        self._server: HTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._port: int | None = None
        self._host: str | None = None

    def start(self, port: int | None = None, host: str | None = None) -> int:
        """Start background HTTP server on specified port (default: PROMETHEUS_PORT env or 9090).

        The bind host defaults to loopback so a session never publishes its internal
        telemetry on a routable interface unless an operator asks for it.
        """
        if self._server is not None:
            return self._port or 9090

        if port is None:
            port = int(os.environ.get("PROMETHEUS_PORT", "9090"))
        bind_host = host or resolve_prometheus_host()

        handler_class = _MetricsHTTPHandler
        handler_class.registry = self._registry

        # Attempt port binding with automatic fallback if bound
        for p in range(port, port + 10):
            try:
                self._server = HTTPServer((bind_host, p), handler_class)
                self._port = p
                self._host = bind_host
                break
            except OSError:
                continue

        if not self._server:
            raise RuntimeError(
                f"Could not bind Prometheus HTTP server on {bind_host}:{port}-{port + 9}"
            )

        self._thread = threading.Thread(
            target=self._server.serve_forever, daemon=True, name="PrometheusExporter"
        )
        self._thread.start()
        return self._port

    def stop(self) -> None:
        """Shutdown background HTTP server cleanly."""
        if self._server:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread:
            self._thread.join(timeout=1.0)
            self._thread = None
        self._host = None

    def export_text(self) -> str:
        """Return Prometheus text representation directly as string."""
        return format_prometheus_text(self._registry)

    def export_snapshot(
        self, *, directory: str | os.PathLike[str] | None = None, stem: str | None = None
    ) -> dict[str, str]:
        """Persist this exporter's registry as an out-of-process snapshot pair."""
        return export_metrics_snapshot(self._registry, directory=directory, stem=stem)

    @property
    def port(self) -> int | None:
        return self._port

    @property
    def host(self) -> str | None:
        return self._host
