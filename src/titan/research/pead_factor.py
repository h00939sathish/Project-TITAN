"""PEAD + Quality/Low-Beta Factor Engine for Alpaca Retail Swing Execution.

Combines Point-in-Time Post-Earnings Announcement Drift (PEAD) with
Quality and Low-Beta factors. Constructs capital-tiered portfolio weights:
- Tier 1 (>= $30,000): Dollar-neutral Long Top Decile / Short Bottom Decile (ETB-only).
- Tier 2 (< $30,000): Long Top Decile (100%) with optional hedge, zero shorting.
"""

from __future__ import annotations

import hashlib
import hmac
import math
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Collection, Optional

import numpy as np
import pandas as pd

from titan.data.calendar import is_trading_day, previous_trading_day
from titan.research.factors import cross_sectional_zscore, factor_quality_lowvol


TIER_1_MIN_CAPITAL = 30000.0
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class PitDataProvenanceError(ValueError):
    """Fail-closed rejection when PIT earnings provenance or schema checks fail."""

    def __init__(self, message: str, *, reason_code: str = "PIT_EVENTS_INVALID"):
        super().__init__(message)
        self.reason_code = reason_code


def _parse_date_value(value: Any) -> Optional[date]:
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    ts = pd.to_datetime(value, errors="coerce")
    if pd.isna(ts):
        return None
    return ts.date()


def _count_trading_days_after(start: date, end: date) -> int:
    if end <= start:
        return 0
    count = 0
    cursor = start + timedelta(days=1)
    while cursor <= end:
        if is_trading_day(cursor):
            count += 1
        cursor += timedelta(days=1)
    return count


def _extract_sue_value(row: pd.Series) -> Optional[float]:
    explicit_zero = False
    if "sue_price_deflated" in row.index and not pd.isna(row["sue_price_deflated"]):
        try:
            sue_val = float(row["sue_price_deflated"])
        except (TypeError, ValueError):
            sue_val = float("nan")
        if math.isfinite(sue_val):
            if abs(sue_val) >= 1e-12:
                return sue_val
            explicit_zero = True

    if (
        "raw_surprise" in row.index
        and "pre_event_price" in row.index
        and not pd.isna(row["raw_surprise"])
        and not pd.isna(row["pre_event_price"])
    ):
        try:
            raw_surp = float(row["raw_surprise"])
            pre_px = float(row["pre_event_price"])
        except (TypeError, ValueError):
            raw_surp = float("nan")
            pre_px = float("nan")
        if math.isfinite(raw_surp) and math.isfinite(pre_px) and pre_px > 0:
            return raw_surp / pre_px

    if "surprise_pct" in row.index and not pd.isna(row["surprise_pct"]):
        try:
            surp_pct = float(row["surprise_pct"])
        except (TypeError, ValueError):
            surp_pct = float("nan")
        if math.isfinite(surp_pct):
            return surp_pct / 100.0

    return 0.0 if explicit_zero else None


def verify_pit_file_digest(manifest: Any, events_path: Any) -> Path:
    """Verify PIT earnings event file existence and manifest SHA-256 digest."""
    p = Path(events_path)
    if not p.is_file():
        raise PitDataProvenanceError(
            f"PIT_EVENTS_MISSING: PIT earnings events file missing: {p}",
            reason_code="PIT_EVENTS_MISSING",
        )
    if manifest is not None:
        checksums = getattr(manifest, "checksums", {}) or {}
        expected = checksums.get(p.name)
        if expected is None and len(checksums) == 1:
            expected = next(iter(checksums.values()))
        if not isinstance(expected, str) or not _SHA256_RE.fullmatch(expected):
            raise PitDataProvenanceError(
                f"PIT_DIGEST_MISMATCH: missing or invalid SHA-256 checksum for {p.name}",
                reason_code="PIT_DIGEST_MISMATCH",
            )
        actual = hashlib.sha256(p.read_bytes()).hexdigest()
        if not hmac.compare_digest(actual, expected):
            raise PitDataProvenanceError(
                f"PIT_DIGEST_MISMATCH: SHA-256 digest mismatch for {p.name}",
                reason_code="PIT_DIGEST_MISMATCH",
            )
    return p


def verify_pit_earnings_provenance(
    prices: pd.DataFrame,
    events_df: Optional[pd.DataFrame],
    *,
    manifest: Any = None,
    events_path: Any = None,
    max_stale_trading_days: Optional[int] = None,
    reference_date: Any = None,
) -> pd.DataFrame:
    """Validate PIT earnings dataset provenance, schema, freshness, and universe alignment."""
    if events_path is not None:
        verify_pit_file_digest(manifest, events_path)

    if events_df is None:
        raise PitDataProvenanceError(
            "PIT_EVENTS_MISSING: PIT earnings events dataset is required",
            reason_code="PIT_EVENTS_MISSING",
        )
    if not isinstance(events_df, pd.DataFrame) or events_df.empty:
        raise PitDataProvenanceError(
            "PIT_EVENTS_EMPTY: PIT earnings events dataset is empty",
            reason_code="PIT_EVENTS_EMPTY",
        )

    cols = set(events_df.columns)
    has_surprise_col = (
        "sue_price_deflated" in cols
        or ("raw_surprise" in cols and "pre_event_price" in cols)
        or "surprise_pct" in cols
    )
    if "symbol" not in cols or "effective_trade_date" not in cols or not has_surprise_col:
        raise PitDataProvenanceError(
            "PIT_EVENTS_MALFORMED: PIT events missing required symbol, effective_trade_date, or surprise columns",
            reason_code="PIT_EVENTS_MALFORMED",
        )

    if manifest is not None:
        raw_cov = getattr(manifest, "coverage_to", None)
        if raw_cov is not None and str(raw_cov).strip():
            try:
                coverage_date = date.fromisoformat(str(raw_cov).strip()[:10])
            except (ValueError, TypeError) as exc:
                raise PitDataProvenanceError(
                    f"PIT_EVENTS_MALFORMED: invalid manifest coverage_to date {raw_cov!r}",
                    reason_code="PIT_EVENTS_MALFORMED",
                ) from exc

            if reference_date is not None and max_stale_trading_days is not None:
                ref_date = _parse_date_value(reference_date)
                if ref_date is None:
                    raise PitDataProvenanceError(
                        f"PIT_EVENTS_MALFORMED: invalid reference_date {reference_date!r}",
                        reason_code="PIT_EVENTS_MALFORMED",
                    )
                check_target = previous_trading_day(ref_date)
                stale_days = _count_trading_days_after(coverage_date, check_target)
                if stale_days > max_stale_trading_days:
                    raise PitDataProvenanceError(
                        f"PIT_DATA_STALE: PIT coverage_to {coverage_date} is {stale_days} trading days behind {check_target} (max {max_stale_trading_days})",
                        reason_code="PIT_DATA_STALE",
                    )

            if isinstance(prices, pd.DataFrame) and len(prices.index) > 0:
                last_price_date = _parse_date_value(prices.index[-1])
                if last_price_date is not None:
                    price_stale_days = _count_trading_days_after(coverage_date, last_price_date)
                    allowed_lag = max_stale_trading_days or 0
                    if price_stale_days > allowed_lag:
                        raise PitDataProvenanceError(
                            f"PIT_DATA_STALE: PIT coverage_to {coverage_date} is {price_stale_days} trading days behind price horizon {last_price_date}",
                            reason_code="PIT_DATA_STALE",
                        )

    check_alignment = isinstance(prices, pd.DataFrame) and len(prices) >= 10 and prices.shape[1] > 0
    date_set = (
        {pd.to_datetime(d).strftime("%Y-%m-%d") for d in prices.index}
        if check_alignment
        else set()
    )
    sym_set = set(prices.columns) if check_alignment else set()

    usable_found = False
    for _, row in events_df.iterrows():
        raw_sym = row.get("symbol")
        if raw_sym is None or (isinstance(raw_sym, float) and math.isnan(raw_sym)):
            continue
        sym = str(raw_sym).strip()
        if not sym:
            continue
        parsed_date = _parse_date_value(row.get("effective_trade_date"))
        if parsed_date is None:
            continue
        sue_val = _extract_sue_value(row)
        if sue_val is None:
            continue
        if check_alignment:
            mapped_sym = "RTX" if sym == "RTN" and "RTX" in sym_set and sym not in sym_set else sym
            if mapped_sym not in sym_set:
                continue
            if parsed_date.strftime("%Y-%m-%d") not in date_set:
                continue
        usable_found = True
        break

    if not usable_found:
        raise PitDataProvenanceError(
            "PIT_EVENTS_MALFORMED: no usable causal PIT events match universe/dates",
            reason_code="PIT_EVENTS_MALFORMED",
        )

    return events_df


def calculate_pead_factor(
    prices: pd.DataFrame,
    events_df: Optional[pd.DataFrame] = None,
    *,
    holding_days: int = 42,
    vol_window: int = 63,
    event_freq_days: int = 63,
) -> pd.DataFrame:
    """Calculates strictly point-in-time PEAD factor scores across the universe."""
    events_df = verify_pit_earnings_provenance(prices, events_df)

    n_bars, n_assets = prices.shape
    if n_bars < 10 or n_assets == 0:
        return pd.DataFrame(0.0, index=prices.index, columns=prices.columns, dtype=float)

    date_strings = [pd.to_datetime(d).strftime("%Y-%m-%d") for d in prices.index]
    date_to_idx = {d_str: i for i, d_str in enumerate(date_strings)}
    sym_to_idx = {sym: i for i, sym in enumerate(prices.columns)}

    raw_sue = np.zeros((n_bars, n_assets), dtype=float)

    for _, row in events_df.iterrows():
        sym = str(row.get("symbol", "")).strip()
        parsed_date = _parse_date_value(row.get("effective_trade_date"))
        if not sym or parsed_date is None:
            continue
        trade_date = parsed_date.strftime("%Y-%m-%d")

        c_idx = sym_to_idx.get(sym)
        if c_idx is None and sym == "RTN":
            c_idx = sym_to_idx.get("RTX")

        t_idx = date_to_idx.get(trade_date)
        if c_idx is None or t_idx is None:
            continue

        sue_val = _extract_sue_value(row)
        if sue_val is None:
            continue

        end_hold = min(t_idx + holding_days, n_bars)
        raw_sue[t_idx:end_hold, c_idx] = sue_val

    scores_arr = np.zeros_like(raw_sue)
    for t in range(n_bars):
        row_vals = raw_sue[t]
        active_mask = np.abs(row_vals) > 1e-8
        n_active = int(np.sum(active_mask))
        if n_active >= 4:
            active_subset = row_vals[active_mask]
            m = float(np.mean(active_subset))
            s = float(np.std(active_subset))
            if s > 1e-8:
                z = np.zeros_like(row_vals)
                z[active_mask] = (active_subset - m) / s
                scores_arr[t] = z
            else:
                scores_arr[t] = row_vals
        else:
            scores_arr[t] = row_vals

    return pd.DataFrame(scores_arr, index=prices.index, columns=prices.columns)


def calculate_exploratory_pead_proxy(
    prices: pd.DataFrame,
    *,
    holding_days: int = 63,
    vol_window: int = 63,
    event_freq_days: int = 63,
) -> pd.DataFrame:
    """Exploratory-only abnormal price-jump proxy (non-promotable, can_qualify=False)."""
    n_bars, n_assets = prices.shape
    if n_bars < 10 or n_assets == 0:
        return pd.DataFrame(0.0, index=prices.index, columns=prices.columns, dtype=float)

    daily_returns = prices.pct_change().fillna(0.0)
    mkt_ret = daily_returns.mean(axis=1)
    rolling_vol = daily_returns.rolling(vol_window).std().replace(0.0, np.nan).shift(1)

    scores = pd.DataFrame(0.0, index=prices.index, columns=prices.columns, dtype=float)
    start_idx = max(vol_window, event_freq_days)
    event_indices = list(range(start_idx, n_bars, event_freq_days))

    for ev_idx in event_indices:
        p_t = prices.iloc[ev_idx]
        p_prev = prices.iloc[ev_idx - 1]
        raw_ret = (p_t - p_prev) / p_prev.replace(0.0, np.nan)
        abnormal_ret = raw_ret - mkt_ret.iloc[ev_idx]
        vol_slice = rolling_vol.iloc[ev_idx]
        sue = (abnormal_ret / vol_slice).fillna(0.0)

        if sue.std() > 1e-8:
            z_sue = (sue - sue.mean()) / sue.std()
        else:
            z_sue = pd.Series(0.0, index=prices.columns)

        end_hold_idx = min(ev_idx + holding_days, n_bars)
        for h_idx in range(ev_idx, end_hold_idx):
            scores.iloc[h_idx] = z_sue

    return scores


calculate_exploratory_pead_proxy.can_qualify = False


def calculate_quality_lowbeta_factor(
    prices: pd.DataFrame,
    *,
    vol_window: int = 63,
    quality_lookback: int = 252,
    skip: int = 21,
) -> pd.DataFrame:
    """Computes Quality & Low-Volatility factor z-scores."""
    return factor_quality_lowvol(
        prices=prices,
        vol_window=vol_window,
        quality_lookback=quality_lookback,
        skip=skip,
    )


def composite_alpha_scores(
    pead_scores: pd.DataFrame,
    quality_scores: pd.DataFrame,
    *,
    weight_pead: float = 0.50,
    weight_quality: float = 0.50,
) -> pd.DataFrame:
    """Blends PEAD and Quality/Low-Beta scores into a single composite rank."""
    common_idx = pead_scores.index.intersection(quality_scores.index)
    common_cols = pead_scores.columns.intersection(quality_scores.columns)

    p_sub = pead_scores.loc[common_idx, common_cols]
    q_sub = quality_scores.loc[common_idx, common_cols]

    raw_composite = (weight_pead * p_sub) + (weight_quality * q_sub)
    return cross_sectional_zscore(raw_composite)


@dataclass(frozen=True)
class TargetPortfolio:
    """Target portfolio weights and tier classification."""
    weights: dict[str, float]
    tier: int
    gross_exposure: float
    net_exposure: float
    long_symbols: tuple[str, ...]
    short_symbols: tuple[str, ...]


def generate_target_weights(
    scores_slice: pd.Series,
    capital_usd: float,
    *,
    etb_symbols: Optional[Collection[str]] = None,
    top_k: int = 5,
    bottom_k: int = 5,
    gross_exposure: float = 1.0,
    deadband_prev_weights: Optional[dict[str, float]] = None,
) -> TargetPortfolio:
    """Generates compliance-verified target portfolio weights based on account capital.

    Parameters:
    - scores_slice: Factor scores for universe at decision point t.
    - capital_usd: Account equity in USD.
    - etb_symbols: Whitelist of Easy-To-Borrow symbols. If None, all are treated as ETB.
    - top_k: Number of long positions.
    - bottom_k: Number of short positions.
    - gross_exposure: Total gross leverage (1.0 = 100% total, 0.5 long / 0.5 short).
    - deadband_prev_weights: Previous target weights for turnover buffering.
    """
    valid_scores = scores_slice.dropna()
    if len(valid_scores) < top_k + bottom_k:
        return TargetPortfolio(
            weights={},
            tier=1 if capital_usd >= TIER_1_MIN_CAPITAL else 2,
            gross_exposure=0.0,
            net_exposure=0.0,
            long_symbols=(),
            short_symbols=(),
        )

    # Sort assets by score descending
    sorted_syms = list(valid_scores.sort_values(ascending=False).index)
    target_longs = sorted_syms[:top_k]

    # Tier 1 vs Tier 2 Determination
    if capital_usd >= TIER_1_MIN_CAPITAL:
        # Tier 1: Dollar-Neutral Long/Short
        tier = 1
        leg_weight = gross_exposure / 2.0

        # Candidate shorts are bottom_k, filtered by ETB
        candidate_shorts = sorted_syms[-bottom_k:]
        if etb_symbols is not None:
            etb_set = {s.upper() for s in etb_symbols}
            # Keep candidate if ETB, otherwise backfill from lowest ranked ETB stocks
            filtered_shorts = [s for s in candidate_shorts if s.upper() in etb_set]
            if len(filtered_shorts) < bottom_k:
                remaining_candidates = [s for s in reversed(sorted_syms) if s.upper() in etb_set and s not in target_longs and s not in filtered_shorts]
                needed = bottom_k - len(filtered_shorts)
                filtered_shorts.extend(remaining_candidates[:needed])
            target_shorts = filtered_shorts
        else:
            target_shorts = candidate_shorts

        weights: dict[str, float] = {}
        for s in target_longs:
            weights[s] = leg_weight / max(len(target_longs), 1)
        for s in target_shorts:
            weights[s] = -leg_weight / max(len(target_shorts), 1)

    else:
        # Tier 2: Long-Only Top K (100% capital allocated across longs, zero shorts)
        tier = 2
        weights = {}
        long_unit = gross_exposure / max(len(target_longs), 1)
        for s in target_longs:
            weights[s] = long_unit
        target_shorts = []

    long_syms_tuple = tuple(s for s, w in weights.items() if w > 0)
    short_syms_tuple = tuple(s for s, w in weights.items() if w < 0)
    gross_exp = sum(abs(w) for w in weights.values())
    net_exp = sum(weights.values())

    return TargetPortfolio(
        weights=weights,
        tier=tier,
        gross_exposure=gross_exp,
        net_exposure=net_exp,
        long_symbols=long_syms_tuple,
        short_symbols=short_syms_tuple,
    )
