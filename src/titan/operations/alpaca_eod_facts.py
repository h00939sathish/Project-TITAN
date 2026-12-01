"""Read-only post-close fact collector for Alpaca Paper fills, positions, and shadow trades."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, time, timezone
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from titan.backtest.alpaca_equity_costs import AlpacaEquityCostModel
from titan.strategies.shadow import ShadowDeployer

_NY_TZ = ZoneInfo("America/New_York")


@dataclass(frozen=True)
class FillSummary:
    """Normalized execution fill summary with modeled Alpaca cost attribution."""

    symbol: str
    side: str
    qty: float
    avg_price: float
    modeled_friction_usd: float


@dataclass(frozen=True)
class EodFactPacket:
    """Immutable end-of-day fact packet combining Alpaca Paper state and shadow trades."""

    trading_date: str
    account_equity: float
    cash: float
    buying_power: float
    day_pnl_usd: float
    fills: tuple[FillSummary, ...]
    open_positions: tuple[dict[str, Any], ...]
    shadow_by_strategy: dict[str, list[dict[str, Any]]]

    def to_dict(self) -> dict[str, Any]:
        """Serialize the EOD fact packet into plain JSON-compatible primitives."""
        return {
            "trading_date": self.trading_date,
            "account_equity": self.account_equity,
            "cash": self.cash,
            "buying_power": self.buying_power,
            "day_pnl_usd": self.day_pnl_usd,
            "fills": [asdict(f) for f in self.fills],
            "open_positions": list(self.open_positions),
            "shadow_by_strategy": self.shadow_by_strategy,
        }


def _enum_str(val: Any) -> str:
    return str(getattr(val, "value", val)).lower()


def collect_alpaca_eod_facts(
    trading_date: str,
    *,
    client: Any,
    shadow_deployer: ShadowDeployer | None = None,
    strategy_ids: tuple[str, ...] = (),
) -> EodFactPacket:
    """Gather deterministic account, fill, and shadow-trade telemetry for one ET session."""
    account = client.get_account()
    equity = float(account.equity)
    raw_last_equity = getattr(account, "last_equity", None)
    last_equity = equity if raw_last_equity in (None, "") else float(raw_last_equity)
    cash = float(account.cash)
    buying_power = float(account.buying_power)

    positions = [
        {
            "symbol": p.symbol,
            "side": _enum_str(p.side),
            "qty": float(p.qty),
            "unrealized_pl": float(getattr(p, "unrealized_pl", 0.0) or 0.0),
        }
        for p in client.get_all_positions()
    ]

    day_obj = datetime.strptime(trading_date, "%Y-%m-%d").date()
    start_utc = datetime.combine(day_obj, time(0, 0), tzinfo=_NY_TZ).astimezone(timezone.utc)
    end_utc = datetime.combine(day_obj, time(23, 59, 59), tzinfo=_NY_TZ).astimezone(timezone.utc)

    order_filter: Any = None
    try:
        from alpaca.trading.enums import QueryOrderStatus
        from alpaca.trading.requests import GetOrdersRequest

        order_filter = GetOrdersRequest(
            status=QueryOrderStatus.CLOSED,
            after=start_utc,
            until=end_utc,
            limit=500,
        )
    except ImportError:
        order_filter = None

    raw_orders = client.get_orders(filter=order_filter) if order_filter is not None else client.get_orders()
    cost_model = AlpacaEquityCostModel()
    fills: list[FillSummary] = []
    for order in raw_orders:
        filled_qty = float(getattr(order, "filled_qty", 0.0) or 0.0)
        avg_price_raw = getattr(order, "filled_avg_price", None)
        if filled_qty <= 0 or avg_price_raw in (None, ""):
            continue
        avg_price = float(avg_price_raw)
        side = _enum_str(order.side)
        breakdown = cost_model.calculate_cost(
            side="buy" if "buy" in side else "sell",
            shares=Decimal(str(filled_qty)),
            price=Decimal(str(avg_price)),
            is_etb=True,
        )
        fills.append(
            FillSummary(
                symbol=str(order.symbol),
                side=side,
                qty=filled_qty,
                avg_price=avg_price,
                modeled_friction_usd=float(breakdown.total_friction_usd),
            )
        )

    shadow_map: dict[str, list[dict[str, Any]]] = {}
    if shadow_deployer is not None:
        all_ids = set(strategy_ids) | set(getattr(shadow_deployer, "_shadow_trades", {}).keys())
        for sid in sorted(all_ids):
            trades = shadow_deployer.trades_for(sid)
            if trades:
                shadow_map[sid] = [asdict(t) for t in trades]

    return EodFactPacket(
        trading_date=trading_date,
        account_equity=equity,
        cash=cash,
        buying_power=buying_power,
        day_pnl_usd=round(equity - last_equity, 2),
        fills=tuple(fills),
        open_positions=tuple(positions),
        shadow_by_strategy=shadow_map,
    )
