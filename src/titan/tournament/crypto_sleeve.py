"""Sleeve B: 24/7 Alpaca Crypto Trend Engine for Project TITAN Tournament.

Evaluates trend-following signals on crypto assets (BTC/USD, ETH/USD, SOL/USD)
using 4-hour bars, accounting for Alpaca's 15-25 bps taker fee structure.
Remains disabled by default under ADR-029 / ADR-032 until a distinct hypothesis
and promotion certificate are accepted.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional

import pandas as pd

from titan.backtest.crypto_costs import CryptoCostModel
from titan.operations._metrics_integration import sleeve_telemetry_failures

_ALPACA_CRYPTO_TAKER_RATE = float(CryptoCostModel.alpaca_crypto_tier1().spot_taker)


DEFAULT_CRYPTO_CAPITAL = 25000.0
CRYPTO_SYMBOLS = ("BTC/USD", "ETH/USD", "SOL/USD")


@dataclass(frozen=True)
class CryptoSignal:
    symbol: str
    target_weight: float  # e.g. +0.33 for long, 0.0 for cash/neutral
    current_price: float
    trend_state: str     # "BULLISH_TREND", "BEARISH_TREND", "NEUTRAL"
    fast_ema: float
    slow_ema: float


class CryptoSleeveEngine:
    """Computes trend signals and target weights for the 24/7 Crypto Sleeve."""

    def __init__(
        self,
        allocated_capital_usd: float = DEFAULT_CRYPTO_CAPITAL,
        fast_window: int = 12,  # 12 bars (e.g., 48 hours on 4h bars)
        slow_window: int = 48,  # 48 bars (e.g., 8 days on 4h bars)
        max_symbols: int = 3,
        enabled: bool = False,
        declared_timeframe: str = "4h",
    ):
        self.allocated_capital_usd = allocated_capital_usd
        self.fast_window = fast_window
        self.slow_window = slow_window
        self.max_symbols = max_symbols
        self.enabled = enabled
        self.declared_timeframe = declared_timeframe

    def compute_signal(self, symbol: str, prices: pd.Series) -> CryptoSignal:
        """Computes trend state and target weight for a single crypto asset."""
        if len(prices) < self.slow_window + 5:
            current_px = float(prices.iloc[-1]) if len(prices) > 0 else 0.0
            if not math.isfinite(current_px) or current_px <= 0:
                current_px = 0.0
            return CryptoSignal(
                symbol=symbol,
                target_weight=0.0,
                current_price=current_px,
                trend_state="NEUTRAL",
                fast_ema=0.0,
                slow_ema=0.0,
            )

        fast_ema = float(prices.ewm(span=self.fast_window, adjust=False).mean().iloc[-1])
        slow_ema = float(prices.ewm(span=self.slow_window, adjust=False).mean().iloc[-1])
        current_px = float(prices.iloc[-1])

        if not (math.isfinite(current_px) and current_px > 0 and math.isfinite(fast_ema) and math.isfinite(slow_ema)):
            return CryptoSignal(
                symbol=symbol,
                target_weight=0.0,
                current_price=0.0,
                trend_state="NEUTRAL",
                fast_ema=0.0,
                slow_ema=0.0,
            )

        # Trend rule: Fast EMA > Slow EMA and Price > Slow EMA
        if fast_ema > slow_ema and current_px > slow_ema:
            trend_state = "BULLISH_TREND"
            target_weight = 1.0 / float(self.max_symbols)
        else:
            trend_state = "BEARISH_TREND"
            target_weight = 0.0

        return CryptoSignal(
            symbol=symbol,
            target_weight=target_weight,
            current_price=current_px,
            trend_state=trend_state,
            fast_ema=fast_ema,
            slow_ema=slow_ema,
        )

    def evaluate_sleeve(
        self,
        prices_map: Mapping[str, pd.Series],
        current_positions: Mapping[str, float],
        total_account_equity: float,
        *,
        timeframe: str = "4h",
        series_timeframes: Optional[Mapping[str, str]] = None,
        provider_error: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Evaluates target crypto assets fail-closed and generates candidate deltas."""
        if provider_error:
            sleeve_telemetry_failures.inc(
                tags={"sleeve": "crypto", "reason_code": "CRYPTO_PROVIDER_ERROR"}
            )
            return {
                "sleeve_name": "crypto_24_7",
                "sleeve_budget_usd": 0.0,
                "status": "UNAVAILABLE",
                "failure_reason": f"CRYPTO_PROVIDER_ERROR: {provider_error}",
                "signals": {},
                "target_weights": {},
                "delta_orders": [],
            }

        if not self.enabled:
            return {
                "sleeve_name": "crypto_24_7",
                "sleeve_budget_usd": 0.0,
                "status": "DISABLED",
                "failure_reason": "CRYPTO_SLEEVE_DISABLED",
                "signals": {},
                "target_weights": {},
                "delta_orders": [],
            }

        signals: Dict[str, CryptoSignal] = {}
        target_weights: Dict[str, float] = {}
        delta_orders: List[Dict[str, Any]] = []
        failure_reasons: List[str] = []
        usable_symbols = 0

        sleeve_budget = min(self.allocated_capital_usd, total_account_equity * 0.30)

        for sym in CRYPTO_SYMBOLS:
            sym_tf = (series_timeframes or {}).get(sym, timeframe)
            if sym_tf != self.declared_timeframe:
                sleeve_telemetry_failures.inc(
                    tags={"sleeve": "crypto", "reason_code": "CRYPTO_TIMEFRAME_MISMATCH"}
                )
                failure_reasons.append(
                    f"CRYPTO_TIMEFRAME_MISMATCH: {sym} timeframe {sym_tf!r} != {self.declared_timeframe!r}"
                )
                signals[sym] = CryptoSignal(
                    symbol=sym,
                    target_weight=0.0,
                    current_price=0.0,
                    trend_state="NEUTRAL",
                    fast_ema=0.0,
                    slow_ema=0.0,
                )
                target_weights[sym] = 0.0
                continue

            series = prices_map.get(sym)
            if series is None or len(series) < self.slow_window + 5:
                sleeve_telemetry_failures.inc(
                    tags={"sleeve": "crypto", "reason_code": "CRYPTO_INSUFFICIENT_BARS"}
                )
                failure_reasons.append(
                    f"CRYPTO_INSUFFICIENT_BARS: {sym} requires >= {self.slow_window + 5} bars"
                )
                signals[sym] = CryptoSignal(
                    symbol=sym,
                    target_weight=0.0,
                    current_price=0.0,
                    trend_state="NEUTRAL",
                    fast_ema=0.0,
                    slow_ema=0.0,
                )
                target_weights[sym] = 0.0
                continue

            last_px = float(series.iloc[-1])
            if not math.isfinite(last_px) or last_px <= 0:
                sleeve_telemetry_failures.inc(
                    tags={"sleeve": "crypto", "reason_code": "CRYPTO_INSUFFICIENT_BARS"}
                )
                failure_reasons.append(f"CRYPTO_INSUFFICIENT_BARS: {sym} invalid latest price")
                signals[sym] = CryptoSignal(
                    symbol=sym,
                    target_weight=0.0,
                    current_price=0.0,
                    trend_state="NEUTRAL",
                    fast_ema=0.0,
                    slow_ema=0.0,
                )
                target_weights[sym] = 0.0
                continue

            sig = self.compute_signal(sym, series)
            signals[sym] = sig
            target_weights[sym] = sig.target_weight
            usable_symbols += 1

            px = sig.current_price
            target_dollar = sleeve_budget * sig.target_weight
            target_qty = target_dollar / px
            current_qty = float(current_positions.get(sym, 0.0))
            delta_qty = target_qty - current_qty

            delta_notional = abs(delta_qty) * px
            if delta_notional >= 50.0:
                side = "buy" if delta_qty > 0 else "sell"
                delta_orders.append({
                    "symbol": sym,
                    "side": side,
                    "qty": round(abs(delta_qty), 5),
                    "price": px,
                    "notional_usd": round(delta_notional, 2),
                    "estimated_fee_usd": round(delta_notional * _ALPACA_CRYPTO_TAKER_RATE, 4),
                })

        if usable_symbols == 0:
            return {
                "sleeve_name": "crypto_24_7",
                "sleeve_budget_usd": 0.0,
                "status": "UNAVAILABLE",
                "failure_reason": "; ".join(failure_reasons) if failure_reasons else "CRYPTO_INSUFFICIENT_BARS",
                "signals": signals,
                "target_weights": target_weights,
                "delta_orders": [],
            }

        return {
            "sleeve_name": "crypto_24_7",
            "sleeve_budget_usd": sleeve_budget,
            "status": "SHADOW_ONLY",
            "failure_reason": "; ".join(failure_reasons) if failure_reasons else "",
            "signals": signals,
            "target_weights": target_weights,
            "delta_orders": delta_orders,
        }
