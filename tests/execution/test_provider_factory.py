"""Provider factory and RealtimeFeed contract tests (ADR-045)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from titan.data.alpaca_realtime_feed import AlpacaRealtimeFeed
from titan.data.realtime_protocol import RealtimeFeed
from titan.data.tws_feed import TWSRealtimeFeed
from titan.execution import AdapterError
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


# --- ADR-045 remediation Task 3: factory is authoritative for TWS fail-closed ---


def _fake_ibkr(*, connected=True, ctor_exc=None, auth_exc=None, hb_exc=None, store=None):
    """Build an IBKRPaperAdapter replacement exercising the failure postures.

    ``store`` records counts so tests can assert which lifecycle hooks the
    factory actually invokes on the default (no ``adapter_factory``) path.
    """

    class _FakeIBKR:
        def __init__(self, *args, **kwargs):
            if store is not None:
                store["ctor"] = store.get("ctor", 0) + 1
            if ctor_exc is not None:
                raise ctor_exc
            self._auth_exc = auth_exc
            self._hb_exc = hb_exc
            self._connected = connected

        def authenticate(self):
            if store is not None:
                store["auth"] = store.get("auth", 0) + 1
            if self._auth_exc is not None:
                raise self._auth_exc

        def heartbeat(self):
            if store is not None:
                store["hb"] = store.get("hb", 0) + 1
            if self._hb_exc is not None:
                raise self._hb_exc
            return SimpleNamespace(connected=self._connected)

    return _FakeIBKR


def _patch_sim_counter(monkeypatch, store):
    """Ensure the factory's simulated default never runs when a broker is required."""

    class _NeverSim:
        def __init__(self, *a, **k):
            store["sim"] = store.get("sim", 0) + 1

    monkeypatch.setattr("titan.execution.provider_factory.SimulatedAdapter", _NeverSim)


def test_default_tws_path_authenticates_and_heartbeats_before_returning(monkeypatch):
    """(h) With no adapter_factory, the TWS default must authenticate + heartbeat."""
    store: dict[str, int] = {}
    monkeypatch.setattr("titan.execution.ibkr_adapter.IBKRPaperAdapter", _fake_ibkr(store=store))
    _patch_sim_counter(monkeypatch, store)

    adapter, feed, policy, config = build_execution_providers(
        broker="tws", data_provider="replay", instruments=("SPY",)
    )

    assert store == {"ctor": 1, "auth": 1, "hb": 1}
    assert store.get("sim", 0) == 0
    assert adapter.__class__.__name__ == "_FakeIBKR"
    assert feed is None
    assert policy is None
    assert (config.broker, config.data_provider) == ("tws", "replay")


@pytest.mark.parametrize("trigger", ["ctor", "auth", "heartbeat"])
def test_default_tws_path_fails_closed_and_preserves_cause(monkeypatch, trigger):
    """(i) Any default TWS construction/auth error raises TWS_PROVIDER_UNAVAILABLE."""
    store: dict[str, int] = {}
    original = ConnectionError("tws socket refused")
    kwargs = {
        "ctor": {"ctor_exc": original},
        "auth": {"auth_exc": original},
        "heartbeat": {"hb_exc": original},
    }[trigger]
    monkeypatch.setattr(
        "titan.execution.ibkr_adapter.IBKRPaperAdapter",
        _fake_ibkr(**kwargs, store=store),
    )
    _patch_sim_counter(monkeypatch, store)

    with pytest.raises(AdapterError) as excinfo:
        build_execution_providers(broker="tws", data_provider="replay", instruments=("SPY",))

    assert "TWS_PROVIDER_UNAVAILABLE" in str(excinfo.value)
    assert excinfo.value.classification == "connection"
    assert excinfo.value.__cause__ is original
    assert store.get("sim", 0) == 0


def test_default_tws_path_rejects_disconnected_heartbeat(monkeypatch):
    """(j) heartbeat.connected == False on the default path raises TWS_PROVIDER_UNAVAILABLE."""
    store: dict[str, int] = {}
    monkeypatch.setattr(
        "titan.execution.ibkr_adapter.IBKRPaperAdapter",
        _fake_ibkr(connected=False, store=store),
    )
    _patch_sim_counter(monkeypatch, store)

    with pytest.raises(AdapterError) as excinfo:
        build_execution_providers(broker="tws", data_provider="replay", instruments=("SPY",))

    assert "TWS_PROVIDER_UNAVAILABLE" in str(excinfo.value)
    assert "heartbeat" in str(excinfo.value).lower()
    assert store.get("sim", 0) == 0


def test_legacy_tws_flag_resolves_through_factory_default(monkeypatch):
    """(k) ``tws=True`` alone must trigger the same authenticated default path."""
    store: dict[str, int] = {}
    monkeypatch.setattr(
        "titan.execution.ibkr_adapter.IBKRPaperAdapter",
        _fake_ibkr(connected=False, store=store),
    )
    _patch_sim_counter(monkeypatch, store)

    with pytest.raises(AdapterError, match="TWS_PROVIDER_UNAVAILABLE"):
        build_execution_providers(tws=True, data_provider="replay", instruments=("SPY",))

    assert store.get("ctor", 0) == 1
    assert store.get("sim", 0) == 0


def test_explicit_adapter_factory_owns_the_build(monkeypatch):
    """(l) A runner-supplied adapter_factory bypasses the default TWS auth path.

    This documents the seam contract: when the caller injects a factory, it owns
    the authentication/heartbeat posture; the factory does not layer extra calls.
    """
    store: dict[str, int] = {}

    class _NeverIBKR:
        def __init__(self, *a, **k):
            store["ctor"] = store.get("ctor", 0) + 1

    monkeypatch.setattr("titan.execution.ibkr_adapter.IBKRPaperAdapter", _NeverIBKR)

    adapter, _, _, config = build_execution_providers(
        broker="tws",
        data_provider="replay",
        instruments=("SPY",),
        adapter_factory=lambda broker: f"adapter:{broker}",
    )

    assert adapter == "adapter:tws"
    assert store.get("ctor", 0) == 0
    assert config.broker == "tws"


def test_alpaca_default_factory_constructs_once(monkeypatch):
    """(m) Default Alpaca path uses create_broker_paper_adapter and attaches the compliance gate."""
    calls: list[int] = []

    def _create():
        calls.append(1)
        return SimpleNamespace(_base_url="https://paper-api.alpaca.markets")

    monkeypatch.setattr("titan.execution.provider_factory.create_broker_paper_adapter", _create)
    adapter, feed, policy, config = build_execution_providers(
        broker="alpaca", data_provider="replay", instruments=("SPY",)
    )
    assert len(calls) == 1
    assert adapter is not None
    assert isinstance(policy, AlpacaComplianceGate)
    assert feed is None
    assert config.broker == "alpaca"


def test_alpaca_factory_wraps_credential_failure(monkeypatch):
    """(n) Missing credentials surface as an AdapterError before any engine exists."""

    def _raise():
        raise AdapterError("APCA_API_KEY_ID / APCA_API_SECRET_KEY not set", "authentication")

    monkeypatch.setattr("titan.execution.provider_factory.create_broker_paper_adapter", _raise)
    with pytest.raises(AdapterError, match="APCA_API_KEY_ID"):
        build_execution_providers(broker="alpaca", data_provider="replay", instruments=("SPY",))
