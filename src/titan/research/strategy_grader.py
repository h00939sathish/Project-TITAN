"""Deterministic strategy grading for shadow and paper soak evaluation."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Literal

from titan.backtest.alpaca_equity_costs import AlpacaEquityCostModel
from titan.operations._metrics_integration import strategy_grader_grades

GradeLabel = Literal["KEEP", "WATCH", "RETIRE", "PROMOTE_CANDIDATE"]

_BASELINE_COST = AlpacaEquityCostModel.standard_retail()
_STRESSED_COST = AlpacaEquityCostModel.stressed_adverse()
BASELINE_SLIPPAGE_BPS = float(
    _BASELINE_COST.half_spread_bps + _BASELINE_COST.slippage_bps
)
PROMOTE_MAX_SLIPPAGE_BPS = 2.0 * BASELINE_SLIPPAGE_BPS
RETIRE_MAX_SLIPPAGE_BPS = float(
    _STRESSED_COST.half_spread_bps + _STRESSED_COST.slippage_bps
)


@dataclass(frozen=True)
class StrategyMetrics:
    """Observed shadow or paper soak metrics for a single strategy."""

    strategy_id: str
    days_observed: int
    trade_count: int
    net_sharpe: float
    max_drawdown: float
    avg_slippage_bps: float


@dataclass(frozen=True)
class StrategyGrade:
    """Deterministic advisory grade emitted by ``grade_strategy``."""

    strategy_id: str
    grade: GradeLabel
    reasons: tuple[str, ...]


def _require_finite_number(value: object, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(
            f"{field_name} must be a finite number, not {type(value).__name__}"
        )
    numeric = float(value)
    if not math.isfinite(numeric):
        raise ValueError(f"{field_name} must be finite, got {value!r}")
    return numeric


def _require_non_negative_int(value: object, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(
            f"{field_name} must be a non-negative integer, not {type(value).__name__}"
        )
    if value < 0:
        raise ValueError(f"{field_name} must be >= 0, got {value}")
    return value


def _classify_grade(
    strategy_id: str,
    days_observed: int,
    trade_count: int,
    net_sharpe: float,
    max_drawdown: float,
    avg_slippage_bps: float,
) -> StrategyGrade:
    if max_drawdown > 0.10:
        return StrategyGrade(strategy_id, "RETIRE", ("max_drawdown > 10%",))
    if avg_slippage_bps > RETIRE_MAX_SLIPPAGE_BPS:
        return StrategyGrade(
            strategy_id,
            "RETIRE",
            ("avg_slippage_bps > 4.50 bps stressed ceiling",),
        )
    if days_observed >= 10 and net_sharpe < 0.0:
        return StrategyGrade(
            strategy_id, "RETIRE", ("negative net_sharpe after 10d",)
        )
    if (
        days_observed >= 20
        and trade_count >= 20
        and net_sharpe >= 1.20
        and max_drawdown <= 0.06
    ):
        if avg_slippage_bps <= PROMOTE_MAX_SLIPPAGE_BPS:
            return StrategyGrade(
                strategy_id,
                "PROMOTE_CANDIDATE",
                ("20d soak & Sharpe >= 1.20 met",),
            )
        return StrategyGrade(
            strategy_id,
            "WATCH",
            ("slippage drift > 3.00 bps blocks promotion",),
        )
    if days_observed >= 7 and net_sharpe >= 0.50:
        return StrategyGrade(
            strategy_id,
            "KEEP",
            ("positive net_sharpe within drawdown bound",),
        )
    return StrategyGrade(strategy_id, "WATCH", ("accumulating soak evidence",))


def grade_strategy(metrics: StrategyMetrics) -> StrategyGrade:
    """Score a strategy deterministically; never issues promotion certificates."""
    if not isinstance(metrics.strategy_id, str) or not metrics.strategy_id.strip():
        raise ValueError("strategy_id must be a non-empty string")
    strategy_id = metrics.strategy_id.strip()

    days_observed = _require_non_negative_int(metrics.days_observed, "days_observed")
    trade_count = _require_non_negative_int(metrics.trade_count, "trade_count")
    net_sharpe = _require_finite_number(metrics.net_sharpe, "net_sharpe")
    max_drawdown = _require_finite_number(metrics.max_drawdown, "max_drawdown")
    avg_slippage_bps = _require_finite_number(
        metrics.avg_slippage_bps, "avg_slippage_bps"
    )

    if max_drawdown < 0.0:
        raise ValueError(f"max_drawdown must be >= 0, got {max_drawdown!r}")
    if avg_slippage_bps < 0.0:
        raise ValueError(
            f"avg_slippage_bps must be >= 0, got {avg_slippage_bps!r}"
        )

    result = _classify_grade(
        strategy_id=strategy_id,
        days_observed=days_observed,
        trade_count=trade_count,
        net_sharpe=net_sharpe,
        max_drawdown=max_drawdown,
        avg_slippage_bps=avg_slippage_bps,
    )
    strategy_grader_grades.inc(tags={"grade": result.grade})
    return result
