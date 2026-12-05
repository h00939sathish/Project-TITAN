"""Metric definitions and wiring helpers for TITAN subsystems."""

from titan.operations.metrics import MetricsRegistry


# Global instance — codebase convention uses module-level registry
_REGISTRY = MetricsRegistry()


def get_registry() -> MetricsRegistry:
    return _REGISTRY


# Risk gate metrics
intents_evaluated = _REGISTRY.counter("intents_evaluated")
intents_rejected = _REGISTRY.counter("intents_rejected")
kill_switch_triggered = _REGISTRY.counter("kill_switch_triggered")
trading_state_changed = _REGISTRY.counter("trading_state_changed")
# 0.0 released, 1.0 armed, 2.0 triggered/halted
risk_kill_switch_state = _REGISTRY.gauge("risk.kill_switch_state")

# Portfolio metrics
positions_open = _REGISTRY.gauge("positions_open")
gross_exposure = _REGISTRY.gauge("gross_exposure")
cash_balance = _REGISTRY.gauge("cash_balance")
drawdown_fraction = _REGISTRY.gauge("drawdown_fraction")

# Execution metrics
orders_submitted = _REGISTRY.counter("orders_submitted")
orders_filled = _REGISTRY.counter("orders_filled")
orders_rejected = _REGISTRY.counter("orders_rejected")
certificate_rejections = _REGISTRY.counter("execution.certificate_rejections")
broker_truth_freshness_rejections = _REGISTRY.counter(
    "execution.broker_truth_freshness_rejections"
)
paper_runner_preflight_rejections = _REGISTRY.counter(
    "execution.paper_runner_preflight_rejections"
)
orders_cancelled = _REGISTRY.counter("orders_cancelled")
orders_unknown = _REGISTRY.counter("orders_unknown")
order_latency_seconds = _REGISTRY.histogram("order_latency_seconds")
fill_price_basis_fallbacks = _REGISTRY.counter("fill_price_basis_fallbacks")
# 0.0 read_only/dry_run, 1.0 paper, 2.0 halted
execution_mode_state = _REGISTRY.gauge("execution.mode_state")
execution_fill_delta_bps = _REGISTRY.histogram("execution.fill_delta_bps")
feed_recovery_attempts = _REGISTRY.counter("execution.feed_recovery_attempts")
compliance_policy_rejections = _REGISTRY.counter(
    "execution.compliance_policy_rejections"
)
# 1.0 adapter connected, 0.0 disconnected or unverified
adapter_health = _REGISTRY.gauge("execution.adapter_health")

# Event store health metrics
event_store_health = _REGISTRY.gauge("event_store.health")  # 1.0 healthy, 0.0 degraded/error
event_store_errors = _REGISTRY.counter("event_store.errors")


# Reconciliation metrics
drift_count_warning = _REGISTRY.gauge("drift_count_warning")
drift_count_critical = _REGISTRY.gauge("drift_count_critical")
last_reconciliation_age_seconds = _REGISTRY.gauge("last_reconciliation_age_seconds")

# System state
system_state = _REGISTRY.gauge("system_state")

# Governance & Qualification metrics
qualified_strategies = _REGISTRY.gauge("qualified_strategies")
watchlist_strategies = _REGISTRY.gauge("watchlist_strategies")
shadow_trades_total = _REGISTRY.counter("shadow_trades_total")
blocked_orders_total = _REGISTRY.counter("blocked_orders_total")
gate_rejections_total = _REGISTRY.counter("gate_rejections_total")
qualification_age_days = _REGISTRY.gauge("qualification_age_days")

# Data provenance & sleeve telemetry metrics (ADR-039)
pit_provenance_rejections = _REGISTRY.counter("data.pit_provenance_rejections")
# 1.0 valid, 0.0 invalid/missing
data_pit_digest_valid = _REGISTRY.gauge("data.pit_digest_valid")
sleeve_telemetry_failures = _REGISTRY.counter("sleeve.telemetry_failures")

# Scheduler session & idempotency metrics (ADR-040)
scheduler_cycle_skips = _REGISTRY.counter("scheduler.cycle_skips")
scheduler_cycle_duplicates = _REGISTRY.counter("scheduler.cycle_duplicates")
scheduler_cycle_executions = _REGISTRY.counter("scheduler.cycle_executions")

# Dashboard telemetry & authority metrics (ADR-041)
dashboard_requests_total = _REGISTRY.counter("dashboard.requests_total")
dashboard_telemetry_errors = _REGISTRY.counter("dashboard.telemetry_errors")
dashboard_blocked_control_attempts = _REGISTRY.counter(
    "dashboard.blocked_control_attempts"
)

# Daily alpha research, EOD debate, and strategy grading metrics (ADR-043)
trial_ledger_admitted = _REGISTRY.counter("research.trial_ledger.admitted")
trial_ledger_rejected = _REGISTRY.counter("research.trial_ledger.rejected")
eod_debate_runs = _REGISTRY.counter("eod_debate.runs")
strategy_grader_grades = _REGISTRY.counter("strategy_grader.grades")

# Out-of-process observability delivery metrics
alerts_dispatched = _REGISTRY.counter("operations.alerts_dispatched")
alert_delivery_failures = _REGISTRY.counter("operations.alert_delivery_failures")
export_snapshot_failures = _REGISTRY.counter("operations.export_snapshot_failures")

