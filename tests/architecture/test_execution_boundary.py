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
import uuid
import warnings
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from titan._core import Money, RiskConfig, TradeIntent
from titan.execution.engine import PaperConfig, PaperTradingEngine

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = REPO_ROOT / "src" / "titan"
SCRIPTS_ROOT = REPO_ROOT / "scripts"
DASHBOARD_ROOT = REPO_ROOT / "dashboard"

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

    def heartbeat(self):
        self.heartbeats += 1
        return SimpleNamespace(connected=True)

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
