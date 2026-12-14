"""Realtime intraday bar feed from Alpaca's StockDataStream (IEX/SIP).

Implements the same realtime feed and ADR-019 FeedHealthSnapshot contract as
``TWSRealtimeFeed`` so ``paper_session.py --mode broker-paper --intraday`` can
stream completed bars, aggregate N-minute bars from Alpaca 1-minute WebSocket
bars, recover from stream disconnects, and fail closed when stalled.
"""

from __future__ import annotations

import os
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from alpaca.data.enums import DataFeed
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.live import StockDataStream
from alpaca.data.requests import StockBarsRequest
from alpaca.data.timeframe import TimeFrame, TimeFrameUnit

from titan.data.approved import DataSourceError


def _parse_bar_minutes(bar_size: str) -> int:
    """Parse a bar-size string ('5 mins', '1 min') into positive integer minutes."""
    parts = (bar_size or "5 mins").strip().split()
    try:
        n = int(parts[0])
    except (ValueError, IndexError) as exc:
        raise ValueError(f"Unsupported bar_size {bar_size!r}; expected e.g. '1 min' or '5 mins'") from exc
    if n <= 0:
        raise ValueError(f"bar_size must be positive, got {bar_size!r}")
    if len(parts) >= 2 and not parts[1].lower().startswith("min"):
        raise ValueError(f"AlpacaRealtimeFeed supports minute bars only, got {bar_size!r}")
    return n


def _resolve_data_feed(data_feed: str | DataFeed) -> DataFeed:
    if isinstance(data_feed, DataFeed):
        return data_feed
    norm = (data_feed or "iex").strip().lower()
    if norm == "iex":
        return DataFeed.IEX
    if norm == "sip":
        return DataFeed.SIP
    raise ValueError(f"data_feed must be 'iex' or 'sip', got {data_feed!r}")


def _to_utc_datetime(ts: Any) -> datetime:
    if isinstance(ts, datetime):
        dt = ts
    elif isinstance(ts, str):
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    else:
        raise TypeError(f"Unsupported timestamp type: {type(ts).__name__}")
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


class AlpacaRealtimeFeed:
    """Streams completed intraday bars from Alpaca (DataFeed.IEX by default)."""

    def __init__(
        self,
        instruments: list[str],
        bar_size: str = "5 mins",
        data_feed: str | DataFeed = DataFeed.IEX,
        *,
        window: int = 500,
        warmup_days: int = 5,
        connect_timeout: float = 10.0,
        api_key: Optional[str] = None,
        secret_key: Optional[str] = None,
        historical_client: Optional[Any] = None,
        stream_factory: Optional[Callable[[str, str, DataFeed], Any]] = None,
        auto_start: bool = True,
        now_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        cleaned = [s.strip().upper() for s in instruments if s and s.strip()]
        if not cleaned:
            raise ValueError("instruments must be a non-empty list")
        if window <= 0:
            raise ValueError(f"window must be positive, got {window!r}")

        self._api_key = (api_key if api_key is not None else os.environ.get("APCA_API_KEY_ID", "")).strip()
        self._secret_key = (
            secret_key if secret_key is not None else os.environ.get("APCA_API_SECRET_KEY", "")
        ).strip()
        if not self._api_key or not self._secret_key:
            raise DataSourceError(
                "Alpaca credentials not configured. "
                "Set APCA_API_KEY_ID and APCA_API_SECRET_KEY."
            )

        self._instruments = cleaned
        self._bar_size = bar_size
        self._bar_minutes = _parse_bar_minutes(bar_size)
        self._bar_seconds = self._bar_minutes * 60
        self._data_feed = _resolve_data_feed(data_feed)
        self._window = int(window)
        self._warmup_days = int(warmup_days)
        self._connect_timeout = float(connect_timeout)
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))

        self._historical_client = historical_client or StockHistoricalDataClient(
            self._api_key, self._secret_key, raw_data=False
        )
        self._stream_factory = stream_factory or (
            lambda k, s, f: StockDataStream(k, s, raw_data=False, feed=f)
        )

        self._lock = threading.Lock()
        self._bars: dict[str, list[tuple[str, float]]] = {i: [] for i in cleaned}
        self._bars_ohlc: dict[str, list[dict[str, Any]]] = {i: [] for i in cleaned}
        self._forming: dict[str, tuple[str, float] | None] = {i: None for i in cleaned}
        self._forming_ohlc: dict[str, dict[str, Any] | None] = {i: None for i in cleaned}

        self._recovery_needed = False
        self._recovering = False
        self._stopping = False
        self._last_update = time.monotonic()
        self._has_any_bar = False

        self._stream: Any = None
        self._thread: Optional[threading.Thread] = None

        if auto_start:
            self._warmup()
            self._start_stream()

    def _bucket_epoch(self, dt_utc: datetime) -> int:
        epoch = int(dt_utc.timestamp())
        return (epoch // self._bar_seconds) * self._bar_seconds

    @staticmethod
    def _format_epoch(epoch: int) -> str:
        return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _promote_bar_locked(self, instr: str, ohlc: dict[str, Any]) -> None:
        ts = str(ohlc["timestamp"])
        close = float(ohlc["close"])
        existing = self._bars[instr]
        if existing and ts <= existing[-1][0]:
            return
        self._bars[instr].append((ts, close))
        self._bars_ohlc[instr].append(dict(ohlc))
        if len(self._bars[instr]) > self._window:
            self._bars[instr] = self._bars[instr][-self._window:]
            self._bars_ohlc[instr] = self._bars_ohlc[instr][-self._window:]

    def _flush_elapsed_forming_locked(self) -> None:
        now_epoch = int(self._now_fn().timestamp())
        for instr in self._instruments:
            forming_ohlc = self._forming_ohlc.get(instr)
            if forming_ohlc is None:
                continue
            bucket_epoch = int(_to_utc_datetime(forming_ohlc["timestamp"]).timestamp())
            if now_epoch >= bucket_epoch + self._bar_seconds + 2:
                self._promote_bar_locked(instr, forming_ohlc)
                self._forming[instr] = None
                self._forming_ohlc[instr] = None

    def _warmup(self) -> None:
        """Backfill recent completed intraday bars via Alpaca REST historical API."""
        now_utc = self._now_fn()
        current_bucket = self._bucket_epoch(now_utc)
        start_utc = now_utc - timedelta(days=max(1, self._warmup_days))
        tf = TimeFrame.Minute if self._bar_minutes == 1 else TimeFrame(self._bar_minutes, TimeFrameUnit.Minute)
        req = StockBarsRequest(
            symbol_or_symbols=self._instruments,
            timeframe=tf,
            start=start_utc,
            end=now_utc,
            adjustment="all",
            feed=self._data_feed,
        )
        try:
            bar_set = self._historical_client.get_stock_bars(req)
        except Exception as exc:
            print(f"[alpaca_realtime] warmup fetch warning: {exc}", flush=True)
            return

        data = getattr(bar_set, "data", {}) or {}
        with self._lock:
            for instr in self._instruments:
                raw_bars = sorted(data.get(instr, []), key=lambda b: _to_utc_datetime(b.timestamp))
                for b in raw_bars:
                    dt_utc = _to_utc_datetime(b.timestamp)
                    b_epoch = self._bucket_epoch(dt_utc)
                    if b_epoch >= current_bucket:
                        continue  # exclude any still-forming bucket
                    ohlc = {
                        "timestamp": self._format_epoch(b_epoch),
                        "open": float(b.open),
                        "high": float(b.high),
                        "low": float(b.low),
                        "close": float(b.close),
                        "volume": int(float(b.volume)) if getattr(b, "volume", None) else 0,
                    }
                    self._promote_bar_locked(instr, ohlc)
                    self._has_any_bar = True
            if self._has_any_bar:
                self._last_update = time.monotonic()

    def ingest_bar(self, bar: Any) -> None:
        """Ingest one 1-minute Alpaca Bar (or dict), aggregating into ``bar_size`` buckets."""
        if isinstance(bar, dict):
            sym = str(bar.get("symbol", "")).strip().upper()
            raw_ts = bar.get("timestamp")
            o, h, l, c = float(bar["open"]), float(bar["high"]), float(bar["low"]), float(bar["close"])
            vol = int(float(bar.get("volume", 0) or 0))
        else:
            sym = str(getattr(bar, "symbol", "")).strip().upper()
            raw_ts = getattr(bar, "timestamp")
            o = float(getattr(bar, "open"))
            h = float(getattr(bar, "high"))
            l = float(getattr(bar, "low"))
            c = float(getattr(bar, "close"))
            raw_vol = getattr(bar, "volume", 0)
            vol = int(float(raw_vol)) if raw_vol else 0

        if sym not in self._bars:
            return

        dt_utc = _to_utc_datetime(raw_ts)
        bucket_epoch = self._bucket_epoch(dt_utc)
        bucket_ts = self._format_epoch(bucket_epoch)
        incoming = {
            "timestamp": bucket_ts,
            "open": o,
            "high": h,
            "low": l,
            "close": c,
            "volume": vol,
        }

        with self._lock:
            self._last_update = time.monotonic()
            self._has_any_bar = True

            if self._bar_minutes == 1:
                self._promote_bar_locked(sym, incoming)
                return

            forming = self._forming_ohlc.get(sym)
            if forming is not None and forming["timestamp"] != bucket_ts:
                if bucket_ts > forming["timestamp"]:
                    self._promote_bar_locked(sym, forming)
                else:
                    return  # out-of-order stale bar
                forming = None

            if forming is None:
                self._forming[sym] = (bucket_ts, c)
                self._forming_ohlc[sym] = incoming
            else:
                forming["high"] = max(float(forming["high"]), h)
                forming["low"] = min(float(forming["low"]), l)
                forming["close"] = c
                forming["volume"] = int(forming["volume"]) + vol
                self._forming[sym] = (bucket_ts, c)

    async def _on_bar(self, bar: Any) -> None:
        self.ingest_bar(bar)

    def _run_stream(self, stream: Any) -> None:
        try:
            stream.run()
        except Exception as exc:
            if not self._stopping:
                print(f"[alpaca_realtime] stream error: {exc}", flush=True)
                self._recovery_needed = True
        finally:
            if not self._stopping:
                self._recovery_needed = True

    def _start_stream(self) -> None:
        self._stopping = False
        stream = self._stream_factory(self._api_key, self._secret_key, self._data_feed)
        stream.subscribe_bars(self._on_bar, *self._instruments)
        self._stream = stream
        self._thread = threading.Thread(
            target=self._run_stream,
            args=(stream,),
            name="alpaca-realtime-feed",
            daemon=True,
        )
        self._thread.start()

    def disconnect(self) -> None:
        """Stop the background WebSocket stream cleanly."""
        self._stopping = True
        stream = self._stream
        self._stream = None
        if stream is not None:
            try:
                stream.stop()
            except Exception:
                pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None

    def needs_recovery(self) -> bool:
        return bool(self._recovery_needed or self._recovering)

    def recover(self) -> None:
        """Reconnect and resubscribe after a stream drop; preserves completed bars."""
        if self._recovering:
            return
        self._recovering = True
        try:
            self.disconnect()
            with self._lock:
                self._forming = {i: None for i in self._instruments}
                self._forming_ohlc = {i: None for i in self._instruments}
            self._warmup()
            self._start_stream()
            self._recovery_needed = False
            self._last_update = time.monotonic()
        finally:
            self._recovering = False

    def is_healthy(self, stale_after_s: float = 30.0) -> bool:
        if self._recovering or self._recovery_needed:
            return False
        if self._has_any_bar and time.monotonic() - self._last_update > stale_after_s:
            return False
        return True

    def bars_advancing(self, since_ts: str | None = None) -> bool:
        with self._lock:
            self._flush_elapsed_forming_locked()
            for bars in self._bars.values():
                if bars and (since_ts is None or bars[-1][0] > since_ts):
                    return True
        return False

    def latest_ts(self) -> str | None:
        with self._lock:
            self._flush_elapsed_forming_locked()
            latest = None
            for bars in self._bars.values():
                if bars and (latest is None or bars[-1][0] > latest):
                    latest = bars[-1][0]
            return latest

    def completed_bars(self, instr: str) -> list[tuple[str, float]]:
        """Return completed bars as [(iso_ts, close)] — never an in-progress bar."""
        with self._lock:
            self._flush_elapsed_forming_locked()
            return list(self._bars.get(instr.upper(), []))

    def completed_ohlc(self, instr: str) -> list[dict[str, Any]]:
        """Return completed full-OHLC bar dicts matching ``completed_bars``."""
        with self._lock:
            self._flush_elapsed_forming_locked()
            return [dict(b) for b in self._bars_ohlc.get(instr.upper(), [])]

    def latest_completed_ohlc(self, instr: str) -> dict[str, Any] | None:
        bars = self.completed_ohlc(instr)
        return bars[-1] if bars else None

    def latest_completed(self, instr: str) -> tuple[str, float] | None:
        bars = self.completed_bars(instr)
        return bars[-1] if bars else None
