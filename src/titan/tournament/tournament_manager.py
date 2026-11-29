"""TITAN Multi-Asset Tournament Manager.

Orchestrates read-only tournament scoreboard telemetry across 3 sleeves:
1. Sleeve A ($60k / 60%): Equity Factor Swing (PEAD + Quality L/S)
2. Sleeve B ($25k / 25%): 24/7 Crypto Trend Following (BTC/ETH/SOL)
3. Sleeve C ($15k / 15%): Defined-Risk Options Systematic Spreads (SPY/QQQ)
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, Mapping, Optional

import pandas as pd

from titan.tournament.crypto_sleeve import CryptoSleeveEngine, DEFAULT_CRYPTO_CAPITAL
from titan.tournament.options_sleeve import OptionsSleeveEngine, DEFAULT_OPTIONS_CAPITAL


@dataclass
class SleeveTelemetry:
    name: str
    target_capital_usd: float
    current_value_usd: Optional[float]
    unrealized_pnl_usd: Optional[float]
    cumulative_fees_usd: Optional[float]
    active_orders_count: Optional[int]
    open_positions_count: Optional[int]
    status: str = "UNAVAILABLE"
    failure_reason: str = ""


class TournamentManager:
    """Central coordination hub for truthful multi-asset sleeve telemetry."""

    def __init__(
        self,
        total_account_capital: float = 100000.0,
        equity_budget: float = 60000.0,
        crypto_budget: float = DEFAULT_CRYPTO_CAPITAL,
        options_budget: float = DEFAULT_OPTIONS_CAPITAL,
    ):
        self.total_account_capital = total_account_capital
        self.equity_budget = equity_budget
        self.crypto_engine = CryptoSleeveEngine(allocated_capital_usd=crypto_budget)
        self.options_engine = OptionsSleeveEngine(allocated_capital_usd=options_budget)

    def evaluate_tournament(
        self,
        account_equity: float,
        equity_summary: Optional[Dict[str, Any]] = None,
        crypto_prices: Optional[Mapping[str, pd.Series]] = None,
        crypto_positions: Optional[Mapping[str, float]] = None,
        options_positions: Optional[Mapping[str, Any]] = None,
        current_market_prices: Optional[Mapping[str, float]] = None,
        *,
        crypto_timeframe: str = "4h",
        crypto_provider_error: Optional[str] = None,
        option_chain: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Generates unified scoreboard telemetry strictly from authoritative inputs."""
        now_utc = datetime.now(timezone.utc).isoformat()
        prices = current_market_prices or {}

        # 1. Sleeve A: Equities
        if equity_summary is None:
            eq_telemetry = SleeveTelemetry(
                name="Sleeve A: US Equities (PEAD + Quality L/S)",
                target_capital_usd=self.equity_budget,
                current_value_usd=None,
                unrealized_pnl_usd=None,
                cumulative_fees_usd=None,
                active_orders_count=None,
                open_positions_count=None,
                status="UNAVAILABLE",
                failure_reason="EQUITIES_TELEMETRY_UNAVAILABLE",
            )
        else:
            eq_telemetry = SleeveTelemetry(
                name="Sleeve A: US Equities (PEAD + Quality L/S)",
                target_capital_usd=self.equity_budget,
                current_value_usd=(
                    float(equity_summary["total_equity"])
                    if equity_summary.get("total_equity") is not None
                    else None
                ),
                unrealized_pnl_usd=(
                    float(equity_summary["unrealized_pnl"])
                    if equity_summary.get("unrealized_pnl") is not None
                    else None
                ),
                cumulative_fees_usd=(
                    float(equity_summary["total_fees"])
                    if equity_summary.get("total_fees") is not None
                    else None
                ),
                active_orders_count=(
                    int(equity_summary["orders_count"])
                    if equity_summary.get("orders_count") is not None
                    else None
                ),
                open_positions_count=(
                    int(equity_summary["positions_count"])
                    if equity_summary.get("positions_count") is not None
                    else None
                ),
                status=str(equity_summary.get("status") or "UNAVAILABLE"),
                failure_reason=str(equity_summary.get("failure_reason", "")),
            )

        # 2. Sleeve B: 24/7 Crypto (candidate telemetry never counts as working orders)
        crypto_res = self.crypto_engine.evaluate_sleeve(
            prices_map=crypto_prices or {},
            current_positions=crypto_positions or {},
            total_account_equity=account_equity,
            timeframe=crypto_timeframe,
            provider_error=crypto_provider_error,
        )
        crypto_telemetry = SleeveTelemetry(
            name="Sleeve B: 24/7 Crypto Trend (BTC/ETH/SOL)",
            target_capital_usd=self.crypto_engine.allocated_capital_usd,
            current_value_usd=None,
            unrealized_pnl_usd=None,
            cumulative_fees_usd=None,
            active_orders_count=None,
            open_positions_count=len(crypto_positions) if crypto_positions is not None else None,
            status=str(crypto_res.get("status", "UNAVAILABLE")),
            failure_reason=str(crypto_res.get("failure_reason", "")),
        )

        # 3. Sleeve C: Defined-Risk Options (candidate spread never counts as working orders)
        options_res = self.options_engine.evaluate_sleeve(
            current_prices=prices,
            current_options_positions=options_positions or {},
            total_account_equity=account_equity,
            option_chain=option_chain,
        )
        options_telemetry = SleeveTelemetry(
            name="Sleeve C: Defined-Risk Options (SPY Spreads)",
            target_capital_usd=self.options_engine.allocated_capital_usd,
            current_value_usd=None,
            unrealized_pnl_usd=None,
            cumulative_fees_usd=None,
            active_orders_count=None,
            open_positions_count=len(options_positions) if options_positions is not None else None,
            status=str(options_res.get("status", "UNAVAILABLE")),
            failure_reason=str(options_res.get("failure_reason", "")),
        )

        return {
            "timestamp_utc": now_utc,
            "total_account_equity": account_equity,
            "sleeves": {
                "equities": eq_telemetry,
                "crypto": crypto_telemetry,
                "options": options_telemetry,
            },
            "crypto_eval": crypto_res,
            "options_eval": options_res,
        }
