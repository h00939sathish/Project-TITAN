"""Architecture checks for the strategy-originated equity rebalance path."""

import ast
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[2]
REBALANCE_PATHS = (
    Path("src/titan/operations/daily_rebalance.py"),
    Path("src/titan/execution/alpaca_batch.py"),
    Path("scripts/run_live_paper_session.py"),
)


def _calls_named(tree: ast.AST, method_name: str) -> list[ast.Call]:
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == method_name
    ]


def test_rebalance_path_does_not_call_broker_sdk_submit_order() -> None:
    """Broker submission must stay behind the canonical engine and adapter."""
    violations: list[str] = []

    for relative_path in REBALANCE_PATHS:
        source_path = REPO_ROOT / relative_path
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        violations.extend(
            f"{relative_path}:{call.lineno}"
            for call in _calls_named(tree, "submit_order")
        )

    assert not violations, "direct submit_order calls in rebalance path: " + ", ".join(
        violations
    )


def test_rebalance_orchestrator_does_not_dispatch_batch_orders() -> None:
    """The rebalance service creates proposals; the paper engine owns admission."""
    relative_path = Path("src/titan/operations/daily_rebalance.py")
    source_path = REPO_ROOT / relative_path
    tree = ast.parse(source_path.read_text(encoding="utf-8"))

    imports_batch_dispatcher = any(
        isinstance(node, ast.ImportFrom)
        and node.module == "titan.execution.alpaca_batch"
        for node in ast.walk(tree)
    )
    dispatch_calls = _calls_named(tree, "execute_rebalance")

    assert not imports_batch_dispatcher and not dispatch_calls, (
        "DailyRebalanceOrchestrator must emit proposals for canonical engine admission; "
        "it still imports or calls AlpacaBatchDispatcher"
    )
