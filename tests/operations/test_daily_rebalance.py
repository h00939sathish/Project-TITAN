"""Unit tests for the Alpaca daily rebalance orchestrator.

The orchestrator now generates :class:`TradeIntent` proposals and routes them
through an attached :class:`PaperTradingEngine` (certified execution). Without
an engine, proposals are generated but never submitted — fail closed.
"""

from decimal import Decimal
import uuid
import numpy as np
import pandas as pd
import pytest

from titan._core import TradeIntent
from titan.execution._broker_types import BrokerOrderId, OrderResult
from titan.operations.daily_rebalance import DailyRebalanceOrchestrator
from titan.risk.alpaca_compliance import AlpacaComplianceGate


@pytest.fixture
def mock_market():
    dates = pd.date_range("2023-01-01", periods=100, freq="B")
    symbols = ["AAPL", "MSFT", "NVDA", "GOOGL", "AMZN", "META", "JPM", "XOM", "INTC", "F"]
    np.random.seed(42)
    daily_rets = np.random.normal(0.0005, 0.015, size=(100, len(symbols)))
    prices = 100.0 * np.exp(np.cumsum(daily_rets, axis=0))
    prices_df = pd.DataFrame(prices, index=dates, columns=symbols)

    current_prices = {sym: float(prices_df[sym].iloc[-1]) for sym in symbols}
    return prices_df, current_prices


class MockEngine:
    """Stand-in for PaperTradingEngine that records intents and accepts them."""

    def __init__(self):
        self.submitted: list[TradeIntent] = []

    def submit_intent(self, intent: TradeIntent, *, correlation_id: str = "") -> OrderResult:
        self.submitted.append(intent)
        return OrderResult(accepted=True, broker_order_id=BrokerOrderId(id="mock-order"))


def test_rebalance_aborts_below_pdt_buffer(mock_market):
    prices_df, current_prices = mock_market
    orchestrator = DailyRebalanceOrchestrator()

    # Capital is $25,000 (below $26,250 safety buffer)
    summary = orchestrator.execute_daily_cycle(
        prices_df=prices_df,
        current_positions={},
        current_prices=current_prices,
        account_equity=25000.0,
    )

    assert not summary.compliance_approved
    assert summary.orders_dispatched == 0
    assert any("PDT buffer" in r for r in summary.rejection_reasons)


def test_tier_1_rebalance_success(mock_market):
    prices_df, current_prices = mock_market
    engine = MockEngine()
    orchestrator = DailyRebalanceOrchestrator(engine=engine, strategy_package_digest="test-digest")

    # Capital is $35,000 (Tier 1 >= $30k)
    summary = orchestrator.execute_daily_cycle(
        prices_df=prices_df,
        current_positions={},
        current_prices=current_prices,
        account_equity=35000.0,
        etb_symbols=["AAPL", "MSFT", "NVDA", "GOOGL", "AMZN", "META", "JPM", "XOM", "INTC", "F"],
        top_k=2,
        bottom_k=2,
    )

    assert summary.compliance_approved
    assert summary.tier == 1
    assert summary.orders_dispatched == 4  # 2 longs + 2 shorts
    assert summary.orders_rejected == 0
    assert summary.orders_authorized == 4
    assert len(engine.submitted) == 4

    # Verify both buys and sells (shorts are opened by selling)
    sides = [str(o.side) for o in engine.submitted]
    assert "BUY" in sides
    assert "SELL" in sides


def test_rebalance_selects_certificate_reference_per_instrument_and_side(mock_market):
    prices_df, current_prices = mock_market
    engine = MockEngine()
    certificate_refs = {
        (symbol, side): f"signed-ref:{symbol}:{side}"
        for symbol in current_prices
        for side in ("BUY", "SELL")
    }
    orchestrator = DailyRebalanceOrchestrator(
        engine=engine,
        strategy_package_digest="test-digest",
        certificate_refs=certificate_refs,
    )

    summary = orchestrator.execute_daily_cycle(
        prices_df=prices_df,
        current_positions={},
        current_prices=current_prices,
        account_equity=35000.0,
        etb_symbols=list(current_prices),
        top_k=2,
        bottom_k=2,
    )

    assert summary.orders_dispatched == 4
    assert all(
        intent.certificate_ref == certificate_refs[(str(intent.instrument_id), str(intent.side))]
        for intent in engine.submitted
    )


def test_certificate_batch_preflight_failure_submits_nothing(mock_market):
    prices_df, current_prices = mock_market

    class PreflightRejectingEngine(MockEngine):
        def __init__(self):
            super().__init__()
            self.preflighted = []

        def validate_intent_batch(self, intents, *, correlation_id=""):
            self.preflighted = list(intents)
            raise ValueError("certificate scope mismatch")

    engine = PreflightRejectingEngine()
    orchestrator = DailyRebalanceOrchestrator(
        engine=engine, strategy_package_digest="test-digest"
    )

    summary = orchestrator.execute_daily_cycle(
        prices_df=prices_df,
        current_positions={},
        current_prices=current_prices,
        account_equity=35000.0,
        etb_symbols=list(current_prices),
        top_k=2,
        bottom_k=2,
    )

    assert len(engine.preflighted) == 4
    assert engine.submitted == []
    assert summary.orders_authorized == 0
    assert summary.orders_dispatched == 0
    assert summary.orders_rejected == 4
    assert any("certificate preflight" in reason.lower() for reason in summary.rejection_reasons)


def test_tier_2_rebalance_success_long_only(mock_market):
    prices_df, current_prices = mock_market
    engine = MockEngine()
    orchestrator = DailyRebalanceOrchestrator(engine=engine, strategy_package_digest="test-digest")

    # Capital is $28,000 (Tier 2: above $26,250 PDT buffer, below $30,000 Tier 1)
    summary = orchestrator.execute_daily_cycle(
        prices_df=prices_df,
        current_positions={},
        current_prices=current_prices,
        account_equity=28000.0,
        top_k=2,
        bottom_k=2,
    )

    assert summary.compliance_approved
    assert summary.tier == 2
    assert summary.orders_dispatched == 2  # 2 longs only
    assert summary.orders_rejected == 0
    assert len(engine.submitted) == 2

    # Strictly NO short orders — longs are opened by buying
    sides = [str(o.side) for o in engine.submitted]
    assert all(s == "BUY" for s in sides)


def test_uncertified_rebalance_never_calls_broker(mock_market):
    """The rebalance path has no authority to submit without engine admission."""
    prices_df, current_prices = mock_market

    # No engine attached: proposals are generated but never submitted.
    orchestrator = DailyRebalanceOrchestrator()

    summary = orchestrator.execute_daily_cycle(
        prices_df=prices_df,
        current_positions={},
        current_prices=current_prices,
        account_equity=35000.0,
        etb_symbols=["AAPL", "MSFT", "NVDA", "GOOGL", "AMZN", "META", "JPM", "XOM", "INTC", "F"],
        top_k=2,
        bottom_k=2,
    )

    assert summary.orders_dispatched == 0
    assert summary.orders_authorized == 0
    assert summary.orders_rejected == 0
    assert summary.dispatched_orders == ()


def test_engine_submission_failure_fail_closed(mock_market):
    """An unexpected engine error has an ambiguous outcome: the cycle halts."""
    prices_df, current_prices = mock_market
    calls = []

    class FailingEngine:
        def submit_intent(self, intent, *, correlation_id=""):
            calls.append(intent)
            raise RuntimeError("engine admission unavailable")

    engine = FailingEngine()
    orchestrator = DailyRebalanceOrchestrator(engine=engine, strategy_package_digest="test-digest")

    summary = orchestrator.execute_daily_cycle(
        prices_df=prices_df,
        current_positions={},
        current_prices=current_prices,
        account_equity=35000.0,
        etb_symbols=list(current_prices),
        top_k=2,
        bottom_k=2,
    )

    # The first error leaves the order outcome unknown: no further proposal is sent.
    assert len(calls) == 1
    assert summary.orders_dispatched == 0
    assert summary.orders_rejected == 1
    assert summary.orders_authorized == 1
    assert summary.dispatched_orders == ()
    assert "cycle halted" in summary.rejection_reasons[0].lower()


def test_ambiguous_result_halts_remaining_proposals(mock_market):
    """An ambiguous engine result stops the cycle instead of risking a double submit."""
    prices_df, current_prices = mock_market
    calls = []

    class AmbiguousEngine:
        def submit_intent(self, intent, *, correlation_id=""):
            calls.append(intent)
            return OrderResult(accepted=False, rejection_reason="Broker outcome UNKNOWN",
                               ambiguous=True)

    orchestrator = DailyRebalanceOrchestrator(
        engine=AmbiguousEngine(), strategy_package_digest="test-digest"
    )
    summary = orchestrator.execute_daily_cycle(
        prices_df=prices_df, current_positions={}, current_prices=current_prices,
        account_equity=35000.0, etb_symbols=list(current_prices), top_k=2, bottom_k=2,
    )

    assert len(calls) == 1
    assert summary.orders_dispatched == 0
    assert summary.orders_rejected == 1
    assert not summary.compliance_approved


def test_value_error_halts_remaining_proposals(mock_market):
    """An unclassified ValueError may follow a side effect, so halt the cycle."""
    prices_df, current_prices = mock_market
    calls = []

    class ValueErrorEngine:
        def submit_intent(self, intent, *, correlation_id=""):
            calls.append(intent)
            raise ValueError("submission state could not be persisted")

    orchestrator = DailyRebalanceOrchestrator(
        engine=ValueErrorEngine(), strategy_package_digest="test-digest"
    )
    summary = orchestrator.execute_daily_cycle(
        prices_df=prices_df, current_positions={}, current_prices=current_prices,
        account_equity=35000.0, etb_symbols=list(current_prices), top_k=2, bottom_k=2,
    )

    assert len(calls) == 1
    assert summary.orders_authorized == 1
    assert summary.orders_rejected == 1
    assert summary.orders_dispatched == 0
    assert "cycle halted" in summary.rejection_reasons[0]


def test_missing_digest_never_reaches_the_engine(mock_market):
    """Without verified provenance the engine is never called."""
    prices_df, current_prices = mock_market

    class ExplodingEngine:
        def submit_intent(self, intent, *, correlation_id=""):
            raise AssertionError("engine must not be contacted without provenance")

    orchestrator = DailyRebalanceOrchestrator(engine=ExplodingEngine())
    summary = orchestrator.execute_daily_cycle(
        prices_df=prices_df, current_positions={}, current_prices=current_prices,
        account_equity=35000.0, top_k=2, bottom_k=2,
    )

    assert summary.orders_authorized == 0
    assert summary.orders_rejected == len(summary.planned_orders)
    assert summary.orders_dispatched == 0
    assert all("digest" in r for r in summary.rejection_reasons)


def test_cycle_id_is_deterministic_uuid_from_actual_cycle(mock_market):
    """Cycle IDs are UUIDs of account + strategy + trading date, stable per day."""
    prices_df, current_prices = mock_market
    seen: list[str] = []

    class RecordingEngine:
        def submit_intent(self, intent, *, correlation_id=""):
            seen.append(correlation_id)
            return OrderResult(accepted=True, broker_order_id=BrokerOrderId(id="mock-order"))

    day_one = 1_700_000_000.0  # 2023-11-14T22:13:20Z
    orchestrator = DailyRebalanceOrchestrator(
        engine=RecordingEngine(),
        strategy_package_digest="test-digest",
        account_id="paper-1",
        clock=lambda: day_one,
    )
    for _ in range(2):
        orchestrator.execute_daily_cycle(
            prices_df=prices_df, current_positions={}, current_prices=current_prices,
            account_equity=35000.0, top_k=2, bottom_k=2,
        )

    expected = str(
        uuid.uuid5(uuid.NAMESPACE_URL, "paper-1:daily-rebalance:2023-11-14")
    )
    assert set(seen) == {expected}, "retries must reuse the same correlation UUID"
    assert uuid.UUID(seen[0])

    next_day = DailyRebalanceOrchestrator(
        engine=RecordingEngine(),
        strategy_package_digest="test-digest",
        account_id="paper-1",
        clock=lambda: day_one + 86_400,
    )
    summary = next_day.execute_daily_cycle(
        prices_df=prices_df, current_positions={}, current_prices=current_prices,
        account_equity=35000.0, top_k=2, bottom_k=2,
    )
    assert summary.orders_dispatched > 0
    assert seen[-1] != expected, "a new trading date is a new cycle"


def test_daily_rebalance_rejects_over_50k_notional_before_engine(mock_market):
    prices_df, current_prices = mock_market
    engine = MockEngine()
    orchestrator = DailyRebalanceOrchestrator(
        engine=engine,
        strategy_package_digest="test-digest",
    )

    # $250k equity across 2 longs + 2 shorts => ~$62,500 per order > $50,000 safety limit.
    summary = orchestrator.execute_daily_cycle(
        prices_df=prices_df,
        current_positions={},
        current_prices=current_prices,
        account_equity=250000.0,
        etb_symbols=list(current_prices),
        top_k=2,
        bottom_k=2,
    )

    assert not summary.compliance_approved
    assert engine.submitted == []
    assert summary.orders_authorized == 0
    assert summary.orders_dispatched == 0
    assert summary.orders_rejected == len(summary.planned_orders) > 0
    assert all("retail safety limit" in r for r in summary.rejection_reasons)


def test_daily_rebalance_rejects_htb_short_before_engine(mock_market, monkeypatch):
    from titan.research.pead_factor import TargetPortfolio

    prices_df, current_prices = mock_market
    engine = MockEngine()
    orchestrator = DailyRebalanceOrchestrator(
        engine=engine,
        strategy_package_digest="test-digest",
    )

    # Simulate an HTB short proposal alongside a valid long proposal.
    monkeypatch.setattr(
        "titan.operations.daily_rebalance.generate_target_weights",
        lambda **kwargs: TargetPortfolio(
            weights={"AAPL": 0.25, "META": -0.25},
            tier=1,
            gross_exposure=0.50,
            net_exposure=0.0,
            long_symbols=("AAPL",),
            short_symbols=("META",),
        ),
    )

    summary = orchestrator.execute_daily_cycle(
        prices_df=prices_df,
        current_positions={},
        current_prices=current_prices,
        account_equity=35000.0,
        etb_symbols=["AAPL"],  # META is NOT ETB => HTB short must be rejected
        top_k=1,
        bottom_k=1,
    )

    assert not summary.compliance_approved
    assert [str(intent.instrument_id) for intent in engine.submitted] == ["AAPL"]
    assert summary.orders_authorized == 1
    assert summary.orders_dispatched == 1
    assert summary.orders_rejected == 1
    assert any("Hard-To-Borrow" in r for r in summary.rejection_reasons)


def test_daily_rebalance_unknown_locate_rejects_shorts_while_longs_execute(mock_market):
    prices_df, current_prices = mock_market
    engine = MockEngine()
    orchestrator = DailyRebalanceOrchestrator(
        engine=engine,
        strategy_package_digest="test-digest",
    )

    # etb_symbols=None => locate status unknown => fail-closed on short intents, longs proceed.
    summary = orchestrator.execute_daily_cycle(
        prices_df=prices_df,
        current_positions={},
        current_prices=current_prices,
        account_equity=35000.0,
        top_k=2,
        bottom_k=2,
    )

    assert not summary.compliance_approved
    assert all(str(intent.side) == "BUY" for intent in engine.submitted)
    assert summary.orders_dispatched == 2
    assert summary.orders_rejected == 2
    assert all("Locate status unknown" in r for r in summary.rejection_reasons)
