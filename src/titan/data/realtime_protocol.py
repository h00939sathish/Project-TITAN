"""Structural contract for realtime intraday bar feeds (ADR-045).

``TWSRealtimeFeed`` and ``AlpacaRealtimeFeed`` already expose these
primitives and back ``FeedHealthSnapshot`` (ADR-019). Declaring the protocol
here lets the provider factory, the release gate, and new providers agree on
one interface without inheritance.
"""

from __future__ import annotations

from typing import Any, Optional, Protocol, runtime_checkable


@runtime_checkable
class RealtimeFeed(Protocol):
    """A completed-bar feed with health, recovery, and watermark accessors."""

    def is_healthy(self, stale_after_s: float = 30.0) -> bool: ...

    def needs_recovery(self) -> bool: ...

    def recover(self) -> None: ...

    def bars_advancing(self, since_ts: Optional[str] = None) -> bool: ...

    def latest_ts(self) -> Optional[str]: ...

    def completed_bars(self, instr: str) -> list[tuple[str, float]]: ...

    def completed_ohlc(self, instr: str) -> list[dict[str, Any]]: ...

    def latest_completed_ohlc(self, instr: str) -> Optional[dict[str, Any]]: ...

    def latest_completed(self, instr: str) -> Optional[tuple[str, float]]: ...

    def disconnect(self) -> None: ...
