"""Tests for deterministic strategy grading."""

from __future__ import annotations

from dataclasses import FrozenInstanceError

import pytest

from titan.operations._metrics_integration import get_registry, strategy_grader_grades
from titan.research.strategy_grader import StrategyGrade, StrategyMetrics, grade_strategy

_VALID_GRADES = frozenset({"KEEP", "WATCH", "RETIRE", "PROMOTE_CANDIDATE"})


def test_retires_strategy_breaching_drawdown_or_negative_sharpe_after_soak() -> None:
    bad_dd = StrategyMetrics(
        "CM-001",
        days_observed=5,
        trade_count=12,
        net_sharpe=0.5,
        max_drawdown=0.12,
        avg_slippage_bps=1.0,
    )
    res_dd = grade_strategy(bad_dd)
    assert isinstance(res_dd, StrategyGrade)
    assert res_dd.grade == "RETIRE"
    assert res_dd.grade in _VALID_GRADES
    assert res_dd.reasons

    bad_sharpe = StrategyMetrics(
        "CM-002",
        days_observed=15,
        trade_count=20,
        net_sharpe=-0.2,
        max_drawdown=0.04,
        avg_slippage_bps=1.0,
    )
    res_sharpe = grade_strategy(bad_sharpe)
    assert res_sharpe.grade == "RETIRE"
    assert res_sharpe.reasons


def test_keeps_early_soak_and_marks_strong_soak_as_promote_candidate() -> None:
    early = StrategyMetrics(
        "CM-003",
        days_observed=4,
        trade_count=5,
        net_sharpe=0.1,
        max_drawdown=0.02,
        avg_slippage_bps=1.2,
    )
    assert grade_strategy(early).grade == "WATCH"

    steady = StrategyMetrics(
        "CM-004",
        days_observed=10,
        trade_count=12,
        net_sharpe=0.8,
        max_drawdown=0.04,
        avg_slippage_bps=1.5,
    )
    assert grade_strategy(steady).grade == "KEEP"

    winner = StrategyMetrics(
        "CM-005",
        days_observed=20,
        trade_count=30,
        net_sharpe=1.4,
        max_drawdown=0.03,
        avg_slippage_bps=1.0,
    )
    assert grade_strategy(winner).grade == "PROMOTE_CANDIDATE"


def test_threshold_boundaries_and_precedence() -> None:
    # Drawdown exactly at 10% is within bound; > 10% retires.
    at_dd_limit = StrategyMetrics(
        "CM-010",
        days_observed=10,
        trade_count=15,
        net_sharpe=0.6,
        max_drawdown=0.10,
        avg_slippage_bps=1.0,
    )
    assert grade_strategy(at_dd_limit).grade == "KEEP"

    # Negative Sharpe before 10 days stays in WATCH rather than immediate RETIRE.
    early_neg = StrategyMetrics(
        "CM-011",
        days_observed=9,
        trade_count=10,
        net_sharpe=-0.2,
        max_drawdown=0.03,
        avg_slippage_bps=1.0,
    )
    assert grade_strategy(early_neg).grade == "WATCH"

    # Exact promote candidate boundary.
    promote_edge = StrategyMetrics(
        "CM-012",
        days_observed=20,
        trade_count=20,
        net_sharpe=1.20,
        max_drawdown=0.06,
        avg_slippage_bps=3.00,
    )
    assert grade_strategy(promote_edge).grade == "PROMOTE_CANDIDATE"

    # Insufficient trade count falls back to KEEP, not PROMOTE_CANDIDATE.
    low_trades = StrategyMetrics(
        "CM-013",
        days_observed=20,
        trade_count=19,
        net_sharpe=1.5,
        max_drawdown=0.03,
        avg_slippage_bps=0.5,
    )
    assert grade_strategy(low_trades).grade == "KEEP"

    # Drawdown above 6% but <= 10% keeps instead of promoting.
    mid_dd = StrategyMetrics(
        "CM-014",
        days_observed=25,
        trade_count=30,
        net_sharpe=1.6,
        max_drawdown=0.07,
        avg_slippage_bps=0.5,
    )
    assert grade_strategy(mid_dd).grade == "KEEP"

    # Exact KEEP threshold (7d, 0.50 Sharpe) vs 6d WATCH.
    keep_edge = StrategyMetrics(
        "CM-015",
        days_observed=7,
        trade_count=5,
        net_sharpe=0.50,
        max_drawdown=0.02,
        avg_slippage_bps=0.5,
    )
    assert grade_strategy(keep_edge).grade == "KEEP"
    watch_edge = StrategyMetrics(
        "CM-016",
        days_observed=6,
        trade_count=5,
        net_sharpe=0.50,
        max_drawdown=0.02,
        avg_slippage_bps=0.5,
    )
    assert grade_strategy(watch_edge).grade == "WATCH"


def test_slippage_drift_blocks_promotion_and_retires_above_stressed_ceiling() -> None:
    drift_blocks = StrategyMetrics(
        "CM-SLIP-1",
        days_observed=25,
        trade_count=30,
        net_sharpe=1.50,
        max_drawdown=0.03,
        avg_slippage_bps=3.01,
    )
    res_watch = grade_strategy(drift_blocks)
    assert res_watch.grade == "WATCH"
    assert res_watch.reasons == ("slippage drift > 3.00 bps blocks promotion",)

    at_stressed_edge = StrategyMetrics(
        "CM-SLIP-2",
        days_observed=25,
        trade_count=30,
        net_sharpe=1.50,
        max_drawdown=0.03,
        avg_slippage_bps=4.50,
    )
    assert grade_strategy(at_stressed_edge).grade == "WATCH"

    above_stressed = StrategyMetrics(
        "CM-SLIP-3",
        days_observed=25,
        trade_count=30,
        net_sharpe=1.80,
        max_drawdown=0.02,
        avg_slippage_bps=4.51,
    )
    res_retire = grade_strategy(above_stressed)
    assert res_retire.grade == "RETIRE"
    assert res_retire.reasons == ("avg_slippage_bps > 4.50 bps stressed ceiling",)


@pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), float("-inf")])
def test_rejects_non_finite_metrics(bad_value: float) -> None:
    with pytest.raises(ValueError, match="net_sharpe"):
        grade_strategy(
            StrategyMetrics(
                "CM-NAN-1",
                days_observed=25,
                trade_count=30,
                net_sharpe=bad_value,
                max_drawdown=0.02,
                avg_slippage_bps=1.0,
            )
        )

    with pytest.raises(ValueError, match="max_drawdown"):
        grade_strategy(
            StrategyMetrics(
                "CM-NAN-2",
                days_observed=25,
                trade_count=30,
                net_sharpe=1.5,
                max_drawdown=bad_value,
                avg_slippage_bps=1.0,
            )
        )

    with pytest.raises(ValueError, match="avg_slippage_bps"):
        grade_strategy(
            StrategyMetrics(
                "CM-NAN-3",
                days_observed=25,
                trade_count=30,
                net_sharpe=1.5,
                max_drawdown=0.02,
                avg_slippage_bps=bad_value,
            )
        )


def test_rejects_invalid_domain_inputs_normalizes_id_and_emits_metric() -> None:
    with pytest.raises(ValueError, match="strategy_id"):
        grade_strategy(
            StrategyMetrics(
                "   ",
                days_observed=10,
                trade_count=10,
                net_sharpe=1.0,
                max_drawdown=0.02,
                avg_slippage_bps=1.0,
            )
        )

    with pytest.raises(ValueError, match="days_observed"):
        grade_strategy(
            StrategyMetrics(
                "CM-020",
                days_observed=-1,
                trade_count=10,
                net_sharpe=1.0,
                max_drawdown=0.02,
                avg_slippage_bps=1.0,
            )
        )

    with pytest.raises(ValueError, match="trade_count"):
        grade_strategy(
            StrategyMetrics(
                "CM-021",
                days_observed=10,
                trade_count=-1,
                net_sharpe=1.0,
                max_drawdown=0.02,
                avg_slippage_bps=1.0,
            )
        )

    with pytest.raises(ValueError, match="max_drawdown"):
        grade_strategy(
            StrategyMetrics(
                "CM-022",
                days_observed=10,
                trade_count=10,
                net_sharpe=1.0,
                max_drawdown=-0.01,
                avg_slippage_bps=1.0,
            )
        )

    with pytest.raises(ValueError, match="avg_slippage_bps"):
        grade_strategy(
            StrategyMetrics(
                "CM-022B",
                days_observed=10,
                trade_count=10,
                net_sharpe=1.0,
                max_drawdown=0.02,
                avg_slippage_bps=-0.01,
            )
        )

    with pytest.raises(ValueError, match="net_sharpe"):
        grade_strategy(
            StrategyMetrics(
                "CM-023",
                days_observed=10,
                trade_count=10,
                net_sharpe=True,  # type: ignore[arg-type]
                max_drawdown=0.02,
                avg_slippage_bps=1.0,
            )
        )

    before = strategy_grader_grades.value
    metrics = StrategyMetrics(
        "  CM-024  ",
        days_observed=10,
        trade_count=12,
        net_sharpe=0.8,
        max_drawdown=0.04,
        avg_slippage_bps=1.5,
    )
    grade = grade_strategy(metrics)
    assert grade.strategy_id == "CM-024"
    assert strategy_grader_grades.value == before + 1.0
    assert any(
        mv.name == "strategy_grader.grades" and mv.tags == {"grade": "KEEP"}
        for mv in get_registry().snapshot_metrics()
    )
    with pytest.raises(FrozenInstanceError):
        grade.grade = "RETIRE"  # type: ignore[misc]
