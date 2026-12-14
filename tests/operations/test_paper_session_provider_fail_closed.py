"""Task 1 (remediation): TWS/broker provider failure must fail closed.

Proves the ``TWS_PROVIDER_UNAVAILABLE`` contract for ``scripts/paper_session.py``:
a TWS (IBKR) provider that cannot connect raises a stable reason code and never
falls back to ``SimulatedAdapter``, ``AlpacaAdapter``, or ``_synthetic_prices()``.

See specifications/Execution.spec.md and specifications/FAILURE_MATRIX.md.
"""

from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest

from scripts import paper_session
from titan.execution import AdapterError


def _fake_ibkr(*, connected=True, ctor_exc=None, auth_exc=None, store=None):
    """Build an IBKRPaperAdapter replacement exercising the failure postures."""

    class _FakeIBKR:
        def __init__(self, *args, **kwargs):
            if store is not None:
                store["ctor"] = store.get("ctor", 0) + 1
            if ctor_exc is not None:
                raise ctor_exc
            self._auth_exc = auth_exc
            self._connected = connected

        def authenticate(self):
            if store is not None:
                store["auth"] = store.get("auth", 0) + 1
            if self._auth_exc is not None:
                raise self._auth_exc

        def heartbeat(self):
            return SimpleNamespace(connected=self._connected)

    return _FakeIBKR


def _spy(cls_registry_key, store):
    """Count constructions of a placeholder adapter/engine class."""

    class _Spy:
        def __init__(self, *args, **kwargs):
            store[cls_registry_key] = store.get(cls_registry_key, 0) + 1

        def heartbeat(self):
            return SimpleNamespace(connected=True)

        def _base_url(self):  # pragma: no cover - attribute parity only
            return "spy"

    return _Spy


def test_build_adapter_simulation_with_tws_heartbeat_fail_raises_fail_closed(monkeypatch):
    """(a) heartbeat.connected == False -> TWS_PROVIDER_UNAVAILABLE, never SimulatedAdapter."""
    store: dict[str, int] = {}
    monkeypatch.setattr(
        "titan.execution.ibkr_adapter.IBKRPaperAdapter",
        _fake_ibkr(connected=False),
    )
    monkeypatch.setattr(
        "titan.execution.provider_factory.SimulatedAdapter", _spy("sim", store)
    )

    with pytest.raises(AdapterError) as excinfo:
        paper_session._build_adapter("simulation", use_tws=True)

    assert "TWS_PROVIDER_UNAVAILABLE" in str(excinfo.value)
    assert store.get("sim", 0) == 0


@pytest.mark.parametrize("trigger", ["ctor", "auth"])
def test_build_adapter_simulation_with_tws_error_preserves_cause(monkeypatch, trigger):
    """(b) constructor or authenticate() exception -> TWS_PROVIDER_UNAVAILABLE with __cause__."""
    store: dict[str, int] = {}
    original = ConnectionError("tws socket refused")
    kwargs = {"ctor_exc": original} if trigger == "ctor" else {"auth_exc": original}
    monkeypatch.setattr("titan.execution.ibkr_adapter.IBKRPaperAdapter", _fake_ibkr(**kwargs))
    monkeypatch.setattr(
        "titan.execution.provider_factory.SimulatedAdapter", _spy("sim", store)
    )

    with pytest.raises(AdapterError) as excinfo:
        paper_session._build_adapter("simulation", use_tws=True)

    assert "TWS_PROVIDER_UNAVAILABLE" in str(excinfo.value)
    assert excinfo.value.__cause__ is original
    assert store.get("sim", 0) == 0


def test_build_adapter_broker_paper_with_tws_never_falls_back_to_alpaca_or_sim(monkeypatch):
    """(c) broker-paper + use_tws on TWS failure -> no AlpacaAdapter, no SimulatedAdapter."""
    store: dict[str, int] = {}
    monkeypatch.setattr(
        "titan.execution.ibkr_adapter.IBKRPaperAdapter",
        _fake_ibkr(connected=False),
    )
    monkeypatch.setattr(
        "titan.execution.provider_factory.SimulatedAdapter", _spy("sim", store)
    )
    monkeypatch.setattr(
        "titan.execution.provider_factory.create_broker_paper_adapter",
        lambda *a, **k: store.__setitem__("alpaca", store.get("alpaca", 0) + 1),
    )

    with pytest.raises(AdapterError) as excinfo:
        paper_session._build_adapter("broker-paper", use_tws=True)

    assert "TWS_PROVIDER_UNAVAILABLE" in str(excinfo.value)
    assert store.get("alpaca", 0) == 0
    assert store.get("sim", 0) == 0


@pytest.mark.parametrize(
    "argv",
    [
        ["paper_session.py", "--tws"],
        ["paper_session.py", "--broker", "tws", "--data-provider", "replay"],
    ],
)
def test_main_exits_nonzero_on_tws_failure_without_fallback(monkeypatch, tmp_path, capsys, argv):
    """(d) main() on TWS failure exits non-zero; no SimulatedAdapter, no engine."""
    store: dict[str, int] = {}
    monkeypatch.setattr(
        "titan.execution.ibkr_adapter.IBKRPaperAdapter",
        _fake_ibkr(connected=False),
    )
    monkeypatch.setattr(
        "titan.execution.provider_factory.SimulatedAdapter", _spy("sim", store)
    )
    monkeypatch.setattr(paper_session, "PaperTradingEngine", _spy("engine", store))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", argv)

    with pytest.raises(SystemExit) as excinfo:
        paper_session.main()

    captured = capsys.readouterr()
    assert excinfo.value.code != 0
    assert "TWS_PROVIDER_UNAVAILABLE" in captured.out
    assert store.get("sim", 0) == 0
    assert store.get("engine", 0) == 0


def test_strategy_runner_tws_fails_closed_on_empty_live_fetch(monkeypatch):
    """(e) TWS posture + empty fetch_to_approved -> halt, never _synthetic_prices()."""
    calls: dict[str, int] = {}
    monkeypatch.setattr(
        paper_session,
        "_synthetic_prices",
        lambda instr: calls.__setitem__("synthetic", calls.get("synthetic", 0) + 1) or [1.0, 2.0],
    )

    class _EmptyFeed:
        def fetch_to_approved(self, instrument_id):
            return []

    with pytest.raises(SystemExit) as excinfo:
        paper_session.StrategyRunner(
            ["SPY"], "simulation", live_feed=_EmptyFeed(), tws=True
        )

    assert excinfo.value.code != 0
    assert calls.get("synthetic", 0) == 0


def test_build_adapter_simulation_without_tws_still_returns_simulated(monkeypatch):
    """(f) regression guard: explicit non-TWS simulation keeps SimulatedAdapter.

    Task 3 moves construction into ``build_execution_providers``, so the seam to
    patch is the factory's ``SimulatedAdapter`` — the guarantee (a plain
    simulation still yields a simulated adapter, never a broker) is unchanged.
    """

    class _Sim:
        def heartbeat(self):
            return SimpleNamespace(connected=True)

    monkeypatch.setattr("titan.execution.provider_factory.SimulatedAdapter", _Sim)

    adapter = paper_session._build_adapter("simulation", use_tws=False)

    assert isinstance(adapter, _Sim)


def test_main_exits_on_disconnected_nonintraday_tws_data_feed(monkeypatch, tmp_path, capsys):
    """Adapter connects but the TWS daily-data feed cannot (serverVersion None) -> halt, no engine."""
    store: dict[str, int] = {}
    monkeypatch.setattr(
        "titan.execution.ibkr_adapter.IBKRPaperAdapter", _fake_ibkr(connected=True)
    )
    monkeypatch.setattr(
        "titan.execution.provider_factory.SimulatedAdapter", _spy("sim", store)
    )
    monkeypatch.setattr(paper_session, "PaperTradingEngine", _spy("engine", store))

    class _DisconnectedFeed:
        def __init__(self, *args, **kwargs):
            self._client = SimpleNamespace(serverVersion=lambda: None)

        def disconnect(self):
            return None

    monkeypatch.setattr("titan.data.tws_feed.TWSDataFeed", _DisconnectedFeed)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        sys, "argv", ["paper_session.py", "--broker", "tws", "--data-provider", "replay"]
    )

    with pytest.raises(SystemExit) as excinfo:
        paper_session.main()

    captured = capsys.readouterr()
    assert excinfo.value.code != 0
    assert "TWS_PROVIDER_UNAVAILABLE" in captured.out
    assert store.get("engine", 0) == 0


def test_build_adapter_auth_adaptererror_still_normalized(monkeypatch):
    """(g) authenticate() raising an AdapterError is still wrapped as TWS_PROVIDER_UNAVAILABLE."""
    store: dict[str, int] = {}
    original = AdapterError("IBKR authentication timeout", "authentication")
    monkeypatch.setattr(
        "titan.execution.ibkr_adapter.IBKRPaperAdapter", _fake_ibkr(auth_exc=original)
    )
    monkeypatch.setattr(
        "titan.execution.provider_factory.SimulatedAdapter", _spy("sim", store)
    )

    with pytest.raises(AdapterError) as excinfo:
        paper_session._build_adapter("simulation", use_tws=True)

    assert "TWS_PROVIDER_UNAVAILABLE" in str(excinfo.value)
    assert excinfo.value.__cause__ is original
    assert excinfo.value.classification == "connection"
    assert store.get("sim", 0) == 0
