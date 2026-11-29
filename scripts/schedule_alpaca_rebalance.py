"""Project TITAN — Hardened Automated Alpaca Daily Rebalance Scheduler & Daemon.

Evaluates market clock freshness, US equities calendar rules (weekends,
holidays, early-close cutoffs), post-wait revalidation, and persistent
cycle-key idempotency before delegating to ``run_live_paper_rebalance``.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional, Union
from zoneinfo import ZoneInfo

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT / "src"))
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts.run_live_paper_session import run_live_paper_rebalance
from titan.data.calendar import is_early_close, is_trading_day, next_trading_day
from titan.operations._metrics_integration import (
    scheduler_cycle_duplicates,
    scheduler_cycle_executions,
    scheduler_cycle_skips,
)

_NY_TZ = ZoneInfo("America/New_York")
_TERMINAL_OR_ACTIVE_STATUSES = ("completed", "in_flight", "halted_on_error")


class _CorruptLedgerError(RuntimeError):
    """Raised when the persisted scheduler state file fails JSON or schema checks."""


@dataclass(frozen=True)
class SchedulerCycleResult:
    """Structured outcome of a single scheduler evaluation/dispatch step."""

    executed: bool
    skipped: bool
    reason_code: str
    cycle_key: str
    trading_date: str
    next_target_et: Optional[datetime] = None
    summary: Optional[Any] = None


@dataclass(frozen=True)
class _SessionVerdict:
    kind: str  # "READY", "WAIT", "SKIP"
    reason_code: str
    cycle_key: str
    trading_date: str
    diff_sec: float = 0.0
    next_target_et: Optional[datetime] = None


def derive_cycle_key(account_id: str, strategy_id: str, trading_date: str) -> str:
    """Derive deterministic cycle UUID5 for (account_id, strategy_id, trading_date)."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"{account_id}:{strategy_id}:{trading_date}"))


def _default_clock_provider() -> Any:
    from dotenv import load_dotenv
    from alpaca.trading.client import TradingClient

    load_dotenv()
    api_key = os.environ.get("APCA_API_KEY_ID")
    secret_key = os.environ.get("APCA_API_SECRET_KEY")
    if not api_key or not secret_key:
        raise RuntimeError("APCA_API_KEY_ID and APCA_API_SECRET_KEY must be configured")
    client = TradingClient(api_key, secret_key, paper=True)
    return client.get_clock()


def _default_wall_clock() -> datetime:
    return datetime.now(timezone.utc)


def _resolve_account_id(account_id: Optional[str]) -> str:
    if account_id is not None and account_id.strip():
        return account_id.strip()
    return os.environ.get("TITAN_ACCOUNT_ID", "").strip() or "paper-1"


def _resolve_state_path(state_path: Optional[Union[str, Path]]) -> Path:
    if state_path is not None:
        if isinstance(state_path, str) and not state_path.strip():
            raise ValueError("state_path must not be an empty string")
        return Path(state_path)
    env_path = os.environ.get("TITAN_SCHEDULER_STATE_PATH", "").strip()
    if env_path:
        return Path(env_path)
    return _REPO_ROOT / ".titan_scheduler_state.json"


def _is_aware_datetime(value: Any) -> bool:
    return (
        isinstance(value, datetime)
        and value.tzinfo is not None
        and value.utcoffset() is not None
    )


def _validate_positive_finite(name: str, value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a positive finite number, got {value!r}")
    fval = float(value)
    if not math.isfinite(fval) or fval <= 0.0:
        raise ValueError(f"{name} must be a positive finite number, got {value!r}")
    return fval


def _validate_parameters(
    *,
    target_hour_et: int,
    target_minute_et: int,
    max_clock_age_seconds: float,
    trigger_window_seconds: float,
    sleep_cap_seconds: float,
) -> None:
    if (
        isinstance(target_hour_et, bool)
        or not isinstance(target_hour_et, int)
        or not (0 <= target_hour_et <= 23)
    ):
        raise ValueError(f"target_hour_et must be in 0..23, got {target_hour_et!r}")
    if (
        isinstance(target_minute_et, bool)
        or not isinstance(target_minute_et, int)
        or not (0 <= target_minute_et <= 59)
    ):
        raise ValueError(f"target_minute_et must be in 0..59, got {target_minute_et!r}")
    _validate_positive_finite("max_clock_age_seconds", max_clock_age_seconds)
    _validate_positive_finite("trigger_window_seconds", trigger_window_seconds)
    _validate_positive_finite("sleep_cap_seconds", sleep_cap_seconds)


def _next_trading_target(
    et_date: date,
    *,
    target_hour_et: int,
    target_minute_et: int,
    next_open: Any,
    is_trading_day_fn: Callable[[date], bool],
    next_trading_day_fn: Callable[[date], date],
) -> datetime:
    next_date = next_trading_day_fn(et_date)
    if _is_aware_datetime(next_open):
        next_open_date = next_open.astimezone(_NY_TZ).date()
        if next_open_date > et_date and is_trading_day_fn(next_open_date):
            next_date = max(next_date, next_open_date)
    return datetime(
        next_date.year,
        next_date.month,
        next_date.day,
        target_hour_et,
        target_minute_et,
        0,
        0,
        tzinfo=_NY_TZ,
    )


def _validate_session_clock(
    *,
    resolved_account_id: str,
    strategy_id: str,
    target_hour_et: int,
    target_minute_et: int,
    clock_provider: Callable[[], Any],
    wall_clock: Callable[[], datetime],
    is_trading_day_fn: Callable[[date], bool],
    is_early_close_fn: Callable[[date], bool],
    next_trading_day_fn: Callable[[date], date],
    max_clock_age_seconds: float,
    trigger_window_seconds: float,
    sleep_cap_seconds: float,
) -> _SessionVerdict:
    _validate_parameters(
        target_hour_et=target_hour_et,
        target_minute_et=target_minute_et,
        max_clock_age_seconds=max_clock_age_seconds,
        trigger_window_seconds=trigger_window_seconds,
        sleep_cap_seconds=sleep_cap_seconds,
    )

    try:
        clock = clock_provider()
    except Exception:
        return _SessionVerdict(
            kind="SKIP",
            reason_code="SCHEDULER_CLOCK_UNAVAILABLE",
            cycle_key="",
            trading_date="",
        )

    if clock is None:
        return _SessionVerdict(
            kind="SKIP",
            reason_code="SCHEDULER_CLOCK_UNAVAILABLE",
            cycle_key="",
            trading_date="",
        )

    clk_ts = getattr(clock, "timestamp", None)
    is_open = getattr(clock, "is_open", None)
    next_open = getattr(clock, "next_open", None)

    if not _is_aware_datetime(clk_ts) or not isinstance(is_open, bool):
        return _SessionVerdict(
            kind="SKIP",
            reason_code="SCHEDULER_CLOCK_UNAVAILABLE",
            cycle_key="",
            trading_date="",
        )

    try:
        wall_now = wall_clock()
    except Exception:
        return _SessionVerdict(
            kind="SKIP",
            reason_code="SCHEDULER_CLOCK_UNAVAILABLE",
            cycle_key="",
            trading_date="",
        )

    if not _is_aware_datetime(wall_now):
        return _SessionVerdict(
            kind="SKIP",
            reason_code="SCHEDULER_CLOCK_UNAVAILABLE",
            cycle_key="",
            trading_date="",
        )

    now_et = clk_ts.astimezone(_NY_TZ)
    et_date = now_et.date()
    trading_date = et_date.isoformat()
    cycle_key = derive_cycle_key(resolved_account_id, strategy_id, trading_date)

    if abs((wall_now - clk_ts).total_seconds()) > max_clock_age_seconds:
        return _SessionVerdict(
            kind="SKIP",
            reason_code="SCHEDULER_CLOCK_STALE",
            cycle_key=cycle_key,
            trading_date=trading_date,
        )

    next_target = _next_trading_target(
        et_date,
        target_hour_et=target_hour_et,
        target_minute_et=target_minute_et,
        next_open=next_open,
        is_trading_day_fn=is_trading_day_fn,
        next_trading_day_fn=next_trading_day_fn,
    )

    if now_et.weekday() >= 5 or not is_trading_day_fn(et_date):
        return _SessionVerdict(
            kind="SKIP",
            reason_code="SCHEDULER_HOLIDAY_CLOSED",
            cycle_key=cycle_key,
            trading_date=trading_date,
            next_target_et=next_target,
        )

    early = bool(is_early_close_fn(et_date))
    open_et = now_et.replace(hour=9, minute=30, second=0, microsecond=0)
    close_et = now_et.replace(hour=13 if early else 16, minute=0, second=0, microsecond=0)
    target_et = now_et.replace(
        hour=target_hour_et,
        minute=target_minute_et,
        second=0,
        microsecond=0,
    )

    if early and (now_et >= close_et or target_et >= close_et or target_et < open_et):
        return _SessionVerdict(
            kind="SKIP",
            reason_code="SCHEDULER_EARLY_CLOSE_CLOSED",
            cycle_key=cycle_key,
            trading_date=trading_date,
            next_target_et=next_target,
        )

    if target_et < open_et or target_et >= close_et:
        return _SessionVerdict(
            kind="SKIP",
            reason_code="SCHEDULER_MARKET_CLOSED",
            cycle_key=cycle_key,
            trading_date=trading_date,
            next_target_et=next_target,
        )

    diff_sec = (target_et - now_et).total_seconds()
    if diff_sec > 0.0:
        return _SessionVerdict(
            kind="WAIT",
            reason_code="WAITING",
            cycle_key=cycle_key,
            trading_date=trading_date,
            diff_sec=diff_sec,
            next_target_et=target_et,
        )

    if diff_sec < -trigger_window_seconds:
        return _SessionVerdict(
            kind="SKIP",
            reason_code="SCHEDULER_WINDOW_EXPIRED",
            cycle_key=cycle_key,
            trading_date=trading_date,
            next_target_et=next_target,
        )

    if now_et < open_et or now_et >= close_et or not is_open:
        reason_code = (
            "SCHEDULER_EARLY_CLOSE_CLOSED"
            if (early and now_et >= close_et)
            else "SCHEDULER_MARKET_CLOSED"
        )
        return _SessionVerdict(
            kind="SKIP",
            reason_code=reason_code,
            cycle_key=cycle_key,
            trading_date=trading_date,
            next_target_et=target_et if now_et < open_et else next_target,
        )

    return _SessionVerdict(
        kind="READY",
        reason_code="READY",
        cycle_key=cycle_key,
        trading_date=trading_date,
        next_target_et=target_et,
    )


def _load_ledger(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"version": 1, "cycles": {}}
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except Exception as exc:
        raise _CorruptLedgerError(f"Failed to read scheduler ledger {path}: {exc}") from exc

    if (
        not isinstance(data, dict)
        or isinstance(data.get("version"), bool)
        or data.get("version") != 1
        or not isinstance(data.get("cycles"), dict)
    ):
        raise _CorruptLedgerError(f"Invalid scheduler ledger schema in {path}")

    for key, entry in data["cycles"].items():
        if not isinstance(key, str) or not isinstance(entry, dict) or not isinstance(entry.get("status"), str):
            raise _CorruptLedgerError(f"Invalid cycle entry {key!r} in {path}")

    return data


def _write_ledger_atomic(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _wall_iso(wall_clock: Callable[[], datetime]) -> str:
    try:
        now = wall_clock()
        if _is_aware_datetime(now):
            return now.astimezone(timezone.utc).isoformat()
    except Exception:
        pass
    return datetime.now(timezone.utc).isoformat()


def run_scheduler_cycle(
    *,
    target_hour_et: int = 10,
    target_minute_et: int = 30,
    dry_run: bool = True,
    account_id: Optional[str] = None,
    strategy_id: str = "daily-rebalance",
    clock_provider: Optional[Callable[[], Any]] = None,
    wall_clock: Optional[Callable[[], datetime]] = None,
    is_trading_day_fn: Optional[Callable[[date], bool]] = None,
    is_early_close_fn: Optional[Callable[[date], bool]] = None,
    next_trading_day_fn: Optional[Callable[[date], date]] = None,
    sleep_fn: Optional[Callable[[float], None]] = None,
    rebalance_fn: Optional[Callable[..., Any]] = None,
    state_path: Optional[Union[str, Path]] = None,
    max_clock_age_seconds: float = 60.0,
    trigger_window_seconds: float = 300.0,
    sleep_cap_seconds: float = 300.0,
    allow_wait: bool = True,
) -> SchedulerCycleResult:
    """Evaluate session clock/calendar/idempotency for one scheduler cycle."""
    resolved_account_id = _resolve_account_id(account_id)
    resolved_state_path = _resolve_state_path(state_path)
    clock_impl = clock_provider or _default_clock_provider
    wall_impl = wall_clock or _default_wall_clock
    trading_day_impl = is_trading_day_fn or is_trading_day
    early_close_impl = is_early_close_fn or is_early_close
    next_day_impl = next_trading_day_fn or next_trading_day
    sleep_impl = sleep_fn or time.sleep
    rebalance_impl = rebalance_fn or run_live_paper_rebalance

    verdict = _validate_session_clock(
        resolved_account_id=resolved_account_id,
        strategy_id=strategy_id,
        target_hour_et=target_hour_et,
        target_minute_et=target_minute_et,
        clock_provider=clock_impl,
        wall_clock=wall_impl,
        is_trading_day_fn=trading_day_impl,
        is_early_close_fn=early_close_impl,
        next_trading_day_fn=next_day_impl,
        max_clock_age_seconds=max_clock_age_seconds,
        trigger_window_seconds=trigger_window_seconds,
        sleep_cap_seconds=sleep_cap_seconds,
    )

    if verdict.kind == "SKIP":
        scheduler_cycle_skips.inc(tags={"reason_code": verdict.reason_code})
        return SchedulerCycleResult(
            executed=False,
            skipped=True,
            reason_code=verdict.reason_code,
            cycle_key=verdict.cycle_key,
            trading_date=verdict.trading_date,
            next_target_et=verdict.next_target_et,
        )

    if verdict.kind == "WAIT":
        if not allow_wait:
            return SchedulerCycleResult(
                executed=False,
                skipped=True,
                reason_code="WAITING",
                cycle_key=verdict.cycle_key,
                trading_date=verdict.trading_date,
                next_target_et=verdict.next_target_et,
            )

        sleep_duration = (
            verdict.diff_sec
            if verdict.diff_sec <= sleep_cap_seconds
            else min(max(verdict.diff_sec - 10.0, 10.0), sleep_cap_seconds)
        )
        sleep_impl(sleep_duration)

        # Revalidate immediately after waking before any execution decision.
        verdict = _validate_session_clock(
            resolved_account_id=resolved_account_id,
            strategy_id=strategy_id,
            target_hour_et=target_hour_et,
            target_minute_et=target_minute_et,
            clock_provider=clock_impl,
            wall_clock=wall_impl,
            is_trading_day_fn=trading_day_impl,
            is_early_close_fn=early_close_impl,
            next_trading_day_fn=next_day_impl,
            max_clock_age_seconds=max_clock_age_seconds,
            trigger_window_seconds=trigger_window_seconds,
            sleep_cap_seconds=sleep_cap_seconds,
        )
        if verdict.kind != "READY":
            if verdict.kind == "SKIP":
                scheduler_cycle_skips.inc(tags={"reason_code": verdict.reason_code})
            return SchedulerCycleResult(
                executed=False,
                skipped=True,
                reason_code=verdict.reason_code,
                cycle_key=verdict.cycle_key,
                trading_date=verdict.trading_date,
                next_target_et=verdict.next_target_et,
            )

    try:
        ledger = _load_ledger(resolved_state_path)
    except _CorruptLedgerError:
        scheduler_cycle_skips.inc(tags={"reason_code": "SCHEDULER_LEDGER_CORRUPT"})
        return SchedulerCycleResult(
            executed=False,
            skipped=True,
            reason_code="SCHEDULER_LEDGER_CORRUPT",
            cycle_key=verdict.cycle_key,
            trading_date=verdict.trading_date,
            next_target_et=verdict.next_target_et,
        )

    existing = ledger["cycles"].get(verdict.cycle_key)
    if isinstance(existing, dict) and existing.get("status") in _TERMINAL_OR_ACTIVE_STATUSES:
        scheduler_cycle_duplicates.inc(tags={"account_id": resolved_account_id})
        return SchedulerCycleResult(
            executed=False,
            skipped=True,
            reason_code="SCHEDULER_DUPLICATE_CYCLE",
            cycle_key=verdict.cycle_key,
            trading_date=verdict.trading_date,
            next_target_et=verdict.next_target_et,
        )

    ledger["cycles"][verdict.cycle_key] = {
        "status": "in_flight",
        "trading_date": verdict.trading_date,
        "account_id": resolved_account_id,
        "strategy_id": strategy_id,
        "updated_at": _wall_iso(wall_impl),
    }
    _write_ledger_atomic(resolved_state_path, ledger)

    mode_tag = "dry_run" if dry_run else "live"
    try:
        summary = rebalance_impl(dry_run=dry_run)
    except Exception as exc:
        ledger["cycles"][verdict.cycle_key] = {
            "status": "halted_on_error",
            "trading_date": verdict.trading_date,
            "account_id": resolved_account_id,
            "strategy_id": strategy_id,
            "updated_at": _wall_iso(wall_impl),
            "error": f"{type(exc).__name__}: {exc}",
        }
        _write_ledger_atomic(resolved_state_path, ledger)
        scheduler_cycle_executions.inc(tags={"mode": mode_tag, "outcome": "error"})
        raise

    ledger["cycles"][verdict.cycle_key] = {
        "status": "completed",
        "trading_date": verdict.trading_date,
        "account_id": resolved_account_id,
        "strategy_id": strategy_id,
        "updated_at": _wall_iso(wall_impl),
    }
    _write_ledger_atomic(resolved_state_path, ledger)
    scheduler_cycle_executions.inc(tags={"mode": mode_tag, "outcome": "executed"})
    return SchedulerCycleResult(
        executed=True,
        skipped=False,
        reason_code="EXECUTED",
        cycle_key=verdict.cycle_key,
        trading_date=verdict.trading_date,
        next_target_et=verdict.next_target_et,
        summary=summary,
    )


def wait_and_execute_rebalance(
    target_hour_et: int = 10,
    target_minute_et: int = 30,
    dry_run: bool = True,
    *,
    account_id: Optional[str] = None,
    strategy_id: str = "daily-rebalance",
    clock_provider: Optional[Callable[[], Any]] = None,
    wall_clock: Optional[Callable[[], datetime]] = None,
    is_trading_day_fn: Optional[Callable[[date], bool]] = None,
    is_early_close_fn: Optional[Callable[[date], bool]] = None,
    next_trading_day_fn: Optional[Callable[[date], date]] = None,
    sleep_fn: Optional[Callable[[float], None]] = None,
    rebalance_fn: Optional[Callable[..., Any]] = None,
    state_path: Optional[Union[str, Path]] = None,
    max_clock_age_seconds: float = 60.0,
    trigger_window_seconds: float = 300.0,
    sleep_cap_seconds: float = 300.0,
    max_cycles: Optional[int] = None,
    post_execution_cooldown_seconds: float = 1800.0,
    error_backoff_seconds: float = 30.0,
    skip_backoff_seconds: float = 300.0,
) -> list[SchedulerCycleResult]:
    """Run the scheduler loop up to ``max_cycles`` (or indefinitely when ``None``)."""
    sleep_impl = sleep_fn or time.sleep
    results: list[SchedulerCycleResult] = []
    attempts = 0

    print("=" * 78, flush=True)
    print("PROJECT TITAN — ALPACA REBALANCE AUTOMATION DAEMON", flush=True)
    print(
        f"Target Window: {target_hour_et:02d}:{target_minute_et:02d} Eastern Time (Post-Open Auction)",
        flush=True,
    )
    print(
        f"Mode:          {'DRY-RUN (Preflight Only)' if dry_run else 'LIVE PAPER EXECUTION'}",
        flush=True,
    )
    print("=" * 78, flush=True)

    while max_cycles is None or attempts < max_cycles:
        attempts += 1
        try:
            result = run_scheduler_cycle(
                target_hour_et=target_hour_et,
                target_minute_et=target_minute_et,
                dry_run=dry_run,
                account_id=account_id,
                strategy_id=strategy_id,
                clock_provider=clock_provider,
                wall_clock=wall_clock,
                is_trading_day_fn=is_trading_day_fn,
                is_early_close_fn=is_early_close_fn,
                next_trading_day_fn=next_trading_day_fn,
                sleep_fn=sleep_impl,
                rebalance_fn=rebalance_fn,
                state_path=state_path,
                max_clock_age_seconds=max_clock_age_seconds,
                trigger_window_seconds=trigger_window_seconds,
                sleep_cap_seconds=sleep_cap_seconds,
                allow_wait=True,
            )
            results.append(result)

            if max_cycles is not None and attempts >= max_cycles:
                break

            if result.executed:
                if post_execution_cooldown_seconds > 0:
                    sleep_impl(post_execution_cooldown_seconds)
            elif result.reason_code == "WAITING":
                continue
            elif result.reason_code in ("SCHEDULER_CLOCK_UNAVAILABLE", "SCHEDULER_CLOCK_STALE"):
                if error_backoff_seconds > 0:
                    sleep_impl(error_backoff_seconds)
            else:
                if skip_backoff_seconds > 0:
                    sleep_impl(skip_backoff_seconds)
        except KeyboardInterrupt:
            print("\nDaemon interrupted by user. Exiting.", flush=True)
            break
        except Exception as exc:
            print(f"Error in scheduler loop: {exc}. Retrying in {error_backoff_seconds:.0f} seconds...", flush=True)
            if max_cycles is not None and attempts >= max_cycles:
                break
            if error_backoff_seconds > 0:
                sleep_impl(error_backoff_seconds)

    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="TITAN Alpaca Rebalance Scheduler Daemon")
    parser.add_argument("--live", action="store_true", help="Execute live paper orders (default is dry-run)")
    parser.add_argument("--hour", type=int, default=10, help="Target hour in Eastern Time (default 10)")
    parser.add_argument("--minute", type=int, default=30, help="Target minute in Eastern Time (default 30)")
    parser.add_argument("--account-id", type=str, default=None, help="Account identifier for cycle key derivation")
    parser.add_argument("--state-path", type=str, default=None, help="Path to persistent scheduler cycle ledger JSON")
    args = parser.parse_args()

    wait_and_execute_rebalance(
        target_hour_et=args.hour,
        target_minute_et=args.minute,
        dry_run=not args.live,
        account_id=args.account_id,
        state_path=args.state_path,
    )
