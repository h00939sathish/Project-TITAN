"""Read-only post-close fact collector for Alpaca Paper fills, positions, and shadow trades."""

from __future__ import annotations

import copy
import math
import re
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from titan.backtest.alpaca_equity_costs import AlpacaEquityCostModel
from titan.strategies.shadow import ShadowDeployer

_NY_TZ = ZoneInfo("America/New_York")
_VALID_FILL_SIDES = frozenset({"buy", "sell", "sell_short", "buy_to_cover"})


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
            "open_positions": copy.deepcopy(list(self.open_positions)),
            "shadow_by_strategy": copy.deepcopy(self.shadow_by_strategy),
        }


def _enum_str(val: Any) -> str:
    return str(getattr(val, "value", val)).lower()


def _parse_trading_date(trading_date: str) -> date:
    if not isinstance(trading_date, str) or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}", trading_date
    ):
        raise ValueError(f"trading_date must be YYYY-MM-DD, got {trading_date!r}")
    try:
        return date.fromisoformat(trading_date)
    except ValueError as exc:
        raise ValueError(
            f"trading_date must be a valid YYYY-MM-DD date, got {trading_date!r}"
        ) from exc


def _require_finite_float(raw: Any, field_name: str) -> float:
    if isinstance(raw, bool):
        raise ValueError(f"{field_name} must be a finite number, not bool")
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"{field_name} must be a finite number, got {raw!r}"
        ) from exc
    if not math.isfinite(value):
        raise ValueError(f"{field_name} must be finite, got {raw!r}")
    return value


def _parse_utc_datetime(raw: Any, field_name: str) -> datetime:
    if isinstance(raw, datetime):
        dt = raw
    elif isinstance(raw, str):
        try:
            dt = datetime.fromisoformat(raw.strip())
        except ValueError as exc:
            raise ValueError(
                f"{field_name} must be an ISO-8601 timestamp, got {raw!r}"
            ) from exc
    else:
        raise ValueError(
            f"{field_name} must be a datetime or ISO string, got {type(raw).__name__}"
        )
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _earliest_page_timestamp(page: list[Any]) -> datetime | None:
    timestamps: list[datetime] = []
    for order in page:
        for attr in ("submitted_at", "created_at", "filled_at"):
            raw = getattr(order, attr, None)
            if raw not in (None, ""):
                timestamps.append(_parse_utc_datetime(raw, attr))
                break
    return min(timestamps) if timestamps else None


def _fetch_orders(
    client: Any, start_utc: datetime, end_utc: datetime
) -> list[Any]:
    try:
        from alpaca.trading.enums import QueryOrderStatus
        from alpaca.trading.requests import GetOrdersRequest
    except ImportError:
        return list(client.get_orders())

    until_cursor = end_utc
    seen_ids: set[str] = set()
    orders: list[Any] = []

    while True:
        order_filter = GetOrdersRequest(
            status=QueryOrderStatus.CLOSED,
            after=start_utc,
            until=until_cursor,
            limit=500,
        )
        page = list(client.get_orders(filter=order_filter))
        for order in page:
            order_id = getattr(order, "id", None)
            if order_id is not None:
                id_key = str(order_id)
                if id_key in seen_ids:
                    continue
                seen_ids.add(id_key)
            orders.append(order)

        if len(page) < 500:
            break
        earliest = _earliest_page_timestamp(page)
        if earliest is None or earliest <= start_utc or earliest >= until_cursor:
            break
        until_cursor = earliest

    return orders


def _is_equity_order(symbol: str, asset_class: str) -> bool:
    return "/" not in symbol and asset_class not in {"crypto", "crypto_perp"}


def _shadow_trade_matches_date(timestamp: str, trading_date: str) -> bool:
    ts = str(timestamp).strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", ts):
        return ts == trading_date
    try:
        dt = datetime.fromisoformat(ts)
    except ValueError:
        return ts.startswith(trading_date)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(_NY_TZ).date().isoformat() == trading_date


def collect_alpaca_eod_facts(
    trading_date: str,
    *,
    client: Any,
    shadow_deployer: ShadowDeployer | None = None,
    strategy_ids: tuple[str, ...] = (),
) -> EodFactPacket:
    """Gather deterministic account, fill, and shadow-trade telemetry for one ET session."""
    day_obj = _parse_trading_date(trading_date)
    start_utc = datetime.combine(day_obj, time(0, 0), tzinfo=_NY_TZ).astimezone(
        timezone.utc
    )
    end_utc = start_utc + timedelta(days=1)

    account = client.get_account()
    equity = _require_finite_float(account.equity, "equity")
    raw_last_equity = getattr(account, "last_equity", None)
    last_equity = (
        equity
        if raw_last_equity in (None, "")
        else _require_finite_float(raw_last_equity, "last_equity")
    )
    cash = _require_finite_float(account.cash, "cash")
    buying_power = _require_finite_float(account.buying_power, "buying_power")

    positions: list[dict[str, Any]] = []
    for pos in client.get_all_positions():
        raw_upl = getattr(pos, "unrealized_pl", None)
        unrealized_pl = (
            0.0
            if raw_upl in (None, "")
            else _require_finite_float(raw_upl, "unrealized_pl")
        )
        positions.append(
            {
                "symbol": str(pos.symbol),
                "side": _enum_str(pos.side),
                "qty": _require_finite_float(pos.qty, "qty"),
                "unrealized_pl": unrealized_pl,
            }
        )

    raw_orders = _fetch_orders(client, start_utc, end_utc)
    cost_model = AlpacaEquityCostModel()
    fills: list[FillSummary] = []

    for order in raw_orders:
        raw_qty = getattr(order, "filled_qty", None)
        filled_qty = (
            0.0
            if raw_qty in (None, "")
            else _require_finite_float(raw_qty, "filled_qty")
        )
        avg_price_raw = getattr(order, "filled_avg_price", None)
        if filled_qty <= 0.0 or avg_price_raw in (None, ""):
            continue
        avg_price = _require_finite_float(avg_price_raw, "filled_avg_price")

        filled_at_raw = getattr(order, "filled_at", None)
        if filled_at_raw not in (None, ""):
            filled_dt = _parse_utc_datetime(filled_at_raw, "filled_at")
            if not (start_utc <= filled_dt < end_utc):
                continue

        raw_side = getattr(order, "side", None)
        side = "" if raw_side is None else _enum_str(raw_side).strip()
        if side not in _VALID_FILL_SIDES:
            raise ValueError(
                f"Unsupported order side {side!r} for symbol {order.symbol!r}"
            )

        symbol = str(order.symbol)
        raw_asset_class = getattr(order, "asset_class", None)
        asset_class = (
            "" if raw_asset_class is None else _enum_str(raw_asset_class).strip()
        )
        if _is_equity_order(symbol, asset_class):
            breakdown = cost_model.calculate_cost(
                side=side,
                shares=Decimal(str(filled_qty)),
                price=Decimal(str(avg_price)),
                is_etb=True,
            )
            friction_usd = float(breakdown.total_friction_usd)
        else:
            # Non-equity fills (e.g., crypto) bypass US equity SEC/FINRA regulatory costs.
            friction_usd = 0.0

        fills.append(
            FillSummary(
                symbol=symbol,
                side=side,
                qty=filled_qty,
                avg_price=avg_price,
                modeled_friction_usd=friction_usd,
            )
        )

    shadow_map: dict[str, list[dict[str, Any]]] = {}
    if shadow_deployer is not None:
        all_ids = set(strategy_ids) | set(shadow_deployer.strategy_ids())
        for sid in sorted(all_ids):
            day_trades = [
                asdict(trade)
                for trade in shadow_deployer.trades_for(sid)
                if _shadow_trade_matches_date(trade.timestamp, trading_date)
            ]
            if day_trades:
                shadow_map[sid] = day_trades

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
