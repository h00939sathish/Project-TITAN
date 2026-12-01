"""Deterministic strategy grading for shadow and paper soak evaluation."""

from __future__ import annotations

import math
from dataclasses import dataclass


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
    grade: str  # KEEP | WATCH | RETIRE | PROMOTE_CANDIDATE
    reasons: tuple[str, ...]


def _require_finite_number(value: object, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a finite number, not {type(value).__name__}")
    numeric = float(value)
    if not math.isfinite(numeric):
        raise ValueError(f"{field_name} must be finite, got {value!r}")
    return numeric


def _require_non_negative_int(value: object, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field_name} must be a non-negative integer, not {type(value).__name__}")
    if value < 0:
        raise ValueError(f"{field_name} must be >= 0, got {value}")
    return value


def grade_strategy(metrics: StrategyMetrics) -> StrategyGrade:
    """Score a strategy deterministically; never issues promotion certificates."""
    if not isinstance(metrics.strategy_id, str) or not metrics.strategy_id.strip():
        raise ValueError("strategy_id must be a non-empty string")

    days_observed = _require_non_negative_int(metrics.days_observed, "days_observed")
    trade_count = _require_non_negative_int(metrics.trade_count, "trade_count")
    net_sharpe = _require_finite_number(metrics.net_sharpe, "net_sharpe")
    max_drawdown = _require_finite_number(metrics.max_drawdown, "max_drawdown")
    _require_finite_number(metrics.avg_slippage_bps, "avg_slippage_bps")

    if max_drawdown < 0.0:
        raise ValueError(f"max_drawdown must be >= 0, got {max_drawdown!r}")

    if max_drawdown > 0.10:
        return StrategyGrade(metrics.strategy_id, "RETIRE", ("max_drawdown > 10%",))
    if days_observed >= 10 and net_sharpe < 0.0:
        return StrategyGrade(metrics.strategy_id, "RETIRE", ("negative net_sharpe after 10d",))
    if (
        days_observed >= 20
        and trade_count >= 20
        and net_sharpe >= 1.20
        and max_drawdown <= 0.06
    ):
        return StrategyGrade(metrics.strategy_id, "PROMOTE_CANDIDATE", ("20d soak & Sharpe >= 1.20 met",))
    if days_observed >= 7 and net_sharpe >= 0.50:
        return StrategyGrade(metrics.strategy_id, "KEEP", ("positive net_sharpe within drawdown bound",))
    return StrategyGrade(metrics.strategy_id, "WATCH", ("accumulating soak evidence",))
