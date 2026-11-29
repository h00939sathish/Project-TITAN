"""Tests for operational metrics, alert rules, Prometheus export, and engine telemetry hooks."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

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
from titan.operations._metrics_integration import (
    blocked_orders_total,
    data_pit_digest_valid,
    drift_count_critical,
    drift_count_warning,
    event_store_errors,
    event_store_health,
    execution_fill_delta_bps,
    execution_mode_state,
    get_registry,
    intents_rejected,
    last_reconciliation_age_seconds,
    orders_unknown,
    risk_kill_switch_state,
)
from titan.operations.alerts import (
    ALERT_RULES,
    CLOSED_MARKET_REASON_CODES,
    OperationalAlert,
    evaluate_operational_alerts,
)
from titan.operations.export import format_prometheus_text
from titan.operations.metrics import MetricsRegistry
from titan.risk.release_authorization import (
    ReleaseApproval,
    ReleaseAuthorization,
    new_nonce,
)


def _make_config(state_path: str = "") -> PaperConfig:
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
        account_id="test-1",
        state_path=state_path,
    )


def _make_intent(
    instrument: str = "AAPL",
    side: str = "BUY",
    quantity: str = "10",
    price: str | None = "100",
    strategy_id: str = "test-strat",
) -> TradeIntent:
    return TradeIntent(
        strategy_id,
        "test-pkg",
        "test-1",
        instrument,
        side,
        quantity,
        "MARKET",
        "DAY",
        "1.0",
        datetime.now(timezone.utc).isoformat(),
        price=price,
        certificate_ref="test-cert",
    )


def _healthy_feed():
    now = datetime.now(timezone.utc).isoformat()
    return lambda: FeedHealthVerdict(True, "ok", {"AAPL": now}, now)


def _release_auth(correlation_id: str) -> ReleaseAuthorization:
    now = datetime.now(timezone.utc)
    return ReleaseAuthorization(
        correlation_id=correlation_id,
        assessment="Verified broker truth and reconciled state",
        remediation="Confirmed clean positions before release",
        approvers=[
            ReleaseApproval("risk-owner", now.isoformat()),
            ReleaseApproval("ops-lead", now.isoformat()),
        ],
        issued_at=now.isoformat(),
        expiry=(now + timedelta(minutes=15)).isoformat(),
        nonce=new_nonce("ops-alert-test"),
    )


class _DivergingAdapter(SimulatedAdapter):
    def positions(self, account_id: str) -> BrokerPositionSnapshot:
        return BrokerPositionSnapshot(
            account_id=account_id,
            positions=[BrokerPosition("MSFT", "LONG", 500)],
            timestamp=datetime.now(timezone.utc).isoformat(),
        )

    def holdings(self, account_id: str) -> BrokerBalanceSnapshot:
        return BrokerBalanceSnapshot(
            account_id=account_id,
            currency="USD",
            cash=Money("500000", "USD"),
            portfolio_value=Money("500000", "USD"),
            buying_power=Money("500000", "USD"),
            equity=Money("500000", "USD"),
            timestamp=datetime.now(timezone.utc).isoformat(),
        )


class TestOperationalAlertRules:
    def test_empty_registry_emits_no_alerts(self):
        reg = MetricsRegistry()
        assert evaluate_operational_alerts(reg) == []

    def test_healthy_baseline_emits_no_alerts(self):
        reg = MetricsRegistry()
        reg.gauge("execution.mode_state").set(1.0)
        reg.gauge("data.pit_digest_valid").set(1.0)
        reg.gauge("event_store.health").set(1.0)
        reg.gauge("risk.kill_switch_state").set(1.0)
        reg.gauge("drift_count_critical").set(0.0)
        reg.gauge("drift_count_warning").set(0.0)
        reg.counter("scheduler.cycle_skips").inc(tags={"reason_code": "SCHEDULER_NOT_DUE"})

        assert evaluate_operational_alerts(reg, pit_active=True) == []

    def test_alert_rules_catalog_contains_all_seven_rules(self):
        expected = {
            "bypass_attempt",
            "closed_market_run",
            "pit_or_freshness_failure",
            "persistent_unknown_order",
            "reconciliation_drift",
            "event_store_unhealthy",
            "kill_switch_latched",
        }
        assert expected.issubset(set(ALERT_RULES.keys()))

    @pytest.mark.parametrize(
        "metric_name,tags",
        [
            ("blocked_orders_total", {"reason": "SAFETY_KILL_SWITCH"}),
            ("dashboard.blocked_control_attempts", {"endpoint": "/halt"}),
            ("execution.certificate_rejections", {"reason_code": "CERTIFICATE_MISSING"}),
        ],
    )
    def test_bypass_attempt_rule(self, metric_name: str, tags: dict[str, str]):
        reg = MetricsRegistry()
        reg.counter(metric_name).inc(tags=tags)

        alerts = evaluate_operational_alerts(reg)
        assert len(alerts) == 1
        alert = alerts[0]
        assert isinstance(alert, OperationalAlert)
        assert alert.rule_id == "bypass_attempt"
        assert alert.severity == "CRITICAL"
        assert alert.metric == metric_name
        assert alert.value == 1.0

    @pytest.mark.parametrize("reason_code", CLOSED_MARKET_REASON_CODES)
    def test_closed_market_run_rule_fires_only_for_closed_market_reason_codes(
        self, reason_code: str
    ):
        reg = MetricsRegistry()
        reg.counter("scheduler.cycle_skips").inc(tags={"reason_code": reason_code})

        alerts = evaluate_operational_alerts(reg)
        assert len(alerts) == 1
        assert alerts[0].rule_id == "closed_market_run"
        assert alerts[0].severity in ("WARNING", "CRITICAL")
        assert alerts[0].metric == "scheduler.cycle_skips"

    def test_closed_market_run_ignores_non_closed_skip_reasons(self):
        reg = MetricsRegistry()
        reg.counter("scheduler.cycle_skips").inc(tags={"reason_code": "SCHEDULER_ALREADY_RAN"})
        assert evaluate_operational_alerts(reg) == []

    def test_pit_or_freshness_failure_rules(self):
        reg_pit = MetricsRegistry()
        reg_pit.counter("data.pit_provenance_rejections").inc(tags={"reason": "digest_mismatch"})
        alerts_pit = evaluate_operational_alerts(reg_pit)
        assert [a.rule_id for a in alerts_pit] == ["pit_or_freshness_failure"]
        assert alerts_pit[0].severity == "CRITICAL"

        reg_fresh = MetricsRegistry()
        reg_fresh.counter("execution.broker_truth_freshness_rejections").inc(
            tags={"reason_code": "positions_snapshot_stale"}
        )
        alerts_fresh = evaluate_operational_alerts(reg_fresh)
        assert [a.rule_id for a in alerts_fresh] == ["pit_or_freshness_failure"]

        reg_missing_digest = MetricsRegistry()
        assert evaluate_operational_alerts(reg_missing_digest, pit_active=False) == []
        alerts_missing = evaluate_operational_alerts(reg_missing_digest, pit_active=True)
        assert [a.rule_id for a in alerts_missing] == ["pit_or_freshness_failure"]
        assert alerts_missing[0].metric == "data.pit_digest_valid"

        reg_zero_digest = MetricsRegistry()
        reg_zero_digest.gauge("data.pit_digest_valid").set(0.0)
        alerts_zero = evaluate_operational_alerts(reg_zero_digest, pit_active=True)
        assert [a.rule_id for a in alerts_zero] == ["pit_or_freshness_failure"]

    def test_persistent_unknown_order_rule(self):
        reg = MetricsRegistry()
        reg.counter("orders_unknown").inc()
        alerts = evaluate_operational_alerts(reg)
        assert len(alerts) == 1
        assert alerts[0].rule_id == "persistent_unknown_order"
        assert alerts[0].severity == "CRITICAL"

    def test_reconciliation_drift_rule_critical_and_warning(self):
        reg_warn = MetricsRegistry()
        reg_warn.gauge("drift_count_warning").set(2.0)
        alerts_warn = evaluate_operational_alerts(reg_warn)
        assert len(alerts_warn) == 1
        assert alerts_warn[0].rule_id == "reconciliation_drift"
        assert alerts_warn[0].severity == "WARNING"
        assert alerts_warn[0].metric == "drift_count_warning"

        reg_crit = MetricsRegistry()
        reg_crit.gauge("drift_count_warning").set(2.0)
        reg_crit.gauge("drift_count_critical").set(1.0)
        alerts_crit = evaluate_operational_alerts(reg_crit)
        assert len(alerts_crit) == 1
        assert alerts_crit[0].rule_id == "reconciliation_drift"
        assert alerts_crit[0].severity == "CRITICAL"
        assert alerts_crit[0].metric == "drift_count_critical"

    def test_event_store_unhealthy_rule(self):
        reg_err = MetricsRegistry()
        reg_err.counter("event_store.errors").inc()
        alerts_err = evaluate_operational_alerts(reg_err)
        assert [a.rule_id for a in alerts_err] == ["event_store_unhealthy"]
        assert alerts_err[0].severity == "CRITICAL"

        reg_down = MetricsRegistry()
        reg_down.gauge("event_store.health").set(0.0)
        alerts_down = evaluate_operational_alerts(reg_down)
        assert [a.rule_id for a in alerts_down] == ["event_store_unhealthy"]
        assert alerts_down[0].metric == "event_store.health"

    def test_kill_switch_latched_rule(self):
        reg_cnt = MetricsRegistry()
        reg_cnt.counter("kill_switch_triggered").inc()
        alerts_cnt = evaluate_operational_alerts(reg_cnt)
        assert [a.rule_id for a in alerts_cnt] == ["kill_switch_latched"]
        assert alerts_cnt[0].severity == "CRITICAL"

        reg_state = MetricsRegistry()
        reg_state.gauge("risk.kill_switch_state").set(2.0)
        alerts_state = evaluate_operational_alerts(reg_state)
        assert [a.rule_id for a in alerts_state] == ["kill_switch_latched"]
        assert alerts_state[0].metric == "risk.kill_switch_state"

        reg_armed = MetricsRegistry()
        reg_armed.gauge("risk.kill_switch_state").set(1.0)
        assert evaluate_operational_alerts(reg_armed) == []

    def test_prometheus_text_formats_new_metrics(self):
        reg = MetricsRegistry()
        reg.gauge("execution.mode_state").set(1.0)
        reg.gauge("data.pit_digest_valid").set(1.0)
        reg.gauge("event_store.health").set(1.0)
        reg.counter("event_store.errors").inc()
        reg.gauge("risk.kill_switch_state").set(2.0)
        reg.histogram("execution.fill_delta_bps").observe(12.5)

        text = format_prometheus_text(reg)
        assert "execution.mode_state 1.0" in text
        assert "data.pit_digest_valid 1.0" in text
        assert "event_store.health 1.0" in text
        assert "event_store.errors 1.0" in text
        assert "risk.kill_switch_state 2.0" in text
        assert "execution.fill_delta_bps_count 1" in text
        assert "execution.fill_delta_bps_sum 12.5" in text


@pytest.mark.usefixtures("sign_uncertified_intents")
class TestEngineTelemetryHooks:
    def test_unknown_order_metric_increments_on_submit_timeout(self):
        adapter = SimulatedAdapter()
        adapter.set_default_fill_quality(SimFillQuality.TIMEOUT)
        engine = PaperTradingEngine(_make_config(), adapter)
        initialize_fresh(engine)
        engine.start()
        engine.register_instrument(
            Instrument(InstrumentId("AAPL", "STOCK"), "0.01", 1, "1.0", ContractType.Stock, "USD", 2)
        )

        before_unknown = orders_unknown.value
        result = engine.submit_intent(
            _make_intent(instrument="AAPL", quantity="10", price="150"),
            correlation_id="timeout-telemetry-1",
        )
        engine.stop()

        assert not result.accepted
        assert result.ambiguous
        assert orders_unknown.value == before_unknown + 1.0
        assert any(sm.current == OrderState.Unknown for sm in engine.order_states.values())
        assert risk_kill_switch_state.value == 2.0
        assert execution_mode_state.value == 2.0

    def test_reconciliation_updates_critical_drift_and_resets_when_insync(self):
        adapter = _DivergingAdapter()
        engine = PaperTradingEngine(_make_config(), adapter)
        initialize_fresh(engine)
        engine.start()

        crit_result = engine.reconcile()
        assert crit_result.severity == ReconciliationDriftSeverity.Critical
        assert drift_count_critical.value >= 1.0
        assert drift_count_warning.value == 0.0
        assert last_reconciliation_age_seconds.value == 0.0

        # Clean adapter resets drift gauges back to 0.0
        engine.adapter = SimulatedAdapter()
        insync_result = engine.reconcile()
        engine.stop()

        assert insync_result.severity == ReconciliationDriftSeverity.InSync
        assert drift_count_critical.value == 0.0
        assert drift_count_warning.value == 0.0
        assert last_reconciliation_age_seconds.value == 0.0

    def test_kill_switch_state_and_mode_gauges_track_lifecycle(self):
        adapter = SimulatedAdapter()
        engine = PaperTradingEngine(_make_config(), adapter, feed_health=_healthy_feed())
        # Fail-closed startup before explicit initialization
        assert risk_kill_switch_state.value == 2.0
        assert execution_mode_state.value == 2.0

        initialize_fresh(engine)
        assert risk_kill_switch_state.value == 1.0
        assert execution_mode_state.value == 1.0

        engine.trigger_kill_switch(reason="telemetry_test")
        assert risk_kill_switch_state.value == 2.0
        assert execution_mode_state.value == 2.0

        engine.release_kill_switch(_release_auth(engine._kill_correlation))
        engine.stop()
        assert risk_kill_switch_state.value == 0.0
        assert execution_mode_state.value == 1.0

    def test_fill_delta_bps_histogram_records_slippage_vs_reference_price(self):
        adapter = SimulatedAdapter()
        adapter.set_default_fill_quality(SimFillQuality.IMMEDIATE_FULL)
        engine = PaperTradingEngine(_make_config(), adapter)
        initialize_fresh(engine)
        engine.start()
        engine.register_instrument(
            Instrument(InstrumentId("AAPL", "STOCK"), "0.01", 1, "1.0", ContractType.Stock, "USD", 2)
        )
        # Set prior reference price 100.0; SimulatedAdapter fills at intent price 101.0 -> 100 bps
        engine.update_price("AAPL", "100.0")
        before_count = execution_fill_delta_bps.count
        before_sum = execution_fill_delta_bps.sum

        res = engine.submit_intent(_make_intent(instrument="AAPL", quantity="10", price="101.0"))
        engine.stop()

        assert res.accepted
        assert execution_fill_delta_bps.count == before_count + 1
        assert execution_fill_delta_bps.sum == pytest.approx(before_sum + 100.0, rel=1e-6)

    def test_event_store_health_and_error_counter_preserve_raise_behavior(self, tmp_path: Path):
        class _FailingEventStore:
            def append(self, _event):
                raise RuntimeError("disk full")

        state_file = tmp_path / "state.json"
        engine = PaperTradingEngine(_make_config(str(state_file)), SimulatedAdapter())
        initialize_fresh(engine)
        assert event_store_health.value == 1.0

        before_errors = event_store_errors.value
        real_store = engine._event_store
        engine._event_store = _FailingEventStore()
        try:
            with pytest.raises(RuntimeError, match="disk full"):
                engine._save_state(raise_on_error=True)
        finally:
            engine._event_store = real_store
            real_store.close()

        assert event_store_health.value == 0.0
        assert event_store_errors.value == before_errors + 1.0

    def test_kill_switch_rejection_records_reason_tag_and_blocked_orders(self):
        engine = PaperTradingEngine(_make_config(), SimulatedAdapter())
        initialize_fresh(engine)
        engine.trigger_kill_switch(reason="gate_block_test")

        before_blocked = blocked_orders_total.value
        before_rejected = intents_rejected.value
        res = engine.submit_intent(_make_intent(instrument="AAPL", quantity="10", price="100"))
        engine.stop()

        assert not res.accepted
        assert blocked_orders_total.value == before_blocked + 1.0
        assert intents_rejected.value == before_rejected + 1.0
        assert any(
            mv.name == "intents_rejected" and mv.tags.get("reason") == "SAFETY_KILL_SWITCH"
            for mv in get_registry().snapshot_metrics()
        )
        assert any(
            mv.name == "blocked_orders_total" and mv.tags.get("reason") == "SAFETY_KILL_SWITCH"
            for mv in get_registry().snapshot_metrics()
        )
