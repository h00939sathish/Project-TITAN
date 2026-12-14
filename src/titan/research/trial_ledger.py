"""Append-only daily hypothesis trial budget and multiple-testing ledger."""

from __future__ import annotations

import contextlib
import json
import math
import os
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

from titan.operations._metrics_integration import (
    trial_ledger_admitted,
    trial_ledger_rejected,
)

EXCLUDED_FAMILIES = frozenset({
    "liquid_fx_ohlcv_momentum",
    "fx_carry_vol_carry",
    "crypto_perp_directional_ohlcv",
    "unhedged_single_asset_mean_reversion",
    "bar_close_constant_bps",
})

EXCLUDED_HYPOTHESIS_IDS = frozenset({
    "EQ-009",
    *(f"EXP-{i:05d}" for i in range(16, 28)),
    "EXP-00033",
    "CRYPTO-001",
    "CRYPTO-002",
    "CRYPTO-003",
})

_PATH_LOCKS: dict[Path, threading.Lock] = {}
_PATH_LOCKS_GUARD = threading.Lock()


def _get_thread_lock(path: Path) -> threading.Lock:
    resolved = path.resolve()
    with _PATH_LOCKS_GUARD:
        lock = _PATH_LOCKS.get(resolved)
        if lock is None:
            lock = threading.Lock()
            _PATH_LOCKS[resolved] = lock
        return lock


def _normalize_inputs(hypothesis_id: str, family: str) -> tuple[str, str]:
    norm_id = hypothesis_id.strip().upper()
    norm_family = family.strip().lower()
    if not norm_id:
        raise ValueError("hypothesis_id must not be blank")
    if not norm_family:
        raise ValueError("family must not be blank")
    return norm_id, norm_family


def _validate_date_utc(date_utc: date) -> str:
    if not isinstance(date_utc, date) or isinstance(date_utc, datetime):
        raise TypeError(
            f"date_utc must be a datetime.date (not datetime), got {type(date_utc).__name__}"
        )
    return date_utc.isoformat()


def _is_outcome_record(record: dict[str, Any]) -> bool:
    rec_type = record.get("record_type")
    if rec_type is not None:
        return rec_type == "outcome"
    return "oos_sharpe" in record


@dataclass(frozen=True)
class TrialDecision:
    admitted: bool
    reason_code: str
    cumulative_trials: int
    adjusted_min_sharpe: float


class DailyTrialLedger:
    """Enforces daily candidate caps, absorbing exclusions, and trial-adjusted Sharpe hurdles."""

    def __init__(
        self,
        ledger_path: Path,
        max_daily_trials: int = 2,
        base_min_sharpe: float = 1.20,
    ) -> None:
        if max_daily_trials < 1:
            raise ValueError("max_daily_trials must be >= 1")
        if not math.isfinite(base_min_sharpe) or base_min_sharpe <= 0:
            raise ValueError("base_min_sharpe must be finite and positive")
        self.ledger_path = Path(ledger_path)
        self.max_daily_trials = max_daily_trials
        self.base_min_sharpe = base_min_sharpe

    @contextlib.contextmanager
    def _ledger_lock(self) -> Iterator[None]:
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.ledger_path.with_name(f"{self.ledger_path.name}.lock")
        thread_lock = _get_thread_lock(lock_path)
        with thread_lock:
            with lock_path.open("a+b") as fh:
                fh.seek(0, os.SEEK_END)
                if fh.tell() == 0:
                    fh.write(b"\0")
                    fh.flush()
                if os.name == "nt":
                    import msvcrt

                    deadline = time.monotonic() + 10.0
                    while True:
                        try:
                            fh.seek(0)
                            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                            break
                        except OSError:
                            if time.monotonic() >= deadline:
                                raise
                            time.sleep(0.01)
                    try:
                        yield
                    finally:
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                    try:
                        yield
                    finally:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    def _load_records(self) -> list[dict[str, Any]]:
        if not self.ledger_path.exists():
            return []
        records: list[dict[str, Any]] = []
        lines = self.ledger_path.read_text(encoding="utf-8").splitlines()
        for line_no, line in enumerate(lines, start=1):
            if not line.strip():
                continue
            parsed = json.loads(line)
            if not isinstance(parsed, dict):
                raise ValueError(
                    f"Ledger line {line_no} in {self.ledger_path} must decode to a JSON "
                    f"object, got {type(parsed).__name__}"
                )
            records.append(parsed)
        return records

    def _append_record(self, payload: dict[str, Any]) -> None:
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        with self.ledger_path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(payload, sort_keys=True, allow_nan=False) + "\n")
            fh.flush()

    def adjusted_sharpe_hurdle(self, cumulative_trials: int) -> float:
        """Conservative Bonferroni-inspired Sharpe haircut scaling with log(1 + N)."""
        n = max(1, cumulative_trials)
        return round(self.base_min_sharpe + 0.15 * math.log1p(n - 1), 4)

    def admit(self, hypothesis_id: str, family: str, date_utc: date) -> TrialDecision:
        day_str = _validate_date_utc(date_utc)
        norm_id, norm_family = _normalize_inputs(hypothesis_id, family)

        with self._ledger_lock():
            records = self._load_records()
            cumulative = sum(1 for r in records if _is_outcome_record(r))
            hurdle = self.adjusted_sharpe_hurdle(cumulative + 1)

            if norm_id in EXCLUDED_HYPOTHESIS_IDS or norm_family in EXCLUDED_FAMILIES:
                decision = TrialDecision(False, "REJECTED_EXCLUDED_FAMILY", cumulative, hurdle)
            elif any(
                str(r.get("hypothesis_id", "")).strip().upper() == norm_id for r in records
            ):
                decision = TrialDecision(False, "REJECTED_DUPLICATE_ID", cumulative, hurdle)
            else:
                day_ids = {
                    str(r.get("hypothesis_id", "")).strip().upper()
                    for r in records
                    if r.get("date_utc") == day_str
                    and str(r.get("hypothesis_id", "")).strip()
                }
                if len(day_ids) >= self.max_daily_trials:
                    decision = TrialDecision(False, "REJECTED_DAILY_CAP", cumulative, hurdle)
                else:
                    self._append_record(
                        {
                            "record_type": "admitted",
                            "date_utc": day_str,
                            "hypothesis_id": norm_id,
                            "family": norm_family,
                        }
                    )
                    decision = TrialDecision(True, "ADMITTED", cumulative, hurdle)

        if decision.admitted:
            trial_ledger_admitted.inc()
        else:
            trial_ledger_rejected.inc(tags={"reason_code": decision.reason_code})
        return decision

    def record_outcome(
        self,
        hypothesis_id: str,
        family: str,
        date_utc: date,
        oos_sharpe: float,
        status: str,
    ) -> None:
        day_str = _validate_date_utc(date_utc)
        norm_id, norm_family = _normalize_inputs(hypothesis_id, family)
        if not isinstance(status, str) or not status.strip():
            raise ValueError("status must not be blank")
        norm_status = status.strip().lower()

        if isinstance(oos_sharpe, bool) or not isinstance(oos_sharpe, (int, float)):
            raise ValueError("oos_sharpe must be a finite number, not bool")
        sharpe_val = float(oos_sharpe)
        if not math.isfinite(sharpe_val):
            raise ValueError("oos_sharpe must be finite")

        is_excluded = (
            norm_id in EXCLUDED_HYPOTHESIS_IDS or norm_family in EXCLUDED_FAMILIES
        )
        if is_excluded and norm_status != "negative_result":
            raise ValueError(
                f"Excluded hypothesis {norm_id!r} ({norm_family!r}) may only record "
                f"status='negative_result', got {norm_status!r}"
            )

        payload = {
            "record_type": "outcome",
            "date_utc": day_str,
            "hypothesis_id": norm_id,
            "family": norm_family,
            "oos_sharpe": sharpe_val,
            "status": norm_status,
        }
        with self._ledger_lock():
            self._append_record(payload)
