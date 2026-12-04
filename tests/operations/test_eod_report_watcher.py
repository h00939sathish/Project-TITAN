"""Unit tests for scripts/eod_report_watcher.py and scripts/run_eod_report.sh."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from scripts import eod_report_watcher as watcher
from scripts.schedule_alpaca_rebalance import derive_cycle_key

NY_TZ = ZoneInfo("America/New_York")


def _et(year: int, month: int, day: int, hour: int, minute: int, second: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, second, tzinfo=NY_TZ)


def test_is_live_paper_command_detects_only_live_paper_sessions(tmp_path: Path) -> None:
    assert watcher.is_live_paper_command("python scripts/schedule_alpaca_rebalance.py --live") is True
    assert watcher.is_live_paper_command("python scripts/schedule_alpaca_rebalance.py") is False

    assert watcher.is_live_paper_command("python scripts/run_live_paper_session.py --live") is True
    assert watcher.is_live_paper_command("python scripts/run_live_paper_session.py") is False

    assert watcher.is_live_paper_command("python scripts/paper_session.py --tws --intraday") is True
    assert watcher.is_live_paper_command("python scripts/paper_session.py --mode broker-paper") is True
    assert watcher.is_live_paper_command("python scripts/paper_session.py --mode=broker-paper") is True
    assert watcher.is_live_paper_command("python scripts/paper_session.py --mode simulation") is False
    assert watcher.is_live_paper_command("python scripts/paper_session.py --tws --status-only") is False

    # Never self-match the watcher or wrapper script
    assert watcher.is_live_paper_command("python scripts/eod_report_watcher.py --watch") is False
    assert watcher.is_live_paper_command("bash scripts/run_eod_report.sh --watch") is False

    # Detect live session configured via session_config.json when CLI leaves defaults
    (tmp_path / "session_config.json").write_text(json.dumps({"tws": True}), encoding="utf-8")
    assert watcher.is_live_paper_command(
        "python scripts/paper_session.py --enable-fx", repo_root=tmp_path
    ) is True
    assert watcher.is_live_paper_command(
        "python scripts/paper_session.py --mode simulation --enable-fx", repo_root=tmp_path
    ) is False


def test_evaluate_eod_window_handles_regular_early_close_and_holidays() -> None:
    # Regular day before 16:05 ET -> NOT_DUE
    status_pre, day_pre, target_pre = watcher.evaluate_eod_window(
        _et(2026, 11, 24, 16, 4, 59).astimezone(timezone.utc)
    )
    assert status_pre == "NOT_DUE"
    assert day_pre == "2026-11-24"
    assert target_pre == _et(2026, 11, 24, 16, 5, 0)

    # Regular day at 16:05 ET -> DUE
    status_due, day_due, _ = watcher.evaluate_eod_window(
        _et(2026, 11, 24, 16, 5, 0).astimezone(timezone.utc)
    )
    assert status_due == "DUE"
    assert day_due == "2026-11-24"

    # Early close (2026-11-27, day after Thanksgiving) -> 13:05 ET
    status_ec_pre, _, target_ec = watcher.evaluate_eod_window(
        _et(2026, 11, 27, 13, 4, 59).astimezone(timezone.utc)
    )
    assert status_ec_pre == "NOT_DUE"
    assert target_ec == _et(2026, 11, 27, 13, 5, 0)

    status_ec_due, _, _ = watcher.evaluate_eod_window(
        _et(2026, 11, 27, 13, 5, 0).astimezone(timezone.utc)
    )
    assert status_ec_due == "DUE"

    # Weekend / Thanksgiving -> HOLIDAY_CLOSED
    for closed in (_et(2026, 11, 21, 16, 10, 0), _et(2026, 11, 26, 16, 10, 0)):
        st, _, tgt = watcher.evaluate_eod_window(closed.astimezone(timezone.utc))
        assert st == "HOLIDAY_CLOSED"
        assert tgt is None


def test_run_if_live_due_executes_once_and_respects_existing_eod_debate_ledger(
    tmp_path: Path,
) -> None:
    state_path = tmp_path / "scheduler_state.json"
    calls: list[str] = []
    now_utc = _et(2026, 11, 24, 16, 5, 0).astimezone(timezone.utc)

    # No live paper process -> skips cleanly
    executed, reason, rc = watcher.run_if_live_due(
        state_path=state_path,
        wall_clock=lambda: now_utc,
        process_lister=lambda: ["python scripts/paper_session.py --mode simulation"],
        report_runner=lambda d: (calls.append(d), 0)[1],
        repo_root=tmp_path,
    )
    assert (executed, reason, rc) == (False, "EOD_NO_LIVE_PAPER_SESSION", 0)
    assert calls == []

    # Live TWS session active after close -> executes once and records ledger
    executed2, reason2, rc2 = watcher.run_if_live_due(
        state_path=state_path,
        account_id="acct-1",
        wall_clock=lambda: now_utc,
        process_lister=lambda: ["python scripts/paper_session.py --tws"],
        report_runner=lambda d: (calls.append(d), 0)[1],
        repo_root=tmp_path,
    )
    assert (executed2, reason2, rc2) == (True, "EOD_REPORT_EXECUTED", 0)
    assert calls == ["2026-11-24"]

    # Second call same day -> suppressed
    executed3, reason3, rc3 = watcher.run_if_live_due(
        state_path=state_path,
        account_id="acct-1",
        wall_clock=lambda: now_utc,
        process_lister=lambda: ["python scripts/paper_session.py --tws"],
        report_runner=lambda d: (calls.append(d), 0)[1],
        repo_root=tmp_path,
    )
    assert (executed3, reason3, rc3) == (False, "EOD_ALREADY_RAN", 0)
    assert calls == ["2026-11-24"]

    # If a live runner already completed *:eod-debate for a day, watcher also skips
    state_path2 = tmp_path / "shared_state.json"
    key = derive_cycle_key("acct-1", "daily-rebalance:eod-debate", "2026-11-25")
    state_path2.write_text(
        json.dumps(
            {
                "version": 1,
                "cycles": {
                    key: {
                        "status": "completed",
                        "trading_date": "2026-11-25",
                        "account_id": "acct-1",
                        "strategy_id": "daily-rebalance:eod-debate",
                        "updated_at": now_utc.isoformat(),
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    day2_utc = _et(2026, 11, 25, 16, 6, 0).astimezone(timezone.utc)
    calls2: list[str] = []
    executed4, reason4, rc4 = watcher.run_if_live_due(
        state_path=state_path2,
        account_id="acct-1",
        wall_clock=lambda: day2_utc,
        process_lister=lambda: ["python scripts/schedule_alpaca_rebalance.py --live"],
        report_runner=lambda d: (calls2.append(d), 0)[1],
        repo_root=tmp_path,
    )
    assert (executed4, reason4, rc4) == (False, "EOD_ALREADY_RAN", 0)
    assert calls2 == []


def test_wait_mode_waits_until_market_close_then_runs(tmp_path: Path) -> None:
    current_utc = _et(2026, 11, 24, 16, 4, 30).astimezone(timezone.utc)
    sleeps: list[float] = []
    runs: list[str] = []

    def _sleep(sec: float) -> None:
        nonlocal current_utc
        sleeps.append(sec)
        current_utc = current_utc + timedelta(seconds=sec)

    rc = watcher.wait_or_watch(
        watch=False,
        delay_minutes=5,
        poll_seconds=30.0,
        state_path=tmp_path / "wait_state.json",
        account_id="acct-wait",
        wall_clock=lambda: current_utc,
        sleep_fn=_sleep,
        process_lister=lambda: ["python scripts/paper_session.py --mode broker-paper"],
        report_runner=lambda d: (runs.append(d), 0)[1],
        repo_root=tmp_path,
    )
    assert rc == 0
    assert sleeps == [30.0]
    assert runs == ["2026-11-24"]


def test_run_eod_report_sh_supports_live_flags_and_invokes_both_scripts() -> None:
    sh_path = Path(__file__).resolve().parents[2] / "scripts" / "run_eod_report.sh"
    content = sh_path.read_text(encoding="utf-8")
    assert "scripts/eod_report_watcher.py" in content
    assert "--if-live" in content
    assert "--wait" in content
    assert "--watch" in content
    assert "scripts/daily_telegram_report.py" in content
    assert "scripts/run_eod_debate.py" in content
