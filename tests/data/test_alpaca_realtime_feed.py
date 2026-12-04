"""Unit and contract tests for AlpacaRealtimeFeed and paper_session wiring."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from alpaca.data.enums import DataFeed

from scripts import paper_session
from titan.data.alpaca_realtime_feed import AlpacaRealtimeFeed
from titan.data.approved import DataSourceError
from titan.data.feed_health import FeedHealthSnapshot


class _FakeHistoricalClient:
    def __init__(self, bars_by_symbol: dict[str, list[Any]] | None = None) -> None:
        self._bars_by_symbol = bars_by_symbol or {}
        self.requests: list[Any] = []

    def get_stock_bars(self, req: Any) -> Any:
        self.requests.append(req)
        return SimpleNamespace(data=self._bars_by_symbol)


class _FakeStream:
    def __init__(self, api_key: str, secret_key: str, feed: DataFeed, *, should_fail: bool = False) -> None:
        self.api_key = api_key
        self.secret_key = secret_key
        self.feed = feed
        self.should_fail = should_fail
        self.subscribed: tuple[Any, ...] = ()
        self.stopped = False
        self.started = False

    def subscribe_bars(self, handler: Any, *symbols: str) -> None:
        self.subscribed = (handler, symbols)

    def run(self) -> None:
        self.started = True
        if self.should_fail:
            raise RuntimeError("simulated websocket drop")

    def stop(self) -> None:
        self.stopped = True


def _bar(symbol: str, ts: datetime, o: float, h: float, l: float, c: float, v: int = 100) -> SimpleNamespace:
    return SimpleNamespace(symbol=symbol, timestamp=ts, open=o, high=h, low=l, close=c, volume=v)


def test_validation_rejects_missing_credentials_and_bad_args(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("APCA_API_KEY_ID", raising=False)
    monkeypatch.delenv("APCA_API_SECRET_KEY", raising=False)

    with pytest.raises(DataSourceError):
        AlpacaRealtimeFeed(["SPY"], auto_start=False)

    with pytest.raises(ValueError):
        AlpacaRealtimeFeed([], api_key="k", secret_key="s", auto_start=False)

    with pytest.raises(ValueError):
        AlpacaRealtimeFeed(["SPY"], bar_size="1 day", api_key="k", secret_key="s", auto_start=False)

    with pytest.raises(ValueError):
        AlpacaRealtimeFeed(["SPY"], data_feed="polygon", api_key="k", secret_key="s", auto_start=False)


def test_warmup_excludes_forming_bucket_and_uses_iex_feed() -> None:
    now_utc = datetime(2026, 12, 2, 14, 37, 10, tzinfo=timezone.utc)
    hist = _FakeHistoricalClient(
        {
            "SPY": [
                _bar("SPY", datetime(2026, 12, 2, 14, 30, 0, tzinfo=timezone.utc), 500.0, 501.0, 499.5, 500.5, 1000),
                _bar("SPY", datetime(2026, 12, 2, 14, 35, 0, tzinfo=timezone.utc), 500.5, 502.0, 500.0, 501.5, 500),
            ]
        }
    )
    created_streams: list[_FakeStream] = []

    def _make_stream(k: str, s: str, f: DataFeed) -> _FakeStream:
        st = _FakeStream(k, s, f)
        created_streams.append(st)
        return st

    feed = AlpacaRealtimeFeed(
        ["SPY"],
        bar_size="5 mins",
        data_feed="iex",
        api_key="k",
        secret_key="s",
        historical_client=hist,
        stream_factory=_make_stream,
        now_fn=lambda: now_utc,
    )
    try:
        assert len(hist.requests) == 1
        assert hist.requests[0].feed == DataFeed.IEX
        assert created_streams[0].feed == DataFeed.IEX
        assert created_streams[0].subscribed[1] == ("SPY",)

        # 14:35 bucket is still forming at 14:37:10 -> excluded from completed bars
        assert feed.completed_bars("SPY") == [("2026-12-02T14:30:00Z", 500.5)]
        assert feed.latest_completed("SPY") == ("2026-12-02T14:30:00Z", 500.5)
    finally:
        feed.disconnect()


def test_5min_aggregation_promotes_on_bucket_rollover_and_elapsed_clock() -> None:
    clock = [datetime(2026, 12, 2, 14, 30, 0, tzinfo=timezone.utc)]
    feed = AlpacaRealtimeFeed(
        ["SPY"],
        bar_size="5 mins",
        api_key="k",
        secret_key="s",
        historical_client=_FakeHistoricalClient(),
        stream_factory=lambda k, s, f: _FakeStream(k, s, f),
        auto_start=False,
        now_fn=lambda: clock[0],
    )

    # Two 1-min bars in 14:30..14:35 bucket remain forming until rollover
    feed.ingest_bar(_bar("SPY", datetime(2026, 12, 2, 14, 31, 0, tzinfo=timezone.utc), 100.0, 101.0, 99.5, 100.5, 10))
    feed.ingest_bar(_bar("SPY", datetime(2026, 12, 2, 14, 34, 0, tzinfo=timezone.utc), 100.5, 103.0, 100.0, 102.0, 20))
    assert feed.completed_bars("SPY") == []

    # Next bucket (14:35) promotes 14:30 OHLCV bar
    feed.ingest_bar(_bar("SPY", datetime(2026, 12, 2, 14, 35, 0, tzinfo=timezone.utc), 102.0, 102.5, 101.5, 102.2, 15))
    assert feed.completed_bars("SPY") == [("2026-12-02T14:30:00Z", 102.0)]
    assert feed.completed_ohlc("SPY") == [
        {
            "timestamp": "2026-12-02T14:30:00Z",
            "open": 100.0,
            "high": 103.0,
            "low": 99.5,
            "close": 102.0,
            "volume": 30,
        }
    ]

    # Advancing wall clock past 14:40:02 promotes the 14:35 bucket even without a 14:40 bar
    clock[0] = datetime(2026, 12, 2, 14, 40, 3, tzinfo=timezone.utc)
    assert feed.completed_bars("SPY") == [
        ("2026-12-02T14:30:00Z", 102.0),
        ("2026-12-02T14:35:00Z", 102.2),
    ]


def test_feed_health_snapshot_and_recovery_contract() -> None:
    now_utc = datetime.now(timezone.utc)
    recent_bucket_epoch = (int(now_utc.timestamp()) // 300 - 1) * 300
    recent_dt = datetime.fromtimestamp(recent_bucket_epoch, tz=timezone.utc)

    hist = _FakeHistoricalClient(
        {
            "SPY": [_bar("SPY", recent_dt, 500.0, 501.0, 499.0, 500.5, 100)],
            "QQQ": [_bar("QQQ", recent_dt, 400.0, 401.0, 399.0, 400.5, 100)],
        }
    )

    fail_first = [True]

    def _stream_factory(k: str, s: str, f: DataFeed) -> _FakeStream:
        st = _FakeStream(k, s, f, should_fail=fail_first[0])
        fail_first[0] = False
        return st

    feed = AlpacaRealtimeFeed(
        ["SPY", "QQQ"],
        bar_size="5 mins",
        api_key="k",
        secret_key="s",
        historical_client=hist,
        stream_factory=_stream_factory,
        now_fn=lambda: datetime.now(timezone.utc),
    )
    try:
        # Wait briefly for failing mock stream thread to exit and flag recovery
        if feed._thread is not None:
            feed._thread.join(timeout=1.0)
        assert feed.needs_recovery() is True

        snap = FeedHealthSnapshot(feed, ["SPY", "QQQ"], stale_after_s=601.0)
        verdict_down = snap.evaluate()
        assert verdict_down.healthy is False
        assert verdict_down.reason == "feed_recovering"

        feed.recover()
        assert feed.needs_recovery() is False
        assert feed.is_healthy(stale_after_s=601.0) is True
        verdict_ok = snap.evaluate()
        assert verdict_ok.healthy is True
        assert verdict_ok.reason == ""
        assert set(verdict_ok.watermarks) == {"SPY", "QQQ"}
    finally:
        feed.disconnect()


def test_paper_session_cli_and_strategy_runner_with_alpaca_realtime() -> None:
    args = paper_session._build_arg_parser().parse_args(
        ["--mode", "broker-paper", "--intraday", "--data-feed", "iex", "--instruments", "SPY,QQQ"]
    )
    assert args.mode == "broker-paper"
    assert args.intraday is True
    assert args.data_feed == "iex"

    now_utc = datetime(2026, 12, 2, 14, 37, 0, tzinfo=timezone.utc)
    hist = _FakeHistoricalClient(
        {
            "SPY": [_bar("SPY", datetime(2026, 12, 2, 14, 30, 0, tzinfo=timezone.utc), 500.0, 501.0, 499.0, 500.5, 50)],
        }
    )
    feed = AlpacaRealtimeFeed(
        ["SPY"],
        bar_size="5 mins",
        api_key="k",
        secret_key="s",
        historical_client=hist,
        stream_factory=lambda k, s, f: _FakeStream(k, s, f),
        now_fn=lambda: now_utc,
    )
    try:
        runner = paper_session.StrategyRunner(["SPY"], "broker-paper", live_feed=feed, intraday=True)
        assert runner.current_price("SPY") == 500.5
        assert runner.current_bar_date("SPY") == "2026-12-02T14:30:00Z"
        assert runner.current_bar_ohlc("SPY")["close"] == 500.5
    finally:
        feed.disconnect()
