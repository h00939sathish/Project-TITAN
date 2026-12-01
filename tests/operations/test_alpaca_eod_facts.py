from datetime import datetime, timezone
from types import SimpleNamespace

from titan.operations.alpaca_eod_facts import EodFactPacket, FillSummary, collect_alpaca_eod_facts
from titan.strategies.shadow import ShadowDeployer, ShadowTrade


class _FakeAlpacaClient:
    def __init__(self, *, account=None, positions=None, orders=None):
        self._account = account
        self._positions = positions
        self._orders = orders
        self.last_order_filter = None

    def get_account(self):
        if self._account is not None:
            return self._account
        return SimpleNamespace(
            equity="100500.00",
            last_equity="100000.00",
            cash="65000.00",
            buying_power="130000.00",
        )

    def get_all_positions(self):
        if self._positions is not None:
            return self._positions
        return [
            SimpleNamespace(symbol="SPY", side=SimpleNamespace(value="long"), qty="10", unrealized_pl="250.00"),
        ]

    def get_orders(self, filter=None):
        self.last_order_filter = filter
        if self._orders is not None:
            return self._orders
        return [
            SimpleNamespace(
                symbol="SPY",
                side=SimpleNamespace(value="buy"),
                filled_qty="10",
                filled_avg_price="500.00",
                status=SimpleNamespace(value="filled"),
            ),
            SimpleNamespace(
                symbol="QQQ",
                side=SimpleNamespace(value="sell"),
                filled_qty="0",
                filled_avg_price=None,
                status=SimpleNamespace(value="canceled"),
            ),
        ]


def test_collects_filled_orders_positions_and_shadow_trades() -> None:
    shadow = ShadowDeployer()
    shadow.record(ShadowTrade("CM-001", "TLT", "BUY", "20", 95.0, "2026-12-01T14:35:00Z", would_have_pnl=120.5))

    packet = collect_alpaca_eod_facts("2026-12-01", client=_FakeAlpacaClient(), shadow_deployer=shadow)

    assert isinstance(packet, EodFactPacket)
    assert packet.trading_date == "2026-12-01"
    assert packet.account_equity == 100500.0
    assert packet.cash == 65000.0
    assert packet.buying_power == 130000.0
    assert packet.day_pnl_usd == 500.0
    assert len(packet.fills) == 1
    assert isinstance(packet.fills[0], FillSummary)
    assert packet.fills[0].symbol == "SPY"
    assert packet.fills[0].modeled_friction_usd > 0.0
    assert len(packet.open_positions) == 1
    assert "CM-001" in packet.shadow_by_strategy
    assert packet.shadow_by_strategy["CM-001"][0]["would_have_pnl"] == 120.5


def test_sell_short_and_buy_to_cover_friction_attribution() -> None:
    orders = [
        SimpleNamespace(
            symbol="IWM",
            side=SimpleNamespace(value="sell_short"),
            filled_qty="100",
            filled_avg_price="200.00",
            status=SimpleNamespace(value="filled"),
        ),
        SimpleNamespace(
            symbol="IWM",
            side=SimpleNamespace(value="buy_to_cover"),
            filled_qty="100",
            filled_avg_price="200.00",
            status=SimpleNamespace(value="filled"),
        ),
    ]
    client = _FakeAlpacaClient(positions=[], orders=orders)

    packet = collect_alpaca_eod_facts("2026-12-01", client=client)

    assert len(packet.fills) == 2
    short_fill, cover_fill = packet.fills
    assert short_fill.side == "sell_short"
    assert cover_fill.side == "buy_to_cover"
    # sell_short incurs SEC + FINRA TAF regulatory fees on top of spread/slippage; buy_to_cover does not.
    assert short_fill.modeled_friction_usd > cover_fill.modeled_friction_usd
    assert cover_fill.modeled_friction_usd == 3.0  # $20,000 notional * (1.0 + 0.5) bps = $3.00


def test_missing_or_none_last_equity_defaults_day_pnl_to_zero() -> None:
    account_missing = SimpleNamespace(equity="50000.00", cash="50000.00", buying_power="100000.00")
    packet_missing = collect_alpaca_eod_facts(
        "2026-12-01",
        client=_FakeAlpacaClient(account=account_missing, positions=[], orders=[]),
    )
    assert packet_missing.day_pnl_usd == 0.0

    account_none = SimpleNamespace(
        equity="50000.00",
        last_equity=None,
        cash="50000.00",
        buying_power="100000.00",
    )
    packet_none = collect_alpaca_eod_facts(
        "2026-12-01",
        client=_FakeAlpacaClient(account=account_none, positions=[], orders=[]),
    )
    assert packet_none.day_pnl_usd == 0.0


def test_empty_shadow_trades_and_none_deployer() -> None:
    client = _FakeAlpacaClient(positions=[], orders=[])

    packet_none = collect_alpaca_eod_facts("2026-12-01", client=client, shadow_deployer=None)
    assert packet_none.shadow_by_strategy == {}

    empty_shadow = ShadowDeployer()
    packet_empty = collect_alpaca_eod_facts(
        "2026-12-01",
        client=client,
        shadow_deployer=empty_shadow,
        strategy_ids=("CM-001", "EQ-005"),
    )
    assert packet_empty.shadow_by_strategy == {}


def test_to_dict_serializes_nested_structures() -> None:
    shadow = ShadowDeployer()
    shadow.record(ShadowTrade("CM-001", "TLT", "BUY", "20", 95.0, "2026-12-01T14:35:00Z", would_have_pnl=120.5))
    packet = collect_alpaca_eod_facts("2026-12-01", client=_FakeAlpacaClient(), shadow_deployer=shadow)

    payload = packet.to_dict()

    assert payload["trading_date"] == "2026-12-01"
    assert isinstance(payload["fills"], list)
    assert isinstance(payload["fills"][0], dict)
    assert payload["fills"][0]["symbol"] == "SPY"
    assert isinstance(payload["open_positions"], list)
    assert payload["open_positions"][0] == {
        "symbol": "SPY",
        "side": "long",
        "qty": 10.0,
        "unrealized_pl": 250.0,
    }
    assert payload["shadow_by_strategy"]["CM-001"][0]["instrument_id"] == "TLT"


def test_get_orders_request_uses_et_session_utc_bounds() -> None:
    client = _FakeAlpacaClient(positions=[], orders=[])

    collect_alpaca_eod_facts("2026-12-01", client=client)

    assert client.last_order_filter is not None
    # 2026-12-01 is EST (UTC-5): 00:00 ET == 05:00 UTC, 23:59:59 ET == 2026-12-02 04:59:59 UTC
    assert client.last_order_filter.after == datetime(2026, 12, 1, 5, 0, 0, tzinfo=timezone.utc)
    assert client.last_order_filter.until == datetime(2026, 12, 2, 4, 59, 59, tzinfo=timezone.utc)
    assert client.last_order_filter.limit == 500
