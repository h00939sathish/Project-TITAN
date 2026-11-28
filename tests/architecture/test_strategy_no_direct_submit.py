"""Architecture checks: the equity rebalance strategy path must never submit orders directly.

Only the canonical execution engine (via :class:`TradeIntent` proposals and a valid,
non-revoked execution certificate) holds submission authority. The daily rebalance
orchestrator and the live paper session driver are strategy/orchestration code: they
may emit proposals, but they must not import the broker SDK or call
``submit_order`` / ``place_order`` / ``TradingClient`` directly.

See specifications/Execution.spec.md "Paper rebalance integration (ADR-028)".
"""

from __future__ import annotations

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

# Strategy/orchestration files in the rebalance path (not the execution dispatcher,
# which is the canonical engine layer and is allowed to own broker submission).
REBALANCE_STRATEGY_PATHS = (
    Path("src/titan/operations/daily_rebalance.py"),
    Path("scripts/run_live_paper_session.py"),
)

BROKER_SDK_MODULES = ("alpaca.trading.client", "alpaca.trading")
BROKER_SDK_SYMBOLS = ("TradingClient",)
DIRECT_SUBMIT_METHODS = ("submit_order", "place_order")


def _imports_broker_sdk(tree: ast.AST) -> list[str]:
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.module and any(node.module == m or node.module.startswith(m + ".") for m in BROKER_SDK_MODULES):
                for alias in node.names:
                    violations.append(f"{node.module}.{alias.name} (line {node.lineno})")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name and any(alias.name == m or alias.name.startswith(m + ".") for m in BROKER_SDK_MODULES):
                    violations.append(f"import {alias.name} (line {alias.lineno})")
    return violations


def _calls_named(tree: ast.AST, method_name: str) -> list[ast.Call]:
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == method_name
    ]


def test_rebalance_strategy_does_not_import_broker_sdk() -> None:
    """Strategy/orchestration code must not import the Alpaca broker SDK."""
    violations: list[str] = []
    for relative_path in REBALANCE_STRATEGY_PATHS:
        source_path = REPO_ROOT / relative_path
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        for detail in _imports_broker_sdk(tree):
            violations.append(f"{relative_path}:{detail}")
    assert not violations, (
        "rebalance strategy path imports the broker SDK (must emit TradeIntent "
        "proposals only): " + "; ".join(violations)
    )


def test_rebalance_strategy_does_not_call_submit_order() -> None:
    """Strategy/orchestration code must not call submit_order directly."""
    violations: list[str] = []
    for relative_path in REBALANCE_STRATEGY_PATHS:
        source_path = REPO_ROOT / relative_path
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        violations.extend(
            f"{relative_path}:{call.lineno}" for call in _calls_named(tree, "submit_order")
        )
    assert not violations, (
        "direct submit_order calls in rebalance strategy path: " + ", ".join(violations)
    )


def test_rebalance_strategy_does_not_call_place_order() -> None:
    """Strategy/orchestration code must not call place_order directly."""
    violations: list[str] = []
    for relative_path in REBALANCE_STRATEGY_PATHS:
        source_path = REPO_ROOT / relative_path
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        violations.extend(
            f"{relative_path}:{call.lineno}" for call in _calls_named(tree, "place_order")
        )
    assert not violations, (
        "direct place_order calls in rebalance strategy path: " + ", ".join(violations)
    )
