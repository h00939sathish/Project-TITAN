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

from scripts.schedule_alpaca_rebalance import (
    SchedulerCycleResult,
    derive_cycle_key,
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
