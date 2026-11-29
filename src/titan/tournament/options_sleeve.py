"""Sleeve C: Defined-Risk Systematic Options Engine for Project TITAN Tournament.

Disabled by default until verified live option chains (expiration, bid/ask quotes,
and underlying marks) are supplied. Never fabricates prices, credits, or expirations.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date
from typing import Any, Dict, Mapping, Optional

from titan.operations._metrics_integration import sleeve_telemetry_failures


DEFAULT_OPTIONS_CAPITAL = 15000.0
ALPACA_OPTION_CONTRACT_FEE = 0.65


@dataclass(frozen=True)
class OptionSpreadIntent:
    underlying: str
    strategy_type: str        # "BULL_PUT_SPREAD", "BEAR_CALL_SPREAD", "IRON_CONDOR"
    short_strike: float
    long_strike: float
    expiration_date: str
    target_credit_usd: float
    max_loss_usd: float
    contracts: int
    contract_fees_usd: float
    short_contract_symbol: str
    long_contract_symbol: str


class OptionsSleeveEngine:
    """Manages defined-risk systematic option spreads on SPY / QQQ."""

    def __init__(
        self,
        allocated_capital_usd: float = DEFAULT_OPTIONS_CAPITAL,
        max_collateral_per_trade: float = 750.0,
        target_delta: float = 0.18,
        min_dte: int = 14,
        max_dte: int = 35,
        enabled: bool = False,
    ):
        self.allocated_capital_usd = allocated_capital_usd
        self.max_collateral_per_trade = max_collateral_per_trade
        self.target_delta = target_delta
        self.min_dte = min_dte
        self.max_dte = max_dte
        self.enabled = enabled

    def construct_bull_put_spread(
        self,
        underlying_price: float,
        underlying_symbol: str = "SPY",
        spread_width: float = 5.0,
        expiration_date: str = "",
        *,
        short_put_bid: Optional[float] = None,
        long_put_ask: Optional[float] = None,
    ) -> OptionSpreadIntent:
        """Constructs a bull put credit spread from verified market quotes."""
        if not isinstance(expiration_date, str) or not expiration_date.strip():
            raise ValueError("expiration_date must be a non-empty string")
        expiry = expiration_date.strip()
        date.fromisoformat(expiry)
        if not math.isfinite(underlying_price) or underlying_price <= 0:
            raise ValueError("underlying_price must be positive and finite")
        if not math.isfinite(spread_width) or spread_width <= 0:
            raise ValueError("spread_width must be positive and finite")
        if short_put_bid is None or not math.isfinite(short_put_bid) or short_put_bid <= 0:
            raise ValueError("short_put_bid must be a positive finite quote")
        if long_put_ask is None or not math.isfinite(long_put_ask) or long_put_ask < 0:
            raise ValueError("long_put_ask must be a non-negative finite quote")
        if short_put_bid <= long_put_ask:
            raise ValueError("short_put_bid must exceed long_put_ask")

        est_credit_per_share = float(short_put_bid) - float(long_put_ask)
        if est_credit_per_share >= spread_width:
            raise ValueError("net credit per share must be less than spread_width")

        short_strike = round(underlying_price * (1.0 - 0.035), 0)
        long_strike = short_strike - spread_width

        total_credit_per_contract = est_credit_per_share * 100.0
        max_loss_per_contract = (spread_width - est_credit_per_share) * 100.0

        contracts = max(1, int(self.max_collateral_per_trade / max_loss_per_contract))
        total_max_loss = max_loss_per_contract * contracts
        total_credit = total_credit_per_contract * contracts
        fees = ALPACA_OPTION_CONTRACT_FEE * 2 * contracts

        return OptionSpreadIntent(
            underlying=underlying_symbol,
            strategy_type="BULL_PUT_SPREAD",
            short_strike=short_strike,
            long_strike=long_strike,
            expiration_date=expiry,
            target_credit_usd=round(total_credit, 2),
            max_loss_usd=round(total_max_loss, 2),
            contracts=contracts,
            contract_fees_usd=round(fees, 2),
            short_contract_symbol=f"{underlying_symbol}_{expiry}_P{int(short_strike)}",
            long_contract_symbol=f"{underlying_symbol}_{expiry}_P{int(long_strike)}",
        )

    def evaluate_sleeve(
        self,
        current_prices: Mapping[str, float],
        current_options_positions: Mapping[str, Any],
        total_account_equity: float,
        *,
        option_chain: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Evaluates option opportunities fail-closed against live option-chain quotes."""
        spy_price = current_prices.get("SPY")

        if not self.enabled:
            return {
                "sleeve_name": "options_defined_risk",
                "sleeve_budget_usd": 0.0,
                "status": "DISABLED",
                "failure_reason": "OPTIONS_SLEEVE_DISABLED",
                "underlying_price": spy_price,
                "active_positions_count": len(current_options_positions),
                "candidate_spread": None,
            }

        required_keys = ("expiration_date", "underlying_price", "short_put_bid", "long_put_ask")
        if option_chain is None or not all(k in option_chain for k in required_keys):
            sleeve_telemetry_failures.inc(
                tags={"sleeve": "options", "reason_code": "OPTIONS_CHAIN_MISSING"}
            )
            return {
                "sleeve_name": "options_defined_risk",
                "sleeve_budget_usd": 0.0,
                "status": "UNAVAILABLE",
                "failure_reason": "OPTIONS_CHAIN_MISSING",
                "underlying_price": spy_price,
                "active_positions_count": len(current_options_positions),
                "candidate_spread": None,
            }

        try:
            chain_underlying = float(option_chain["underlying_price"])
            spread = self.construct_bull_put_spread(
                underlying_price=chain_underlying,
                underlying_symbol=str(option_chain.get("underlying_symbol", "SPY")),
                spread_width=float(option_chain.get("spread_width", 5.0)),
                expiration_date=str(option_chain["expiration_date"]),
                short_put_bid=float(option_chain["short_put_bid"]),
                long_put_ask=float(option_chain["long_put_ask"]),
            )
        except (TypeError, ValueError):
            sleeve_telemetry_failures.inc(
                tags={"sleeve": "options", "reason_code": "OPTIONS_CHAIN_MISSING"}
            )
            return {
                "sleeve_name": "options_defined_risk",
                "sleeve_budget_usd": 0.0,
                "status": "UNAVAILABLE",
                "failure_reason": "OPTIONS_CHAIN_MISSING",
                "underlying_price": spy_price,
                "active_positions_count": len(current_options_positions),
                "candidate_spread": None,
            }

        sleeve_budget = min(self.allocated_capital_usd, total_account_equity * 0.20)
        return {
            "sleeve_name": "options_defined_risk",
            "sleeve_budget_usd": sleeve_budget,
            "status": "SHADOW_ONLY",
            "failure_reason": "",
            "underlying_price": chain_underlying,
            "active_positions_count": len(current_options_positions),
            "candidate_spread": spread,
        }
