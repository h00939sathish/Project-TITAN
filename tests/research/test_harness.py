"""Tests for validation-harness acceptance criteria."""

from titan.backtest.results import BacktestResult
from titan.research.gate import check_min_trades
from titan.research.harness import evaluate_success_criteria
from titan.research.hypothesis import Hypothesis


def _hypothesis_with_minimum_trade_criterion() -> Hypothesis:
    return Hypothesis(
        id="test-minimum-trades",
        title="Minimum-trades criterion",
        economic_rationale="Verify textual trade criteria remain enforceable.",
        strategy_id="volatility-regime",
        strategy_params={"vol_window": 20, "median_window": 60, "vol_multiple": 1.0},
        instrument="TEST",
        universe="TEST only",
        calendar="2020-01-01 to 2024-12-31",
        train_period="2020-01-01 to 2022-12-31",
        test_period="2023-01-01 to 2024-12-31",
        success_criteria=[
            "Sharpe > 0.3 OOS",
            "Max drawdown < benchmark max drawdown OOS",
            "Win rate > 40% OOS",
            "Minimum 30 OOS trades",
        ],
        failure_criteria=[],
        costs="1.0 bps commission, 0.5 bps slippage",
        expected_trade_frequency="At least 30 OOS trades",
        sample_adequacy_policy="Path A",
    )


def test_minimum_oos_trade_criterion_rejects_29_trades_when_gate_is_overridden():
    """The textual criterion remains enforced even when a gate is passed."""
    candidate = BacktestResult(
        sharpe_ratio=0.8,
        max_drawdown_pct=1.0,
        win_rate=60.0,
        total_trades=29,
    )
    benchmark = BacktestResult(max_drawdown_pct=2.0)

    assert evaluate_success_criteria(
        _hypothesis_with_minimum_trade_criterion(),
        candidate,
        benchmark,
        check_min_trades(29, override_doc="preregistered-path-b-evidence.md"),
    ) is False


def test_signal_from_bar_t_fills_no_earlier_than_bar_t_plus_1_open():
    from titan.backtest.fx_costs import FxCostModel
    from titan.research.harness import StrategyRunner

    cost_model = FxCostModel.ibkr_spot_fx_tier_one(fill_mode="BAR_NEXT_OPEN")
    runner = StrategyRunner(
        lambda bar: "BUY" if bar.get("timestamp") == "t0" else None,
        cost_model=cost_model,
    )
    bars = [
        {"timestamp": "t0", "open": 1.00, "close": 1.00},
        {"timestamp": "t1", "open": 1.10, "close": 1.15},
    ]
    _, trades = runner.run(bars)
    assert len(trades) == 1
    assert trades[0]["timestamp"] == "t1"
    assert trades[0]["price"] >= 1.10


def test_run_backtest_result_uses_the_supplied_model_not_defaults():
    from titan.backtest.fx_costs import FxCostModel
    from titan.research.harness import run_backtest_result

    cost_model = FxCostModel.ibkr_spot_fx_tier_one(fill_mode="QUOTE_NEXT_EVENT")
    bars = [
        {
            "timestamp": f"t{i}",
            "open": 1.0 + i * 0.01,
            "close": 1.0 + i * 0.01,
            "ask": 1.0 + i * 0.01 + 0.0001,
            "bid": 1.0 + i * 0.01 - 0.0001,
        }
        for i in range(10)
    ]
    result = run_backtest_result(
        bars,
        {},
        signal_factory=lambda p: (lambda b: "BUY" if b["timestamp"] == "t1" else "SELL" if b["timestamp"] == "t5" else None),
        cost_model=cost_model,
    )
    assert result.cost_model_digest == cost_model.digest()


def test_strategy_runner_records_pnl_only_on_closing_trade():
    from titan.backtest.results import BacktestResult
    from titan.research.harness import StrategyRunner

    bars = [
        {"timestamp": "t0", "open": 100.0, "close": 100.0},
        {"timestamp": "t1", "open": 100.0, "close": 100.0},
        {"timestamp": "t2", "open": 100.0, "close": 110.0},
        {"timestamp": "t3", "open": 110.0, "close": 110.0},
    ]
    runner = StrategyRunner(
        lambda b: "BUY" if b["timestamp"] == "t0" else ("SELL" if b["timestamp"] == "t2" else None),
        slippage_bps=0.0,
        commission_bps=0.0,
    )
    _, trades = runner.run(bars)
    assert len(trades) == 2
    assert trades[0]["side"] == "buy"
    assert trades[0]["pnl"] == 0.0
    assert trades[1]["side"] == "sell"
    assert trades[1]["pnl"] > 0.0
    res = BacktestResult.compute([100000.0, 100000.0, 101000.0, 101000.0], trades)
    assert res.profit_factor == 100.0


def test_compute_sharpe_and_volatility_accept_periods_per_year():
    from math import sqrt
    from titan.backtest.results import BacktestResult, _compute_sharpe, _compute_volatility

    rets = [0.01, 0.02, 0.005, 0.015]
    s_daily = _compute_sharpe(rets, periods_per_year=252.0)
    s_5m = _compute_sharpe(rets, periods_per_year=252.0 * 78.0)
    assert abs(s_5m - s_daily * sqrt(78.0)) < 1e-6

    v_daily = _compute_volatility(rets, periods_per_year=252.0)
    v_5m = _compute_volatility(rets, periods_per_year=252.0 * 78.0)
    assert abs(v_5m - v_daily * sqrt(78.0)) < 1e-6

    res = BacktestResult.compute([100.0, 101.0, 103.02, 103.5351, 105.0881265], [], periods_per_year=252.0 * 78.0)
    assert abs(res.sharpe_ratio - round(s_5m, 4)) < 1e-3


def test_bar_fill_and_runner_support_alpaca_equity_cost_model():
    from titan.backtest.alpaca_equity_costs import AlpacaEquityCostModel
    from titan.research.harness import run_backtest_result

    alpaca = AlpacaEquityCostModel.standard_retail()
    bars = [
        {"timestamp": f"t{i}", "open": 100.0 + i, "close": 100.0 + i, "bid": 99.9 + i, "ask": 100.1 + i}
        for i in range(6)
    ]
    res = run_backtest_result(
        bars,
        {},
        signal_factory=lambda p: (lambda b: "BUY" if b["timestamp"] == "t0" else ("SELL" if b["timestamp"] == "t3" else None)),
        cost_model=alpaca,
        periods_per_year=252.0,
    )
    assert res.cost_model_digest == alpaca.digest()
    assert res.total_commission > 0.0  # SEC + TAF + CAT regulatory fees booked
    assert res.evidence_artifact is not None
    assert res.evidence_artifact["fidelity"] == "quote"


def test_qualification_pipeline_does_not_leak_test_bars_during_grid_search(monkeypatch):
    import scripts.qualification_pipeline as qp

    bars = [
        {"timestamp": f"2020-01-{i + 1:02d}", "open": 100.0 + i, "high": 101.0 + i, "low": 99.0 + i, "close": 100.0 + i, "volume": 1000}
        for i in range(25)
    ] + [
        {"timestamp": f"2023-01-{i + 1:02d}", "open": 200.0 + i, "high": 201.0 + i, "low": 199.0 + i, "close": 200.0 + i, "volume": 1000}
        for i in range(20)
    ]

    called_timestamps: list[list[str]] = []
    real_run = qp.run_backtest_result

    def spy_run(sub_bars, *args, **kwargs):
        called_timestamps.append([b["timestamp"] for b in sub_bars])
        return real_run(sub_bars, *args, **kwargs)

    monkeypatch.setattr(qp, "run_backtest_result", spy_run)
    monkeypatch.setitem(qp.PARAM_GRIDS, "ma-crossover", [{"fast": 2, "slow": 4}, {"fast": 3, "slow": 6}])
    qp.qualify_strategy(bars, "ma-crossover", train_date="2022-01-01", test_date="2023-01-01")

    # Grid has 2 param sets -> first 4 calls (IS + Val per param) must NOT contain 2023 test bars
    grid_calls = called_timestamps[:4]
    assert len(grid_calls) == 4
    assert all(all(ts.startswith("2020-") for ts in call) for call in grid_calls)


