"""Unit tests for the hardened Alpaca daily rebalance scheduler (ADR-040)."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from scripts import paper_session
from scripts.schedule_alpaca_rebalance import (
    EodDebateResult,
    SchedulerCycleResult,
    _default_eod_debate_runner,
    _default_eod_report_runner,
    derive_cycle_key,
    maybe_run_eod_debate_after_close,
    run_scheduler_cycle,
    wait_and_execute_rebalance,
)
from titan.operations._metrics_integration import (
    get_registry,
    scheduler_cycle_duplicates,
    scheduler_cycle_executions,
    scheduler_cycle_skips,
)

NY_TZ = ZoneInfo("America/New_York")


def _et(year: int, month: int, day: int, hour: int, minute: int, second: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, second, tzinfo=NY_TZ)


def _clock(
    ts: datetime,
    *,
    is_open: bool = True,
    next_open: datetime | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        timestamp=ts.astimezone(timezone.utc) if ts.tzinfo is not None else ts,
        is_open=is_open,
        next_open=next_open.astimezone(timezone.utc) if next_open is not None else None,
    )


def _fake_summary() -> SimpleNamespace:
    return SimpleNamespace(orders_dispatched=2, orders_rejected=0)


def _metric_value(name: str, tags: dict[str, str]) -> float:
    tag_str = ",".join(f"{k}={v}" for k, v in sorted(tags.items()))
    key = f"{name}{{{tag_str}}}" if tags else name
    for mv in get_registry().snapshot_metrics():
        mv_tag_str = ",".join(f"{k}={v}" for k, v in sorted(mv.tags.items()))
        mv_key = f"{mv.name}{{{mv_tag_str}}}" if mv.tags else mv.name
        if mv_key == key:
            return mv.value
    return 0.0


def test_normal_rth_open_executes_once_and_persists_cycle_key(tmp_path: Path) -> None:
    now_et = _et(2026, 11, 24, 10, 30, 5)
    state_path = tmp_path / "scheduler_state.json"
    calls: list[bool] = []

    def rebalance_fn(*, dry_run: bool = True) -> Any:
        calls.append(dry_run)
        return _fake_summary()

    before_exec = scheduler_cycle_executions.value
    result = run_scheduler_cycle(
        account_id="acct-1",
        strategy_id="daily-rebalance",
        clock_provider=lambda: _clock(now_et, is_open=True, next_open=_et(2026, 11, 25, 9, 30)),
        wall_clock=lambda: now_et.astimezone(timezone.utc),
        rebalance_fn=rebalance_fn,
        state_path=state_path,
    )

    expected_key = str(uuid.uuid5(uuid.NAMESPACE_URL, "acct-1:daily-rebalance:2026-11-24"))
    assert isinstance(result, SchedulerCycleResult)
    assert result.executed is True
    assert result.skipped is False
    assert result.reason_code == "EXECUTED"
    assert result.trading_date == "2026-11-24"
    assert result.cycle_key == expected_key
    assert derive_cycle_key("acct-1", "daily-rebalance", "2026-11-24") == expected_key
    assert calls == [True]
    assert scheduler_cycle_executions.value == before_exec + 1.0

    persisted = json.loads(state_path.read_text(encoding="utf-8"))
    assert persisted["version"] == 1
    assert persisted["cycles"][expected_key]["status"] == "completed"
    assert persisted["cycles"][expected_key]["trading_date"] == "2026-11-24"


def test_pre_target_wait_revalidates_and_executes_when_open(tmp_path: Path) -> None:
    current_et = _et(2026, 11, 24, 10, 29, 30)
    state_path = tmp_path / "scheduler_state.json"
    sleeps: list[float] = []
    calls: list[bool] = []
    clock_reads = 0

    def clock_provider() -> SimpleNamespace:
        nonlocal clock_reads
        clock_reads += 1
        return _clock(current_et, is_open=True, next_open=_et(2026, 11, 25, 9, 30))

    def sleep_fn(seconds: float) -> None:
        nonlocal current_et
        sleeps.append(seconds)
        current_et = current_et + timedelta(seconds=seconds)

    def rebalance_fn(*, dry_run: bool = True) -> Any:
        calls.append(dry_run)
        return _fake_summary()

    result = run_scheduler_cycle(
        clock_provider=clock_provider,
        wall_clock=lambda: current_et.astimezone(timezone.utc),
        sleep_fn=sleep_fn,
        rebalance_fn=rebalance_fn,
        state_path=state_path,
    )

    assert clock_reads == 2
    assert sleeps == [30.0]
    assert result.executed is True
    assert result.skipped is False
    assert result.reason_code == "EXECUTED"
    assert calls == [True]


def test_post_wait_closure_aborts_without_calling_rebalance(tmp_path: Path) -> None:
    current_et = _et(2026, 11, 24, 10, 29, 45)
    state_path = tmp_path / "scheduler_state.json"
    sleeps: list[float] = []
    calls: list[bool] = []
    clock_reads = 0

    def clock_provider() -> SimpleNamespace:
        nonlocal clock_reads
        clock_reads += 1
        # Pre-wait clock says open; post-wait clock flips to closed (halt/closure).
        is_open = clock_reads == 1
        return _clock(current_et, is_open=is_open, next_open=_et(2026, 11, 25, 9, 30))

    def sleep_fn(seconds: float) -> None:
        nonlocal current_et
        sleeps.append(seconds)
        current_et = current_et + timedelta(seconds=seconds)

    def rebalance_fn(*, dry_run: bool = True) -> Any:
        calls.append(dry_run)
        return _fake_summary()

    before_skips = scheduler_cycle_skips.value
    result = run_scheduler_cycle(
        clock_provider=clock_provider,
        wall_clock=lambda: current_et.astimezone(timezone.utc),
        sleep_fn=sleep_fn,
        rebalance_fn=rebalance_fn,
        state_path=state_path,
    )

    assert clock_reads == 2
    assert sleeps == [15.0]
    assert result.executed is False
    assert result.skipped is True
    assert result.reason_code == "SCHEDULER_MARKET_CLOSED"
    assert calls == []
    assert scheduler_cycle_skips.value == before_skips + 1.0


@pytest.mark.parametrize(
    "weekend_et",
    [
        _et(2026, 11, 21, 10, 30, 0),  # Saturday
        _et(2026, 11, 22, 10, 30, 0),  # Sunday
    ],
)
def test_weekend_skips_with_zero_rebalance_calls(tmp_path: Path, weekend_et: datetime) -> None:
    calls: list[bool] = []
    result = run_scheduler_cycle(
        clock_provider=lambda: _clock(weekend_et, is_open=True, next_open=_et(2026, 11, 23, 9, 30)),
        wall_clock=lambda: weekend_et.astimezone(timezone.utc),
        rebalance_fn=lambda **kw: calls.append(kw.get("dry_run", True)),
        state_path=tmp_path / "scheduler_state.json",
    )

    assert result.executed is False
    assert result.skipped is True
    assert result.reason_code == "SCHEDULER_HOLIDAY_CLOSED"
    assert result.next_target_et == _et(2026, 11, 23, 10, 30, 0)
    assert calls == []


@pytest.mark.parametrize(
    ("holiday_et", "expected_next_et"),
    [
        (_et(2026, 11, 26, 10, 30, 0), _et(2026, 11, 27, 10, 30, 0)),  # Thanksgiving
        (_et(2026, 12, 25, 10, 30, 0), _et(2026, 12, 28, 10, 30, 0)),  # Christmas
    ],
)
def test_exchange_holiday_skips_even_if_buggy_clock_says_open(
    tmp_path: Path,
    holiday_et: datetime,
    expected_next_et: datetime,
) -> None:
    calls: list[bool] = []
    result = run_scheduler_cycle(
        clock_provider=lambda: _clock(holiday_et, is_open=True, next_open=expected_next_et.replace(hour=9)),
        wall_clock=lambda: holiday_et.astimezone(timezone.utc),
        rebalance_fn=lambda **kw: calls.append(kw.get("dry_run", True)),
        state_path=tmp_path / "scheduler_state.json",
    )

    assert result.executed is False
    assert result.skipped is True
    assert result.reason_code == "SCHEDULER_HOLIDAY_CLOSED"
    assert result.next_target_et == expected_next_et
    assert calls == []


def test_early_close_executes_at_1030_and_skips_at_or_after_1300(tmp_path: Path) -> None:
    # 2026-11-27 is day after Thanksgiving (early close at 13:00 ET).
    morning_et = _et(2026, 11, 27, 10, 30, 0)
    morning_calls: list[bool] = []
    morning_res = run_scheduler_cycle(
        clock_provider=lambda: _clock(morning_et, is_open=True, next_open=_et(2026, 11, 30, 9, 30)),
        wall_clock=lambda: morning_et.astimezone(timezone.utc),
        rebalance_fn=lambda **kw: (morning_calls.append(kw.get("dry_run", True)), _fake_summary())[1],
        state_path=tmp_path / "morning.json",
    )
    assert morning_res.executed is True
    assert morning_res.reason_code == "EXECUTED"
    assert morning_calls == [True]

    # At 13:05 ET with target 13:00 ET, even if clock.is_open wrongly claims True -> hard fail closed.
    afternoon_et = _et(2026, 11, 27, 13, 5, 0)
    afternoon_calls: list[bool] = []
    afternoon_res = run_scheduler_cycle(
        target_hour_et=13,
        target_minute_et=0,
        clock_provider=lambda: _clock(afternoon_et, is_open=True, next_open=_et(2026, 11, 30, 9, 30)),
        wall_clock=lambda: afternoon_et.astimezone(timezone.utc),
        rebalance_fn=lambda **kw: afternoon_calls.append(kw.get("dry_run", True)),
        state_path=tmp_path / "afternoon.json",
    )
    assert afternoon_res.executed is False
    assert afternoon_res.skipped is True
    assert afternoon_res.reason_code == "SCHEDULER_EARLY_CLOSE_CLOSED"
    assert afternoon_calls == []


def test_stale_future_and_naive_clocks_skip_with_zero_rebalance_calls(tmp_path: Path) -> None:
    wall_utc = _et(2026, 11, 24, 10, 30, 0).astimezone(timezone.utc)
    calls: list[bool] = []

    stale_ts = wall_utc - timedelta(seconds=120)
    stale_res = run_scheduler_cycle(
        clock_provider=lambda: _clock(stale_ts, is_open=True),
        wall_clock=lambda: wall_utc,
        max_clock_age_seconds=60.0,
        rebalance_fn=lambda **kw: calls.append(kw.get("dry_run", True)),
        state_path=tmp_path / "stale.json",
    )
    assert stale_res.executed is False
    assert stale_res.skipped is True
    assert stale_res.reason_code == "SCHEDULER_CLOCK_STALE"

    future_ts = wall_utc + timedelta(seconds=120)
    future_res = run_scheduler_cycle(
        clock_provider=lambda: _clock(future_ts, is_open=True),
        wall_clock=lambda: wall_utc,
        max_clock_age_seconds=60.0,
        rebalance_fn=lambda **kw: calls.append(kw.get("dry_run", True)),
        state_path=tmp_path / "future.json",
    )
    assert future_res.executed is False
    assert future_res.skipped is True
    assert future_res.reason_code == "SCHEDULER_CLOCK_STALE"

    naive_ts = datetime(2026, 11, 24, 10, 30, 0)
    naive_res = run_scheduler_cycle(
        clock_provider=lambda: _clock(naive_ts, is_open=True),
        wall_clock=lambda: wall_utc,
        rebalance_fn=lambda **kw: calls.append(kw.get("dry_run", True)),
        state_path=tmp_path / "naive.json",
    )
    assert naive_res.executed is False
    assert naive_res.skipped is True
    assert naive_res.reason_code in ("SCHEDULER_CLOCK_UNAVAILABLE", "SCHEDULER_CLOCK_STALE")
    assert calls == []


def test_clock_api_timeout_skips_with_zero_rebalance_calls(tmp_path: Path) -> None:
    calls: list[bool] = []

    def failing_clock() -> Any:
        raise TimeoutError("broker clock timed out")

    result = run_scheduler_cycle(
        clock_provider=failing_clock,
        wall_clock=lambda: _et(2026, 11, 24, 10, 30, 0).astimezone(timezone.utc),
        rebalance_fn=lambda **kw: calls.append(kw.get("dry_run", True)),
        state_path=tmp_path / "timeout.json",
    )

    assert result.executed is False
    assert result.skipped is True
    assert result.reason_code == "SCHEDULER_CLOCK_UNAVAILABLE"
    assert calls == []


def test_duplicate_tick_and_process_restart_skip_then_next_day_executes(tmp_path: Path) -> None:
    day1_et = _et(2026, 11, 24, 10, 30, 5)
    day1_tick2_et = _et(2026, 11, 24, 10, 31, 0)
    day2_et = _et(2026, 11, 25, 10, 30, 5)
    state_path = tmp_path / "scheduler_state.json"
    calls: list[str] = []

    def rebalance_fn(*, dry_run: bool = True) -> Any:
        calls.append("called")
        return _fake_summary()

    first = run_scheduler_cycle(
        account_id="acct-dup",
        clock_provider=lambda: _clock(day1_et, is_open=True),
        wall_clock=lambda: day1_et.astimezone(timezone.utc),
        rebalance_fn=rebalance_fn,
        state_path=state_path,
    )
    assert first.executed is True
    assert first.reason_code == "EXECUTED"

    before_dups = scheduler_cycle_duplicates.value
    # Same-day duplicate tick within trigger window
    second = run_scheduler_cycle(
        account_id="acct-dup",
        clock_provider=lambda: _clock(day1_tick2_et, is_open=True),
        wall_clock=lambda: day1_tick2_et.astimezone(timezone.utc),
        rebalance_fn=rebalance_fn,
        state_path=state_path,
    )
    assert second.executed is False
    assert second.skipped is True
    assert second.reason_code == "SCHEDULER_DUPLICATE_CYCLE"
    assert second.cycle_key == first.cycle_key
    assert scheduler_cycle_duplicates.value == before_dups + 1.0

    # Simulated process restart: fresh loop invocation reading the same persisted state_path
    restarted_results = wait_and_execute_rebalance(
        account_id="acct-dup",
        clock_provider=lambda: _clock(day1_tick2_et, is_open=True),
        wall_clock=lambda: day1_tick2_et.astimezone(timezone.utc),
        sleep_fn=lambda _s: None,
        rebalance_fn=rebalance_fn,
        state_path=state_path,
        max_cycles=1,
    )
    assert len(restarted_results) == 1
    assert restarted_results[0].executed is False
    assert restarted_results[0].skipped is True
    assert restarted_results[0].reason_code == "SCHEDULER_DUPLICATE_CYCLE"

    # Next trading day generates a fresh cycle_key and executes cleanly
    next_day = run_scheduler_cycle(
        account_id="acct-dup",
        clock_provider=lambda: _clock(day2_et, is_open=True),
        wall_clock=lambda: day2_et.astimezone(timezone.utc),
        rebalance_fn=rebalance_fn,
        state_path=state_path,
    )
    assert next_day.executed is True
    assert next_day.reason_code == "EXECUTED"
    assert next_day.cycle_key != first.cycle_key
    assert calls == ["called", "called"]


def test_corrupt_ledger_fails_closed_and_preserves_exact_bytes(tmp_path: Path) -> None:
    now_et = _et(2026, 11, 24, 10, 30, 5)
    state_path = tmp_path / "scheduler_state.json"
    corrupt_bytes = b"{not-valid-json!!\n\x00"
    state_path.write_bytes(corrupt_bytes)
    calls: list[bool] = []

    result = run_scheduler_cycle(
        clock_provider=lambda: _clock(now_et, is_open=True),
        wall_clock=lambda: now_et.astimezone(timezone.utc),
        rebalance_fn=lambda **kw: calls.append(kw.get("dry_run", True)),
        state_path=state_path,
    )

    assert result.executed is False
    assert result.skipped is True
    assert result.reason_code == "SCHEDULER_LEDGER_CORRUPT"
    assert calls == []
    assert state_path.read_bytes() == corrupt_bytes


def test_runner_failure_records_halted_on_error_and_blocks_retry(tmp_path: Path) -> None:
    now_et = _et(2026, 11, 24, 10, 30, 5)
    tick2_et = _et(2026, 11, 24, 10, 31, 0)
    state_path = tmp_path / "scheduler_state.json"
    calls: list[str] = []

    def failing_rebalance(*, dry_run: bool = True) -> Any:
        calls.append("attempted")
        raise RuntimeError("boom during rebalance")

    with pytest.raises(RuntimeError, match="boom during rebalance"):
        run_scheduler_cycle(
            account_id="acct-err",
            clock_provider=lambda: _clock(now_et, is_open=True),
            wall_clock=lambda: now_et.astimezone(timezone.utc),
            rebalance_fn=failing_rebalance,
            state_path=state_path,
        )

    persisted = json.loads(state_path.read_text(encoding="utf-8"))
    cycle_key = derive_cycle_key("acct-err", "daily-rebalance", "2026-11-24")
    assert persisted["cycles"][cycle_key]["status"] == "halted_on_error"
    assert "RuntimeError: boom during rebalance" in persisted["cycles"][cycle_key]["error"]

    retry_res = run_scheduler_cycle(
        account_id="acct-err",
        clock_provider=lambda: _clock(tick2_et, is_open=True),
        wall_clock=lambda: tick2_et.astimezone(timezone.utc),
        rebalance_fn=failing_rebalance,
        state_path=state_path,
    )
    assert retry_res.executed is False
    assert retry_res.skipped is True
    assert retry_res.reason_code == "SCHEDULER_DUPLICATE_CYCLE"
    assert calls == ["attempted"]


def test_window_expired_and_allow_wait_false_and_parameter_validation(tmp_path: Path) -> None:
    expired_et = _et(2026, 11, 24, 10, 36, 0)
    calls: list[bool] = []
    expired_res = run_scheduler_cycle(
        clock_provider=lambda: _clock(expired_et, is_open=True, next_open=_et(2026, 11, 25, 9, 30)),
        wall_clock=lambda: expired_et.astimezone(timezone.utc),
        rebalance_fn=lambda **kw: calls.append(kw.get("dry_run", True)),
        state_path=tmp_path / "expired.json",
    )
    assert expired_res.executed is False
    assert expired_res.skipped is True
    assert expired_res.reason_code == "SCHEDULER_WINDOW_EXPIRED"
    assert expired_res.next_target_et == _et(2026, 11, 25, 10, 30, 0)
    assert calls == []

    early_et = _et(2026, 11, 24, 10, 29, 0)
    wait_res = run_scheduler_cycle(
        clock_provider=lambda: _clock(early_et, is_open=True),
        wall_clock=lambda: early_et.astimezone(timezone.utc),
        sleep_fn=lambda _s: pytest.fail("sleep_fn must not be called when allow_wait=False"),
        rebalance_fn=lambda **kw: calls.append(kw.get("dry_run", True)),
        state_path=tmp_path / "nowait.json",
        allow_wait=False,
    )
    assert wait_res.executed is False
    assert wait_res.skipped is True
    assert wait_res.reason_code == "WAITING"
    assert wait_res.next_target_et == _et(2026, 11, 24, 10, 30, 0)

    with pytest.raises(ValueError):
        run_scheduler_cycle(target_hour_et=25, state_path=tmp_path / "bad.json")
    with pytest.raises(ValueError):
        run_scheduler_cycle(max_clock_age_seconds=0.0, state_path=tmp_path / "bad.json")


def test_eod_debate_disabled_in_dry_run_and_when_explicitly_disabled(tmp_path: Path) -> None:
    calls: list[str] = []
    clock_calls = 0

    def _fail_clock() -> Any:
        nonlocal clock_calls
        clock_calls += 1
        return _clock(_et(2026, 11, 24, 16, 10, 0), is_open=False)

    dry_res = maybe_run_eod_debate_after_close(
        dry_run=True,
        enable_eod_debate=True,
        clock_provider=_fail_clock,
        eod_debate_fn=lambda day: calls.append(day),
        state_path=tmp_path / "dry.json",
    )
    assert isinstance(dry_res, EodDebateResult)
    assert dry_res == EodDebateResult(
        executed=False,
        skipped=True,
        reason_code="EOD_DEBATE_DISABLED_IN_DRY_RUN",
        cycle_key="",
        trading_date="",
    )

    disabled_res = maybe_run_eod_debate_after_close(
        dry_run=False,
        enable_eod_debate=False,
        clock_provider=_fail_clock,
        eod_debate_fn=lambda day: calls.append(day),
        state_path=tmp_path / "disabled.json",
    )
    assert disabled_res == EodDebateResult(
        executed=False,
        skipped=True,
        reason_code="EOD_DEBATE_DISABLED",
        cycle_key="",
        trading_date="",
    )
    assert calls == []
    assert clock_calls == 0


def test_eod_debate_executes_once_after_close_and_suppresses_duplicates(tmp_path: Path) -> None:
    day1_et = _et(2026, 11, 24, 16, 5, 0)
    day1_tick2_et = _et(2026, 11, 24, 16, 10, 0)
    day2_et = _et(2026, 11, 25, 16, 5, 0)
    state_path = tmp_path / "scheduler_state.json"
    calls: list[str] = []

    def debate_fn(trading_date: str) -> int:
        calls.append(trading_date)
        return 0

    # Rebalance cycle uses a distinct key on the same ledger and does not block EOD debate.
    morning_et = _et(2026, 11, 24, 10, 30, 5)
    rebalance_res = run_scheduler_cycle(
        dry_run=False,
        account_id="acct-live",
        strategy_id="daily-rebalance",
        clock_provider=lambda: _clock(morning_et, is_open=True),
        wall_clock=lambda: morning_et.astimezone(timezone.utc),
        rebalance_fn=lambda **kw: _fake_summary(),
        state_path=state_path,
    )
    assert rebalance_res.executed is True

    first = maybe_run_eod_debate_after_close(
        dry_run=False,
        account_id="acct-live",
        strategy_id="daily-rebalance",
        clock_provider=lambda: _clock(day1_et, is_open=False),
        wall_clock=lambda: day1_et.astimezone(timezone.utc),
        eod_debate_fn=debate_fn,
        state_path=state_path,
    )
    expected_key = derive_cycle_key("acct-live", "daily-rebalance:eod-debate", "2026-11-24")
    assert first == EodDebateResult(
        executed=True,
        skipped=False,
        reason_code="EOD_DEBATE_EXECUTED",
        cycle_key=expected_key,
        trading_date="2026-11-24",
    )
    assert expected_key != rebalance_res.cycle_key

    persisted = json.loads(state_path.read_text(encoding="utf-8"))
    assert persisted["cycles"][expected_key]["status"] == "completed"
    assert persisted["cycles"][expected_key]["trading_date"] == "2026-11-24"
    assert persisted["cycles"][expected_key]["strategy_id"] == "daily-rebalance:eod-debate"

    duplicate = maybe_run_eod_debate_after_close(
        dry_run=False,
        account_id="acct-live",
        strategy_id="daily-rebalance",
        clock_provider=lambda: _clock(day1_tick2_et, is_open=False),
        wall_clock=lambda: day1_tick2_et.astimezone(timezone.utc),
        eod_debate_fn=debate_fn,
        state_path=state_path,
    )
    assert duplicate == EodDebateResult(
        executed=False,
        skipped=True,
        reason_code="EOD_DEBATE_DUPLICATE_CYCLE",
        cycle_key=expected_key,
        trading_date="2026-11-24",
    )

    next_day = maybe_run_eod_debate_after_close(
        dry_run=False,
        account_id="acct-live",
        strategy_id="daily-rebalance",
        clock_provider=lambda: _clock(day2_et, is_open=False),
        wall_clock=lambda: day2_et.astimezone(timezone.utc),
        eod_debate_fn=debate_fn,
        state_path=state_path,
    )
    assert next_day.executed is True
    assert next_day.reason_code == "EOD_DEBATE_EXECUTED"
    assert next_day.cycle_key != expected_key
    assert calls == ["2026-11-24", "2026-11-25"]


def test_eod_debate_early_close_triggers_at_1305_not_1304(tmp_path: Path) -> None:
    # 2026-11-27 is day after Thanksgiving (early close at 13:00 ET).
    state_path = tmp_path / "early_close.json"
    calls: list[str] = []

    before_et = _et(2026, 11, 27, 13, 4, 59)
    before_res = maybe_run_eod_debate_after_close(
        dry_run=False,
        account_id="acct-ec",
        clock_provider=lambda: _clock(before_et, is_open=False),
        wall_clock=lambda: before_et.astimezone(timezone.utc),
        is_early_close_fn=lambda d: d.isoformat() == "2026-11-27",
        eod_debate_fn=lambda day: (calls.append(day), 0)[1],
        state_path=state_path,
    )
    assert before_res.executed is False
    assert before_res.skipped is True
    assert before_res.reason_code == "EOD_DEBATE_NOT_DUE"
    assert calls == []

    at_1305_et = _et(2026, 11, 27, 13, 5, 0)
    due_res = maybe_run_eod_debate_after_close(
        dry_run=False,
        account_id="acct-ec",
        clock_provider=lambda: _clock(at_1305_et, is_open=False),
        wall_clock=lambda: at_1305_et.astimezone(timezone.utc),
        is_early_close_fn=lambda d: d.isoformat() == "2026-11-27",
        eod_debate_fn=lambda day: (calls.append(day), 0)[1],
        state_path=state_path,
    )
    assert due_res.executed is True
    assert due_res.skipped is False
    assert due_res.reason_code == "EOD_DEBATE_EXECUTED"
    assert due_res.trading_date == "2026-11-27"
    assert calls == ["2026-11-27"]


def test_eod_debate_fails_closed_on_open_before_close_holiday_clock_and_corrupt_ledger(
    tmp_path: Path,
) -> None:
    calls: list[str] = []

    def _rec(day: str) -> int:
        calls.append(day)
        return 0

    # Market still open even at 16:10 ET -> not due
    open_et = _et(2026, 11, 24, 16, 10, 0)
    open_res = maybe_run_eod_debate_after_close(
        dry_run=False,
        clock_provider=lambda: _clock(open_et, is_open=True),
        wall_clock=lambda: open_et.astimezone(timezone.utc),
        eod_debate_fn=_rec,
        state_path=tmp_path / "open.json",
    )
    assert open_res.executed is False
    assert open_res.skipped is True
    assert open_res.reason_code == "EOD_DEBATE_NOT_DUE"

    # Before 16:05 ET on regular day -> not due
    pre_et = _et(2026, 11, 24, 16, 4, 59)
    pre_res = maybe_run_eod_debate_after_close(
        dry_run=False,
        clock_provider=lambda: _clock(pre_et, is_open=False),
        wall_clock=lambda: pre_et.astimezone(timezone.utc),
        eod_debate_fn=_rec,
        state_path=tmp_path / "pre.json",
    )
    assert pre_res.executed is False
    assert pre_res.skipped is True
    assert pre_res.reason_code == "EOD_DEBATE_NOT_DUE"

    # Weekend & exchange holiday -> holiday closed
    for closed_et in (_et(2026, 11, 21, 16, 10, 0), _et(2026, 11, 26, 16, 10, 0)):
        holiday_res = maybe_run_eod_debate_after_close(
            dry_run=False,
            clock_provider=lambda: _clock(closed_et, is_open=False),
            wall_clock=lambda: closed_et.astimezone(timezone.utc),
            eod_debate_fn=_rec,
            state_path=tmp_path / "holiday.json",
        )
        assert holiday_res.executed is False
        assert holiday_res.skipped is True
        assert holiday_res.reason_code == "EOD_DEBATE_HOLIDAY_CLOSED"

    # Stale / future clock -> clock stale
    wall_utc = _et(2026, 11, 24, 16, 10, 0).astimezone(timezone.utc)
    stale_res = maybe_run_eod_debate_after_close(
        dry_run=False,
        clock_provider=lambda: _clock(wall_utc - timedelta(seconds=120), is_open=False),
        wall_clock=lambda: wall_utc,
        max_clock_age_seconds=60.0,
        eod_debate_fn=_rec,
        state_path=tmp_path / "stale.json",
    )
    assert stale_res.executed is False
    assert stale_res.skipped is True
    assert stale_res.reason_code == "EOD_DEBATE_CLOCK_STALE"

    # Clock provider raises / returns None / naive datetime -> clock unavailable
    unavail_timeout = maybe_run_eod_debate_after_close(
        dry_run=False,
        clock_provider=lambda: (_ for _ in ()).throw(TimeoutError("clock timeout")),
        wall_clock=lambda: wall_utc,
        eod_debate_fn=_rec,
        state_path=tmp_path / "timeout.json",
    )
    assert unavail_timeout.executed is False
    assert unavail_timeout.skipped is True
    assert unavail_timeout.reason_code == "EOD_DEBATE_CLOCK_UNAVAILABLE"

    unavail_none = maybe_run_eod_debate_after_close(
        dry_run=False,
        clock_provider=lambda: None,
        wall_clock=lambda: wall_utc,
        eod_debate_fn=_rec,
        state_path=tmp_path / "none.json",
    )
    assert unavail_none.reason_code == "EOD_DEBATE_CLOCK_UNAVAILABLE"

    unavail_naive = maybe_run_eod_debate_after_close(
        dry_run=False,
        clock_provider=lambda: _clock(datetime(2026, 11, 24, 16, 10, 0), is_open=False),
        wall_clock=lambda: wall_utc,
        eod_debate_fn=_rec,
        state_path=tmp_path / "naive.json",
    )
    assert unavail_naive.reason_code == "EOD_DEBATE_CLOCK_UNAVAILABLE"

    # Corrupt ledger -> fail closed & preserve exact bytes
    corrupt_path = tmp_path / "corrupt.json"
    corrupt_bytes = b"{corrupt-eod-ledger!!\n\x00"
    corrupt_path.write_bytes(corrupt_bytes)
    corrupt_res = maybe_run_eod_debate_after_close(
        dry_run=False,
        clock_provider=lambda: _clock(_et(2026, 11, 24, 16, 10, 0), is_open=False),
        wall_clock=lambda: _et(2026, 11, 24, 16, 10, 0).astimezone(timezone.utc),
        eod_debate_fn=_rec,
        state_path=corrupt_path,
    )
    assert corrupt_res.executed is False
    assert corrupt_res.skipped is True
    assert corrupt_res.reason_code == "EOD_DEBATE_LEDGER_CORRUPT"
    assert corrupt_path.read_bytes() == corrupt_bytes
    assert calls == []


def test_eod_debate_parameter_validation(tmp_path: Path) -> None:
    for bad_delay in (-1, True, "5"):
        with pytest.raises(ValueError):
            maybe_run_eod_debate_after_close(
                eod_delay_minutes=bad_delay,  # type: ignore[arg-type]
                state_path=tmp_path / "bad.json",
            )
    for bad_age in (0.0, -5.0, float("nan"), True):
        with pytest.raises(ValueError):
            maybe_run_eod_debate_after_close(
                max_clock_age_seconds=bad_age,  # type: ignore[arg-type]
                state_path=tmp_path / "bad.json",
            )


def test_eod_debate_failure_records_halted_on_error_without_raising(tmp_path: Path) -> None:
    now_et = _et(2026, 11, 24, 16, 5, 0)
    exc_state = tmp_path / "exc.json"
    exc_calls: list[str] = []

    def raising_debate(trading_date: str) -> int:
        exc_calls.append(trading_date)
        raise RuntimeError("telegram unreachable")

    exc_res = maybe_run_eod_debate_after_close(
        dry_run=False,
        account_id="acct-err",
        clock_provider=lambda: _clock(now_et, is_open=False),
        wall_clock=lambda: now_et.astimezone(timezone.utc),
        eod_debate_fn=raising_debate,
        state_path=exc_state,
    )
    expected_key = derive_cycle_key("acct-err", "daily-rebalance:eod-debate", "2026-11-24")
    assert exc_res == EodDebateResult(
        executed=False,
        skipped=False,
        reason_code="EOD_DEBATE_FAILED",
        cycle_key=expected_key,
        trading_date="2026-11-24",
    )
    persisted_exc = json.loads(exc_state.read_text(encoding="utf-8"))
    assert persisted_exc["cycles"][expected_key]["status"] == "halted_on_error"
    assert "RuntimeError: telegram unreachable" in persisted_exc["cycles"][expected_key]["error"]

    retry_res = maybe_run_eod_debate_after_close(
        dry_run=False,
        account_id="acct-err",
        clock_provider=lambda: _clock(now_et, is_open=False),
        wall_clock=lambda: now_et.astimezone(timezone.utc),
        eod_debate_fn=raising_debate,
        state_path=exc_state,
    )
    assert retry_res.reason_code == "EOD_DEBATE_DUPLICATE_CYCLE"
    assert exc_calls == ["2026-11-24"]

    # Non-zero int exit code -> EOD_DEBATE_FAILED; bool True -> excluded from int failure check
    rc_state = tmp_path / "rc.json"
    rc_res = maybe_run_eod_debate_after_close(
        dry_run=False,
        account_id="acct-rc",
        clock_provider=lambda: _clock(now_et, is_open=False),
        wall_clock=lambda: now_et.astimezone(timezone.utc),
        eod_debate_fn=lambda _d: 1,
        state_path=rc_state,
    )
    assert rc_res.executed is False
    assert rc_res.skipped is False
    assert rc_res.reason_code == "EOD_DEBATE_FAILED"
    rc_key = derive_cycle_key("acct-rc", "daily-rebalance:eod-debate", "2026-11-24")
    assert json.loads(rc_state.read_text(encoding="utf-8"))["cycles"][rc_key]["status"] == (
        "halted_on_error"
    )

    bool_state = tmp_path / "bool.json"
    bool_res = maybe_run_eod_debate_after_close(
        dry_run=False,
        account_id="acct-bool",
        clock_provider=lambda: _clock(now_et, is_open=False),
        wall_clock=lambda: now_et.astimezone(timezone.utc),
        eod_debate_fn=lambda _d: True,
        state_path=bool_state,
    )
    assert bool_res.executed is True
    assert bool_res.reason_code == "EOD_DEBATE_EXECUTED"


def test_default_eod_debate_runner_calls_run_eod_debate_with_send_telegram(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    received: list[list[str]] = []

    def _fake_main(argv: list[str] | None = None) -> int:
        received.append(list(argv or []))
        return 0

    monkeypatch.setattr("scripts.run_eod_debate.main", _fake_main)
    rc = _default_eod_debate_runner("2026-11-24")
    assert rc == 0
    assert received == [["2026-11-24", "--send-telegram"]]


def test_wait_and_execute_rebalance_invokes_eod_debate_and_survives_failures(
    tmp_path: Path,
) -> None:
    now_et = _et(2026, 11, 24, 16, 5, 0)
    state_ok = tmp_path / "loop_ok.json"
    debate_calls: list[str] = []

    results = wait_and_execute_rebalance(
        dry_run=False,
        account_id="acct-loop",
        clock_provider=lambda: _clock(now_et, is_open=False),
        wall_clock=lambda: now_et.astimezone(timezone.utc),
        sleep_fn=lambda _s: None,
        rebalance_fn=lambda **kw: _fake_summary(),
        eod_debate_fn=lambda day: (debate_calls.append(day), 0)[1],
        state_path=state_ok,
        max_cycles=2,
        post_execution_cooldown_seconds=0.0,
        error_backoff_seconds=0.0,
        skip_backoff_seconds=0.0,
    )
    assert len(results) == 2
    assert all(
        (not r.executed and r.reason_code == "SCHEDULER_WINDOW_EXPIRED") for r in results
    )
    assert debate_calls == ["2026-11-24"]

    # Failing eod_debate_fn must not crash wait_and_execute_rebalance
    state_fail = tmp_path / "loop_fail.json"
    fail_calls: list[str] = []

    def _boom(day: str) -> int:
        fail_calls.append(day)
        raise RuntimeError("debate boom")

    fail_results = wait_and_execute_rebalance(
        dry_run=False,
        account_id="acct-loop-fail",
        clock_provider=lambda: _clock(now_et, is_open=False),
        wall_clock=lambda: now_et.astimezone(timezone.utc),
        sleep_fn=lambda _s: None,
        rebalance_fn=lambda **kw: _fake_summary(),
        eod_debate_fn=_boom,
        state_path=state_fail,
        max_cycles=2,
        post_execution_cooldown_seconds=0.0,
        error_backoff_seconds=0.0,
        skip_backoff_seconds=0.0,
    )
    assert len(fail_results) == 2
    assert fail_calls == ["2026-11-24"]

    # enable_eod_debate=False skips debate even when dry_run=False
    disabled_calls: list[str] = []
    wait_and_execute_rebalance(
        dry_run=False,
        enable_eod_debate=False,
        account_id="acct-loop-off",
        clock_provider=lambda: _clock(now_et, is_open=False),
        wall_clock=lambda: now_et.astimezone(timezone.utc),
        sleep_fn=lambda _s: None,
        rebalance_fn=lambda **kw: _fake_summary(),
        eod_debate_fn=lambda day: disabled_calls.append(day),
        state_path=tmp_path / "loop_off.json",
        max_cycles=1,
        skip_backoff_seconds=0.0,
    )
    assert disabled_calls == []


def test_paper_session_broker_paper_triggers_eod_debate_after_1305_et(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[bool, str]] = []
    responses: list[EodDebateResult] = [
        EodDebateResult(
            executed=False,
            skipped=True,
            reason_code="EOD_DEBATE_NOT_DUE",
            cycle_key="k1",
            trading_date="2026-11-24",
        ),
        EodDebateResult(
            executed=True,
            skipped=False,
            reason_code="EOD_DEBATE_EXECUTED",
            cycle_key="k1",
            trading_date="2026-11-24",
        ),
    ]

    def _fake_maybe(
        *, dry_run: bool = True, strategy_id: str = "daily-rebalance"
    ) -> EodDebateResult:
        calls.append((dry_run, strategy_id))
        return responses.pop(0)

    monkeypatch.setattr(
        "scripts.schedule_alpaca_rebalance.maybe_run_eod_debate_after_close",
        _fake_maybe,
    )

    done_dates: set[Any] = set()
    dummy_logger = SimpleNamespace(info=lambda *a, **kw: None, warning=lambda *a, **kw: None)

    # Non-broker-paper mode and --no-eod-debate do not trigger
    paper_session._maybe_trigger_eod_debate(
        mode="simulation",
        no_eod_debate=False,
        now=_et(2026, 11, 24, 16, 10, 0).astimezone(timezone.utc),
        eod_done_dates=done_dates,
        logger=dummy_logger,
    )
    paper_session._maybe_trigger_eod_debate(
        mode="broker-paper",
        no_eod_debate=True,
        now=_et(2026, 11, 24, 16, 10, 0).astimezone(timezone.utc),
        eod_done_dates=done_dates,
        logger=dummy_logger,
    )
    # Before 13:05 ET does not trigger
    paper_session._maybe_trigger_eod_debate(
        mode="broker-paper",
        no_eod_debate=False,
        now=_et(2026, 11, 24, 13, 4, 59).astimezone(timezone.utc),
        eod_done_dates=done_dates,
        logger=dummy_logger,
    )
    assert calls == []

    # At 13:05 ET on a regular day: returns NOT_DUE -> must retry later at 16:05 ET
    paper_session._maybe_trigger_eod_debate(
        mode="broker-paper",
        no_eod_debate=False,
        now=_et(2026, 11, 24, 13, 5, 0).astimezone(timezone.utc),
        eod_done_dates=done_dates,
        logger=dummy_logger,
    )
    assert calls == [(False, "broker-paper")]

    # At 16:05 ET: executes and marks date done; second tick on same date is suppressed
    paper_session._maybe_trigger_eod_debate(
        mode="broker-paper",
        no_eod_debate=False,
        now=_et(2026, 11, 24, 16, 5, 0).astimezone(timezone.utc),
        eod_done_dates=done_dates,
        logger=dummy_logger,
    )
    paper_session._maybe_trigger_eod_debate(
        mode="broker-paper",
        no_eod_debate=False,
        now=_et(2026, 11, 24, 16, 10, 0).astimezone(timezone.utc),
        eod_done_dates=done_dates,
        logger=dummy_logger,
    )
    assert calls == [(False, "broker-paper"), (False, "broker-paper")]

    # Unexpected exception does not propagate
    monkeypatch.setattr(
        "scripts.schedule_alpaca_rebalance.maybe_run_eod_debate_after_close",
        lambda **kw: (_ for _ in ()).throw(RuntimeError("unexpected")),
    )
    paper_session._maybe_trigger_eod_debate(
        mode="broker-paper",
        no_eod_debate=False,
        now=_et(2026, 11, 25, 16, 5, 0).astimezone(timezone.utc),
        eod_done_dates=done_dates,
        logger=dummy_logger,
    )


def test_cli_flags_for_eod_debate_in_scheduler_and_paper_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from scripts import schedule_alpaca_rebalance

    captured: list[dict[str, Any]] = []

    def _fake_wait(*args: Any, **kwargs: Any) -> list[SchedulerCycleResult]:
        captured.append({"args": args, "kwargs": kwargs})
        return []

    monkeypatch.setattr(schedule_alpaca_rebalance, "wait_and_execute_rebalance", _fake_wait)
    schedule_alpaca_rebalance.main(["--live", "--no-eod-debate", "--eod-delay-minutes", "12"])
    assert len(captured) == 1
    assert captured[0]["kwargs"]["dry_run"] is False
    assert captured[0]["kwargs"]["enable_eod_debate"] is False
    assert captured[0]["kwargs"]["eod_delay_minutes"] == 12

    ps_args_default = paper_session._build_arg_parser().parse_args(["--mode", "broker-paper"])
    assert ps_args_default.no_eod_debate is False
    ps_args_disabled = paper_session._build_arg_parser().parse_args(
        ["--mode", "broker-paper", "--no-eod-debate"]
    )
    assert ps_args_disabled.no_eod_debate is True


def test_default_eod_report_runner_invokes_daily_report_and_debate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    subproc_calls: list[list[str]] = []
    debate_calls: list[list[str]] = []

    def _fake_run(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        subproc_calls.append(list(cmd))
        return SimpleNamespace(returncode=0)

    def _fake_debate_main(argv: list[str] | None = None) -> int:
        debate_calls.append(list(argv or []))
        return 0

    monkeypatch.setattr("scripts.schedule_alpaca_rebalance.subprocess.run", _fake_run)
    monkeypatch.setattr("scripts.run_eod_debate.main", _fake_debate_main)

    rc = _default_eod_report_runner("2026-11-24")
    assert rc == 0
    assert len(subproc_calls) == 1
    assert subproc_calls[0][1].endswith("daily_telegram_report.py")
    assert subproc_calls[0][2:] == ["2026-11-24", "--label", "EOD"]
    assert debate_calls == [["2026-11-24", "--send-telegram"]]

    # Report-only mode (e.g. TWS without Alpaca keys) skips debate cleanly
    subproc_calls.clear()
    debate_calls.clear()
    rc_no_debate = _default_eod_report_runner("2026-11-24", include_debate=False)
    assert rc_no_debate == 0
    assert len(subproc_calls) == 1
    assert debate_calls == []

    # Non-zero return from daily report still runs debate and propagates non-zero rc
    def _failing_report(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        subproc_calls.append(list(cmd))
        return SimpleNamespace(returncode=2)

    monkeypatch.setattr("scripts.schedule_alpaca_rebalance.subprocess.run", _failing_report)
    subproc_calls.clear()
    rc_fail = _default_eod_report_runner("2026-11-24")
    assert rc_fail == 2
    assert len(subproc_calls) == 1
    assert debate_calls == [["2026-11-24", "--send-telegram"]]


def test_paper_session_tws_triggers_eod_report_with_and_without_alpaca_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []

    def _fake_maybe(**kwargs: Any) -> EodDebateResult:
        calls.append(kwargs)
        return EodDebateResult(
            executed=True,
            skipped=False,
            reason_code="EOD_DEBATE_EXECUTED",
            cycle_key="k-tws",
            trading_date="2026-11-24",
        )

    monkeypatch.setattr(
        "scripts.schedule_alpaca_rebalance.maybe_run_eod_debate_after_close",
        _fake_maybe,
    )
    dummy_logger = SimpleNamespace(info=lambda *a, **kw: None, warning=lambda *a, **kw: None)

    # Without Alpaca keys: uses wall-clock provider and report-only runner
    monkeypatch.delenv("APCA_API_KEY_ID", raising=False)
    monkeypatch.delenv("APCA_API_SECRET_KEY", raising=False)
    done_dates: set[Any] = set()
    paper_session._maybe_trigger_eod_debate(
        mode="simulation",
        use_tws=True,
        no_eod_debate=False,
        now=_et(2026, 11, 24, 16, 5, 0).astimezone(timezone.utc),
        eod_done_dates=done_dates,
        logger=dummy_logger,
    )
    assert len(calls) == 1
    assert calls[0]["strategy_id"] == "tws-paper"
    assert calls[0]["dry_run"] is False
    assert "clock_provider" in calls[0]
    assert "eod_debate_fn" in calls[0]

    # With Alpaca keys: uses standard broker clock + full report & debate runner
    monkeypatch.setenv("APCA_API_KEY_ID", "k")
    monkeypatch.setenv("APCA_API_SECRET_KEY", "s")
    calls.clear()
    done_dates.clear()
    paper_session._maybe_trigger_eod_debate(
        mode="simulation",
        use_tws=True,
        no_eod_debate=False,
        now=_et(2026, 11, 24, 16, 5, 0).astimezone(timezone.utc),
        eod_done_dates=done_dates,
        logger=dummy_logger,
    )
    assert calls == [{"dry_run": False, "strategy_id": "tws-paper"}]
