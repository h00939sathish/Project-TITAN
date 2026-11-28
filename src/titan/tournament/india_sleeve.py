"""Sleeve D: Indian Equities Systematic Paper Trading Engine for Project TITAN.

Manages an independent ₹1,00,000 INR virtual portfolio tracking the NIFTY 50 universe,
incorporating exact statutory Indian financial transaction costs (STT, Stamp Duty, GST, Exchange charges).
Fail-closed on missing, malformed, or over-cap ledger state: never overwrites or reseeds on disk.
"""

from __future__ import annotations

import json
import logging
import math
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from titan.data.india_feed import IndiaDataFeed
from titan.operations._metrics_integration import sleeve_telemetry_failures

logger = logging.getLogger("india-sleeve")

DEFAULT_INDIA_CAPITAL_INR = 100_000.0  # ₹1,00,000 (1 Lakh INR)


class IndiaLedgerError(ValueError):
    """Fail-closed validation error for the India virtual ledger."""

    def __init__(self, reason_code: str, message: str):
        super().__init__(message)
        self.reason_code = reason_code


def _is_valid_number(value: Any, *, allow_zero: bool = True) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    val = float(value)
    if not math.isfinite(val):
        return False
    return val >= 0.0 if allow_zero else val > 0.0


@dataclass
class IndianPosition:
    symbol: str
    display_name: str
    quantity: int
    entry_price_inr: float
    current_price_inr: float
    market_value_inr: float
    unrealized_pnl_inr: float
    unrealized_pnl_pct: float
    side: str = "LONG"


@dataclass
class IndiaSleeveTelemetry:
    name: str
    currency: str
    allocated_capital_inr: float
    total_equity_inr: float
    cash_inr: float
    unrealized_pnl_inr: float
    total_statutory_fees_inr: float
    daily_return_pct: float
    positions_count: int
    positions: List[Dict[str, Any]]
    market_status: str
    timestamp_ist: str
    status: str = "SHADOW_ONLY"
    failure_reason: str = ""
    authorized_by_broker: bool = False


class IndiaSleeveEngine:
    """Quantitative momentum and factor swing engine for Indian equities."""

    def __init__(
        self,
        allocated_capital_inr: float = DEFAULT_INDIA_CAPITAL_INR,
        max_positions: int = 5,
        state_file: Optional[Path] = None,
    ):
        self.allocated_capital_inr = allocated_capital_inr
        self.max_positions = max_positions
        self.state_file = state_file or (Path(__file__).resolve().parents[3] / ".titan_india_state.json")
        self.feed = IndiaDataFeed()

    def _calculate_statutory_friction(self, notional_inr: float, is_buy: bool = True) -> float:
        """Calculates exact Indian statutory trading friction."""
        stt = notional_inr * 0.001
        stamp_duty = notional_inr * 0.00015 if is_buy else 0.0
        exchange_turnover = notional_inr * 0.0000325
        sebi_charges = notional_inr * 0.000001
        gst = (exchange_turnover + sebi_charges) * 0.18
        slippage = notional_inr * 0.0002

        return round(stt + stamp_duty + exchange_turnover + sebi_charges + gst + slippage, 2)

    def load_validated_state(self) -> Dict[str, Any]:
        """Load and strictly validate the persistent India ledger without modifying disk."""
        if not self.state_file.exists():
            raise IndiaLedgerError(
                "INDIA_LEDGER_MISSING",
                f"India ledger file does not exist: {self.state_file}",
            )
        try:
            raw_text = self.state_file.read_text(encoding="utf-8")
            state = json.loads(raw_text)
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise IndiaLedgerError(
                "INDIA_LEDGER_MALFORMED",
                f"Failed to parse India ledger JSON: {exc}",
            ) from exc

        if not isinstance(state, dict):
            raise IndiaLedgerError(
                "INDIA_LEDGER_MALFORMED",
                "India ledger root JSON must be an object",
            )

        cash_inr = state.get("cash_inr")
        fees_inr = state.get("cumulative_fees_inr")
        raw_positions = state.get("positions")
        if not _is_valid_number(cash_inr, allow_zero=True):
            raise IndiaLedgerError(
                "INDIA_LEDGER_MALFORMED",
                "India ledger cash_inr must be a non-negative finite number",
            )
        if not _is_valid_number(fees_inr, allow_zero=True):
            raise IndiaLedgerError(
                "INDIA_LEDGER_MALFORMED",
                "India ledger cumulative_fees_inr must be a non-negative finite number",
            )
        if not isinstance(raw_positions, dict):
            raise IndiaLedgerError(
                "INDIA_LEDGER_MALFORMED",
                "India ledger positions must be an object",
            )

        cost_basis_total = float(cash_inr)
        for sym, pos_data in raw_positions.items():
            if not isinstance(sym, str) or not sym.strip():
                raise IndiaLedgerError(
                    "INDIA_LEDGER_MALFORMED",
                    "India ledger position symbol must be a non-empty string",
                )
            if not isinstance(pos_data, dict):
                raise IndiaLedgerError(
                    "INDIA_LEDGER_MALFORMED",
                    f"India ledger position for {sym} must be an object",
                )
            qty = pos_data.get("qty")
            entry_price = pos_data.get("entry_price")
            side = pos_data.get("side", "LONG")
            if isinstance(qty, bool) or not isinstance(qty, int) or qty < 0:
                raise IndiaLedgerError(
                    "INDIA_LEDGER_MALFORMED",
                    f"India ledger position {sym} qty must be a non-negative integer",
                )
            if not _is_valid_number(entry_price, allow_zero=False):
                raise IndiaLedgerError(
                    "INDIA_LEDGER_MALFORMED",
                    f"India ledger position {sym} entry_price must be positive and finite",
                )
            if not isinstance(side, str) or not side.strip():
                raise IndiaLedgerError(
                    "INDIA_LEDGER_MALFORMED",
                    f"India ledger position {sym} side must be a string",
                )
            cost_basis_total += qty * float(entry_price)

        if cost_basis_total > self.allocated_capital_inr:
            raise IndiaLedgerError(
                "INDIA_LEDGER_OVER_CAP",
                f"India ledger cost-basis capital {cost_basis_total:.2f} exceeds cap {self.allocated_capital_inr:.2f}",
            )

        return state

    def save_state(self, state: Dict[str, Any]) -> None:
        try:
            self.state_file.write_text(json.dumps(state, indent=2), encoding="utf-8")
        except Exception as exc:
            logger.error("Failed to save India state: %s", exc)

    def _halted_telemetry(self, *, now_ist: datetime, reason_code: str, detail: str) -> IndiaSleeveTelemetry:
        sleeve_telemetry_failures.inc(
            tags={"sleeve": "india", "reason_code": reason_code}
        )
        return IndiaSleeveTelemetry(
            name="Sleeve D: Indian Equities (NSE NIFTY 50)",
            currency="INR (₹)",
            allocated_capital_inr=self.allocated_capital_inr,
            total_equity_inr=0.0,
            cash_inr=0.0,
            unrealized_pnl_inr=0.0,
            total_statutory_fees_inr=0.0,
            daily_return_pct=0.0,
            positions_count=0,
            positions=[],
            market_status="HALTED",
            timestamp_ist=now_ist.strftime("%d-%b %I:%M %p IST"),
            status="HALTED",
            failure_reason=f"{reason_code}: {detail} ({self.state_file})",
            authorized_by_broker=False,
        )

    def evaluate_sleeve(self) -> IndiaSleeveTelemetry:
        """Evaluates live market marks fail-closed without mutating ledger state on disk."""
        now_ist = datetime.now(ZoneInfo("Asia/Kolkata"))

        try:
            state = self.load_validated_state()
        except IndiaLedgerError as exc:
            return self._halted_telemetry(
                now_ist=now_ist,
                reason_code=exc.reason_code,
                detail=str(exc),
            )

        cash = float(state["cash_inr"])
        fees = float(state["cumulative_fees_inr"])
        raw_positions = state["positions"]

        symbols_to_fetch = list(raw_positions.keys()) + ["^NSEI", "^NSEBANK"]
        quotes = self.feed.fetch_universe(symbols_to_fetch)

        missing_quotes: List[str] = []
        active_positions: List[IndianPosition] = []
        total_market_value = 0.0
        total_unrealized_pnl = 0.0

        for sym, pos_data in raw_positions.items():
            qty = int(pos_data["qty"])
            entry_px = float(pos_data["entry_price"])
            quote = quotes.get(sym)
            if quote is None or not _is_valid_number(getattr(quote, "price_inr", None), allow_zero=False):
                missing_quotes.append(sym)
                continue

            current_px = float(quote.price_inr)
            mkt_val = round(qty * current_px, 2)
            cost_basis = round(qty * entry_px, 2)
            pnl = round(mkt_val - cost_basis, 2)
            pnl_pct = round((pnl / cost_basis * 100.0) if cost_basis else 0.0, 2)

            total_market_value += mkt_val
            total_unrealized_pnl += pnl

            active_positions.append(
                IndianPosition(
                    symbol=sym,
                    display_name=sym.replace(".NS", ""),
                    quantity=qty,
                    entry_price_inr=entry_px,
                    current_price_inr=current_px,
                    market_value_inr=mkt_val,
                    unrealized_pnl_inr=pnl,
                    unrealized_pnl_pct=pnl_pct,
                    side=pos_data.get("side", "LONG"),
                )
            )

        if missing_quotes:
            sleeve_telemetry_failures.inc(
                tags={"sleeve": "india", "reason_code": "INDIA_QUOTES_UNAVAILABLE"}
            )
            return IndiaSleeveTelemetry(
                name="Sleeve D: Indian Equities (NSE NIFTY 50)",
                currency="INR (₹)",
                allocated_capital_inr=self.allocated_capital_inr,
                total_equity_inr=0.0,
                cash_inr=round(cash, 2),
                unrealized_pnl_inr=0.0,
                total_statutory_fees_inr=round(fees, 2),
                daily_return_pct=0.0,
                positions_count=len(raw_positions),
                positions=[],
                market_status="UNAVAILABLE",
                timestamp_ist=now_ist.strftime("%d-%b %I:%M %p IST"),
                status="UNAVAILABLE",
                failure_reason=f"INDIA_QUOTES_UNAVAILABLE: missing live quotes for {', '.join(missing_quotes)}",
                authorized_by_broker=False,
            )

        total_equity = round(cash + total_market_value, 2)
        if total_equity > self.allocated_capital_inr:
            return self._halted_telemetry(
                now_ist=now_ist,
                reason_code="INDIA_LEDGER_OVER_CAP",
                detail=f"Marked equity {total_equity:.2f} exceeds cap {self.allocated_capital_inr:.2f}",
            )

        day_return_pct = round(
            ((total_equity - self.allocated_capital_inr) / self.allocated_capital_inr) * 100.0,
            2,
        )

        return IndiaSleeveTelemetry(
            name="Sleeve D: Indian Equities (NSE NIFTY 50)",
            currency="INR (₹)",
            allocated_capital_inr=self.allocated_capital_inr,
            total_equity_inr=total_equity,
            cash_inr=round(cash, 2),
            unrealized_pnl_inr=round(total_unrealized_pnl, 2),
            total_statutory_fees_inr=round(fees, 2),
            daily_return_pct=day_return_pct,
            positions_count=len(active_positions),
            positions=[p.__dict__ for p in active_positions],
            market_status=(
                "CLOSED (Next Session: 09:15 AM IST)"
                if now_ist.hour >= 15 or now_ist.hour < 9
                else "OPEN (Live Session)"
            ),
            timestamp_ist=now_ist.strftime("%d-%b %I:%M %p IST"),
            status="SHADOW_ONLY",
            failure_reason="",
            authorized_by_broker=False,
        )
