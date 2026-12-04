"""Offline acceptance tests for the unified provider gateway (P2b).

Covers:
- AlpacaComplianceGate entry vs. exit evaluation in ``scripts.paper_session``;
- ETB symbol parsing, reason tagging, and broker/provider validation errors;
- Deferred feed/adapter resolution via ``build_execution_providers``;
- CLI ``--broker`` / ``--data-provider`` parsing and ``_merge_config`` precedence;
- ``scripts.eod_report_watcher`` detection of ``--broker`` and ``session_config.json``;
- Registration of ``execution.feed_recovery_attempts`` and
  ``execution.compliance_policy_rejections`` metrics.
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest

from scripts import eod_report_watcher as watcher
from scripts import paper_session
from titan._core import TradeIntent
from titan.execution import SimulatedAdapter
from titan.execution.provider_factory import build_execution_providers
from titan.operations._metrics_integration import get_registry
from titan.risk.alpaca_compliance import AlpacaComplianceGate


def _make_intent(
    *,
    instrument_id: str = "AAPL",
    side: str = "BUY",
    quantity: str = "10",
    price: str | None = "150.00",
    order_type: str = "LIMIT",
    time_in_force: str = "DAY",
) -> TradeIntent:
    return TradeIntent(
        strategy_id="ma-crossover",
        strategy_package_digest="0" * 64,
        account_id="ACC-PAPER-01",
        instrument_id=instrument_id,
        side=side,
        quantity=quantity,
        order_type=order_type,
        time_in_force=time_in_force,
        risk_profile_version="1.0",
        market_data_timestamp="2026-12-04T15:30:00Z",
        price=price,
    )


def test_evaluate_alpaca_entry_compliance_no_policy_is_noop() -> None:
    intent = _make_intent(side="BUY", quantity="10", price="150.00")
    allowed, reason, is_entry = paper_session.evaluate_alpaca_entry_compliance(
        None, intent, current_equity=Decimal("1000.00")
    )
    assert allowed is True
    assert reason == "NO_POLICY"
    assert is_entry is False


def test_evaluate_alpaca_entry_compliance_buy_authorization_and_pdt_rejection() -> None:
    gate = AlpacaComplianceGate()
    intent = _make_intent(side="BUY", quantity="10", price="150.00")

    allowed_ok, reason_ok, is_entry_ok = paper_session.evaluate_alpaca_entry_compliance(
        gate, intent, current_equity=Decimal("28000.00")
    )
    assert allowed_ok is True
    assert reason_ok == "AUTHORIZED"
    assert is_entry_ok is True

    allowed_pdt, reason_pdt, is_entry_pdt = paper_session.evaluate_alpaca_entry_compliance(
        gate, intent, current_equity=Decimal("25000.00")
    )
    assert allowed_pdt is False
    assert "PDT" in reason_pdt
    assert is_entry_pdt is True
    assert paper_session._compliance_reason_tag(reason_pdt) == "pdt_restricted"


def test_evaluate_alpaca_entry_compliance_sell_exit_vs_short_etb_and_notional() -> None:
    gate = AlpacaComplianceGate()

    # SELL closing an existing long is treated as an exit even under $30k and without ETB
    exit_intent = _make_intent(side="SELL", quantity="10", price="150.00")
    ok_exit, reason_exit, is_entry_exit = paper_session.evaluate_alpaca_entry_compliance(
        gate,
        exit_intent,
        current_equity=Decimal("27000.00"),
        long_qty=10,
        etb_set=None,
    )
    assert ok_exit is True
    assert reason_exit == "EXIT_LONG"
    assert is_entry_exit is False

    # BUY covering an existing short is also treated as an exit
    cover_intent = _make_intent(side="BUY", quantity="5", price="150.00")
    ok_cover, reason_cover, is_entry_cover = paper_session.evaluate_alpaca_entry_compliance(
        gate,
        cover_intent,
        current_equity=Decimal("25000.00"),
        short_qty=5,
    )
    assert ok_cover is True
    assert reason_cover == "EXIT_COVER"
    assert is_entry_cover is False

    # SELL opening a short with missing/None ETB list is rejected fail-closed
    short_intent = _make_intent(instrument_id="SPY", side="SELL", quantity="10", price="500.00")
    ok_no_etb, reason_no_etb, is_entry_short = paper_session.evaluate_alpaca_entry_compliance(
        gate,
        short_intent,
        current_equity=Decimal("50000.00"),
        long_qty=0,
        etb_set=None,
    )
    assert ok_no_etb is False
    assert "ETB" in reason_no_etb or "locate" in reason_no_etb.lower()
    assert is_entry_short is True
    assert paper_session._compliance_reason_tag(reason_no_etb) == "etb_short_rejected"

    # SELL opening a short when symbol IS in ETB list and equity >= $30k is authorized
    ok_etb, reason_etb, is_entry_etb = paper_session.evaluate_alpaca_entry_compliance(
        gate,
        short_intent,
        current_equity=Decimal("50000.00"),
        long_qty=0,
        etb_set=frozenset({"SPY", "QQQ"}),
    )
    assert ok_etb is True
    assert reason_etb == "AUTHORIZED"
    assert is_entry_etb is True

    # Notional exceeding $50,000 limit is rejected
    oversized_intent = _make_intent(side="BUY", quantity="1000", price="60.00")
    ok_notional, reason_notional, is_entry_notional = (
        paper_session.evaluate_alpaca_entry_compliance(
            gate, oversized_intent, current_equity=Decimal("100000.00")
        )
    )
    assert ok_notional is False
    assert "notional" in reason_notional.lower()
    assert is_entry_notional is True
    assert paper_session._compliance_reason_tag(reason_notional) == "max_notional"

    # Unsupported order side is rejected
    bad_side_intent = _make_intent(side="HOLD", quantity="10", price="100.00")
    ok_side, reason_side, is_entry_side = paper_session.evaluate_alpaca_entry_compliance(
        gate, bad_side_intent, current_equity=Decimal("100000.00")
    )
    assert ok_side is False
    assert "unsupported order side" in reason_side
    assert is_entry_side is True


def test_parse_etb_symbols_reason_tags_and_connect_errors() -> None:
    assert paper_session._parse_etb_symbols(None) is None
    assert paper_session._parse_etb_symbols("   ") is None
    assert paper_session._parse_etb_symbols("spy, aapl , QQQ") == frozenset({"SPY", "AAPL", "QQQ"})

    assert paper_session._compliance_reason_tag("equity below Long-Only threshold") == "long_only_tier"
    assert paper_session._compliance_reason_tag("auction cross prohibited") == "auction_cross"
    assert paper_session._compliance_reason_tag("fill-to-cancel ratio breached") == "surveillance_ratio"
    assert paper_session._compliance_reason_tag("share count below minimum") == "min_shares"
    assert paper_session._compliance_reason_tag("other failure") == "policy_rejected"

    sim = paper_session._connect_broker_adapter("simulated")
    assert isinstance(sim, SimulatedAdapter)

    with pytest.raises(ValueError, match="Unknown broker"):
        paper_session._connect_broker_adapter("unknown-broker")

    with pytest.raises(ValueError, match="Unknown realtime data provider"):
        paper_session._connect_realtime_feed("replay", ("SPY",), "5 mins")


def test_build_execution_providers_with_deferred_factories() -> None:
    seen_adapters: list[str] = []
    seen_feeds: list[tuple[str, tuple[str, ...], str]] = []

    def fake_adapter(broker: str) -> object:
        seen_adapters.append(broker)
        return f"adapter:{broker}"

    def fake_feed(provider: str, instruments: tuple[str, ...], bar_size: str) -> object:
        seen_feeds.append((provider, tuple(instruments), bar_size))
        return f"feed:{provider}"

    adapter, feed, policy, cfg = build_execution_providers(
        broker="alpaca",
        data_provider="alpaca-iex",
        instruments=("SPY", "QQQ"),
        bar_size="5 mins",
        adapter_factory=fake_adapter,
        feed_factory=fake_feed,
    )
    assert adapter == "adapter:alpaca"
    assert feed == "feed:alpaca-iex"
    assert isinstance(policy, AlpacaComplianceGate)
    assert cfg.broker == "alpaca"
    assert cfg.data_provider == "alpaca-iex"
    assert cfg.instruments == ("SPY", "QQQ")
    assert cfg.bar_size == "5 mins"
    assert seen_adapters == ["alpaca"]
    assert seen_feeds == [("alpaca-iex", ("SPY", "QQQ"), "5 mins")]

    # Non-intraday mode passes feed_factory=None -> feed remains None without contacting broker/feed
    adapter_ni, feed_ni, policy_ni, cfg_ni = build_execution_providers(
        broker="tws",
        data_provider="replay",
        instruments=("SPY",),
        adapter_factory=fake_adapter,
        feed_factory=None,
    )
    assert adapter_ni == "adapter:tws"
    assert feed_ni is None
    assert policy_ni is None
    assert cfg_ni.broker == "tws"
    assert cfg_ni.data_provider == "replay"


def test_cli_parser_and_merge_config_precedence() -> None:
    parser = paper_session._build_arg_parser()

    parsed = parser.parse_args(["--broker", "alpaca", "--data-provider", "alpaca-iex"])
    assert parsed.broker == "alpaca"
    assert parsed.data_provider == "alpaca-iex"

    with pytest.raises(SystemExit):
        parser.parse_args(["--broker", "invalid-broker"])

    # Defaults absorb session_config values
    args_from_cfg = parser.parse_args([])
    paper_session._merge_config(
        args_from_cfg,
        {"broker": "tws", "data_provider": "alpaca-sip"},
    )
    assert args_from_cfg.broker == "tws"
    assert args_from_cfg.data_provider == "alpaca-sip"

    # Explicit CLI args win over session_config values
    args_cli_override = parser.parse_args(["--broker", "alpaca", "--data-provider", "replay"])
    paper_session._merge_config(
        args_cli_override,
        {"broker": "tws", "data_provider": "alpaca-sip"},
    )
    assert args_cli_override.broker == "alpaca"
    assert args_cli_override.data_provider == "replay"


def test_eod_watcher_detects_broker_flags_and_session_config(tmp_path: Path) -> None:
    assert watcher.is_live_paper_command("python scripts/paper_session.py --broker alpaca") is True
    assert watcher.is_live_paper_command("python scripts/paper_session.py --broker=tws") is True
    assert watcher.is_live_paper_command("python scripts/paper_session.py --broker simulated") is False
    assert watcher.is_live_paper_command("python scripts/paper_session.py --broker alpaca --status-only") is False
    # Explicit --broker simulated overrides legacy --tws flag
    assert watcher.is_live_paper_command("python scripts/paper_session.py --tws --broker simulated") is False

    (tmp_path / "session_config.json").write_text(json.dumps({"broker": "alpaca"}), encoding="utf-8")
    assert watcher.is_live_paper_command("python scripts/paper_session.py", repo_root=tmp_path) is True

    (tmp_path / "session_config.json").write_text(json.dumps({"broker": "simulated"}), encoding="utf-8")
    assert watcher.is_live_paper_command("python scripts/paper_session.py", repo_root=tmp_path) is False


def test_gateway_metrics_registered_in_registry() -> None:
    reg = get_registry()
    assert reg.counter("execution.feed_recovery_attempts") is paper_session.feed_recovery_attempts
    assert (
        reg.counter("execution.compliance_policy_rejections")
        is paper_session.compliance_policy_rejections
    )
