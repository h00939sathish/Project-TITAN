"""Unit tests for Sleeve D: Indian Equities systematic engine."""

import json
from unittest.mock import patch
import pytest

from titan.tournament.india_sleeve import IndiaSleeveEngine, DEFAULT_INDIA_CAPITAL_INR
from titan.data.india_feed import IndianStockQuote


def test_statutory_friction_math():
    engine = IndiaSleeveEngine()
    # For a buy notional of 10,000 INR:
    # STT: 10,000 * 0.001 = 10.0
    # Stamp duty: 10,000 * 0.00015 = 1.5
    # Exchange turnover: 10,000 * 0.0000325 = 0.325
    # SEBI: 10,000 * 0.000001 = 0.01
    # GST: (0.325 + 0.01) * 0.18 = 0.0603
    # Slippage: 10,000 * 0.0002 = 2.0
    # Total = 10.0 + 1.5 + 0.325 + 0.01 + 0.0603 + 2.0 = 13.8953 -> 13.90
    friction = engine._calculate_statutory_friction(10_000.0, is_buy=True)
    assert 13.80 <= friction <= 14.00

    # Sell does not incur stamp duty
    friction_sell = engine._calculate_statutory_friction(10_000.0, is_buy=False)
    assert friction_sell < friction


def test_sleeve_evaluation_with_mock_quotes(tmp_path):
    state_file = tmp_path / "test_india_state.json"
    state_file.write_text(json.dumps({
        "cash_inr": 40_000.0,
        "cumulative_fees_inr": 100.0,
        "positions": {
            "HDFCBANK.NS": {"qty": 20, "entry_price": 800.0, "side": "LONG"},
            "SBIN.NS": {"qty": 10, "entry_price": 1000.0, "side": "LONG"},
        }
    }), encoding="utf-8")

    engine = IndiaSleeveEngine(allocated_capital_inr=100_000.0, state_file=state_file)

    mock_quotes = {
        "HDFCBANK.NS": IndianStockQuote(
            symbol="HDFCBANK.NS", display_name="HDFCBANK", price_inr=850.0,
            previous_close_inr=800.0, change_inr=50.0, change_pct=6.25,
            high_inr=860.0, low_inr=790.0, volume=100000, timestamp_utc="2026-11-21T00:00:00Z"
        ),
        "SBIN.NS": IndianStockQuote(
            symbol="SBIN.NS", display_name="SBIN", price_inr=1100.0,
            previous_close_inr=1000.0, change_inr=100.0, change_pct=10.0,
            high_inr=1120.0, low_inr=990.0, volume=50000, timestamp_utc="2026-11-21T00:00:00Z"
        ),
    }

    with patch.object(engine.feed, "fetch_universe", return_value=mock_quotes):
        tel = engine.evaluate_sleeve()

        assert tel.status == "SHADOW_ONLY"
        assert tel.authorized_by_broker is False
        assert tel.allocated_capital_inr == 100_000.0
        assert tel.total_equity_inr == 68_000.0
        assert tel.cash_inr == 40_000.0
        assert tel.positions_count == 2
        assert tel.unrealized_pnl_inr == 2000.0


def test_india_sleeve_missing_ledger_halts_without_creating_file(tmp_path):
    state_file = tmp_path / "missing_india_state.json"
    engine = IndiaSleeveEngine(allocated_capital_inr=100_000.0, state_file=state_file)

    tel = engine.evaluate_sleeve()
    assert tel.status == "HALTED"
    assert "INDIA_LEDGER_MISSING" in tel.failure_reason
    assert tel.authorized_by_broker is False
    assert not state_file.exists()


def test_india_sleeve_corrupted_json_halts_and_preserves_bytes(tmp_path):
    state_file = tmp_path / "corrupt_india_state.json"
    corrupt_bytes = b"{not valid json: [1, 2,"
    state_file.write_bytes(corrupt_bytes)
    engine = IndiaSleeveEngine(allocated_capital_inr=100_000.0, state_file=state_file)

    tel = engine.evaluate_sleeve()
    assert tel.status == "HALTED"
    assert "INDIA_LEDGER_MALFORMED" in tel.failure_reason
    assert state_file.read_bytes() == corrupt_bytes


def test_india_sleeve_invalid_schema_and_negative_values_halt_without_overwrite(tmp_path):
    state_file = tmp_path / "invalid_schema.json"
    bad_payload = json.dumps({
        "cash_inr": -500.0,
        "cumulative_fees_inr": 10.0,
        "positions": {"HDFCBANK.NS": {"qty": True, "entry_price": 800.0}},
    }).encode("utf-8")
    state_file.write_bytes(bad_payload)
    engine = IndiaSleeveEngine(allocated_capital_inr=100_000.0, state_file=state_file)

    tel = engine.evaluate_sleeve()
    assert tel.status == "HALTED"
    assert "INDIA_LEDGER_MALFORMED" in tel.failure_reason
    assert state_file.read_bytes() == bad_payload


def test_india_sleeve_over_cap_halts_and_preserves_file(tmp_path):
    state_file = tmp_path / "over_cap_india_state.json"
    over_cap_bytes = json.dumps({
        "cash_inr": 178_540.0,
        "cumulative_fees_inr": 420.50,
        "positions": {
            "HDFCBANK.NS": {"qty": 140, "entry_price": 816.50, "side": "LONG"},
        },
    }).encode("utf-8")
    state_file.write_bytes(over_cap_bytes)
    engine = IndiaSleeveEngine(allocated_capital_inr=100_000.0, state_file=state_file)

    tel = engine.evaluate_sleeve()
    assert tel.status == "HALTED"
    assert "INDIA_LEDGER_OVER_CAP" in tel.failure_reason
    assert state_file.read_bytes() == over_cap_bytes


def test_india_sleeve_missing_quotes_returns_unavailable(tmp_path):
    state_file = tmp_path / "valid_india_state.json"
    state_file.write_text(json.dumps({
        "cash_inr": 40_000.0,
        "cumulative_fees_inr": 100.0,
        "positions": {
            "HDFCBANK.NS": {"qty": 20, "entry_price": 800.0, "side": "LONG"},
        },
    }), encoding="utf-8")
    engine = IndiaSleeveEngine(allocated_capital_inr=100_000.0, state_file=state_file)

    with patch.object(engine.feed, "fetch_universe", return_value={}):
        tel = engine.evaluate_sleeve()

    assert tel.status == "UNAVAILABLE"
    assert "INDIA_QUOTES_UNAVAILABLE" in tel.failure_reason
