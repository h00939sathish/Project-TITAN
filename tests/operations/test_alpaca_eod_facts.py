from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from titan.operations.alpaca_eod_facts import (
    EodFactPacket,
    FillSummary,
    collect_alpaca_eod_facts,
)
from titan.strategies.shadow import ShadowDeployer, ShadowTrade


class _FakeAlpacaClient:
    def __init__(self, *, account=None, positions=None, orders=None):
        self._account = account
        self._positions = positions
        self._orders = orders
        self.last_order_filter = None
        self.order_filters = []
        self.get_account_calls = 0
        self.get_positions_calls = 0
        self.get_orders_calls = 0

    def get_account(self):
        self.get_account_calls += 1
        if self._account is not None:
            return self._account
        return SimpleNamespace(
            equity="100500.00",
            last_equity="100000.00",
            cash="65000.00",
            buying_power="130000.00",
        )

    def get_all_positions(self):
        self.get_positions_calls += 1
        if self._positions is not None:
            return self._positions
        return [
            SimpleNamespace(
                symbol="SPY",
                side=SimpleNamespace(value="long"),
                qty="10",
                unrealized_pl="250.00",
            ),
        ]

    def get_orders(self, filter=None):
        self.get_orders_calls += 1
        self.last_order_filter = filter
        self.order_filters.append(filter)
        if callable(self._orders):
            return self._orders(filter)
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
    shadow.record(
        ShadowTrade(
            "CM-001",
            "TLT",
            "BUY",
            "20",
            95.0,
            "2026-12-01T14:35:00Z",
            would_have_pnl=120.5,
        )
    )

    packet = collect_alpaca_eod_facts(
        "2026-12-01", client=_FakeAlpacaClient(), shadow_deployer=shadow
    )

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
    # sell_short incurs SEC + FINRA TAF fees on top of spread/slippage + CAT; buy_to_cover incurs spread/slippage + CAT.
    assert short_fill.modeled_friction_usd > cover_fill.modeled_friction_usd
    assert cover_fill.modeled_friction_usd == 3.0003


def test_missing_or_none_last_equity_defaults_day_pnl_to_zero() -> None:
    account_missing = SimpleNamespace(
        equity="50000.00", cash="50000.00", buying_power="100000.00"
    )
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


def test_to_dict_serializes_and_deep_copies_nested_structures() -> None:
    shadow = ShadowDeployer()
    shadow.record(
        ShadowTrade(
            "CM-001",
            "TLT",
            "BUY",
            "20",
            95.0,
            "2026-12-01T14:35:00Z",
            would_have_pnl=120.5,
        )
    )
    packet = collect_alpaca_eod_facts(
        "2026-12-01", client=_FakeAlpacaClient(), shadow_deployer=shadow
    )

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

    # Mutating serialized output must not mutate the immutable EodFactPacket contents.
    payload["open_positions"][0]["qty"] = 9999.0
    payload["shadow_by_strategy"]["CM-001"][0]["price"] = 0.01
    payload["shadow_by_strategy"]["CM-001"].append({"injected": True})
    assert packet.open_positions[0]["qty"] == 10.0
    assert len(packet.shadow_by_strategy["CM-001"]) == 1
    assert packet.shadow_by_strategy["CM-001"][0]["price"] == 95.0


def test_get_orders_request_uses_et_session_utc_bounds() -> None:
    client = _FakeAlpacaClient(positions=[], orders=[])

    collect_alpaca_eod_facts("2026-12-01", client=client)

    assert client.last_order_filter is not None
    # 2026-12-01 is EST (UTC-5): [2026-12-01 05:00 UTC, 2026-12-02 05:00 UTC)
    assert client.last_order_filter.after == datetime(2026, 12, 1, 5, 0, 0, tzinfo=timezone.utc)
    assert client.last_order_filter.until == datetime(2026, 12, 2, 5, 0, 0, tzinfo=timezone.utc)
    assert client.last_order_filter.limit == 500


@pytest.mark.parametrize("bad_date", ["2026-12-1", "2026/12/01", "not-a-date", ""])
def test_invalid_trading_date_fails_before_client_calls(bad_date: str) -> None:
    client = _FakeAlpacaClient()

    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        collect_alpaca_eod_facts(bad_date, client=client)

    assert client.get_account_calls == 0
    assert client.get_positions_calls == 0
    assert client.get_orders_calls == 0


@pytest.mark.parametrize("bad_num", ["nan", "inf", "-inf", float("nan"), float("inf")])
def test_rejects_non_finite_account_position_and_order_floats(bad_num: object) -> None:
    account_cases = [
        {"equity": bad_num, "last_equity": "100.0", "cash": "50.0", "buying_power": "100.0"},
        {"equity": "100.0", "last_equity": bad_num, "cash": "50.0", "buying_power": "100.0"},
        {"equity": "100.0", "last_equity": "100.0", "cash": bad_num, "buying_power": "100.0"},
        {"equity": "100.0", "last_equity": "100.0", "cash": "50.0", "buying_power": bad_num},
    ]
    for kwargs in account_cases:
        with pytest.raises(ValueError, match="finite"):
            collect_alpaca_eod_facts(
                "2026-12-01",
                client=_FakeAlpacaClient(
                    account=SimpleNamespace(**kwargs), positions=[], orders=[]
                ),
            )

    pos_cases = [
        {"symbol": "SPY", "side": SimpleNamespace(value="long"), "qty": bad_num},
        {
            "symbol": "SPY",
            "side": SimpleNamespace(value="long"),
            "qty": "10",
            "unrealized_pl": bad_num,
        },
    ]
    for pos_kwargs in pos_cases:
        with pytest.raises(ValueError, match="finite"):
            collect_alpaca_eod_facts(
                "2026-12-01",
                client=_FakeAlpacaClient(positions=[SimpleNamespace(**pos_kwargs)], orders=[]),
            )

    ord_cases = [
        {
            "symbol": "SPY",
            "side": SimpleNamespace(value="buy"),
            "filled_qty": bad_num,
            "filled_avg_price": "10.0",
        },
        {
            "symbol": "SPY",
            "side": SimpleNamespace(value="buy"),
            "filled_qty": "10",
            "filled_avg_price": bad_num,
        },
    ]
    for ord_kwargs in ord_cases:
        with pytest.raises(ValueError, match="finite"):
            collect_alpaca_eod_facts(
                "2026-12-01",
                client=_FakeAlpacaClient(positions=[], orders=[SimpleNamespace(**ord_kwargs)]),
            )


@pytest.mark.parametrize("bad_side", ["short_exempt", "", None])
def test_rejects_unknown_or_missing_order_side(bad_side: object) -> None:
    orders = [
        SimpleNamespace(
            symbol="SPY",
            side=SimpleNamespace(value=bad_side) if bad_side is not None else None,
            filled_qty="5",
            filled_avg_price="500.0",
        )
    ]
    with pytest.raises(ValueError, match="side"):
        collect_alpaca_eod_facts(
            "2026-12-01",
            client=_FakeAlpacaClient(positions=[], orders=orders),
        )


def test_paginates_500_order_pages_deduplicates_and_filters_filled_at_and_crypto() -> None:
    base_ts = datetime(2026, 12, 1, 20, 0, 0, tzinfo=timezone.utc)
    page1 = [
        SimpleNamespace(
            id=f"ord-{i}",
            symbol="SPY",
            asset_class="us_equity",
            side="buy",
            filled_qty="1",
            filled_avg_price="500.00",
            submitted_at=base_ts - timedelta(seconds=i),
            filled_at=base_ts - timedelta(seconds=i),
        )
        for i in range(500)
    ]
    page2 = [
        page1[-1],  # boundary duplicate id="ord-499"
        SimpleNamespace(
            id="ord-500",
            symbol="BTC/USD",
            asset_class="crypto",
            side="buy",
            filled_qty="0.5",
            filled_avg_price="90000.00",
            submitted_at=base_ts - timedelta(seconds=500),
            filled_at=base_ts - timedelta(seconds=500),
        ),
        SimpleNamespace(
            id="ord-outside-early",
            symbol="QQQ",
            asset_class="us_equity",
            side="buy",
            filled_qty="10",
            filled_avg_price="400.00",
            submitted_at=datetime(2026, 12, 1, 4, 59, 59, tzinfo=timezone.utc),
            filled_at=datetime(2026, 12, 1, 4, 59, 59, tzinfo=timezone.utc),
        ),
        SimpleNamespace(
            id="ord-outside-late",
            symbol="IWM",
            asset_class="us_equity",
            side="sell",
            filled_qty="10",
            filled_avg_price="200.00",
            submitted_at=datetime(2026, 12, 2, 5, 0, 0, tzinfo=timezone.utc),
            filled_at=datetime(2026, 12, 2, 5, 0, 0, tzinfo=timezone.utc),
        ),
    ]

    pages = [page1, page2]

    def fake_get_orders(_filter):
        return pages.pop(0)

    client = _FakeAlpacaClient(positions=[], orders=fake_get_orders)
    packet = collect_alpaca_eod_facts("2026-12-01", client=client)

    assert client.get_orders_calls == 2
    assert client.order_filters[1].until == page1[-1].submitted_at
    assert len(packet.fills) == 501
    crypto_fill = packet.fills[-1]
    assert crypto_fill.symbol == "BTC/USD"
    assert crypto_fill.modeled_friction_usd == 0.0


def test_filters_shadow_trades_by_et_trading_date_via_public_api() -> None:
    shadow = ShadowDeployer()
    # Included: within 2026-12-01 ET (14:35Z = 09:35 ET, 02:00Z Dec 2 = 21:00 ET Dec 1, date-only)
    shadow.record(ShadowTrade("CM-001", "TLT", "BUY", "10", 95.0, "2026-12-01T14:35:00Z"))
    shadow.record(ShadowTrade("CM-001", "IEF", "BUY", "10", 92.0, "2026-12-02T02:00:00Z"))
    shadow.record(ShadowTrade("CM-002", "GLD", "BUY", "5", 240.0, "2026-12-01"))
    # Excluded: prior ET day (2026-12-01T04:00:00Z = 2026-11-30 23:00 ET) & next ET day
    shadow.record(ShadowTrade("CM-001", "SHY", "SELL", "10", 82.0, "2026-12-01T04:00:00Z"))
    shadow.record(ShadowTrade("CM-003", "SPY", "BUY", "5", 500.0, "2026-12-02T05:00:00Z"))

    assert shadow.strategy_ids() == ["CM-001", "CM-002", "CM-003"]

    packet = collect_alpaca_eod_facts(
        "2026-12-01",
        client=_FakeAlpacaClient(positions=[], orders=[]),
        shadow_deployer=shadow,
    )

    assert sorted(packet.shadow_by_strategy.keys()) == ["CM-001", "CM-002"]
    assert [t["instrument_id"] for t in packet.shadow_by_strategy["CM-001"]] == ["TLT", "IEF"]
    assert [t["instrument_id"] for t in packet.shadow_by_strategy["CM-002"]] == ["GLD"]
