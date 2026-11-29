"""Unit tests for TITAN Multi-Asset Tournament System."""

import pandas as pd
import pytest

from titan.tournament.crypto_sleeve import CryptoSleeveEngine
from titan.tournament.options_sleeve import OptionsSleeveEngine
from titan.tournament.tournament_manager import TournamentManager
from scripts.run_tournament_dashboard import fetch_crypto_bars


def test_crypto_sleeve_defaults_to_disabled():
    engine = CryptoSleeveEngine(allocated_capital_usd=25000.0, fast_window=5, slow_window=10)
    prices_map = {
        "BTC/USD": pd.Series([50000.0 + i * 500.0 for i in range(25)]),
        "ETH/USD": pd.Series([3000.0 + i * 20.0 for i in range(25)]),
    }
    res = engine.evaluate_sleeve(
        prices_map=prices_map,
        current_positions={"BTC/USD": 0.0, "ETH/USD": 0.0},
        total_account_equity=100000.0,
    )
    assert res["status"] == "DISABLED"
    assert res["failure_reason"] == "CRYPTO_SLEEVE_DISABLED"
    assert res["delta_orders"] == []
    assert res["signals"] == {}
    assert res["target_weights"] == {}


def test_crypto_sleeve_bullish_and_bearish_signals():
    engine = CryptoSleeveEngine(
        allocated_capital_usd=25000.0,
        fast_window=5,
        slow_window=10,
        enabled=True,
    )

    # Bullish series (upward trend)
    bull_prices = pd.Series([100.0 + i * 2.0 for i in range(25)])
    sig_bull = engine.compute_signal("BTC/USD", bull_prices)
    assert sig_bull.trend_state == "BULLISH_TREND"
    assert sig_bull.target_weight > 0.0

    # Bearish series (downward trend)
    bear_prices = pd.Series([100.0 - i * 2.0 for i in range(25)])
    sig_bear = engine.compute_signal("BTC/USD", bear_prices)
    assert sig_bear.trend_state == "BEARISH_TREND"
    assert sig_bear.target_weight == 0.0


def test_crypto_sleeve_evaluation_orders_and_fail_closed_guards():
    engine = CryptoSleeveEngine(
        allocated_capital_usd=25000.0,
        fast_window=5,
        slow_window=10,
        enabled=True,
    )
    prices_map = {
        "BTC/USD": pd.Series([50000.0 + i * 500.0 for i in range(20)]),
        "ETH/USD": pd.Series([3000.0 + i * 20.0 for i in range(20)]),
    }

    res = engine.evaluate_sleeve(
        prices_map=prices_map,
        current_positions={"BTC/USD": 0.0, "ETH/USD": 0.0},
        total_account_equity=100000.0,
        timeframe="4h",
    )
    assert res["sleeve_name"] == "crypto_24_7"
    assert res["status"] in ("SHADOW_ONLY", "ACTIVE")
    assert len(res["delta_orders"]) > 0
    for order in res["delta_orders"]:
        assert order["side"] == "buy"
        assert order["estimated_fee_usd"] > 0.0

    # Provider error -> UNAVAILABLE, zero orders
    err_res = engine.evaluate_sleeve(
        prices_map=prices_map,
        current_positions={},
        total_account_equity=100000.0,
        provider_error="connection timeout",
    )
    assert err_res["status"] == "UNAVAILABLE"
    assert "CRYPTO_PROVIDER_ERROR" in err_res["failure_reason"]
    assert err_res["delta_orders"] == []

    # Timeframe mismatch (1h != 4h) -> UNAVAILABLE, zero orders
    tf_res = engine.evaluate_sleeve(
        prices_map=prices_map,
        current_positions={},
        total_account_equity=100000.0,
        timeframe="1h",
    )
    assert tf_res["status"] == "UNAVAILABLE"
    assert "CRYPTO_TIMEFRAME_MISMATCH" in tf_res["failure_reason"]
    assert tf_res["delta_orders"] == []

    # Short series (< slow_window + 5 = 15) -> UNAVAILABLE, zero orders
    short_res = engine.evaluate_sleeve(
        prices_map={"BTC/USD": pd.Series([60000.0 + i for i in range(10)])},
        current_positions={},
        total_account_equity=100000.0,
        timeframe="4h",
    )
    assert short_res["status"] == "UNAVAILABLE"
    assert "CRYPTO_INSUFFICIENT_BARS" in short_res["failure_reason"]
    assert short_res["delta_orders"] == []


def test_options_sleeve_defaults_disabled_and_requires_chain():
    disabled_engine = OptionsSleeveEngine(allocated_capital_usd=15000.0, max_collateral_per_trade=750.0)
    disabled_res = disabled_engine.evaluate_sleeve(
        current_prices={},
        current_options_positions={},
        total_account_equity=100000.0,
    )
    assert disabled_res["status"] == "DISABLED"
    assert disabled_res["failure_reason"] == "OPTIONS_SLEEVE_DISABLED"
    assert disabled_res["candidate_spread"] is None

    enabled_engine = OptionsSleeveEngine(
        allocated_capital_usd=15000.0,
        max_collateral_per_trade=750.0,
        enabled=True,
    )
    missing_chain = enabled_engine.evaluate_sleeve(
        current_prices={"SPY": 600.0},
        current_options_positions={},
        total_account_equity=100000.0,
        option_chain=None,
    )
    assert missing_chain["status"] == "UNAVAILABLE"
    assert missing_chain["failure_reason"] == "OPTIONS_CHAIN_MISSING"
    assert missing_chain["candidate_spread"] is None

    with pytest.raises(ValueError):
        enabled_engine.construct_bull_put_spread(
            underlying_price=600.0,
            underlying_symbol="SPY",
            spread_width=5.0,
            expiration_date="2026-12-18",
        )

    with pytest.raises(ValueError):
        enabled_engine.construct_bull_put_spread(
            underlying_price=600.0,
            underlying_symbol="SPY",
            spread_width=5.0,
            expiration_date="12/18/2026",
            short_put_bid=1.25,
            long_put_ask=0.40,
        )

    bad_chain_res = enabled_engine.evaluate_sleeve(
        current_prices={"SPY": 600.0},
        current_options_positions={},
        total_account_equity=100000.0,
        option_chain={
            "underlying_price": 600.0,
            "expiration_date": "not-an-iso-date",
            "short_put_bid": 1.25,
            "long_put_ask": 0.40,
        },
    )
    assert bad_chain_res["status"] == "UNAVAILABLE"
    assert bad_chain_res["failure_reason"] == "OPTIONS_CHAIN_MISSING"
    assert bad_chain_res["candidate_spread"] is None

    valid_chain_res = enabled_engine.evaluate_sleeve(
        current_prices={"SPY": 600.0},
        current_options_positions={},
        total_account_equity=100000.0,
        option_chain={
            "underlying_price": 600.0,
            "expiration_date": "2026-12-18",
            "short_put_bid": 1.25,
            "long_put_ask": 0.40,
        },
    )
    assert valid_chain_res["status"] == "SHADOW_ONLY"
    assert valid_chain_res["failure_reason"] == ""
    assert valid_chain_res["candidate_spread"] is not None

    spread = enabled_engine.construct_bull_put_spread(
        underlying_price=600.0,
        underlying_symbol="SPY",
        spread_width=5.0,
        expiration_date="2026-12-18",
        short_put_bid=1.25,
        long_put_ask=0.40,
    )
    assert spread.strategy_type == "BULL_PUT_SPREAD"
    assert spread.underlying == "SPY"
    assert spread.short_strike > spread.long_strike
    assert spread.short_strike < 600.0
    assert spread.target_credit_usd > 0.0
    assert spread.max_loss_usd <= 750.0
    assert spread.contract_fees_usd > 0.0


def test_tournament_manager_truthful_telemetry():
    manager = TournamentManager(
        total_account_capital=100000.0,
        equity_budget=60000.0,
        crypto_budget=25000.0,
        options_budget=15000.0,
    )

    crypto_prices = {
        "BTC/USD": pd.Series([60000.0 + i * 500.0 for i in range(60)]),
        "ETH/USD": pd.Series([3500.0 + i * 30.0 for i in range(60)]),
        "SOL/USD": pd.Series([180.0 + i * 2.0 for i in range(60)]),
    }

    eval_res = manager.evaluate_tournament(
        account_equity=100991.0,
        equity_summary=None,
        crypto_prices=crypto_prices,
        crypto_positions={"BTC/USD": 0.0},
        options_positions={},
        current_market_prices={},
    )

    sleeves = eval_res["sleeves"]
    assert sleeves["equities"].status == "UNAVAILABLE"
    assert sleeves["equities"].current_value_usd is None
    assert sleeves["equities"].active_orders_count is None
    assert sleeves["equities"].open_positions_count is None

    assert sleeves["crypto"].status == "DISABLED"
    assert sleeves["crypto"].current_value_usd is None
    assert sleeves["crypto"].active_orders_count is None
    assert sleeves["crypto"].target_capital_usd == 25000.0

    assert sleeves["options"].status == "DISABLED"
    assert sleeves["options"].current_value_usd is None
    assert sleeves["options"].active_orders_count is None
    assert sleeves["options"].target_capital_usd == 15000.0


def test_dashboard_fetch_crypto_bars_returns_no_synthetic_bars_on_error():
    class FailingCryptoClient:
        def get_crypto_bars(self, req):
            raise RuntimeError("alpaca crypto api down")

    bars, tf, err = fetch_crypto_bars(FailingCryptoClient(), ["BTC/USD", "ETH/USD"])
    assert bars == {}
    assert tf == "4h"
    assert err is not None and "RuntimeError" in err
