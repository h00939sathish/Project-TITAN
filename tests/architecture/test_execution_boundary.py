"""Execution-boundary enforcement (ADR-028; remediation Task 2).

Canonical production path::

    TradeIntent -> PaperTradingEngine.submit_intent() -> RiskGate -> BrokerAdapter.place_order()

This suite freezes the order-capable surface so the boundary is proven, not assumed:

1. Mutating broker calls and adapter construction in ``src/titan`` stay inside the
   execution package (the only order authority).
2. Trading-SDK imports are limited to the paper adapters and explicitly classified
   read-only query modules.
3. Every order-capable file in ``scripts/`` and ``dashboard/`` is inventoried with a
   classification. New unclassified files fail CI. Only test-only diagnostics and the
   documented operator incident tool may call a broker directly.
4. Rejected intents produce zero adapter calls.

See specifications/Execution.spec.md and
knowledge/certifications/2026-12-04-execution-boundary-inventory.md.
"""

from __future__ import annotations

import ast
import json
import uuid
import warnings
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from titan._core import Money, RiskConfig, TradeIntent
from titan.execution.engine import PaperConfig, PaperTradingEngine
from titan.research.db import ResearchDB
from titan.research.qualification import QualifiedStrategyPool
from titan.strategies.registry import get_registry
from tests.fixtures.session_init import initialize_fresh

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = REPO_ROOT / "src" / "titan"
SCRIPTS_ROOT = REPO_ROOT / "scripts"
DASHBOARD_ROOT = REPO_ROOT / "dashboard"
EQ_009_BUNDLE = REPO_ROOT / "research" / "equities" / "results" / "EQ-009-evidence-bundle.json"

MUTATING_BROKER_METHODS = frozenset({
    "place_order",
    "submit_order",
    "cancel_order",
    "cancel_order_by_id",
    "cancel_orders",
    "replace_order_by_id",
    "close_position",
    "close_all_positions",
    "exercise_options_position",
    "placeOrder",
    "cancelOrder",
    "reqGlobalCancel",
    "exerciseOptions",
})
TRADING_SDK_PREFIXES = ("alpaca.trading", "ibapi")
ADAPTER_CONSTRUCTORS = frozenset({
    "AlpacaAdapter",
    "IBKRPaperAdapter",
    "create_broker_paper_adapter",
})
SIMULATED_ADAPTER = "SimulatedAdapter"
ENGINE_CONSTRUCTOR = "PaperTradingEngine"

READ_ONLY = "read-only broker query"
CANONICAL = "canonical engine path"
SIMULATION = "simulation-only"
TEST_ONLY = "test-only operator diagnostic"
OPERATOR_INCIDENT = "operator incident response (documented exception)"

# Frozen inventory. Adding an order-capable file requires classifying it here and
# recording the evidence in the boundary inventory.
SCRIPT_INVENTORY = {
    "backtest_multitimeframe.py": SIMULATION,
    "backtest_smoke.py": SIMULATION,
    "daily_telegram_report.py": READ_ONLY,
    "hourly_council_telegram_daemon.py": READ_ONLY,
    "ibkr_check_connection.py": READ_ONLY,
    "init_session.py": CANONICAL,
    "inspect_alpaca_account.py": READ_ONLY,
    "ops_test_live.py": TEST_ONLY,
    "paper_session.py": CANONICAL,
    "papertrade.py": CANONICAL,
    "pull_tws_daily.py": READ_ONLY,
    "pull_tws_history.py": READ_ONLY,
    "reconcile_and_cancel.py": OPERATOR_INCIDENT,
    "run_eod_debate.py": READ_ONLY,
    "run_live_paper_session.py": CANONICAL,
    "run_tournament_dashboard.py": READ_ONLY,
    "schedule_alpaca_rebalance.py": READ_ONLY,
}
DASHBOARD_INVENTORY = {
    "server.py": READ_ONLY,
}
# Trading SDK imports allowed in production source. Everything else must use the
# canonical engine or an adapter; read-only modules may only query.
SRC_TRADING_SDK_ALLOWLIST = {
    "src/titan/execution/alpaca_adapter.py": "Alpaca paper adapter (order authority)",
    "src/titan/execution/ibkr_adapter.py": "IBKR paper adapter (order authority)",
    "src/titan/data/tws_feed.py": "read-only IBKR market-data feed",
    "src/titan/operations/alpaca_eod_facts.py": "read-only Alpaca order queries",
}


def _parse(path: Path) -> ast.Module:
    with warnings.catch_warnings():
        # Some research scripts contain legacy invalid escape sequences; they are
        # unrelated to the boundary scan.
        warnings.simplefilter("ignore", SyntaxWarning)
        return ast.parse(path.read_text(encoding="utf-8"))


def _broker_surface(path: Path) -> dict[str, list[str]]:
    tree = _parse(path)
    calls: list[str] = []
    imports: list[str] = []
    adapters: list[str] = []
    simulated: list[str] = []
    engines: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr in MUTATING_BROKER_METHODS:
                calls.append(f"{func.attr}@{node.lineno}")
            name = (
                func.id
                if isinstance(func, ast.Name)
                else func.attr
                if isinstance(func, ast.Attribute)
                else ""
            )
            if name in ADAPTER_CONSTRUCTORS:
                adapters.append(f"{name}@{node.lineno}")
            if name == SIMULATED_ADAPTER:
                simulated.append(f"{name}@{node.lineno}")
            if name == ENGINE_CONSTRUCTOR:
                engines.append(f"{ENGINE_CONSTRUCTOR}@{node.lineno}")
        elif isinstance(node, ast.ImportFrom):
            if node.module and any(
                node.module == p or node.module.startswith(p + ".")
                for p in TRADING_SDK_PREFIXES
            ):
                imports.append(f"{node.module}@{node.lineno}")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if any(
                    alias.name == p or alias.name.startswith(p + ".")
                    for p in TRADING_SDK_PREFIXES
                ):
                    imports.append(f"{alias.name}@{node.lineno}")
    return {
        "calls": calls,
        "imports": imports,
        "adapters": adapters,
        "simulated": simulated,
        "engines": engines,
    }


def _python_files(root: Path):
    for path in sorted(root.rglob("*.py")):
        if "__pycache__" not in path.parts:
            yield path


def _has_surface(surface: dict[str, list[str]]) -> bool:
    return any(surface.values())


def test_source_order_calls_stay_inside_execution_package() -> None:
    violations: list[str] = []
    for path in _python_files(SRC_ROOT):
        surface = _broker_surface(path)
        rel = path.relative_to(REPO_ROOT).as_posix()
        if surface["calls"] and not rel.startswith("src/titan/execution/"):
            violations.extend(f"{rel}:{call}" for call in surface["calls"])
        if surface["adapters"] and not rel.startswith("src/titan/execution/"):
            violations.extend(f"{rel}:{ctor}" for ctor in surface["adapters"])
    assert not violations, (
        "mutating broker calls / adapter construction outside the execution package: "
        + ", ".join(violations)
    )


def test_source_trading_sdk_imports_are_allowlisted() -> None:
    violations: list[str] = []
    for path in _python_files(SRC_ROOT):
        surface = _broker_surface(path)
        if not surface["imports"]:
            continue
        rel = path.relative_to(REPO_ROOT).as_posix()
        if rel not in SRC_TRADING_SDK_ALLOWLIST:
            violations.append(f"{rel}: {surface['imports']}")
    assert not violations, (
        "trading-SDK imports outside the adapter/read-only allowlist: "
        + "; ".join(violations)
    )


def test_scripts_order_capable_surface_is_inventoried() -> None:
    violations: list[str] = []
    for path in _python_files(SCRIPTS_ROOT):
        surface = _broker_surface(path)
        if not _has_surface(surface):
            continue
        rel = path.relative_to(REPO_ROOT).as_posix()
        classification = SCRIPT_INVENTORY.get(path.name)
        if classification is None:
            violations.append(
                f"{rel}: unclassified order-capable surface {surface} — classify it "
                "in SCRIPT_INVENTORY and the boundary inventory, or route it through "
                "PaperTradingEngine"
            )
            continue
        if surface["calls"] and classification not in (TEST_ONLY, OPERATOR_INCIDENT):
            violations.append(
                f"{rel}: direct broker call in a {classification!r} file: "
                f"{surface['calls']}"
            )
        if surface["adapters"] and classification == SIMULATION:
            violations.append(
                f"{rel}: broker adapter construction in a {classification!r} file: "
                f"{surface['adapters']}"
            )
    assert not violations, "; ".join(violations)


def test_dashboard_broker_surface_is_read_only() -> None:
    violations: list[str] = []
    for path in _python_files(DASHBOARD_ROOT):
        surface = _broker_surface(path)
        if not _has_surface(surface):
            continue
        rel = path.relative_to(REPO_ROOT).as_posix()
        if surface["calls"] or surface["adapters"] or surface["engines"]:
            violations.append(f"{rel}: mutating broker surface {surface}")
        if surface["imports"] and path.name not in DASHBOARD_INVENTORY:
            violations.append(f"{rel}: unclassified trading-SDK import {surface['imports']}")
    assert not violations, "; ".join(violations)


def test_scanner_detects_known_order_paths() -> None:
    """Guard against a silently empty scan (the 'exists but not wired' failure)."""
    live = _broker_surface(SCRIPTS_ROOT / "ops_test_live.py")
    assert any(call.startswith("place_order@") for call in live["calls"])
    engine = _broker_surface(SRC_ROOT / "execution" / "engine.py")
    assert any(call.startswith("place_order@") for call in engine["calls"])


class _RecordingAdapter:
    """Spy adapter: records any broker-boundary contact instead of routing."""

    def __init__(self) -> None:
        self.submitted: list[object] = []
        self.heartbeats = 0
        self.authenticate_calls = 0

    def heartbeat(self):
        self.heartbeats += 1
        return SimpleNamespace(connected=True)

    def authenticate(self):
        # start() contacts the adapter here; a spy session keeps the engine
        # "armed" without any real broker. Recorded so a test can assert the
        # adapter was only ever asked to authenticate, never to route an order.
        self.authenticate_calls += 1
        return SimpleNamespace(
            session_id="spy-session",
            created_at=datetime.now(timezone.utc).isoformat(),
        )

    def tick(self, order_id):
        # Only consulted for open orders; none are ever placed through the spy.
        return None

    def place_order(self, intent):
        self.submitted.append(intent)
        return SimpleNamespace(accepted=False, rejection_reason="spy adapter")


def _engine(tmp_path: Path, adapter: _RecordingAdapter) -> PaperTradingEngine:
    risk_config = RiskConfig(
        ["EURUSD"],
        Money("50000", "USD"),
        1000,
        5000,
        Money("100000", "USD"),
        0.10,
        Money("5000", "USD"),
        5000,
        100,
    )
    config = PaperConfig(
        risk_config=risk_config,
        account_id="paper-1",
        state_path=str(tmp_path / "execution_state.json"),
    )
    return PaperTradingEngine(config, adapter)


def _intent() -> TradeIntent:
    return TradeIntent(
        strategy_id="boundary-test",
        strategy_package_digest="a" * 64,
        account_id="paper-1",
        instrument_id="EURUSD",
        side="BUY",
        quantity="1",
        order_type="MARKET",
        time_in_force="DAY",
        risk_profile_version="1.0",
        market_data_timestamp=datetime.now(timezone.utc).isoformat(),
        price="1.0500",
    )


def _correlation_id() -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "boundary-test:2026-12-04"))


def test_uncertified_intent_never_reaches_adapter(tmp_path) -> None:
    """Qualification is enforced by certificate possession: no certificate, no route."""
    adapter = _RecordingAdapter()
    engine = _engine(tmp_path, adapter)

    with pytest.raises(ValueError, match="(?i)certificate"):
        engine.submit_intent(_intent(), correlation_id=_correlation_id())

    assert adapter.submitted == []


def test_fail_closed_session_rejects_certified_intent_before_adapter(
    tmp_path, sign_uncertified_intents
) -> None:
    """A fresh engine fails closed (Halted); even a certified intent cannot route."""
    adapter = _RecordingAdapter()
    engine = _engine(tmp_path, adapter)

    result = engine.submit_intent(_intent(), correlation_id=_correlation_id())

    assert result.accepted is False
    assert result.rejection_reason
    assert adapter.submitted == []


def _crossover_series() -> list[float]:
    # A down-then-up ramp that makes the fast MA cross above the slow MA: a pool
    # that *did* load these strategies fires here (see the force-loaded negative
    # control below), so an empty/blocked pool staying silent is a real signal,
    # not an inert price series.
    down = [2.00 - 0.01 * i for i in range(40)]
    up = [down[-1] + 0.02 * i for i in range(40)]
    return down + up


def test_unqualified_and_negative_result_strategies_never_reach_the_adapter(
    tmp_path,
) -> None:
    """Regression: CANDIDATE / FAILED / absorbing ``negative_result`` rows are
    skipped by :meth:`QualifiedStrategyPool.load_qualified` *before* the
    registry-membership check, so they can never vote, emit an intent, or touch
    a broker adapter — even across a series that would otherwise fire the signal.

    This freezes the ADR-022 gate-only qualification invariant and the
    ADR-029/030 absorbing-negative-result guarantee at the execution boundary.
    """
    db_path = tmp_path / "research.db"
    db = ResearchDB(str(db_path))
    # Registered strategy ids, so a leak here can only be a *status* failure.
    db.set_qualification("ma-crossover", status="CANDIDATE")
    db.set_qualification("mean-reversion", status="FAILED")
    db.set_qualification("rsi", status="negative_result")
    db.close()

    registered = get_registry().list_ids()
    assert {"ma-crossover", "mean-reversion", "rsi"}.issubset(registered), (
        "premise: these must be registered ids, else the empty pool would not "
        "prove the *status* gate"
    )

    pool = QualifiedStrategyPool(db_path=str(db_path), account_id="paper-1")
    loaded = pool.load_qualified(include_watchlist=True)

    assert loaded == [], f"unqualified/negative strategies leaked into the pool: {loaded}"
    assert pool.active_count == 0

    adapter = _RecordingAdapter()
    engine = _engine(tmp_path, adapter)
    initialize_fresh(engine)
    engine.start()
    try:
        assert adapter.authenticate_calls == 1  # armed via adapter, but never routed
        assert adapter.submitted == []
        for price in _crossover_series():
            decision = pool.on_price("SPY", price)
            if decision is not None:  # defensive: an empty pool must never emit
                engine.submit_intent(decision, correlation_id=_correlation_id())
            assert decision is None, (
                f"blocked pool emitted an intent at {price}: {decision}"
            )
        assert pool.qualified_ids == []
        assert adapter.submitted == [], (
            "unqualified/negative-result strategy reached the broker adapter"
        )

        # Negative control: force-loading the SAME ids (bypasses the status gate)
        # makes this exact series *emit intents*, proving the silence above is the
        # qualification status — not an inert price series or a dead pool. These
        # intents are only captured here, never submitted to the engine.
        force = QualifiedStrategyPool(db_path=str(db_path), account_id="paper-1")
        assert force.load_explicit(["ma-crossover", "mean-reversion", "rsi"]) == [
            "ma-crossover",
            "mean-reversion",
            "rsi",
        ]
        assert force.active_count == 3
        fired = [x for x in _crossover_series() if force.on_price("SPY", x) is not None]
        assert fired, "force-loaded pool should emit intents on the crossover series"
        assert adapter.submitted == []  # capturing, never routing, the control intents
    finally:
        engine.stop()


def test_load_qualified_still_admits_qualified_status(tmp_path) -> None:
    """Positive control for the pool gate: a QUALIFIED row *is* loaded, proving
    the block in the sibling test is the qualification status — not a dead pool,
    a missing DB, or an unregistered strategy id."""
    db_path = tmp_path / "research.db"
    db = ResearchDB(str(db_path))
    db.set_qualification("ma-crossover", status="QUALIFIED")
    db.close()

    pool = QualifiedStrategyPool(db_path=str(db_path), account_id="paper-1")
    loaded = pool.load_qualified(include_watchlist=True)

    assert loaded == ["ma-crossover"], loaded
    assert pool.active_count == 1


def test_no_registered_strategy_carries_a_baked_qualification() -> None:
    """ADR-022: every registration ships ``qualified_variants == frozenset()`` so
    QUALIFIED can only be granted by the promotion gate writing the research DB,
    never hardcoded at import time."""
    registry = get_registry()
    strategy_ids = registry.list_ids()
    assert strategy_ids, "strategy registry is empty — scanner is silently passing"
    baked = [
        sid
        for sid in strategy_ids
        if registry.get(sid).qualified_variants != frozenset()
    ]
    assert not baked, f"strategies with baked-in qualification: {baked}"


def test_eq009_is_persistently_an_absorbing_negative_result() -> None:
    """ADR-029/030: the EQ-009 evidence bundle must remain a ``negative_result``
    with an explicit mechanism-failure classification; a silent flip back to a
    promotable verdict is what this guards against."""
    assert EQ_009_BUNDLE.exists(), f"missing EQ-009 evidence bundle at {EQ_009_BUNDLE}"
    bundle = json.loads(EQ_009_BUNDLE.read_text(encoding="utf-8"))
    assert bundle["gates"]["verdict"] == "negative_result"
    assert bundle["gates"]["failure_mode"] == "mechanism_failure"


def test_uncertified_negative_result_intent_never_reaches_armed_adapter(
    tmp_path,
) -> None:
    """An uncertified ``EQ-009`` (absorbing-negative) intent is refused *durably*
    with zero adapter submissions even when the engine is armed, started and
    connected to the spy — the certificate gate precedes any broker routing."""
    adapter = _RecordingAdapter()
    engine = _engine(tmp_path, adapter)
    initialize_fresh(engine)
    engine.start()

    eq009 = TradeIntent(
        strategy_id="EQ-009",
        strategy_package_digest="b" * 64,
        account_id="paper-1",
        instrument_id="EURUSD",
        side="BUY",
        quantity="1",
        order_type="MARKET",
        time_in_force="DAY",
        risk_profile_version="1.0",
        market_data_timestamp=datetime.now(timezone.utc).isoformat(),
        price="1.0500",
        certificate_ref=None,
    )
    try:
        with pytest.raises(ValueError, match="(?i)certificate"):
            engine.submit_intent(eq009, correlation_id=_correlation_id())

        assert adapter.submitted == [], (
            "uncertified EQ-009 intent reached the broker adapter"
        )
    finally:
        engine.stop()
