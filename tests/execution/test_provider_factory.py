"""Provider factory and RealtimeFeed contract tests (ADR-045)."""

from __future__ import annotations

import pytest

from titan.data.alpaca_realtime_feed import AlpacaRealtimeFeed
from titan.data.realtime_protocol import RealtimeFeed
from titan.data.tws_feed import TWSRealtimeFeed
from titan.execution.provider_factory import build_execution_providers
from titan.risk.alpaca_compliance import AlpacaComplianceGate

INSTRUMENTS = ["spy", "qqq"]


def _adapter(broker: str) -> str:
    return f"adapter:{broker}"


def _feed(provider: str, instruments: tuple[str, ...], bar_size: str) -> str:
    return f"feed:{provider}:{','.join(instruments)}:{bar_size}"


def _build(**kwargs):
    defaults = dict(
        instruments=INSTRUMENTS,
        adapter_factory=_adapter,
        feed_factory=_feed,
    )
    return build_execution_providers(**{**defaults, **kwargs})


def test_realtime_feeds_satisfy_the_protocol():
    assert isinstance(object.__new__(TWSRealtimeFeed), RealtimeFeed)
    assert isinstance(object.__new__(AlpacaRealtimeFeed), RealtimeFeed)
    assert not isinstance(object(), RealtimeFeed)


def test_legacy_tws_flag_resolves_both_slots_to_tws():
    adapter, feed, policy, config = _build(tws=True)
    assert adapter == "adapter:tws"
    assert feed == "feed:tws:SPY,QQQ:5 mins"
    assert policy is None
    assert (config.broker, config.data_provider) == ("tws", "tws")


def test_broker_paper_mode_resolves_alpaca_with_iex_default():
    adapter, feed, policy, config = _build(mode="broker-paper")
    assert adapter == "adapter:alpaca"
    assert feed == "feed:alpaca-iex:SPY,QQQ:5 mins"
    assert isinstance(policy, AlpacaComplianceGate)
    assert (config.broker, config.data_provider) == ("alpaca", "alpaca-iex")


def test_broker_paper_mode_honours_legacy_data_feed_sip():
    _, feed, _, config = _build(mode="broker-paper", data_feed="sip")
    assert feed == "feed:alpaca-sip:SPY,QQQ:5 mins"
    assert config.data_provider == "alpaca-sip"


def test_simulation_defaults_to_simulated_and_replay_without_feed_or_policy():
    adapter, feed, policy, config = _build(mode="simulation")
    assert adapter == "adapter:simulated"
    assert feed is None
    assert policy is None
    assert config.data_provider == "replay"


@pytest.mark.parametrize(
    ("broker", "provider", "policy_expected"),
    [
        ("simulated", "replay", False),
        ("simulated", "alpaca-iex", False),
        ("alpaca", "alpaca-iex", True),
        ("alpaca", "alpaca-sip", True),
        ("alpaca", "replay", True),
        ("tws", "tws", False),
        ("tws", "alpaca-iex", False),
    ],
)
def test_explicit_matrix_combinations(broker, provider, policy_expected):
    adapter, feed, policy, config = _build(broker=broker, data_provider=provider)
    assert adapter == f"adapter:{broker}"
    assert feed == (None if provider == "replay" else f"feed:{provider}:SPY,QQQ:5 mins")
    assert (policy is not None) is policy_expected
    assert (config.broker, config.data_provider) == (broker, provider)


def test_explicit_flags_override_legacy_aliases():
    _, _, _, config = _build(
        broker="tws", data_provider="alpaca-sip", mode="broker-paper", tws=False
    )
    assert (config.broker, config.data_provider) == ("tws", "alpaca-sip")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"broker": "paper-plus"},
        {"data_provider": "csv-magic"},
        {"mode": "broker-paper", "data_feed": "stale-ta"},
    ],
)
def test_unknown_provider_names_fail_closed(kwargs):
    with pytest.raises(ValueError, match="unknown_(broker|data_provider)"):
        _build(**kwargs)


def test_realtime_provider_requires_instruments():
    with pytest.raises(ValueError, match="empty_instruments"):
        _build(instruments=[], tws=True)


def test_empty_instrument_names_are_dropped_and_normalized():
    _, feed, _, config = _build(broker="alpaca", data_provider="alpaca-iex", instruments=[" spy ", ""])
    assert config.instruments == ("SPY",)
    assert feed == "feed:alpaca-iex:SPY:5 mins"
