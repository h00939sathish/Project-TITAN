# Daily Alpha Research & Multi-Model EOD Debate Loop Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Unblock Project TITAN's stale research state by building a governed daily hypothesis/backtest factory, shadow-first Alpaca paper tournament tracking, and a real multi-model end-of-day (EOD) debate and deterministic strategy grading pipeline.

**Architecture:** Three decoupled, fail-closed stages respect TITAN's deterministic execution boundary (`AGENTS.md`, `ADR-028`, `ADR-033`, `ADR-042`): (1) a bounded `DailyTrialLedger` enforces daily trial caps, absorbing negative-result exclusions, and cumulative multiple-testing accounting before running canonical backtests; (2) an `AlpacaEodFactCollector` builds an authoritative post-close snapshot of real Alpaca Paper fills/positions plus `ShadowDeployer` candidate trades; and (3) a `MultiModelDebateRunner` fans that fact packet to all configured model seats (marking the session `INCOMPLETE` if any seat is missing rather than fabricating responses) while a deterministic `StrategyGrader` scores candidates (`KEEP`, `WATCH`, `RETIRE`) and produces human-signable promotion packets.

**Tech Stack:** Python 3.14.3 (`.venv/Scripts/python.exe`), `pytest` 9.1.1, `alpaca-py` (`TradingClient`), `titan.backtest.alpaca_equity_costs.AlpacaEquityCostModel`, `titan.strategies.shadow.ShadowDeployer`, `titan.tournament.tournament_manager.TournamentManager`, Telegram Bot API.

## Global Constraints

- **Deterministic Capital Authority (`AGENTS.md`, `OPERATING_PRINCIPLES.md`):** AI/LLM outputs are strictly advisory; no model, debate verdict, or nightly runner may self-issue a `PromotionCertificate`, modify `RiskConfig`, or place/approve Alpaca orders without human-ratified `ADR-042` + signed certificates.
- **Absorbing Negative Results (`ADR-029`, `ADR-030`, `ADR-033`, `research/PIVOT_DECISION.md`):** Closed OHLCV directional families (`EXP-00016`..`00027`, `CRYPTO-001`..`003`, `EQ-009`, `EXP-00033`) are permanently excluded and may never be retuned or reopened.
- **Canonical Simulation Evidence (`ADR-031`):** Qualifying backtests must use immutable cost models (`AlpacaEquityCostModel` or venue equivalents) and point-in-time (PIT) verified datasets; constant-bps bar-close tests have `can_qualify=False`.
- **Implementation Gate (`AGENTS.md`):** Specification (`specifications/DailyResearchAndDebate.spec.md`), ADR (`docs/adr/ADR-043-daily-alpha-research-and-eod-debate-loop.md`), unit/integration tests, verification, rollback, and monitoring must all exist before behavior changes ship.
- **Fail-Honest Debate Seats:** Never synthesize placeholder model commentary (unlike the existing static strings in `scripts/hourly_council_telegram_daemon.py:108-111`); if any configured model seat fails or is unavailable, mark the debate status `INCOMPLETE` and list the missing seat(s).

---

### File Structure

- `docs/adr/ADR-043-daily-alpha-research-and-eod-debate-loop.md` — Governance contract for daily trial budgets, shadow-first admission, multi-model EOD deliberation, and deterministic grading.
- `specifications/DailyResearchAndDebate.spec.md` — Boundary, state machine, error codes, metrics, verification, and rollback specification.
- `src/titan/research/trial_ledger.py` — Persistent JSONL daily trial budget, exclusion-family guard, and Deflated Sharpe / Bonferroni multiple-testing adjustment.
- `src/titan/operations/alpaca_eod_facts.py` — Deterministic post-close snapshot of Alpaca Paper orders/fills/positions paired with `ShadowDeployer` candidate trades and `AlpacaEquityCostModel` slippage attribution.
- `src/titan/research/eod_debate.py` — Pluggable multi-model seat registry & deliberation runner with strict seat-presence checks and structured JSON/Markdown debate transcript output.
- `src/titan/research/strategy_grader.py` — Deterministic daily & rolling scorecard producing `KEEP`, `WATCH`, `RETIRE`, or `PROMOTE_CANDIDATE` recommendations (never issuing certificates).
- `scripts/run_eod_debate.py` — CLI entrypoint invoked by `scripts/run_eod_report.sh` (or scheduled at 16:05 ET) to collect facts, run the debate, grade strategies, write local reports (`research/eod_reports/`), and dispatch a concise Telegram summary.
- `scripts/run_eod_report.sh` — Updated EOD wrapper invoking `scripts/run_eod_debate.py` alongside `scripts/daily_telegram_report.py` (or `--alpaca-eod` mode).
- `tests/research/test_trial_ledger.py`
- `tests/operations/test_alpaca_eod_facts.py`
- `tests/research/test_eod_debate.py`
- `tests/research/test_strategy_grader.py`

---

### Task 1: Ratify Governance Specification and ADR-043 (Implementation Gate)

**Files:**
- Create: `docs/adr/ADR-043-daily-alpha-research-and-eod-debate-loop.md`
- Create: `specifications/DailyResearchAndDebate.spec.md`
- Verify: `scripts/check_adr_gate.py`

**Interfaces:**
- Produces: Governance contract consumed by Tasks 2–6 (`max_daily_trials = 2`, excluded families list, seat presence contract `COMPLETE` | `INCOMPLETE`, deterministic grade enum `KEEP` | `WATCH` | `RETIRE` | `PROMOTE_CANDIDATE`).

- [ ] **Step 1: Write `docs/adr/ADR-043-daily-alpha-research-and-eod-debate-loop.md`**

```markdown
# ADR-043: Governed Daily Alpha Research, Shadow Tournament, and EOD Multi-Model Debate

- **Status:** Proposed (2026-12-01) — Pending Architecture Council, Research Platform, and Risk Owner acceptance
- **Date:** 2026-12-01
- **Owners:** Architecture Council, Research Platform, Risk Owner
- **Decision scope:** `src/titan/research/trial_ledger.py`, `src/titan/operations/alpaca_eod_facts.py`, `src/titan/research/eod_debate.py`, `src/titan/research/strategy_grader.py`, `scripts/run_eod_debate.py`, `scripts/run_eod_report.sh`
- **Supersedes / superseded by:** Complements ADR-028, ADR-031, ADR-033, ADR-037, and ADR-042

## Context

Project TITAN's research queue (`research/queue.toml`) is stalled on `EXP-00033` (absorbing negative result), `scripts/hourly_council_telegram_daemon.py` outputs hardcoded static model strings, and `scripts/run_eod_report.sh` reports IBKR logs without an Alpaca Paper EOD review. Enabling daily strategy discovery and multi-model EOD deliberation requires preventing OOS data snooping, preserving AI advisory boundaries, and disallowing fabricated model opinions.

## Decision

1. **Bounded Daily Research Budget:** Allow at most `2` new preregistered hypotheses per UTC trading day (`research/trial_ledger.jsonl`). Reject closed OHLCV directional families (`EXP-00016`..`00027`, `CRYPTO-001`..`003`, `EQ-009`, `EXP-00033`). Apply Bonferroni/FDR haircut across cumulative trials.
2. **Shadow-First Admission:** Canonical backtest survivors enter `ShadowDeployer` + `TournamentManager` telemetry immediately. Real Alpaca Paper routing remains gated on `ADR-042` acceptance and human-signed `PromotionCertificate`s.
3. **Fail-Honest EOD Multi-Model Debate:** Collect deterministic Alpaca Paper fills, positions, and shadow trades post-close (16:05 ET), invoke every configured model seat, and mark status `INCOMPLETE` if any seat is unavailable.
4. **Deterministic Grading:** Grade strategies deterministically (`KEEP`, `WATCH`, `RETIRE`, `PROMOTE_CANDIDATE`) from realized/shadow net Sharpe, slippage drift vs `AlpacaEquityCostModel`, and drawdown.

## Validation and Operations

- **Tests:** Unit and integration tests in `tests/research/test_trial_ledger.py`, `tests/operations/test_alpaca_eod_facts.py`, `tests/research/test_eod_debate.py`, and `tests/research/test_strategy_grader.py`; governance check via `.venv/Scripts/python.exe scripts/check_adr_gate.py`.
- **Monitoring:** Alert on `eod_debate.incomplete_runs`, `trial_ledger.daily_cap_rejected`, and `strategy_grader.retired_count`.
- **Rollback:** Disable `scripts/run_eod_debate.py` invocation in `scripts/run_eod_report.sh`; retain `research/trial_ledger.jsonl` and `research/eod_reports/` append-only logs untouched.
```

- [ ] **Step 2: Write `specifications/DailyResearchAndDebate.spec.md`**

```markdown
# Daily Alpha Research & EOD Debate Loop Specification

> **Owner:** Research Platform & Operations Reliability
> **Status:** Proposed (2026-12-01) — Pending ADR-043 acceptance
> **Date:** 2026-12-01
> **Depends on:** ADR-028, ADR-031, ADR-033, ADR-037, ADR-042, ADR-043
> **Boundary:** Offline daily trial budgeting, post-close Alpaca Paper/Shadow fact aggregation, advisory multi-model deliberation, and deterministic strategy grading. Holds zero broker order-submission authority.

## Boundary / Ownership

- **Owns:** `DailyTrialLedger`, `AlpacaEodFactCollector`, `MultiModelDebateRunner`, `StrategyGrader`.
- **Never Touches:** `PaperTradingEngine.submit_intent`, `RiskGate` limits, `PromotionCertificateRegistry` signing keys, or `research/protocol_WF_v2_PRE_FROZEN.md`.

## State Machine & Contracts

- **Trial Admission:** `ADMITTED` | `REJECTED_DAILY_CAP` | `REJECTED_EXCLUDED_FAMILY` | `REJECTED_DUPLICATE_ID`
- **Debate Status:** `COMPLETE` (all configured seats returned valid structured JSON within timeout) | `INCOMPLETE` (one or more seats errored/timed out; missing seats recorded explicitly)
- **Strategy Grade:** `KEEP` | `WATCH` | `RETIRE` | `PROMOTE_CANDIDATE`

## Metrics, Verification, Rollback

- **Metrics:** `research.trial_ledger.admitted`, `research.trial_ledger.rejected`, `eod_debate.status{COMPLETE|INCOMPLETE}`, `strategy_grader.grade{KEEP|WATCH|RETIRE|PROMOTE_CANDIDATE}`.
- **Verification:** Run `.venv/Scripts/python.exe -m pytest tests/research/test_trial_ledger.py tests/operations/test_alpaca_eod_facts.py tests/research/test_eod_debate.py tests/research/test_strategy_grader.py -v` and `.venv/Scripts/python.exe scripts/check_adr_gate.py`.
- **Rollback:** Revert `scripts/run_eod_report.sh` to invoke `scripts/daily_telegram_report.py` only; keep ledger and report archives intact.
```

- [ ] **Step 3: Run ADR governance gate to verify ADR-043 headers**

Run: `.venv/Scripts/python.exe scripts/check_adr_gate.py`
Expected: `[ADR GATE PASSED] ADR-043-daily-alpha-research-and-eod-debate-loop.md` and exit code `0`.

- [ ] **Step 4: Commit governance artifacts**

```bash
git add docs/adr/ADR-043-daily-alpha-research-and-eod-debate-loop.md specifications/DailyResearchAndDebate.spec.md
git commit -m "docs: propose ADR-043 and spec for daily alpha and EOD debate loop"
```

---

### Task 2: Daily Trial Ledger & Multiple-Testing Budget (`DailyTrialLedger`)

**Files:**
- Create: `src/titan/research/trial_ledger.py`
- Test: `tests/research/test_trial_ledger.py`

**Interfaces:**
- Produces:
  - `TrialDecision(admitted: bool, reason_code: str, cumulative_trials: int, adjusted_min_sharpe: float)`
  - `DailyTrialLedger(ledger_path: Path, max_daily_trials: int = 2, base_min_sharpe: float = 1.20)`
  - `DailyTrialLedger.admit(hypothesis_id: str, family: str, date_utc: date) -> TrialDecision`
  - `DailyTrialLedger.record_outcome(hypothesis_id: str, family: str, date_utc: date, oos_sharpe: float, status: str) -> None`

- [ ] **Step 1: Write the failing tests in `tests/research/test_trial_ledger.py`**

```python
from datetime import date
import math
from pathlib import Path

from titan.research.trial_ledger import DailyTrialLedger


def test_rejects_excluded_ohlcv_families_and_closed_ids(tmp_path: Path) -> None:
    ledger = DailyTrialLedger(tmp_path / "trial_ledger.jsonl", max_daily_trials=2)
    res_family = ledger.admit("CM-002", family="liquid_fx_ohlcv_momentum", date_utc=date(2026, 12, 1))
    assert res_family.admitted is False
    assert res_family.reason_code == "REJECTED_EXCLUDED_FAMILY"

    res_id = ledger.admit("EQ-009", family="cross_market_macro", date_utc=date(2026, 12, 1))
    assert res_id.admitted is False
    assert res_id.reason_code == "REJECTED_EXCLUDED_FAMILY"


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

    d2 = ledger.admit("CM-002", family="cross_market_macro", date_utc=day)
    assert d2.admitted is True
    ledger.record_outcome("CM-002", "cross_market_macro", day, oos_sharpe=1.35, status="candidate")

    d3 = ledger.admit("CM-003", family="cross_market_macro", date_utc=day)
    assert d3.admitted is False
    assert d3.reason_code == "REJECTED_DAILY_CAP"


def test_multiple_testing_sharpe_hurdle_increases_with_cumulative_trials(tmp_path: Path) -> None:
    ledger = DailyTrialLedger(tmp_path / "trial_ledger.jsonl", max_daily_trials=5, base_min_sharpe=1.20)
    first = ledger.admit("CM-010", family="cross_market_macro", date_utc=date(2026, 12, 1))
    for i in range(10):
        ledger.record_outcome(f"CM-{100 + i}", "cross_market_macro", date(2026, 12, 1), 0.2, "negative_result")
    later = ledger.admit("CM-020", family="cross_market_macro", date_utc=date(2026, 12, 2))
    assert math.isfinite(later.adjusted_min_sharpe)
    assert later.adjusted_min_sharpe > first.adjusted_min_sharpe
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/Scripts/python.exe -m pytest tests/research/test_trial_ledger.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'titan.research.trial_ledger'`

- [ ] **Step 3: Implement `src/titan/research/trial_ledger.py`**

```python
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
        *,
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
```

Note: fix the test call signature in Step 1 (`record_outcome` uses keyword args `oos_sharpe=...`, `status=...` or accept positional in `record_outcome`—make `oos_sharpe` and `status` positional-or-keyword in `trial_ledger.py` so both work cleanly).

- [ ] **Step 4: Run tests to verify pass**

Run: `.venv/Scripts/python.exe -m pytest tests/research/test_trial_ledger.py -v`
Expected: `3 passed`

- [ ] **Step 5: Commit Task 2**

```bash
git add src/titan/research/trial_ledger.py tests/research/test_trial_ledger.py
git commit -m "feat(research): add DailyTrialLedger with exclusion and trial-budget guards"
```

---

### Task 3: Alpaca Paper & Shadow EOD Fact Collector (`AlpacaEodFactCollector`)

**Files:**
- Create: `src/titan/operations/alpaca_eod_facts.py`
- Test: `tests/operations/test_alpaca_eod_facts.py`

**Interfaces:**
- Consumes: `titan.strategies.shadow.ShadowDeployer`, `titan.backtest.alpaca_equity_costs.AlpacaEquityCostModel`
- Produces:
  - `FillSummary(symbol: str, side: str, qty: float, avg_price: float, modeled_friction_usd: float)`
  - `EodFactPacket(trading_date: str, account_equity: float, cash: float, buying_power: float, day_pnl_usd: float, fills: tuple[FillSummary, ...], open_positions: tuple[dict, ...], shadow_by_strategy: dict[str, list[dict]])`
  - `collect_alpaca_eod_facts(trading_date: str, client: Any, shadow_deployer: ShadowDeployer | None = None) -> EodFactPacket`

- [ ] **Step 1: Write the failing tests in `tests/operations/test_alpaca_eod_facts.py`**

```python
from types import SimpleNamespace

from titan.operations.alpaca_eod_facts import collect_alpaca_eod_facts
from titan.strategies.shadow import ShadowDeployer, ShadowTrade


class _FakeAlpacaClient:
    def get_account(self):
        return SimpleNamespace(
            equity="100500.00",
            last_equity="100000.00",
            cash="65000.00",
            buying_power="130000.00",
        )

    def get_all_positions(self):
        return [
            SimpleNamespace(symbol="SPY", side=SimpleNamespace(value="long"), qty="10", unrealized_pl="250.00"),
        ]

    def get_orders(self, filter=None):
        return [
            SimpleNamespace(
                symbol="SPY",
                side=SimpleNamespace(value="buy"),
                filled_qty="10",
                filled_avg_price="500.00",
                status=SimpleNamespace(value="filled"),
            ),
            SimpleNamespace(
                symbol="QQQ",
                side=SimpleNamespace(value="sell"),
                filled_qty="0",
                filled_avg_price=None,
                status=SimpleNamespace(value="canceled"),
            ),
        ]


def test_collects_filled_orders_positions_and_shadow_trades() -> None:
    shadow = ShadowDeployer()
    shadow.record(ShadowTrade("CM-001", "TLT", "BUY", "20", 95.0, "2026-12-01T14:35:00Z", would_have_pnl=120.5))

    packet = collect_alpaca_eod_facts("2026-12-01", client=_FakeAlpacaClient(), shadow_deployer=shadow)

    assert packet.trading_date == "2026-12-01"
    assert packet.account_equity == 100500.0
    assert packet.day_pnl_usd == 500.0
    assert len(packet.fills) == 1
    assert packet.fills[0].symbol == "SPY"
    assert packet.fills[0].modeled_friction_usd > 0.0
    assert len(packet.open_positions) == 1
    assert "CM-001" in packet.shadow_by_strategy
    assert packet.shadow_by_strategy["CM-001"][0]["would_have_pnl"] == 120.5
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/Scripts/python.exe -m pytest tests/operations/test_alpaca_eod_facts.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'titan.operations.alpaca_eod_facts'`

- [ ] **Step 3: Implement `src/titan/operations/alpaca_eod_facts.py`**

```python
"""Read-only post-close fact collector for Alpaca Paper fills, positions, and shadow trades."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, time, timezone
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from titan.backtest.alpaca_equity_costs import AlpacaEquityCostModel
from titan.strategies.shadow import ShadowDeployer

_NY_TZ = ZoneInfo("America/New_York")


@dataclass(frozen=True)
class FillSummary:
    symbol: str
    side: str
    qty: float
    avg_price: float
    modeled_friction_usd: float


@dataclass(frozen=True)
class EodFactPacket:
    trading_date: str
    account_equity: float
    cash: float
    buying_power: float
    day_pnl_usd: float
    fills: tuple[FillSummary, ...]
    open_positions: tuple[dict[str, Any], ...]
    shadow_by_strategy: dict[str, list[dict[str, Any]]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "trading_date": self.trading_date,
            "account_equity": self.account_equity,
            "cash": self.cash,
            "buying_power": self.buying_power,
            "day_pnl_usd": self.day_pnl_usd,
            "fills": [asdict(f) for f in self.fills],
            "open_positions": list(self.open_positions),
            "shadow_by_strategy": self.shadow_by_strategy,
        }


def _enum_str(val: Any) -> str:
    return str(getattr(val, "value", val)).lower()


def collect_alpaca_eod_facts(
    trading_date: str,
    *,
    client: Any,
    shadow_deployer: ShadowDeployer | None = None,
    strategy_ids: tuple[str, ...] = (),
) -> EodFactPacket:
    """Gather deterministic account, fill, and shadow-trade telemetry for one ET session."""
    account = client.get_account()
    equity = float(account.equity)
    last_equity = float(getattr(account, "last_equity", equity))
    cash = float(account.cash)
    buying_power = float(account.buying_power)

    positions = [
        {
            "symbol": p.symbol,
            "side": _enum_str(p.side),
            "qty": float(p.qty),
            "unrealized_pl": float(getattr(p, "unrealized_pl", 0.0) or 0.0),
        }
        for p in client.get_all_positions()
    ]

    day_obj = datetime.strptime(trading_date, "%Y-%m-%d").date()
    start_utc = datetime.combine(day_obj, time(0, 0), tzinfo=_NY_TZ).astimezone(timezone.utc)
    end_utc = datetime.combine(day_obj, time(23, 59, 59), tzinfo=_NY_TZ).astimezone(timezone.utc)

    order_filter: Any = None
    try:
        from alpaca.trading.enums import QueryOrderStatus
        from alpaca.trading.requests import GetOrdersRequest

        order_filter = GetOrdersRequest(
            status=QueryOrderStatus.CLOSED,
            after=start_utc,
            until=end_utc,
            limit=500,
        )
    except ImportError:
        order_filter = None

    raw_orders = client.get_orders(filter=order_filter) if order_filter is not None else client.get_orders()
    cost_model = AlpacaEquityCostModel()
    fills: list[FillSummary] = []
    for order in raw_orders:
        filled_qty = float(getattr(order, "filled_qty", 0.0) or 0.0)
        avg_price_raw = getattr(order, "filled_avg_price", None)
        if filled_qty <= 0 or avg_price_raw is None:
            continue
        avg_price = float(avg_price_raw)
        side = _enum_str(order.side)
        breakdown = cost_model.calculate_cost(
            side="buy" if "buy" in side else "sell",
            shares=Decimal(str(filled_qty)),
            price=Decimal(str(avg_price)),
            is_etb=True,
        )
        fills.append(
            FillSummary(
                symbol=str(order.symbol),
                side=side,
                qty=filled_qty,
                avg_price=avg_price,
                modeled_friction_usd=float(breakdown.total_friction_usd),
            )
        )

    shadow_map: dict[str, list[dict[str, Any]]] = {}
    if shadow_deployer is not None:
        all_ids = set(strategy_ids) | set(getattr(shadow_deployer, "_shadow_trades", {}).keys())
        for sid in sorted(all_ids):
            trades = shadow_deployer.trades_for(sid)
            if trades:
                shadow_map[sid] = [asdict(t) for t in trades]

    return EodFactPacket(
        trading_date=trading_date,
        account_equity=equity,
        cash=cash,
        buying_power=buying_power,
        day_pnl_usd=round(equity - last_equity, 2),
        fills=tuple(fills),
        open_positions=tuple(positions),
        shadow_by_strategy=shadow_map,
    )
```

- [ ] **Step 4: Run tests to verify pass**

Run: `.venv/Scripts/python.exe -m pytest tests/operations/test_alpaca_eod_facts.py -v`
Expected: `1 passed`

- [ ] **Step 5: Commit Task 3**

```bash
git add src/titan/operations/alpaca_eod_facts.py tests/operations/test_alpaca_eod_facts.py
git commit -m "feat(operations): add read-only Alpaca EOD fact collector"
```

---

### Task 4: Fail-Honest Multi-Model EOD Debate Runner (`MultiModelDebateRunner`)

**Files:**
- Create: `src/titan/research/eod_debate.py`
- Test: `tests/research/test_eod_debate.py`

**Interfaces:**
- Consumes: `titan.operations.alpaca_eod_facts.EodFactPacket`
- Produces:
  - `ModelSeat` (Protocol: `seat_id: str`, `review(packet_dict: dict, prior_opinions: list[SeatOpinion]) -> SeatOpinion`)
  - `SeatOpinion(seat_id: str, verdict: str, critique: str, next_hypothesis_idea: str)`
  - `DebateTranscript(trading_date: str, status: str, missing_seats: tuple[str, ...], opinions: tuple[SeatOpinion, ...], synthesis: str)`
  - `MultiModelDebateRunner(seats: Sequence[ModelSeat])`
  - `MultiModelDebateRunner.run(packet: EodFactPacket) -> DebateTranscript`

- [ ] **Step 1: Write the failing tests in `tests/research/test_eod_debate.py`**

```python
from titan.operations.alpaca_eod_facts import EodFactPacket, FillSummary
from titan.research.eod_debate import MultiModelDebateRunner, SeatOpinion


class _WorkingSeat:
    def __init__(self, seat_id: str, verdict: str) -> None:
        self.seat_id = seat_id
        self._verdict = verdict
        self.saw_prior_count = 0

    def review(self, packet_dict: dict, prior_opinions: list[SeatOpinion]) -> SeatOpinion:
        self.saw_prior_count = len(prior_opinions)
        return SeatOpinion(
            seat_id=self.seat_id,
            verdict=self._verdict,
            critique=f"{self.seat_id} reviewed {len(packet_dict['fills'])} fills",
            next_hypothesis_idea="CM-002 CPI surprise spread",
        )


class _OfflineSeat:
    def __init__(self, seat_id: str) -> None:
        self.seat_id = seat_id

    def review(self, packet_dict: dict, prior_opinions: list[SeatOpinion]) -> SeatOpinion:
        raise RuntimeError("API key unavailable")


def _sample_packet() -> EodFactPacket:
    return EodFactPacket(
        trading_date="2026-12-01",
        account_equity=100500.0,
        cash=65000.0,
        buying_power=130000.0,
        day_pnl_usd=500.0,
        fills=(FillSummary("SPY", "buy", 10.0, 500.0, 0.75),),
        open_positions=(),
        shadow_by_strategy={},
    )


def test_complete_debate_passes_prior_opinions_across_all_seats() -> None:
    s1 = _WorkingSeat("claude", "KEEP")
    s2 = _WorkingSeat("codex", "WATCH")
    s3 = _WorkingSeat("gemini", "KEEP")
    runner = MultiModelDebateRunner([s1, s2, s3])

    transcript = runner.run(_sample_packet())

    assert transcript.status == "COMPLETE"
    assert transcript.missing_seats == ()
    assert len(transcript.opinions) == 3
    assert s1.saw_prior_count == 0
    assert s2.saw_prior_count == 1
    assert s3.saw_prior_count == 2


def test_missing_seat_marks_transcript_incomplete_without_fabricating_opinion() -> None:
    runner = MultiModelDebateRunner([
        _WorkingSeat("claude", "KEEP"),
        _OfflineSeat("codex"),
        _WorkingSeat("gemini", "WATCH"),
    ])

    transcript = runner.run(_sample_packet())

    assert transcript.status == "INCOMPLETE"
    assert transcript.missing_seats == ("codex",)
    assert [o.seat_id for o in transcript.opinions] == ["claude", "gemini"]
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/Scripts/python.exe -m pytest tests/research/test_eod_debate.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'titan.research.eod_debate'`

- [ ] **Step 3: Implement `src/titan/research/eod_debate.py`**

```python
"""Advisory multi-model EOD deliberation runner with strict seat-presence honesty."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Protocol, Sequence

from titan.operations.alpaca_eod_facts import EodFactPacket


@dataclass(frozen=True)
class SeatOpinion:
    seat_id: str
    verdict: str
    critique: str
    next_hypothesis_idea: str


class ModelSeat(Protocol):
    seat_id: str

    def review(self, packet_dict: dict[str, Any], prior_opinions: list[SeatOpinion]) -> SeatOpinion:
        ...


@dataclass(frozen=True)
class DebateTranscript:
    trading_date: str
    status: str  # COMPLETE | INCOMPLETE
    missing_seats: tuple[str, ...]
    opinions: tuple[SeatOpinion, ...]
    synthesis: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "trading_date": self.trading_date,
            "status": self.status,
            "missing_seats": list(self.missing_seats),
            "opinions": [asdict(o) for o in self.opinions],
            "synthesis": self.synthesis,
        }


class MultiModelDebateRunner:
    """Runs sequential cross-critique across configured seats; never fabricates missing seats."""

    def __init__(self, seats: Sequence[ModelSeat]) -> None:
        if not seats:
            raise ValueError("MultiModelDebateRunner requires at least one configured seat")
        self.seats = tuple(seats)

    def run(self, packet: EodFactPacket) -> DebateTranscript:
        packet_dict = packet.to_dict()
        opinions: list[SeatOpinion] = []
        missing: list[str] = []

        for seat in self.seats:
            try:
                opinion = seat.review(packet_dict, list(opinions))
                opinions.append(opinion)
            except Exception:
                missing.append(seat.seat_id)

        status = "COMPLETE" if not missing else "INCOMPLETE"
        if not opinions:
            synthesis = "No model seats responded; advisory debate unavailable."
        else:
            verdict_summary = ", ".join(f"{o.seat_id}={o.verdict}" for o in opinions)
            missing_note = f" | missing={','.join(missing)}" if missing else ""
            synthesis = f"Advisory panel ({status}): {verdict_summary}{missing_note}"

        return DebateTranscript(
            trading_date=packet.trading_date,
            status=status,
            missing_seats=tuple(missing),
            opinions=tuple(opinions),
            synthesis=synthesis,
        )
```

- [ ] **Step 4: Run tests to verify pass**

Run: `.venv/Scripts/python.exe -m pytest tests/research/test_eod_debate.py -v`
Expected: `2 passed`

- [ ] **Step 5: Commit Task 4**

```bash
git add src/titan/research/eod_debate.py tests/research/test_eod_debate.py
git commit -m "feat(research): add fail-honest MultiModelDebateRunner"
```

---

### Task 5: Deterministic Strategy Grader (`StrategyGrader`)

**Files:**
- Create: `src/titan/research/strategy_grader.py`
- Test: `tests/research/test_strategy_grader.py`

**Interfaces:**
- Produces:
  - `StrategyMetrics(strategy_id: str, days_observed: int, trade_count: int, net_sharpe: float, max_drawdown: float, avg_slippage_bps: float)`
  - `StrategyGrade(strategy_id: str, grade: str, reasons: tuple[str, ...])` (`grade` in `{"KEEP", "WATCH", "RETIRE", "PROMOTE_CANDIDATE"}`)
  - `grade_strategy(metrics: StrategyMetrics) -> StrategyGrade`

- [ ] **Step 1: Write the failing tests in `tests/research/test_strategy_grader.py`**

```python
from titan.research.strategy_grader import StrategyMetrics, grade_strategy


def test_retires_strategy_breaching_drawdown_or_negative_sharpe_after_soak() -> None:
    bad_dd = StrategyMetrics("CM-001", days_observed=5, trade_count=12, net_sharpe=0.5, max_drawdown=0.12, avg_slippage_bps=1.0)
    assert grade_strategy(bad_dd).grade == "RETIRE"

    bad_sharpe = StrategyMetrics("CM-002", days_observed=15, trade_count=20, net_sharpe=-0.2, max_drawdown=0.04, avg_slippage_bps=1.0)
    assert grade_strategy(bad_sharpe).grade == "RETIRE"


def test_keeps_early_soak_and_marks_strong_soak_as_promote_candidate() -> None:
    early = StrategyMetrics("CM-003", days_observed=4, trade_count=5, net_sharpe=0.1, max_drawdown=0.02, avg_slippage_bps=1.2)
    assert grade_strategy(early).grade == "WATCH"

    steady = StrategyMetrics("CM-004", days_observed=10, trade_count=12, net_sharpe=0.8, max_drawdown=0.04, avg_slippage_bps=1.5)
    assert grade_strategy(steady).grade == "KEEP"

    winner = StrategyMetrics("CM-005", days_observed=20, trade_count=30, net_sharpe=1.4, max_drawdown=0.03, avg_slippage_bps=1.0)
    assert grade_strategy(winner).grade == "PROMOTE_CANDIDATE"
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/Scripts/python.exe -m pytest tests/research/test_strategy_grader.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'titan.research.strategy_grader'`

- [ ] **Step 3: Implement `src/titan/research/strategy_grader.py`**

```python
"""Deterministic strategy grading for shadow and paper soak evaluation."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class StrategyMetrics:
    strategy_id: str
    days_observed: int
    trade_count: int
    net_sharpe: float
    max_drawdown: float
    avg_slippage_bps: float


@dataclass(frozen=True)
class StrategyGrade:
    strategy_id: str
    grade: str  # KEEP | WATCH | RETIRE | PROMOTE_CANDIDATE
    reasons: tuple[str, ...]


def grade_strategy(metrics: StrategyMetrics) -> StrategyGrade:
    """Score a strategy deterministically; never issues promotion certificates."""
    if metrics.max_drawdown > 0.10:
        return StrategyGrade(metrics.strategy_id, "RETIRE", ("max_drawdown > 10%",))
    if metrics.days_observed >= 10 and metrics.net_sharpe < 0.0:
        return StrategyGrade(metrics.strategy_id, "RETIRE", ("negative net_sharpe after 10d",))
    if (
        metrics.days_observed >= 20
        and metrics.trade_count >= 20
        and metrics.net_sharpe >= 1.20
        and metrics.max_drawdown <= 0.06
    ):
        return StrategyGrade(metrics.strategy_id, "PROMOTE_CANDIDATE", ("20d soak & Sharpe >= 1.20 met",))
    if metrics.days_observed >= 7 and metrics.net_sharpe >= 0.50:
        return StrategyGrade(metrics.strategy_id, "KEEP", ("positive net_sharpe within drawdown bound",))
    return StrategyGrade(metrics.strategy_id, "WATCH", ("accumulating soak evidence",))
```

- [ ] **Step 4: Run tests to verify pass**

Run: `.venv/Scripts/python.exe -m pytest tests/research/test_strategy_grader.py -v`
Expected: `2 passed`

- [ ] **Step 5: Commit Task 5**

```bash
git add src/titan/research/strategy_grader.py tests/research/test_strategy_grader.py
git commit -m "feat(research): add deterministic StrategyGrader for shadow/paper soak"
```

---

### Task 6: Wire EOD Debate CLI (`scripts/run_eod_debate.py`) and `scripts/run_eod_report.sh`

**Files:**
- Create: `scripts/run_eod_debate.py`
- Modify: `scripts/run_eod_report.sh:1-7`
- Test: `tests/research/test_eod_debate.py` (append CLI artifact formatting test)

**Interfaces:**
- Consumes: `collect_alpaca_eod_facts`, `MultiModelDebateRunner`, `grade_strategy`
- Produces:
  - `research/eod_reports/YYYY-MM-DD.md` and `research/eod_reports/YYYY-MM-DD.json`
  - Optional Telegram summary when `--send-telegram` is passed.

- [ ] **Step 1: Add report-rendering test to `tests/research/test_eod_debate.py`**

```python
from pathlib import Path
from scripts.run_eod_debate import write_eod_report
from titan.research.strategy_grader import StrategyGrade


def test_write_eod_report_writes_markdown_and_json(tmp_path: Path) -> None:
    pkt = _sample_packet()
    transcript = MultiModelDebateRunner([_WorkingSeat("claude", "KEEP")]).run(pkt)
    grades = [StrategyGrade("CM-001", "WATCH", ("accumulating soak evidence",))]

    md_path, json_path = write_eod_report(tmp_path, pkt, transcript, grades)

    assert md_path.exists()
    assert json_path.exists()
    text = md_path.read_text(encoding="utf-8")
    assert "2026-12-01" in text
    assert "COMPLETE" in text
    assert "CM-001: WATCH" in text
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/Scripts/python.exe -m pytest tests/research/test_eod_debate.py::test_write_eod_report_writes_markdown_and_json -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'scripts.run_eod_debate'`

- [ ] **Step 3: Implement `scripts/run_eod_debate.py` and update `scripts/run_eod_report.sh`**

```python
"""Project TITAN — Alpaca Paper & Shadow EOD Debate Runner (Read-Only Advisory)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT / "src"))

from titan.operations.alpaca_eod_facts import EodFactPacket, collect_alpaca_eod_facts
from titan.research.eod_debate import DebateTranscript, ModelSeat, MultiModelDebateRunner, SeatOpinion
from titan.research.strategy_grader import StrategyGrade


class _UnavailableSeat:
    def __init__(self, seat_id: str, reason: str) -> None:
        self.seat_id = seat_id
        self._reason = reason

    def review(self, packet_dict: dict, prior_opinions: list[SeatOpinion]) -> SeatOpinion:
        raise RuntimeError(self._reason)


def build_configured_seats() -> list[ModelSeat]:
    """Build configured seats; seats without live endpoints fail honestly as unavailable."""
    raw = os.environ.get("TITAN_DEBATE_SEATS", "claude,codex,gemini,hermes")
    seats: list[ModelSeat] = []
    for name in [s.strip() for s in raw.split(",") if s.strip()]:
        seats.append(_UnavailableSeat(name, f"seat {name} adapter not yet configured"))
    return seats


def write_eod_report(
    out_dir: Path,
    packet: EodFactPacket,
    transcript: DebateTranscript,
    grades: list[StrategyGrade],
) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    md_path = out_dir / f"{packet.trading_date}.md"
    json_path = out_dir / f"{packet.trading_date}.json"

    lines = [
        f"# TITAN EOD Review — {packet.trading_date}",
        "",
        f"- **Account Equity:** ${packet.account_equity:,.2f} (Day PnL: ${packet.day_pnl_usd:+,.2f})",
        f"- **Fills Today:** {len(packet.fills)}",
        f"- **Debate Status:** `{transcript.status}`",
    ]
    if transcript.missing_seats:
        lines.append(f"- **Missing Seats:** {', '.join(transcript.missing_seats)}")
    lines.extend(["", "## Strategy Grades"])
    for g in grades:
        lines.append(f"- `{g.strategy_id}: {g.grade}` ({'; '.join(g.reasons)})")
    lines.extend(["", "## Model Debate Opinions"])
    for op in transcript.opinions:
        lines.append(f"- **{op.seat_id} ({op.verdict}):** {op.critique} | Next: {op.next_hypothesis_idea}")

    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    json_path.write_text(
        json.dumps(
            {
                "facts": packet.to_dict(),
                "debate": transcript.to_dict(),
                "grades": [{"strategy_id": g.strategy_id, "grade": g.grade, "reasons": list(g.reasons)} for g in grades],
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )
    return md_path, json_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run TITAN Alpaca EOD Debate & Grading")
    parser.add_argument("day", nargs="?", default=datetime.now(ZoneInfo("America/New_York")).date().isoformat())
    parser.add_argument("--out-dir", default=str(_REPO_ROOT / "research" / "eod_reports"))
    args = parser.parse_args(argv)

    from dotenv import load_dotenv
    from alpaca.trading.client import TradingClient

    load_dotenv()
    client = TradingClient(os.environ.get("APCA_API_KEY_ID"), os.environ.get("APCA_API_SECRET_KEY"), paper=True)
    packet = collect_alpaca_eod_facts(args.day, client=client)
    transcript = MultiModelDebateRunner(build_configured_seats()).run(packet)
    md_path, _ = write_eod_report(Path(args.out_dir), packet, transcript, [])
    print(f"EOD report written to {md_path} (status={transcript.status})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
```

Update `scripts/run_eod_report.sh`:
```bash
#!/usr/bin/env bash
# End-of-day TITAN paper & debate report. Runs 16:05 ET daily.
cd "/d/projects/Project TITAN" || exit 1
DAY=$(TZ=America/New_York date +%F)
python scripts/daily_telegram_report.py "$DAY" --label EOD
exec python scripts/run_eod_debate.py "$DAY"
```

- [ ] **Step 4: Run full suite for the new subsystem and ADR gate**

Run: `.venv/Scripts/python.exe -m pytest tests/research/test_trial_ledger.py tests/operations/test_alpaca_eod_facts.py tests/research/test_eod_debate.py tests/research/test_strategy_grader.py -v && .venv/Scripts/python.exe scripts/check_adr_gate.py`
Expected: All 9 tests PASS and ADR gate PASSES.

- [ ] **Step 5: Commit Task 6**

```bash
git add scripts/run_eod_debate.py scripts/run_eod_report.sh tests/research/test_eod_debate.py
git commit -m "feat(operations): add EOD debate CLI and wire run_eod_report.sh"
```

---

## Self-Review

1. **Spec Coverage:**
   - Daily trial budget & closed-family enforcement -> Task 2 (`DailyTrialLedger`)
   - Alpaca Paper + Shadow fill/position snapshot -> Task 3 (`AlpacaEodFactCollector`)
   - Real multi-model EOD debate with fail-honest missing-seat status -> Task 4 (`MultiModelDebateRunner`)
   - Deterministic strategy grading (`KEEP` / `WATCH` / `RETIRE` / `PROMOTE_CANDIDATE`) -> Task 5 (`StrategyGrader`)
   - Local EOD report generation & scheduler hook -> Task 6 (`scripts/run_eod_debate.py`, `scripts/run_eod_report.sh`)
   - Governance gate (`ADR-043` + `.spec.md` + `check_adr_gate.py`) -> Task 1
2. **Next Operational Prerequisites (Outside This PR):**
   - Accept `ADR-042` and deploy signed revocation rotation before arming `scripts/run_live_paper_session.py --live`.
   - Wire PIT macro-surprise / cross-market ETF data (`CM-001` per `research/CROSS_MARKET_ALPHA_CHARTER.md`) and live LLM provider adapters into `build_configured_seats()`.
