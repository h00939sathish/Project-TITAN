"""Project TITAN — End-of-Day Report Live-Session Guard & Watcher.

Detects whether a live paper trading session is running (Alpaca rebalance
daemon, Alpaca broker-paper session, or IBKR TWS paper session) and triggers
the end-of-day paper & debate report once per US equities trading day after
market close (16:05 ET regular, 13:05 ET early close by default).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional
from zoneinfo import ZoneInfo

_REPO_ROOT = Path(__file__).resolve().parents[1]
for _path in (_REPO_ROOT / "src", _REPO_ROOT):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from scripts import schedule_alpaca_rebalance
from titan.data.calendar import is_early_close, is_trading_day

_NY_TZ = ZoneInfo("America/New_York")
_RUNNING = True


def _handle_signal(signum: int, frame: object) -> None:
    global _RUNNING
    _RUNNING = False


def _has_cli_flag(cmdline: str, flag: str) -> bool:
    return re.search(rf"(?:^|\s){re.escape(flag)}(?:\s|$)", cmdline) is not None


def _extract_cli_option(cmdline: str, option: str) -> Optional[str]:
    match = re.search(
        rf"(?:^|\s){re.escape(option)}(?:=|\s+)(?:\"([^\"]+)\"|'([^']+)'|(\S+))",
        cmdline,
    )
    if not match:
        return None
    return match.group(1) or match.group(2) or match.group(3)


def _session_config_is_live(config_path: Path) -> bool:
    if not config_path.exists():
        return False
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(data, dict):
        return False
    broker = str(data.get("broker") or "").strip().lower()
    if broker:
        return broker in ("alpaca", "tws")
    return bool(data.get("tws")) or data.get("mode") == "broker-paper"


def is_live_paper_command(
    cmdline: str,
    *,
    repo_root: Optional[Path] = None,
) -> bool:
    """Return True when a process command line represents an active live paper trade."""
    if not cmdline or not cmdline.strip():
        return False
    if "eod_report_watcher.py" in cmdline or "run_eod_report.sh" in cmdline:
        return False

    if "schedule_alpaca_rebalance.py" in cmdline or "run_live_paper_session.py" in cmdline:
        return _has_cli_flag(cmdline, "--live")

    if "paper_session.py" in cmdline:
        if _has_cli_flag(cmdline, "--status-only"):
            return False
        cli_broker = _extract_cli_option(cmdline, "--broker")
        if cli_broker is not None:
            return cli_broker.strip().lower() in ("alpaca", "tws")
        if _has_cli_flag(cmdline, "--tws"):
            return True
        cli_mode = _extract_cli_option(cmdline, "--mode")
        if cli_mode == "broker-paper":
            return True
        if cli_mode in ("simulation", "paper-preflight"):
            return False

        root = repo_root or _REPO_ROOT
        cfg_arg = _extract_cli_option(cmdline, "--config")
        if cfg_arg:
            cfg_path = Path(cfg_arg)
            if not cfg_path.is_absolute():
                cfg_path = root / cfg_path
            return _session_config_is_live(cfg_path)
        return _session_config_is_live(root / "session_config.json")

    return False


def list_process_command_lines() -> list[str]:
    """Inspect running OS processes for paper-trading command lines."""
    try:
        if sys.platform == "win32":
            ps_cmd = (
                "Get-CimInstance Win32_Process | "
                "Where-Object { $_.CommandLine -match 'paper_session|schedule_alpaca_rebalance|run_live_paper_session' } | "
                "Select-Object -ExpandProperty CommandLine"
            )
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_cmd],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            if proc.returncode != 0:
                return []
            return [line.strip() for line in proc.stdout.splitlines() if line.strip()]

        proc = subprocess.run(
            ["ps", "-eo", "args"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if proc.returncode != 0:
            return []
        return [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    except Exception:
        return []


def is_live_paper_running(
    *,
    process_lister: Optional[Callable[[], list[str]]] = None,
    repo_root: Optional[Path] = None,
) -> bool:
    """Return True if at least one live paper trading session is currently running."""
    lister = process_lister or list_process_command_lines
    return any(is_live_paper_command(cmd, repo_root=repo_root) for cmd in lister())


def evaluate_eod_window(
    now_utc: datetime,
    *,
    delay_minutes: int = 5,
    is_trading_day_fn: Optional[Callable[[date], bool]] = None,
    is_early_close_fn: Optional[Callable[[date], bool]] = None,
) -> tuple[str, str, Optional[datetime]]:
    """Evaluate whether today's post-close EOD report window has been reached.

    Returns ``(status, trading_date, target_et)`` where ``status`` is one of
    ``"HOLIDAY_CLOSED"``, ``"NOT_DUE"``, or ``"DUE"``.
    """
    if isinstance(delay_minutes, bool) or not isinstance(delay_minutes, int) or delay_minutes < 0:
        raise ValueError(f"delay_minutes must be a non-negative integer, got {delay_minutes!r}")
    if now_utc.tzinfo is None or now_utc.utcoffset() is None:
        raise ValueError("now_utc must be timezone-aware")

    trading_day_impl = is_trading_day_fn or is_trading_day
    early_close_impl = is_early_close_fn or is_early_close

    now_et = now_utc.astimezone(_NY_TZ)
    et_date = now_et.date()
    trading_date = et_date.isoformat()

    if now_et.weekday() >= 5 or not trading_day_impl(et_date):
        return ("HOLIDAY_CLOSED", trading_date, None)

    early = bool(early_close_impl(et_date))
    close_et = now_et.replace(hour=13 if early else 16, minute=0, second=0, microsecond=0)
    target_et = close_et + timedelta(minutes=delay_minutes)
    if now_et < target_et:
        return ("NOT_DUE", trading_date, target_et)
    return ("DUE", trading_date, target_et)


def _has_completed_eod_for_date(state_path: Path, trading_date: str) -> bool:
    ledger = schedule_alpaca_rebalance._load_ledger(state_path)
    for entry in ledger.get("cycles", {}).values():
        if not isinstance(entry, dict):
            continue
        if entry.get("trading_date") != trading_date:
            continue
        sid = str(entry.get("strategy_id", ""))
        status = str(entry.get("status", ""))
        if (sid == "eod-report" or sid.endswith(":eod-debate")) and status in (
            "completed",
            "in_flight",
            "halted_on_error",
        ):
            return True
    return False


def _record_eod_status(
    state_path: Path,
    *,
    account_id: str,
    trading_date: str,
    status: str,
    wall_iso: str,
    error: Optional[str] = None,
) -> None:
    ledger = schedule_alpaca_rebalance._load_ledger(state_path)
    cycle_key = schedule_alpaca_rebalance.derive_cycle_key(account_id, "eod-report", trading_date)
    payload: dict[str, str] = {
        "status": status,
        "trading_date": trading_date,
        "account_id": account_id,
        "strategy_id": "eod-report",
        "updated_at": wall_iso,
    }
    if error is not None:
        payload["error"] = error
    ledger["cycles"][cycle_key] = payload
    schedule_alpaca_rebalance._write_ledger_atomic(state_path, ledger)


def run_eod_report_for_day(trading_date: str) -> int:
    """Execute daily_telegram_report.py (EOD) and run_eod_debate.py (--send-telegram)."""
    return schedule_alpaca_rebalance._default_eod_report_runner(trading_date)


def run_if_live_due(
    *,
    trading_date: Optional[str] = None,
    delay_minutes: int = 5,
    state_path: Optional[Path] = None,
    account_id: Optional[str] = None,
    wall_clock: Optional[Callable[[], datetime]] = None,
    process_lister: Optional[Callable[[], list[str]]] = None,
    is_trading_day_fn: Optional[Callable[[date], bool]] = None,
    is_early_close_fn: Optional[Callable[[date], bool]] = None,
    report_runner: Optional[Callable[[str], int]] = None,
    repo_root: Optional[Path] = None,
) -> tuple[bool, str, int]:
    """Run the EOD report once if live paper trading is active and market close passed.

    Returns ``(executed, reason_code, exit_code)``.
    """
    wall_impl = wall_clock or (lambda: datetime.now(timezone.utc))
    now_utc = wall_impl()
    status, inferred_day, _ = evaluate_eod_window(
        now_utc,
        delay_minutes=delay_minutes,
        is_trading_day_fn=is_trading_day_fn,
        is_early_close_fn=is_early_close_fn,
    )
    target_day = trading_date or inferred_day

    if not is_live_paper_running(process_lister=process_lister, repo_root=repo_root):
        return (False, "EOD_NO_LIVE_PAPER_SESSION", 0)
    if status == "HOLIDAY_CLOSED":
        return (False, "EOD_HOLIDAY_CLOSED", 0)
    if status == "NOT_DUE":
        return (False, "EOD_MARKET_NOT_CLOSED", 0)

    resolved_state_path = schedule_alpaca_rebalance._resolve_state_path(state_path)
    resolved_account_id = schedule_alpaca_rebalance._resolve_account_id(account_id)
    try:
        if _has_completed_eod_for_date(resolved_state_path, target_day):
            return (False, "EOD_ALREADY_RAN", 0)
    except schedule_alpaca_rebalance._CorruptLedgerError:
        return (False, "EOD_LEDGER_CORRUPT", 1)

    _record_eod_status(
        resolved_state_path,
        account_id=resolved_account_id,
        trading_date=target_day,
        status="in_flight",
        wall_iso=now_utc.isoformat(),
    )

    runner = report_runner or run_eod_report_for_day
    try:
        rc = int(runner(target_day))
    except Exception as exc:
        _record_eod_status(
            resolved_state_path,
            account_id=resolved_account_id,
            trading_date=target_day,
            status="halted_on_error",
            wall_iso=wall_impl().isoformat(),
            error=f"{type(exc).__name__}: {exc}",
        )
        return (False, "EOD_REPORT_FAILED", 1)

    if rc != 0:
        _record_eod_status(
            resolved_state_path,
            account_id=resolved_account_id,
            trading_date=target_day,
            status="halted_on_error",
            wall_iso=wall_impl().isoformat(),
            error=f"ExitCode: {rc}",
        )
        return (False, "EOD_REPORT_FAILED", rc)

    _record_eod_status(
        resolved_state_path,
        account_id=resolved_account_id,
        trading_date=target_day,
        status="completed",
        wall_iso=wall_impl().isoformat(),
    )
    return (True, "EOD_REPORT_EXECUTED", 0)


def wait_or_watch(
    *,
    watch: bool,
    delay_minutes: int = 5,
    poll_seconds: float = 30.0,
    max_iterations: Optional[int] = None,
    state_path: Optional[Path] = None,
    account_id: Optional[str] = None,
    wall_clock: Optional[Callable[[], datetime]] = None,
    sleep_fn: Optional[Callable[[float], None]] = None,
    process_lister: Optional[Callable[[], list[str]]] = None,
    is_trading_day_fn: Optional[Callable[[date], bool]] = None,
    is_early_close_fn: Optional[Callable[[date], bool]] = None,
    report_runner: Optional[Callable[[str], int]] = None,
    repo_root: Optional[Path] = None,
) -> int:
    """Wait for market close (once) or watch continuously while live paper runs."""
    if isinstance(poll_seconds, bool) or poll_seconds <= 0:
        raise ValueError(f"poll_seconds must be positive, got {poll_seconds!r}")

    wall_impl = wall_clock or (lambda: datetime.now(timezone.utc))
    sleep_impl = sleep_fn or time.sleep
    iterations = 0

    while _RUNNING and (max_iterations is None or iterations < max_iterations):
        iterations += 1
        now_utc = wall_impl()
        status, day, target_et = evaluate_eod_window(
            now_utc,
            delay_minutes=delay_minutes,
            is_trading_day_fn=is_trading_day_fn,
            is_early_close_fn=is_early_close_fn,
        )
        live_active = is_live_paper_running(process_lister=process_lister, repo_root=repo_root)

        if not watch:
            if not live_active:
                print("No live paper trading session running — skipping EOD wait.", flush=True)
                return 0
            if status == "HOLIDAY_CLOSED":
                print(f"Market closed today ({day}) — skipping EOD wait.", flush=True)
                return 0
            if status == "DUE":
                executed, reason, rc = run_if_live_due(
                    trading_date=day,
                    delay_minutes=delay_minutes,
                    state_path=state_path,
                    account_id=account_id,
                    wall_clock=wall_impl,
                    process_lister=process_lister,
                    is_trading_day_fn=is_trading_day_fn,
                    is_early_close_fn=is_early_close_fn,
                    report_runner=report_runner,
                    repo_root=repo_root,
                )
                print(f"EOD result ({day}): {reason} (executed={executed}, rc={rc})", flush=True)
                return rc
            wait_sec = poll_seconds
            if target_et is not None:
                rem = (target_et - now_utc.astimezone(_NY_TZ)).total_seconds()
                if rem > 0:
                    wait_sec = min(poll_seconds, rem)
            sleep_impl(wait_sec)
            continue

        if live_active and status == "DUE":
            executed, reason, rc = run_if_live_due(
                trading_date=day,
                delay_minutes=delay_minutes,
                state_path=state_path,
                account_id=account_id,
                wall_clock=wall_impl,
                process_lister=process_lister,
                is_trading_day_fn=is_trading_day_fn,
                is_early_close_fn=is_early_close_fn,
                report_runner=report_runner,
                repo_root=repo_root,
            )
            if executed or reason in ("EOD_REPORT_FAILED", "EOD_LEDGER_CORRUPT"):
                print(f"EOD watch ({day}): {reason} (executed={executed}, rc={rc})", flush=True)

        if max_iterations is not None and iterations >= max_iterations:
            break
        sleep_impl(poll_seconds)

    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run TITAN EOD report when live paper trading reaches market close."
    )
    parser.add_argument("day", nargs="?", default=None, help="Optional YYYY-MM-DD trading date")
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--if-live",
        action="store_true",
        help="Run only if live paper trading is active and market close has passed",
    )
    mode_group.add_argument(
        "--wait",
        action="store_true",
        help="Wait until today's market close (+delay) while live paper trading is running, then run once",
    )
    mode_group.add_argument(
        "--watch",
        action="store_true",
        help="Continuously watch live paper sessions and run EOD report at market close each trading day",
    )
    parser.add_argument(
        "--delay-minutes",
        type=int,
        default=5,
        help="Minutes after market close before running EOD report (default: 5)",
    )
    parser.add_argument(
        "--poll-seconds",
        type=float,
        default=30.0,
        help="Polling interval in seconds for --wait / --watch (default: 30)",
    )
    parser.add_argument(
        "--state-path",
        type=Path,
        default=None,
        help="Optional scheduler ledger JSON path override",
    )
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)
    args = _build_parser().parse_args(argv)

    if args.watch or args.wait:
        return wait_or_watch(
            watch=args.watch,
            delay_minutes=args.delay_minutes,
            poll_seconds=args.poll_seconds,
            state_path=args.state_path,
        )

    if args.if_live:
        executed, reason, rc = run_if_live_due(
            trading_date=args.day,
            delay_minutes=args.delay_minutes,
            state_path=args.state_path,
        )
        print(f"EOD check: {reason} (executed={executed})", flush=True)
        return rc

    day = args.day or datetime.now(_NY_TZ).date().isoformat()
    return run_eod_report_for_day(day)


if __name__ == "__main__":
    raise SystemExit(main())
