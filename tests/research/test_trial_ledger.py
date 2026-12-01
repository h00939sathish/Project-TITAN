from datetime import date
import math
from pathlib import Path

import pytest

from titan.research.trial_ledger import DailyTrialLedger


def test_rejects_excluded_ohlcv_families_and_closed_ids(tmp_path: Path) -> None:
    ledger = DailyTrialLedger(tmp_path / "trial_ledger.jsonl", max_daily_trials=2)
    res_family = ledger.admit("CM-002", family="liquid_fx_ohlcv_momentum", date_utc=date(2026, 12, 1))
    assert res_family.admitted is False
    assert res_family.reason_code == "REJECTED_EXCLUDED_FAMILY"

    res_id = ledger.admit("EQ-009", family="cross_market_macro", date_utc=date(2026, 12, 1))
    assert res_id.admitted is False
    assert res_id.reason_code == "REJECTED_EXCLUDED_FAMILY"

    for closed_id in ("EXP-00016", "EXP-00027", "eq-009", " eq-009 "):
        res_closed = ledger.admit(closed_id, family="cross_market_macro", date_utc=date(2026, 12, 1))
        assert res_closed.admitted is False
        assert res_closed.reason_code == "REJECTED_EXCLUDED_FAMILY"

    res_mixed_family = ledger.admit("CM-002", family=" Liquid_FX_OHLCV_Momentum ", date_utc=date(2026, 12, 1))
    assert res_mixed_family.admitted is False
    assert res_mixed_family.reason_code == "REJECTED_EXCLUDED_FAMILY"


def test_enforces_daily_trial_cap_and_duplicate_id_guard(tmp_path: Path) -> None:
    ledger = DailyTrialLedger(tmp_path / "trial_ledger.jsonl", max_daily_trials=2)
    day = date(2026, 12, 1)

    d1 = ledger.admit("CM-001", family="cross_market_macro", date_utc=day)
    assert d1.admitted is True
    assert d1.reason_code == "ADMITTED"
    ledger.record_outcome("CM-001", "cross_market_macro", day, oos_sharpe=0.40, status="negative_result")

    dup = ledger.admit("CM-001", family="cross_market_macro", date_utc=day)
    assert dup.admitted is False
    assert dup.reason_code == "REJECTED_DUPLICATE_ID"

    dup_norm = ledger.admit(" cm-001 ", family="cross_market_macro", date_utc=day)
    assert dup_norm.admitted is False
    assert dup_norm.reason_code == "REJECTED_DUPLICATE_ID"

    d2 = ledger.admit("CM-002", family="cross_market_macro", date_utc=day)
    assert d2.admitted is True
    ledger.record_outcome("CM-002", "cross_market_macro", day, oos_sharpe=1.35, status="candidate")

    d3 = ledger.admit("CM-003", family="cross_market_macro", date_utc=day)
    assert d3.admitted is False
    assert d3.reason_code == "REJECTED_DAILY_CAP"


def test_multiple_testing_sharpe_hurdle_increases_with_cumulative_trials(tmp_path: Path) -> None:
    ledger = DailyTrialLedger(tmp_path / "trial_ledger.jsonl", max_daily_trials=5, base_min_sharpe=1.20)
    first = ledger.admit("CM-010", family="cross_market_macro", date_utc=date(2026, 12, 1))
    assert first.cumulative_trials == 0
    for i in range(10):
        ledger.record_outcome(f"CM-{100 + i}", "cross_market_macro", date(2026, 12, 1), 0.2, "negative_result")
    later = ledger.admit("CM-020", family="cross_market_macro", date_utc=date(2026, 12, 2))
    assert later.cumulative_trials == 10
    assert math.isfinite(later.adjusted_min_sharpe)
    assert later.adjusted_min_sharpe > first.adjusted_min_sharpe


def test_rejects_blank_inputs_and_non_finite_sharpe(tmp_path: Path) -> None:
    ledger = DailyTrialLedger(tmp_path / "trial_ledger.jsonl")
    day = date(2026, 12, 1)

    for bad_id in ("", "   "):
        with pytest.raises(ValueError):
            ledger.admit(bad_id, "cross_market_macro", day)
        with pytest.raises(ValueError):
            ledger.record_outcome(bad_id, "cross_market_macro", day, 0.5, "candidate")

    for bad_family in ("", "   "):
        with pytest.raises(ValueError):
            ledger.admit("CM-030", bad_family, day)
        with pytest.raises(ValueError):
            ledger.record_outcome("CM-030", bad_family, day, 0.5, "candidate")

    for bad_sharpe in (True, False, float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError):
            ledger.record_outcome("CM-031", "cross_market_macro", day, bad_sharpe, "candidate")
