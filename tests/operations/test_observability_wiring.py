"""Task 6 — observability wiring: Prometheus export, durable snapshots, alert delivery.

These tests certify the *export and alerting* layer only. Nothing here grants capital
authority: every scenario runs against ``SimulatedAdapter`` or a local fake adapter with
zero broker credentials, and every durable artifact lands under ``tmp_path``.

Coverage:
* metric centralization (``execution.feed_recovery_attempts``,
  ``execution.compliance_policy_rejections``, ``execution.adapter_health``)
* loopback-defaulted ``PrometheusExporter`` plus out-of-process atomic snapshot export
* extended ``ALERT_RULES`` / ``evaluate_operational_alerts`` with ownership metadata
* ``dispatch_operational_alerts`` durable JSONL spool + optional non-production webhook
* failure injection: stale feed, provider disconnect, certificate rejection, ``UNKNOWN``
  order, critical reconciliation drift, kill-switch transition
* runner wiring for ``run_live_paper_rebalance``, ``run_scheduler_cycle``, ``paper_session``
"""

from __future__ import annotations

import ast
import json
import socket
import threading
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from fixtures.session_init import initialize_fresh
from titan._core import (
    BrokerPosition,
    ContractType,
    Instrument,
    InstrumentId,
    Money,
    OrderState,
    ReconciliationConfig,
    ReconciliationDriftSeverity,
    RiskConfig,
    TradeIntent,
)

from titan.data.feed_health import FeedHealthVerdict
from titan.execution import (
    BrokerBalanceSnapshot,
    BrokerPositionSnapshot,
    PaperConfig,
    PaperTradingEngine,
    SimFillQuality,
    SimulatedAdapter,
)
from titan.execution._broker_types import AdapterHealth, AdapterSessionState
from titan.operations import _metrics_integration as metrics_mod
from titan.operations import alerts as alerts_mod
from titan.operations import export as export_mod
from titan.operations._metrics_integration import get_registry
from titan.operations.alerts import OperationalAlert, evaluate_operational_alerts
from titan.operations.export import PrometheusExporter, format_prometheus_text
from titan.operations.metrics import MetricsRegistry
from titan.risk.release_authorization import (
    ReleaseApproval,
    ReleaseAuthorization,
    new_nonce,
)

NY_TZ = ZoneInfo("America/New_York")

REQUIRED_SAFETY_SIGNALS = (
    "execution.feed_recovery_attempts",
    "execution.compliance_policy_rejections",
    "execution.certificate_rejections",
    "execution.paper_runner_preflight_rejections",
    "execution.broker_truth_freshness_rejections",
    "orders_unknown",
    "drift_count_critical",
    "risk.kill_switch_state",
    "execution.adapter_health",
    "event_store.health",
    "event_store.errors",
)


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #


class _AlertReceiver:
    """Non-production local HTTP sink that records POSTed alert payloads."""

    def __init__(self) -> None:
        self.records: list[dict] = []
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 - http.server API name
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length).decode("utf-8") if length else ""
                try:
                    outer.records.append(json.loads(body))
                except json.JSONDecodeError:
                    outer.records.append({"raw": body})
                self.send_response(202)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *_args) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> "_AlertReceiver":
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}/alerts"


def _make_config(state_path: str = "", *, broker_truth_max_age: float | None = None) -> PaperConfig:
    risk_config = RiskConfig(
        ["AAPL", "MSFT"],
        Money("50000", "USD"),
        1000,
        5000,
        Money("100000", "USD"),
        0.10,
        Money("5000", "USD"),
        5000,
        100,
    )
    return PaperConfig(
        risk_config=risk_config,
        reconciliation_config=ReconciliationConfig(),
        currency="USD",
        starting_capital="100000",
        account_id="obs-test-1",
        state_path=state_path,
        broker_truth_max_age_seconds=broker_truth_max_age,
    )


def _make_intent(
    instrument: str = "AAPL",
    side: str = "BUY",
    quantity: str = "10",
    price: str | None = "100",
    certificate_ref: str | None = "test-cert",
) -> TradeIntent:
    return TradeIntent(
        "test-strat",
        "test-pkg",
        "obs-test-1",
        instrument,
        side,
        quantity,
        "MARKET",
        "DAY",
        "1.0",
        datetime.now(timezone.utc).isoformat(),
        price=price,
        certificate_ref=certificate_ref,
    )


def _release_auth(correlation_id: str) -> ReleaseAuthorization:
    now = datetime.now(timezone.utc)
    return ReleaseAuthorization(
        correlation_id=correlation_id,
        assessment="Verified broker truth and reconciled state",
        remediation="Confirmed adapter health before release",
        approvers=[
            ReleaseApproval("risk-owner", now.isoformat()),
            ReleaseApproval("ops-lead", now.isoformat()),
        ],
        issued_at=now.isoformat(),
        expiry=(now + timedelta(minutes=15)).isoformat(),
        nonce=new_nonce("observability-release"),
    )


def _stock(symbol: str = "AAPL") -> Instrument:
    return Instrument(
        InstrumentId(symbol, "STOCK"), "0.01", 1, "1.0", ContractType.Stock, "USD", 2
    )


def _healthy_feed():
    now = datetime.now(timezone.utc).isoformat()
    return lambda: FeedHealthVerdict(True, "ok", {"AAPL": now}, now)


class _FlakyAdapter(SimulatedAdapter):
    """Simulated adapter whose heartbeat can be flipped with zero broker contact."""

    def __init__(self) -> None:
        super().__init__()
        self.connected = True
        self.placed: list[str] = []

    def heartbeat(self) -> AdapterHealth:
        return AdapterHealth(
            connected=self.connected,
            session_state=(
                AdapterSessionState.CONNECTED
                if self.connected
                else AdapterSessionState.DISCONNECTED
            ),
        )

    def place_order(self, intent):
        self.placed.append(str(intent.client_order_id))
        return super().place_order(intent)


class _StaleAdapter(SimulatedAdapter):
    """Simulated adapter whose account snapshots are always observation-stale."""

    stale_seconds = 3600.0

    def _stamp(self) -> str:
        return (datetime.now(timezone.utc) - timedelta(seconds=self.stale_seconds)).isoformat()

    def positions(self, account_id: str) -> BrokerPositionSnapshot:
        return BrokerPositionSnapshot(
            account_id=account_id, positions=[], timestamp=self._stamp()
        )

    def holdings(self, account_id: str) -> BrokerBalanceSnapshot:
        money = Money("100000", "USD")
        return BrokerBalanceSnapshot(
            account_id=account_id,
            currency="USD",
            cash=money,
            portfolio_value=money,
            buying_power=money,
            equity=money,
            timestamp=self._stamp(),
        )


class _DivergingAdapter(SimulatedAdapter):
    def positions(self, account_id: str) -> BrokerPositionSnapshot:
        return BrokerPositionSnapshot(
            account_id=account_id,
            positions=[BrokerPosition("MSFT", "LONG", 500)],
            timestamp=datetime.now(timezone.utc).isoformat(),
        )

    def holdings(self, account_id: str) -> BrokerBalanceSnapshot:
        money = Money("500000", "USD")
        return BrokerBalanceSnapshot(
            account_id=account_id,
            currency="USD",
            cash=money,
            portfolio_value=money,
            buying_power=money,
            equity=money,
            timestamp=datetime.now(timezone.utc).isoformat(),
        )


def _read_jsonl(path: Path) -> list[dict]:
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return [json.loads(line) for line in lines]


def _spool_records(directory: Path) -> list[dict]:
    return [row for path in sorted(directory.glob("alerts-*.jsonl")) for row in _read_jsonl(path)]


def _isolated_env(monkeypatch, tmp_path: Path) -> None:
    """Point durable observability artifacts at tmp_path; zero credentials in scope."""
    monkeypatch.setenv("TITAN_METRICS_DIR", str(tmp_path / "metrics"))
    monkeypatch.setenv("TITAN_ALERT_DIR", str(tmp_path / "alerts"))
    monkeypatch.delenv("TITAN_ALERT_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("TITAN_ALERT_ALLOW_REMOTE_WEBHOOK", raising=False)
    monkeypatch.delenv("PROMETHEUS_HOST", raising=False)
    monkeypatch.delenv("PROMETHEUS_PORT", raising=False)
    for name in ("APCA_API_KEY_ID", "APCA_API_SECRET_KEY", "APCA_API_BASE_URL"):
        monkeypatch.delenv(name, raising=False)


def _seed_alert_signal() -> None:
    """Guarantee one rule fires, so a runner flush has a spool record in any order."""
    get_registry().counter("orders_unknown").inc(
        tags={"reason": "observability_test_seed"}
    )


def _seeded_registry() -> MetricsRegistry:
    registry = MetricsRegistry()
    registry.counter("execution.certificate_rejections").inc(
        tags={"reason_code": "CERTIFICATE_MISSING"}
    )
    registry.gauge("execution.adapter_health").set(0.0)
    registry.counter("orders_unknown").inc()
    return registry


# --------------------------------------------------------------------------- #
# 1. metric centralization
# --------------------------------------------------------------------------- #


def test_safety_metrics_are_centralized_in_the_shared_registry():
    registry = get_registry()
    assert registry.counter("execution.feed_recovery_attempts") is (
        metrics_mod.feed_recovery_attempts
    )
    assert registry.counter("execution.compliance_policy_rejections") is (
        metrics_mod.compliance_policy_rejections
    )
    assert registry.gauge("execution.adapter_health") is metrics_mod.adapter_health


def test_dispatch_counters_are_centralized():
    registry = get_registry()
    assert registry.counter("operations.alerts_dispatched") is metrics_mod.alerts_dispatched
    assert (
        registry.counter("operations.alert_delivery_failures")
        is metrics_mod.alert_delivery_failures
    )
    assert (
        registry.counter("operations.export_snapshot_failures")
        is metrics_mod.export_snapshot_failures
    )


def test_paper_session_reuses_the_centralized_counter_objects():
    from scripts import paper_session

    assert paper_session.feed_recovery_attempts is metrics_mod.feed_recovery_attempts
    assert paper_session.compliance_policy_rejections is metrics_mod.compliance_policy_rejections


def test_centralized_counters_export_with_stable_label_keys():
    registry = MetricsRegistry()
    registry.counter("execution.feed_recovery_attempts").inc(tags={"provider": "tws"})
    registry.counter("execution.compliance_policy_rejections").inc(
        tags={"reason": "etb_blocked"}
    )

    text = format_prometheus_text(registry)
    assert 'execution.feed_recovery_attempts{provider="tws"} 1.0' in text
    assert 'execution.compliance_policy_rejections{reason="etb_blocked"} 1.0' in text


def test_adapter_health_gauge_is_exposed_per_broker_tag():
    registry = MetricsRegistry()
    registry.gauge("execution.adapter_health").set(1.0, tags={"broker": "alpaca"})
    registry.gauge("execution.adapter_health").set(0.0, tags={"broker": "tws"})

    text = format_prometheus_text(registry)
    assert 'execution.adapter_health{broker="alpaca"} 1.0' in text
    assert 'execution.adapter_health{broker="tws"} 0.0' in text


# --------------------------------------------------------------------------- #
# 2. exporter HTTP surface (loopback by default)
# --------------------------------------------------------------------------- #


def test_prometheus_host_defaults_to_loopback(monkeypatch):
    monkeypatch.delenv("PROMETHEUS_HOST", raising=False)
    assert export_mod.resolve_prometheus_host() == "127.0.0.1"

    monkeypatch.setenv("PROMETHEUS_HOST", "0.0.0.0")
    assert export_mod.resolve_prometheus_host() == "0.0.0.0"


def test_exporter_binds_loopback_by_default():
    registry = MetricsRegistry()
    registry.gauge("execution.adapter_health").set(1.0)

    exporter = PrometheusExporter(registry)
    port = exporter.start(port=9310)
    try:
        assert exporter.host == "127.0.0.1"
        assert exporter._server.server_address[0] == "127.0.0.1"
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=2.0) as resp:
            assert resp.status == 200
            assert "execution.adapter_health 1.0" in resp.read().decode("utf-8")
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2.0) as resp:
            assert resp.read() == b"OK"
    finally:
        exporter.stop()


def test_exporter_port_argument_and_env_remain_backward_compatible(monkeypatch):
    monkeypatch.delenv("PROMETHEUS_HOST", raising=False)
    monkeypatch.setenv("PROMETHEUS_PORT", "9330")
    exporter = PrometheusExporter(MetricsRegistry())
    port = exporter.start()
    try:
        assert port >= 9330
        assert exporter.port == port
    finally:
        exporter.stop()


def test_metrics_endpoint_exposes_every_required_safety_signal():
    registry = MetricsRegistry()
    registry.counter("execution.feed_recovery_attempts").inc(tags={"provider": "tws"})
    registry.counter("execution.compliance_policy_rejections").inc(tags={"reason": "etb"})
    registry.counter("execution.certificate_rejections").inc(
        tags={"reason_code": "CERTIFICATE_MISSING"}
    )
    registry.counter("execution.paper_runner_preflight_rejections").inc(
        tags={"reason_code": "MISSING_STATE_PATH"}
    )
    registry.counter("execution.broker_truth_freshness_rejections").inc(
        tags={"reason_code": "positions_snapshot_stale"}
    )
    registry.counter("orders_unknown").inc()
    registry.gauge("drift_count_critical").set(1.0)
    registry.gauge("risk.kill_switch_state").set(2.0)
    registry.gauge("execution.adapter_health").set(0.0)
    registry.gauge("event_store.health").set(0.0)
    registry.counter("event_store.errors").inc()

    exporter = PrometheusExporter(registry)
    port = exporter.start(port=9340)
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=2.0) as resp:
            body = resp.read().decode("utf-8")
    finally:
        exporter.stop()

    for name in REQUIRED_SAFETY_SIGNALS:
        assert f"# HELP {name} " in body, name
        assert f"# TYPE {name} " in body, name
        assert f"{name} " in body or f"{name}{{" in body, name

    assert 'execution.certificate_rejections{reason_code="CERTIFICATE_MISSING"} 1.0' in body
    assert "risk.kill_switch_state 2.0" in body
    assert "execution.adapter_health 0.0" in body


# --------------------------------------------------------------------------- #
# 3. out-of-process snapshot export
# --------------------------------------------------------------------------- #


def test_export_metrics_snapshot_writes_prom_and_json_atomically(tmp_path: Path):
    registry = MetricsRegistry()
    registry.counter("orders_unknown").inc(tags={"client_order_id": "tit-paper-x"})
    registry.gauge("execution.adapter_health").set(0.0)
    registry.histogram("execution.fill_delta_bps").observe(12.5)

    written = export_mod.export_metrics_snapshot(registry, directory=str(tmp_path))

    assert set(written) == {"prometheus", "json"}
    for path in written.values():
        assert Path(path).is_file()
    assert not list(tmp_path.glob("*.tmp*")), "temp files must not survive"

    prom_path = Path(written["prometheus"])
    assert prom_path.read_text(encoding="utf-8") == format_prometheus_text(registry)

    payload = json.loads(Path(written["json"]).read_text(encoding="utf-8"))
    assert payload["schema_version"] == 1
    series = {row["name"]: row for row in payload["metrics"]}
    assert series["orders_unknown"]["tags"]["client_order_id"] == "tit-paper-x"
    assert series["execution.adapter_health"]["value"] == 0.0
    assert series["orders_unknown"]["value"] == 1.0
    assert payload["generated_at_utc"]


def test_export_prometheus_file_matches_the_http_body(tmp_path: Path):
    registry = MetricsRegistry()
    registry.gauge("event_store.health").set(1.0)

    path = export_mod.export_prometheus_file(registry, tmp_path / "metrics.prom")

    assert Path(path).read_text(encoding="utf-8") == format_prometheus_text(registry)


def test_snapshot_export_failure_is_counted_and_never_raises(tmp_path: Path):
    registry = get_registry()
    before = metrics_mod.export_snapshot_failures.value

    blocked = tmp_path / "blocked"
    blocked.write_text("not a directory", encoding="utf-8")

    written = export_mod.export_metrics_snapshot(registry, directory=str(blocked))
    assert written == {}
    assert metrics_mod.export_snapshot_failures.value > before
    assert any(
        mv.name == "operations.export_snapshot_failures" and mv.tags
        for mv in get_registry().snapshot_metrics()
    )


def test_snapshot_stem_controls_the_filenames(tmp_path: Path):
    registry = MetricsRegistry()
    registry.gauge("system_state").set(1.0)

    first = export_mod.export_metrics_snapshot(registry, directory=str(tmp_path), stem="cycle-1")
    second = export_mod.export_metrics_snapshot(registry, directory=str(tmp_path), stem="cycle-2")

    assert Path(first["prometheus"]).name == "cycle-1.prom"
    assert Path(first["json"]).name == "cycle-1.json"
    assert Path(second["json"]).name == "cycle-2.json"
    assert first["json"] != second["json"]


def test_snapshot_and_spool_directories_default_to_ignored_logs(monkeypatch, tmp_path: Path):
    monkeypatch.delenv("TITAN_METRICS_DIR", raising=False)
    monkeypatch.delenv("TITAN_ALERT_DIR", raising=False)

    assert export_mod.resolve_metrics_dir() == Path("logs") / "metrics"
    assert alerts_mod.resolve_alert_dir() == Path("logs") / "alerts"

    monkeypatch.setenv("TITAN_METRICS_DIR", str(tmp_path / "m"))
    monkeypatch.setenv("TITAN_ALERT_DIR", str(tmp_path / "a"))
    assert export_mod.resolve_metrics_dir() == tmp_path / "m"
    assert alerts_mod.resolve_alert_dir() == tmp_path / "a"


def test_snapshot_directory_defaults_from_env_and_is_created(tmp_path: Path, monkeypatch):
    target = tmp_path / "nested" / "metrics"
    monkeypatch.setenv("TITAN_METRICS_DIR", str(target))

    written = export_mod.export_metrics_snapshot(MetricsRegistry())

    assert target.is_dir()
    assert Path(written["json"]).parent == target


# --------------------------------------------------------------------------- #
# 4. alert rule extension and ownership metadata
# --------------------------------------------------------------------------- #


def test_alert_rules_carry_owner_and_runbook_metadata():
    new_rules = {
        "adapter_unhealthy",
        "compliance_policy_rejection",
        "feed_recovery_churn",
        "runner_preflight_blocked",
    }
    assert new_rules.issubset(set(alerts_mod.ALERT_RULES))

    for rule_id, rule in alerts_mod.ALERT_RULES.items():
        for key in ("severity", "owner", "runbook", "containment_action"):
            assert rule.get(key), f"{rule_id} missing {key}"
        # Alert records are spooled as JSON for humans and downstream hooks: a wrapped
        # sentence must stay a single string, and the trigger scalars keep their types.
        action = rule["containment_action"]
        assert isinstance(action, str), f"{rule_id} action is {type(action).__name__}, not str"
        assert len(action.split()) >= 5, f"{rule_id} action is not a sentence: {action!r}"
        assert action.endswith("."), f"{rule_id} action is truncated: {action!r}"
        assert isinstance(rule["metrics"], tuple), f"{rule_id} metrics is not a tuple"
        assert all(isinstance(metric, str) for metric in rule["metrics"]), rule_id
        assert isinstance(rule["threshold"], float), f"{rule_id} threshold is not a float"

    assert alerts_mod.ALERT_RULES["adapter_unhealthy"]["metrics"] == (
        "execution.adapter_health",
    )
    assert alerts_mod.ALERT_RULES["adapter_unhealthy"]["threshold"] == 1.0


def test_alert_records_spool_operator_text_as_json_scalars(tmp_path: Path, monkeypatch):
    from titan.operations.alerts import dispatch_operational_alerts

    _isolated_env(monkeypatch, tmp_path)
    registry = MetricsRegistry()
    registry.counter("blocked_orders_total").inc()
    registry.gauge("execution.adapter_health").set(0.0)

    report = dispatch_operational_alerts(registry=registry, directory=str(tmp_path / "alerts"))
    records = _spool_records(tmp_path / "alerts")

    assert report["alert_count"] == len(records) == 2
    for record in records:
        for key, value in record.items():
            assert isinstance(value, (str, int, float)), f"{key}: {type(value).__name__}"
        assert " " in record["containment_action"]
        assert "orcontrol" not in record["containment_action"]



def test_adapter_unhealthy_rule_only_fires_when_tracked():
    assert evaluate_operational_alerts(MetricsRegistry()) == []

    healthy = MetricsRegistry()
    healthy.gauge("execution.adapter_health").set(1.0)
    assert evaluate_operational_alerts(healthy) == []

    unhealthy = MetricsRegistry()
    unhealthy.gauge("execution.adapter_health").set(0.0)
    alerts = evaluate_operational_alerts(unhealthy)
    assert [a.rule_id for a in alerts] == ["adapter_unhealthy"]
    assert alerts[0].metric == "execution.adapter_health"
    assert alerts[0].value == 0.0
    assert alerts[0].severity in ("WARNING", "CRITICAL")
    assert alerts[0].runbook.startswith("docs/runbooks/")
    assert alerts[0].owner


def test_compliance_and_feed_recovery_signals_are_visible():
    reg = MetricsRegistry()
    reg.counter("execution.compliance_policy_rejections").inc(tags={"reason": "etb_blocked"})
    alerts = evaluate_operational_alerts(reg)
    assert [a.rule_id for a in alerts] == ["compliance_policy_rejection"]
    assert alerts[0].metric == "execution.compliance_policy_rejections"

    reg_feed = MetricsRegistry()
    reg_feed.counter("execution.feed_recovery_attempts").inc(tags={"provider": "tws"})
    feed_alerts = evaluate_operational_alerts(reg_feed)
    assert [a.rule_id for a in feed_alerts] == ["feed_recovery_churn"]
    assert feed_alerts[0].metric == "execution.feed_recovery_attempts"


def test_runner_preflight_blocked_rule():
    reg = MetricsRegistry()
    reg.counter("execution.paper_runner_preflight_rejections").inc(
        tags={"reason_code": "MISSING_STATE_PATH"}
    )
    alerts = evaluate_operational_alerts(reg)
    assert [a.rule_id for a in alerts] == ["runner_preflight_blocked"]
    assert alerts[0].severity == "CRITICAL"
    assert "MISSING_STATE_PATH" in alerts[0].message


def test_alerts_carry_utc_timestamp_and_correlation_id():
    reg = MetricsRegistry()
    reg.counter("orders_unknown").inc()

    alerts = evaluate_operational_alerts(reg, correlation_id="cycle-42")
    assert len(alerts) == 1
    alert = alerts[0]
    assert alert.correlation_id == "cycle-42"
    parsed = datetime.fromisoformat(alert.timestamp_utc.replace("Z", "+00:00"))
    assert parsed.utcoffset() == timedelta(0)

    record = alert.to_dict()
    assert record["rule_id"] == "persistent_unknown_order"
    assert record["timestamp_utc"] == alert.timestamp_utc
    assert record["correlation_id"] == "cycle-42"
    assert record["owner"] and record["runbook"]


def test_generated_correlation_id_is_unique_per_evaluation():
    reg = MetricsRegistry()
    reg.counter("orders_unknown").inc()

    first = evaluate_operational_alerts(reg)[0]
    second = evaluate_operational_alerts(reg)[0]
    assert first.correlation_id and second.correlation_id
    assert first.correlation_id != second.correlation_id


def test_operational_alert_remains_constructible_with_legacy_fields():
    alert = OperationalAlert(
        rule_id="bypass_attempt",
        severity="CRITICAL",
        metric="blocked_orders_total",
        value=1.0,
        threshold=0.0,
        message="legacy",
        containment_action="halt",
    )
    assert alert.owner == ""
    assert alert.runbook == ""
    assert alert.timestamp_utc == ""
    assert alert.correlation_id == ""
    assert alert.to_dict()["rule_id"] == "bypass_attempt"


# --------------------------------------------------------------------------- #
# 5. alert dispatch: durable spool + non-production delivery
# --------------------------------------------------------------------------- #


def test_dispatch_writes_durable_jsonl_spool(tmp_path: Path):
    registry = _seeded_registry()

    report = alerts_mod.dispatch_operational_alerts(registry=registry, directory=str(tmp_path))

    spool_path = Path(report["spool_path"])
    assert spool_path.name.startswith("alerts-")
    assert spool_path.suffix == ".jsonl"
    records = _read_jsonl(spool_path)
    assert report["alert_count"] == len(records)
    assert {row["rule_id"] for row in records} == {
        "bypass_attempt",
        "adapter_unhealthy",
        "persistent_unknown_order",
    }
    for row in records:
        assert row["event"] == "operational_alert"
        assert row["timestamp_utc"]
        assert row["correlation_id"]
        assert row["owner"]
        assert row["runbook"]


def test_dispatch_appends_without_clobbering_previous_records(tmp_path: Path):
    registry = _seeded_registry()

    first = alerts_mod.dispatch_operational_alerts(registry=registry, directory=str(tmp_path))
    second = alerts_mod.dispatch_operational_alerts(
        registry=registry, directory=str(tmp_path), context="second-flush"
    )

    assert first["spool_path"] == second["spool_path"]
    records = _read_jsonl(Path(second["spool_path"]))
    assert len(records) == first["alert_count"] + second["alert_count"]
    assert records[-1]["context"] == "second-flush"


def test_dispatch_posts_json_to_local_receiver(tmp_path: Path):
    registry = _seeded_registry()

    with _AlertReceiver() as receiver:
        report = alerts_mod.dispatch_operational_alerts(
            registry=registry,
            directory=str(tmp_path),
            webhook_url=receiver.url,
        )
        assert receiver.records, "the non-production receiver must observe the delivery"

    assert report["webhook_delivered"] == 1
    assert report["webhook_failures"] == 0
    payload = receiver.records[0]
    assert payload["alert_count"] == report["alert_count"]
    assert {row["rule_id"] for row in payload["alerts"]} >= {"adapter_unhealthy"}
    assert all(row["timestamp_utc"] and row["correlation_id"] for row in payload["alerts"])


def test_dispatch_reads_the_webhook_url_from_env(tmp_path: Path, monkeypatch):
    registry = _seeded_registry()

    with _AlertReceiver() as receiver:
        monkeypatch.setenv("TITAN_ALERT_WEBHOOK_URL", receiver.url)
        alerts_mod.dispatch_operational_alerts(registry=registry, directory=str(tmp_path))
        assert receiver.records


def test_dispatch_sink_callback_receives_every_alert(tmp_path: Path):
    registry = _seeded_registry()
    seen: list[dict] = []

    report = alerts_mod.dispatch_operational_alerts(
        registry=registry,
        directory=str(tmp_path),
        sink=seen.append,
    )

    assert len(seen) == report["alert_count"]
    assert {row["rule_id"] for row in seen} >= {
        "adapter_unhealthy",
        "persistent_unknown_order",
    }


def test_dispatch_webhook_failure_is_counted_and_never_raises(tmp_path: Path):
    registry = _seeded_registry()
    before = metrics_mod.alert_delivery_failures.value

    report = alerts_mod.dispatch_operational_alerts(
        registry=registry,
        directory=str(tmp_path),
        webhook_url="http://127.0.0.1:1/definitely-closed",
    )

    assert report["webhook_delivered"] == 0
    assert report["webhook_failures"] >= 1
    assert Path(report["spool_path"]).is_file(), "the spool survives a dead webhook"
    assert metrics_mod.alert_delivery_failures.value > before


def test_dispatch_sink_exception_is_counted_and_never_raises(tmp_path: Path):
    registry = _seeded_registry()

    def _boom(_payload: dict) -> None:
        raise RuntimeError("sink exploded")

    report = alerts_mod.dispatch_operational_alerts(
        registry=registry, directory=str(tmp_path), sink=_boom
    )
    assert report["sink_failures"] >= 1
    assert Path(report["spool_path"]).is_file()


def test_non_loopback_webhook_requires_explicit_opt_in(tmp_path: Path, monkeypatch):
    registry = _seeded_registry()

    refused = alerts_mod.dispatch_operational_alerts(
        registry=registry,
        directory=str(tmp_path),
        webhook_url="https://alerts.example.invalid/ingest",
    )
    assert refused["webhook_delivered"] == 0
    assert refused["webhook_failures"] >= 1
    assert refused["webhook_refusal"] == "webhook_target_not_loopback"

    monkeypatch.setenv("TITAN_ALERT_ALLOW_REMOTE_WEBHOOK", "1")
    attempted = alerts_mod.dispatch_operational_alerts(
        registry=registry,
        directory=str(tmp_path),
        webhook_url="https://alerts.example.invalid/ingest",
    )
    # Opt-in permits the attempt; an unreachable host still fails safely, never raises.
    assert attempted["webhook_refusal"] is None
    assert attempted["webhook_failures"] >= 1


def test_dispatch_counts_alerts_delivered_metric(tmp_path: Path):
    registry = _seeded_registry()
    before = metrics_mod.alerts_dispatched.value

    report = alerts_mod.dispatch_operational_alerts(registry=registry, directory=str(tmp_path))

    assert metrics_mod.alerts_dispatched.value == before + float(report["alert_count"])


@pytest.mark.usefixtures("sign_uncertified_intents")
def test_dispatch_never_alters_fail_closed_routing(tmp_path: Path):
    adapter = _FlakyAdapter()
    adapter.connected = False
    engine = PaperTradingEngine(_make_config(), adapter)
    initialize_fresh(engine)
    engine.start()
    try:
        engine.trigger_kill_switch(reason="observability-halt")
        assert engine.risk_gate.kill_switch.blocks_routing() is True

        alerts_mod.dispatch_operational_alerts(
            registry=get_registry(),
            directory=str(tmp_path),
            webhook_url="http://127.0.0.1:1/dead",
        )

        assert engine.risk_gate.kill_switch.blocks_routing() is True, (
            "a failed alert delivery must not release the halt"
        )
        assert adapter.placed == [], "alert dispatch must not place or replay orders"
        assert engine.submit_intent(_make_intent()).accepted is False
        assert adapter.placed == []
    finally:
        engine.stop()


def test_dispatch_uses_the_shared_registry_when_none_is_passed(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("TITAN_ALERT_WEBHOOK_URL", raising=False)
    get_registry().counter("execution.compliance_policy_rejections").inc(
        tags={"reason": "observability-probe"}
    )

    report = alerts_mod.dispatch_operational_alerts(directory=str(tmp_path))

    assert report["alert_count"] >= 1
    assert any(
        row["rule_id"] == "compliance_policy_rejection"
        for row in _read_jsonl(Path(report["spool_path"]))
    )


# --------------------------------------------------------------------------- #
# 6. engine telemetry: execution.adapter_health across the lifecycle
# --------------------------------------------------------------------------- #


def test_engine_reports_adapter_health_on_start_and_stop():
    adapter = _FlakyAdapter()
    engine = PaperTradingEngine(_make_config(), adapter)
    initialize_fresh(engine)
    engine.start()
    try:
        assert metrics_mod.adapter_health.value == 1.0
    finally:
        engine.stop()
    assert metrics_mod.adapter_health.value == 0.0


def test_provider_disconnect_zeroes_adapter_health_and_alerts(tmp_path: Path, monkeypatch):
    _isolated_env(monkeypatch, tmp_path)
    adapter = _FlakyAdapter()
    engine = PaperTradingEngine(_make_config(), adapter)
    initialize_fresh(engine)
    engine.start()
    try:
        adapter.connected = False
        engine._health_cache = None
        assert engine._check_adapter_health() is False
        assert metrics_mod.adapter_health.value == 0.0

        alerts = evaluate_operational_alerts(get_registry())
        fired = {a.rule_id for a in alerts}
        assert "adapter_unhealthy" in fired
        assert "kill_switch_latched" in fired

        report = alerts_mod.dispatch_operational_alerts(directory=str(tmp_path))
        assert any(
            row["rule_id"] == "adapter_unhealthy" for row in _read_jsonl(Path(report["spool_path"]))
        )
    finally:
        engine.stop()


def test_reconnect_and_authorized_release_restores_adapter_health():
    adapter = _FlakyAdapter()
    engine = PaperTradingEngine(_make_config(), adapter, feed_health=_healthy_feed())
    initialize_fresh(engine)
    engine.start()
    try:
        adapter.connected = False
        engine._health_cache = None
        assert engine._check_adapter_health() is False
        assert metrics_mod.adapter_health.value == 0.0

        adapter.connected = True
        engine._health_cache = None
        engine.release_kill_switch(_release_auth(engine._kill_correlation))
        assert metrics_mod.adapter_health.value == 1.0
    finally:
        engine.stop()


def test_dry_run_engine_with_no_adapter_reports_health():
    engine = PaperTradingEngine(_make_config(), None)
    initialize_fresh(engine)
    engine.start()
    try:
        assert engine.adapter is None
        assert metrics_mod.adapter_health.value == 1.0
    finally:
        engine.stop()


# --------------------------------------------------------------------------- #
# 7. failure injection: metric + alert + durable record per safety signal
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "scenario",
    ["certificate", "unknown_order", "critical_drift", "stale_broker_truth", "feed_recovery"],
)
def test_failure_injections_emit_metric_alert_and_durable_record(
    scenario: str, tmp_path: Path, monkeypatch, request: pytest.FixtureRequest
):
    monkeypatch.delenv("TITAN_ALERT_WEBHOOK_URL", raising=False)
    registry = get_registry()
    marker = f"observability-{scenario}"
    if scenario != "certificate":
        # The certificate gate must pass so these injections exercise the signal
        # under test; the "certificate" scenario deliberately stays uncertified.
        request.getfixturevalue("sign_uncertified_intents")

    if scenario == "certificate":
        engine = PaperTradingEngine(_make_config(), SimulatedAdapter())
        initialize_fresh(engine)
        engine.start()
        try:
            engine.register_instrument(_stock())
            with pytest.raises(ValueError, match="(?i)certificate"):
                engine.submit_intent(
                    _make_intent(certificate_ref=None), correlation_id=f"{marker}-cert"
                )
        finally:
            engine.stop()
        expected_metric = "execution.certificate_rejections"
        expected_rule = "bypass_attempt"

    elif scenario == "unknown_order":
        adapter = SimulatedAdapter()
        adapter.set_default_fill_quality(SimFillQuality.TIMEOUT)
        engine = PaperTradingEngine(_make_config(), adapter)
        initialize_fresh(engine)
        engine.start()
        try:
            engine.register_instrument(_stock())
            result = engine.submit_intent(
                _make_intent(quantity="10", price="150"), correlation_id=f"{marker}-unknown"
            )
            assert result.ambiguous is True
            assert any(sm.current is OrderState.Unknown for sm in engine.order_states.values())
        finally:
            engine.stop()
        expected_metric = "orders_unknown"
        expected_rule = "persistent_unknown_order"

    elif scenario == "critical_drift":
        engine = PaperTradingEngine(_make_config(), _DivergingAdapter())
        initialize_fresh(engine)
        engine.start()
        try:
            recon = engine.reconcile()
            assert recon.severity is ReconciliationDriftSeverity.Critical
        finally:
            engine.stop()
        expected_metric = "drift_count_critical"
        expected_rule = "reconciliation_drift"

    elif scenario == "stale_broker_truth":
        engine = PaperTradingEngine(_make_config(broker_truth_max_age=30.0), _StaleAdapter())
        initialize_fresh(engine)
        engine.start()
        try:
            engine.register_instrument(_stock())
            engine.reconcile()
            result = engine.submit_intent(_make_intent(), correlation_id=f"{marker}-stale")
            assert result.accepted is False
        finally:
            engine.stop()
        expected_metric = "execution.broker_truth_freshness_rejections"
        expected_rule = "pit_or_freshness_failure"

    else:  # feed_recovery
        metrics_mod.feed_recovery_attempts.inc(tags={"provider": "tws", "reason": "stalled_feed"})
        expected_metric = "execution.feed_recovery_attempts"
        expected_rule = "feed_recovery_churn"

    snapshot = export_mod.export_metrics_snapshot(registry, directory=str(tmp_path), stem=marker)
    prom_text = Path(snapshot["prometheus"]).read_text(encoding="utf-8")
    assert expected_metric in prom_text, (expected_metric, prom_text[:400])

    alerts = evaluate_operational_alerts(registry)
    fired = {a.rule_id for a in alerts}
    assert expected_rule in fired, (expected_rule, fired)

    with _AlertReceiver() as receiver:
        report = alerts_mod.dispatch_operational_alerts(
            registry=registry,
            directory=str(tmp_path / "spool"),
            webhook_url=receiver.url,
            correlation_id=marker,
        )
    assert report["alert_count"] >= 1
    spooled = _read_jsonl(Path(report["spool_path"]))
    spool_rules = {row["rule_id"] for row in spooled}
    assert expected_rule in spool_rules, spool_rules
    assert all(row["timestamp_utc"] and row["correlation_id"] for row in spooled)
    assert receiver.records, "the local receiver must observe the delivery"


def test_kill_switch_transition_alerts_with_correlation_id(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("TITAN_ALERT_WEBHOOK_URL", raising=False)
    engine = PaperTradingEngine(_make_config(), SimulatedAdapter())
    initialize_fresh(engine)
    engine.start()
    try:
        engine.trigger_kill_switch(reason="observability-kill")
        alerts = evaluate_operational_alerts(get_registry(), correlation_id="ks-observability")
        assert "kill_switch_latched" in {a.rule_id for a in alerts}
        assert all(a.correlation_id == "ks-observability" for a in alerts)

        report = alerts_mod.dispatch_operational_alerts(
            registry=get_registry(),
            directory=str(tmp_path),
            correlation_id="ks-observability",
            context="kill_switch_transition",
        )
        records = _read_jsonl(Path(report["spool_path"]))
        assert any(
            row["rule_id"] == "kill_switch_latched"
            and row["correlation_id"] == "ks-observability"
            and row["context"] == "kill_switch_transition"
            for row in records
        )
    finally:
        engine.stop()


# --------------------------------------------------------------------------- #
# 8. runner wiring
# --------------------------------------------------------------------------- #


def test_live_runner_preflight_failure_survives_out_of_process(tmp_path: Path, monkeypatch):
    from scripts import run_live_paper_session as runner

    _isolated_env(monkeypatch, tmp_path)
    monkeypatch.setattr(runner, "load_dotenv", lambda *a, **k: False)
    monkeypatch.setenv("TITAN_STATE_PATH", "")

    def _no_adapter(*args, **kwargs):
        raise AssertionError("preflight rejection must precede adapter construction")

    with pytest.raises(ValueError, match="(?i)state_path"):
        runner.run_live_paper_rebalance(dry_run=False, adapter_factory=_no_adapter)

    snapshots = sorted((tmp_path / "metrics").glob("*.prom"))
    assert snapshots, "a preflight failure must still export a durable metrics snapshot"
    body = snapshots[-1].read_text(encoding="utf-8")
    assert "execution.paper_runner_preflight_rejections" in body

    json_snapshots = sorted((tmp_path / "metrics").glob("*.json"))
    assert json_snapshots, "the snapshot must also be machine-readable"
    rows = json.loads(json_snapshots[-1].read_text(encoding="utf-8"))["metrics"]
    preflight = {
        row["tags"].get("reason_code")
        for row in rows
        if row["name"] == "execution.paper_runner_preflight_rejections"
    }
    assert "MISSING_STATE_PATH" in preflight, rows
    assert all(row["timestamp"] for row in rows)

    records = _spool_records(tmp_path / "alerts")
    assert records, "a preflight failure must still spool evaluated alerts"
    assert any(row["rule_id"] == "runner_preflight_blocked" for row in records), records
    assert all(row["timestamp_utc"] and row["correlation_id"] for row in records)


def test_live_runner_dry_run_completion_flushes_and_stays_non_executable(
    tmp_path: Path, monkeypatch
):
    from scripts import run_live_paper_session as runner

    _isolated_env(monkeypatch, tmp_path)
    _seed_alert_signal()
    monkeypatch.setattr(runner, "load_dotenv", lambda *a, **k: False)

    built: list[object] = []
    summary = runner.RebalanceSummary(
        timestamp_utc=datetime.now(timezone.utc).isoformat(),
        account_equity=100000.0,
        tier=1,
        gross_exposure=0.0,
        net_exposure=0.0,
        compliance_approved=True,
        rejection_reasons=(),
        orders_authorized=0,
        orders_rejected=0,
        orders_dispatched=0,
        dispatched_orders=(),
        planned_orders=(),
    )

    class _Orchestrator:
        def __init__(self, *args, **kwargs):
            return None

        def execute_daily_cycle(self, **kwargs):
            return summary

    monkeypatch.setattr(runner, "EquitiesUniverseManifest", SimpleNamespace(
        load=lambda path: SimpleNamespace(universe=["AAPL"], coverage_to="2026-12-04", checksums={})
    ))
    monkeypatch.setattr(
        runner,
        "_load_verified_pit_events",
        lambda *args, **kwargs: SimpleNamespace(events_df=None, violations=()),
    )
    monkeypatch.setattr(
        runner,
        "_load_universe_prices",
        lambda manifest, live_prices=False: (None, None, {}),
    )
    monkeypatch.setattr(runner, "DailyRebalanceOrchestrator", _Orchestrator)

    result = runner.run_live_paper_rebalance(
        dry_run=True, adapter_factory=lambda *args: built.append(args)
    )

    assert result is summary
    assert built == [], "dry-run must never construct an adapter"
    assert sorted((tmp_path / "metrics").glob("*.prom")), "completion leaves a durable snapshot"
    records = _spool_records(tmp_path / "alerts")
    assert records, "completion spools the alerts that were live"
    assert all(row["timestamp_utc"] and row["correlation_id"] for row in records)


def test_scheduler_tick_flushes_skip_metrics_and_alerts(tmp_path: Path, monkeypatch):
    from scripts import schedule_alpaca_rebalance as scheduler

    _isolated_env(monkeypatch, tmp_path)
    _seed_alert_signal()
    now_et = datetime(2026, 11, 24, 10, 30, 5, tzinfo=NY_TZ)

    def _clock(ts: datetime, *, is_open: bool) -> SimpleNamespace:
        return SimpleNamespace(
            timestamp=ts.astimezone(timezone.utc),
            is_open=is_open,
            next_open=None,
        )

    def _rebalance(*, dry_run: bool = True):
        raise AssertionError("a closed-market tick must not reach the rebalance seam")

    result = scheduler.run_scheduler_cycle(
        account_id="acct-obs",
        strategy_id="daily-rebalance",
        clock_provider=lambda: _clock(now_et, is_open=False),
        wall_clock=lambda: now_et.astimezone(timezone.utc),
        rebalance_fn=_rebalance,
        state_path=tmp_path / "scheduler_state.json",
    )
    assert result.executed is False
    assert result.skipped is True

    metrics_dir = tmp_path / "metrics"
    body = sorted(metrics_dir.glob("*.prom"))[-1].read_text(encoding="utf-8")
    assert "scheduler.cycle_skips" in body
    json_body = json.loads(sorted(metrics_dir.glob("*.json"))[-1].read_text(encoding="utf-8"))
    rows = json_body["metrics"]
    skips = [row for row in rows if row["name"] == "scheduler.cycle_skips"]
    assert skips and all("reason_code" in row["tags"] for row in skips), rows

    records = _spool_records(tmp_path / "alerts")
    assert records, "every scheduler tick must spool evaluated alerts"
    assert all(row["timestamp_utc"] for row in records)


def test_scheduler_execution_tick_flushes_metrics(tmp_path: Path, monkeypatch):
    from scripts import schedule_alpaca_rebalance as scheduler

    _isolated_env(monkeypatch, tmp_path)
    now_et = datetime(2026, 11, 24, 10, 30, 5, tzinfo=NY_TZ)

    result = scheduler.run_scheduler_cycle(
        account_id="acct-obs-exec",
        strategy_id="daily-rebalance",
        clock_provider=lambda: SimpleNamespace(
            timestamp=now_et.astimezone(timezone.utc),
            is_open=True,
            next_open=datetime(2026, 11, 25, 9, 30, tzinfo=NY_TZ).astimezone(timezone.utc),
        ),
        wall_clock=lambda: now_et.astimezone(timezone.utc),
        rebalance_fn=lambda *, dry_run=True: SimpleNamespace(
            orders_dispatched=0, orders_rejected=0
        ),
        state_path=tmp_path / "exec_state.json",
    )
    assert result.executed is True

    body = sorted((tmp_path / "metrics").glob("*.prom"))[-1].read_text(encoding="utf-8")
    assert "scheduler.cycle_executions" in body


def test_scheduler_failure_tick_flushes_before_propagating(tmp_path: Path, monkeypatch):
    from scripts import schedule_alpaca_rebalance as scheduler

    _isolated_env(monkeypatch, tmp_path)
    _seed_alert_signal()
    now_et = datetime(2026, 11, 24, 10, 30, 5, tzinfo=NY_TZ)

    def _failing_rebalance(*, dry_run: bool = True):
        raise RuntimeError("synthetic runner failure")

    with pytest.raises(RuntimeError, match="synthetic runner failure"):
        scheduler.run_scheduler_cycle(
            account_id="acct-obs-error",
            strategy_id="daily-rebalance",
            clock_provider=lambda: SimpleNamespace(
                timestamp=now_et.astimezone(timezone.utc),
                is_open=True,
                next_open=datetime(2026, 11, 25, 9, 30, tzinfo=NY_TZ).astimezone(timezone.utc),
            ),
            wall_clock=lambda: now_et.astimezone(timezone.utc),
            rebalance_fn=_failing_rebalance,
            state_path=tmp_path / "error_state.json",
        )

    assert sorted((tmp_path / "metrics").glob("*.prom")), (
        "the failure tick must still export before propagating"
    )
    records = _spool_records(tmp_path / "alerts")
    assert records


def test_paper_session_flush_helper_writes_snapshot_and_alerts(tmp_path: Path, monkeypatch):
    from scripts import paper_session

    _isolated_env(monkeypatch, tmp_path)
    get_registry().counter("execution.compliance_policy_rejections").inc(
        tags={"reason": "paper_session_probe"}
    )

    paper_session._flush_observability(context="probe")

    assert sorted((tmp_path / "metrics").glob("*.prom"))
    assert sorted((tmp_path / "alerts").glob("alerts-*.jsonl"))


def test_paper_session_flush_never_raises_on_unwritable_target(tmp_path: Path, monkeypatch):
    from scripts import paper_session

    blocked = tmp_path / "blocked"
    blocked.write_text("not a directory", encoding="utf-8")
    monkeypatch.setenv("TITAN_METRICS_DIR", str(blocked))
    monkeypatch.setenv("TITAN_ALERT_DIR", str(blocked / "alerts"))
    monkeypatch.delenv("TITAN_ALERT_WEBHOOK_URL", raising=False)

    paper_session._flush_observability(context="probe")  # must not raise


def test_paper_session_arg_parser_exposes_metrics_port():
    from scripts import paper_session

    parser = paper_session._build_arg_parser()
    actions = {action.dest for action in parser._actions}
    assert "metrics_port" in actions
    assert parser.parse_args(["--metrics-port", "9410"]).metrics_port == 9410


def test_paper_session_metrics_port_precedence(monkeypatch):
    from scripts import paper_session

    monkeypatch.delenv("TITAN_PROMETHEUS_PORT", raising=False)
    monkeypatch.delenv("PROMETHEUS_PORT", raising=False)
    assert paper_session._resolve_metrics_port(None) is None

    monkeypatch.setenv("TITAN_PROMETHEUS_PORT", "9411")
    assert paper_session._resolve_metrics_port(None) == 9411
    assert paper_session._resolve_metrics_port(9422) == 9422

    monkeypatch.delenv("TITAN_PROMETHEUS_PORT")
    monkeypatch.setenv("PROMETHEUS_PORT", "9433")
    assert paper_session._resolve_metrics_port(None) == 9433


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def test_paper_session_exporter_lifecycle_serves_then_releases_the_port(tmp_path, monkeypatch):
    from scripts import paper_session

    _isolated_env(monkeypatch, tmp_path)
    monkeypatch.setattr(paper_session, "_METRICS_EXPORTER", None)
    port = _free_port()

    assert paper_session._start_metrics_exporter(None) is None
    assert paper_session._METRICS_EXPORTER is None

    exporter = paper_session._start_metrics_exporter(port)
    assert exporter is not None
    assert paper_session._METRICS_EXPORTER is exporter
    registry = get_registry()
    registry.gauge("execution.adapter_health").set(1.0, tags={"broker": "LifecycleProbe"})
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=2.0) as resp:
        assert "execution.adapter_health" in resp.read().decode("utf-8")

    paper_session._stop_metrics_exporter()
    assert paper_session._METRICS_EXPORTER is None
    paper_session._stop_metrics_exporter()  # idempotent: shutdown + atexit both call it
    with pytest.raises(OSError):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.settimeout(1.0)
            probe.connect(("127.0.0.1", port))


def _walk(root: ast.AST | list[ast.stmt]):
    roots = [root] if isinstance(root, ast.AST) else list(root)
    for node in roots:
        yield from ast.walk(node)


def _flush_contexts(root: ast.AST | list[ast.stmt]) -> list[tuple[int, str]]:
    """Locate ``_flush_observability(context=...)`` calls with their source line."""
    found: list[tuple[int, str]] = []
    for sub in _walk(root):
        if not (isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name)):
            continue
        if sub.func.id != "_flush_observability":
            continue
        for keyword in sub.keywords:
            if keyword.arg != "context":
                continue
            value = keyword.value
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                found.append((sub.lineno, value.value))
            elif isinstance(value, ast.JoinedStr):
                text = "".join(
                    part.value if isinstance(part, ast.Constant) else "*"
                    for part in value.values
                )
                found.append((sub.lineno, text))
    return found


def _calls_named(root: ast.AST | list[ast.stmt], *names: str) -> list[ast.Call]:
    return [
        sub
        for sub in _walk(root)
        if isinstance(sub, ast.Call)
        and isinstance(sub.func, ast.Name)
        and sub.func.id in names
    ]


def test_paper_session_main_wires_exporter_and_shutdown_flush():
    """Guards the "exists but not wired" gap: start, watch, flush on the way out, release."""
    from scripts import paper_session

    tree = ast.parse(Path(paper_session.__file__).read_text(encoding="utf-8"))
    main_fn = next(
        node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "main"
    )
    loop = next(
        node
        for node in main_fn.body
        if isinstance(node, ast.While)
        and isinstance(node.test, ast.Name)
        and node.test.id == "RUNNING"
    )
    loop_index = main_fn.body.index(loop)
    before = main_fn.body[:loop_index]
    after = main_fn.body[loop_index + 1:]
    assert before and after, "observability must bracket the session loop"

    assert _calls_named(before, "_start_metrics_exporter"), "exporter starts before the loop"
    assert any(
        context.startswith("session_started") for _, context in _flush_contexts(before)
    ), "session start is flushed out of process"

    inside_contexts = [context for _, context in _flush_contexts(loop)]
    assert "safety_signal_change" in inside_contexts, "safety signals flush on change"
    assert "periodic" in inside_contexts, "cadence bounds the blind spot"

    stopped = [lineno for lineno, context in _flush_contexts(after) if context == "session_stopped"]
    assert stopped, "shutdown flush is wired after the loop"
    assert any(
        node.lineno > min(stopped) for node in _calls_named(after, "_stop_metrics_exporter")
    ), "exporter is stopped after the final flush"

    auth_failures = [
        lineno for lineno, context in _flush_contexts(main_fn) if context == "broker_auth_failed"
    ]
    exits = [
        node.lineno
        for node in _walk(main_fn)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "exit"
    ]
    assert auth_failures and exits, "auth failure path must flush before exiting"
    assert any(exit_line > min(auth_failures) for exit_line in exits), "flush precedes the halt"

