"""Append-only daily hypothesis trial budget and multiple-testing ledger."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import date
from pathlib import Path

EXCLUDED_FAMILIES = frozenset({
    "liquid_fx_ohlcv_momentum",
    "fx_carry_vol_carry",
    "crypto_perp_directional_ohlcv",
    "unhedged_single_asset_mean_reversion",
    "bar_close_constant_bps",
})

EXCLUDED_HYPOTHESIS_IDS = frozenset({
    "EQ-009",
    "EXP-00033",
    "CRYPTO-001",
    "CRYPTO-002",
    "CRYPTO-003",
})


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

    def _load_records(self) -> list[dict]:
        if not self.ledger_path.exists():
            return []
        records: list[dict] = []
        for line in self.ledger_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            records.append(json.loads(line))
        return records

    def adjusted_sharpe_hurdle(self, cumulative_trials: int) -> float:
        """Conservative Bonferroni-inspired Sharpe haircut scaling with log(1 + N)."""
        n = max(1, cumulative_trials)
        return round(self.base_min_sharpe + 0.15 * math.log1p(n - 1), 4)

    def admit(self, hypothesis_id: str, family: str, date_utc: date) -> TrialDecision:
        records = self._load_records()
        cumulative = len(records)
        hurdle = self.adjusted_sharpe_hurdle(cumulative + 1)

        if hypothesis_id.strip() in EXCLUDED_HYPOTHESIS_IDS or family.strip() in EXCLUDED_FAMILIES:
            return TrialDecision(False, "REJECTED_EXCLUDED_FAMILY", cumulative, hurdle)

        if any(r.get("hypothesis_id") == hypothesis_id for r in records):
            return TrialDecision(False, "REJECTED_DUPLICATE_ID", cumulative, hurdle)

        day_str = date_utc.isoformat()
        day_count = sum(1 for r in records if r.get("date_utc") == day_str)
        if day_count >= self.max_daily_trials:
            return TrialDecision(False, "REJECTED_DAILY_CAP", cumulative, hurdle)

        return TrialDecision(True, "ADMITTED", cumulative, hurdle)

    def record_outcome(
        self,
        hypothesis_id: str,
        family: str,
        date_utc: date,
        oos_sharpe: float,
        status: str,
    ) -> None:
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "date_utc": date_utc.isoformat(),
            "hypothesis_id": hypothesis_id,
            "family": family,
            "oos_sharpe": float(oos_sharpe),
            "status": status,
        }
        with self.ledger_path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(payload, sort_keys=True) + "\n")
