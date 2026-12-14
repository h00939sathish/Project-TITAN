"""Single construction point for execution brokers, feeds, and policy (ADR-045).

Resolves ``(--broker, --data-provider)`` from explicit flags or the legacy
``--tws`` / ``--mode`` aliases, constructs the provider, and attaches the
Alpaca compliance policy whenever the broker is Alpaca. Invalid or unsafe
combinations raise before an engine exists; realtime providers never fall back
silently to static data.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Optional, Sequence

from titan.data.alpaca_realtime_feed import AlpacaRealtimeFeed
from titan.execution._broker_types import AdapterError
from titan.execution.alpaca_adapter import create_broker_paper_adapter
from titan.execution.simulated_adapter import SimulatedAdapter
from titan.risk.alpaca_compliance import AlpacaComplianceGate

BROKERS = ("simulated", "alpaca", "tws")
DATA_PROVIDERS = ("replay", "alpaca-iex", "alpaca-sip", "tws")

AdapterFactory = Callable[[str], Any]
FeedFactory = Callable[[str, tuple[str, ...], str], Any]


@dataclass(frozen=True)
class ResolvedProviderConfig:
    """The provider pair a runner actually resolved, for logging and tests."""

    broker: str
    data_provider: str
    instruments: tuple[str, ...]
    bar_size: str


def _resolve_broker(broker: Optional[str], mode: Optional[str], tws: bool) -> str:
    if broker is not None:
        return broker.strip().lower()
    if tws:
        return "tws"
    if mode == "broker-paper":
        return "alpaca"
    return "simulated"


def _resolve_data_provider(
    data_provider: Optional[str], broker: str, data_feed: str
) -> str:
    if data_provider is not None:
        return data_provider.strip().lower()
    if broker == "tws":
        return "tws"
    if broker == "alpaca":
        return f"alpaca-{(data_feed or 'iex').strip().lower()}"
    return "replay"


def build_execution_providers(
    *,
    broker: Optional[str] = None,
    data_provider: Optional[str] = None,
    mode: Optional[str] = None,
    tws: bool = False,
    instruments: Sequence[str] = (),
    bar_size: str = "5 mins",
    data_feed: str = "iex",
    adapter_factory: Optional[AdapterFactory] = None,
    feed_factory: Optional[FeedFactory] = None,
) -> tuple[Any, Optional[Any], Optional[AlpacaComplianceGate], ResolvedProviderConfig]:
    """Build ``(adapter, feed, compliance_policy, resolved_config)`` fail-closed."""
    resolved_broker = _resolve_broker(broker, mode, tws)
    resolved_provider = _resolve_data_provider(data_provider, resolved_broker, data_feed)

    if resolved_broker not in BROKERS:
        raise ValueError(
            f"unknown_broker: {resolved_broker!r}; expected one of {BROKERS}"
        )
    if resolved_provider not in DATA_PROVIDERS:
        raise ValueError(
            f"unknown_data_provider: {resolved_provider!r}; expected one of {DATA_PROVIDERS}"
        )

    resolved_instruments = tuple(
        s.strip().upper() for s in instruments if s and s.strip()
    )
    if resolved_provider != "replay" and not resolved_instruments:
        raise ValueError(
            f"empty_instruments: data_provider {resolved_provider!r} requires instruments"
        )

    if adapter_factory is not None:
        adapter = adapter_factory(resolved_broker)
    elif resolved_broker == "simulated":
        adapter = SimulatedAdapter()
    elif resolved_broker == "alpaca":
        adapter = create_broker_paper_adapter()
    else:
        from titan.execution.ibkr_adapter import IBKRPaperAdapter

        try:
            adapter = IBKRPaperAdapter()
            adapter.authenticate()
            health = adapter.heartbeat()
        except Exception as exc:
            raise AdapterError(
                f"TWS_PROVIDER_UNAVAILABLE: {exc}", "connection"
            ) from exc
        if not getattr(health, "connected", False):
            raise AdapterError(
                "TWS_PROVIDER_UNAVAILABLE: IBKR adapter heartbeat failed",
                "connection",
            )

    if resolved_provider == "replay":
        feed = None
    elif feed_factory is not None:
        feed = feed_factory(resolved_provider, resolved_instruments, bar_size)
    elif resolved_provider.startswith("alpaca-"):
        feed = AlpacaRealtimeFeed(
            list(resolved_instruments),
            bar_size=bar_size,
            data_feed=resolved_provider.split("-", 1)[1],
        )
    else:
        from titan.data.tws_feed import TWSRealtimeFeed

        feed = TWSRealtimeFeed(list(resolved_instruments), bar_size=bar_size)

    compliance_policy = (
        AlpacaComplianceGate() if resolved_broker == "alpaca" else None
    )
    resolved_config = ResolvedProviderConfig(
        broker=resolved_broker,
        data_provider=resolved_provider,
        instruments=resolved_instruments,
        bar_size=bar_size,
    )
    return adapter, feed, compliance_policy, resolved_config
