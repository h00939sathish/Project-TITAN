"""Replay engine: drives a historical bar loop through PaperTradingEngine."""

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Protocol


class StrategyLike(Protocol):
    def update(self, price: float) -> str | None: ...

from ..execution.backtest_adapter import BacktestAdapter
from ..execution.engine import PaperConfig, PaperTradingEngine
from ..backtest.fills import BarConservativeFillModel
from ..risk.circuit_breaker import CircuitBreaker
from .._core import ContractType, Instrument, InstrumentId, TradeIntent, Money, RiskConfig
from ..risk.session_initialization import (
    InitializerApproval,
    SessionInitialization,
    new_nonce as _init_nonce,
)



@dataclass
class BacktestBar:
    instrument_id: str
    timestamp: str
    open: float
    high: float
    low: float
    close: float
    volume: float | int


@dataclass
class BacktestResult:
    trades: int = 0
    total_pnl: str = "0"
    final_cash: str = "0"
    total_commission: str = "0"
    max_drawdown: str = "0"
    bars_processed: int = 0
    rejected_intents: int = 0
    bar_results: list = field(default_factory=list)
    # total_pnl is cash-only, so a run that ends holding a position reports the
    # whole position cost as a loss. These two make that legible without
    # redefining total_pnl, which existing research depends on.
    final_equity: str = "0"
    unrealized_pnl: str = "0"


@dataclass
class BarResult:
    timestamp: str
    instrument_id: str
    signal: str | None
    accepted: bool
    fill_qty: int
    fill_price: str
    position_qty: int
    cash: str


def _bar_epoch(timestamp, previous: float) -> float:
    """Simulated clock reading for a bar: its UTC epoch, never moving backwards.

    Unparseable timestamps advance the clock by one second per bar.
    """
    try:
        dt = datetime.fromisoformat(str(timestamp).replace("Z", "+00:00"))
    except ValueError:
        return previous + 1.0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return max(previous, dt.timestamp())


class ReplayEngine:
    """Drives a strategy through PaperTradingEngine over historical bar data.

    Usage::

        engine = ReplayEngine(strategy, bars, risk_config, ...)
        result = engine.run()
    """

    def __init__(
        self,
        strategy: StrategyLike,
        bars: list[dict],
        risk_config: RiskConfig | None = None,
        account_id: str = "backtest-1",
        currency: str = "USD",
        initial_capital: str = "100000",
        client_order_prefix: str = "bt-",
        slippage_bps: float = 0.0,
        commission_bps: float = 0.0,
        intent_qty: int = 10,
        tick_size: str = "0.01",
    ):
        self._strategy = strategy
        self._bars = list(bars)
        self._tick = Decimal(tick_size)
        if self._tick <= 0:
            raise ValueError(f"tick_size must be positive, got {tick_size!r}")
        self._precision = max(0, -self._tick.as_tuple().exponent)
        self._fill_model = BarConservativeFillModel(
            slippage_bps=slippage_bps, commission_bps=commission_bps, price_decimals=self._precision)
        self._slippage_bps = slippage_bps
        self._intent_qty = intent_qty

        if risk_config is None:
            from .._core import RiskConfig as RC
            instruments = {b["instrument_id"] for b in bars}
            risk_config = RC(
                list(instruments),
                Money("10000000", currency),
                5000,
                50000,
                Money("10000000", currency),
                0.25,
                Money("50000", currency),
                1_000_000_000_000,
                1_000_000_000_000,
            )

        self._config = PaperConfig(
            account_id=account_id,
            currency=currency,
            starting_capital=initial_capital,
            client_order_prefix=client_order_prefix,
            risk_config=risk_config,
            state_path="",
            commission_bps=str(commission_bps),
        )

    def _price_str(self, price) -> str:
        return str((Decimal(str(price)) / self._tick).to_integral_value(ROUND_HALF_EVEN) * self._tick)

    def _check_exits(self, bar: dict, ex: dict) -> tuple[str, float] | None:
        """Evaluate one bar against active exit levels.

        Returns (closing_side, fill_price) when a protective exit is hit, else
        None. Convention (per ADR-021 plan): gap pierce at bar.open fills at
        open; intrabar pierce fills at the stop/TP level; stop wins tie-breaks;
        trailing ratchets monotonically from the entry price.
        """
        o = float(bar["open"])
        h = float(bar["high"])
        l = float(bar["low"])
        long_side = ex["side"] == "BUY"
        stop = float(ex["stop_price"]) if ex.get("stop_price") is not None else None
        tp = float(ex["take_profit_price"]) if ex.get("take_profit_price") is not None else None
        trailing = ex.get("trailing")

        # Trailing: ratchet the effective stop from bar extremes.
        eff_stop = stop
        if trailing is not None:
            act = float(getattr(trailing, "activation_distance", "0") or "0")
            trail = float(getattr(trailing, "trail_distance", "0") or "0")
            if long_side:
                if h >= o + act:  # armed this bar
                    eff_stop = max(eff_stop or 0.0, h - trail)
            else:
                if l <= o - act:
                    eff_stop = min(eff_stop or float("inf"), l + trail) if eff_stop else l + trail

        # Gap checks first (fill at open).
        if long_side:
            if stop is not None and o <= float(stop):
                return "SELL", o
            if tp is not None and o >= float(tp):
                return "SELL", o
        else:
            if stop is not None and o >= float(stop):
                return "BUY", o
            if tp is not None and o <= float(tp):
                return "BUY", o

        # Intrabar: stop and TP both pierced -> stop wins (conservative).
        if long_side:
            stop_hit = eff_stop is not None and l <= float(eff_stop)
            tp_hit = tp is not None and h >= float(tp)
            if stop_hit:
                return "SELL", float(eff_stop)
            if tp_hit:
                return "SELL", float(tp)
        else:
            stop_hit = eff_stop is not None and h >= float(eff_stop)
            tp_hit = tp is not None and l <= float(tp)
            if stop_hit:
                return "BUY", float(eff_stop)
            if tp_hit:
                return "BUY", float(tp)
        return None

    def run(self) -> BacktestResult:
        bars = self._bars
        if not bars:
            return BacktestResult()

        instrument_ids = list({b["instrument_id"] for b in bars})
        adapter = BacktestAdapter(bars, fill_model=self._fill_model)
        engine = PaperTradingEngine(self._config, adapter)
        for instr_id in instrument_ids:
            inst = Instrument(InstrumentId(instr_id, "BACKTEST"), str(self._tick), 1, "1.0",
                              ContractType.Stock, "USD", self._precision)
            engine.register_instrument(inst)
        # The breaker's rate limits are wall-clock; a replay submits years of
        # intents in seconds, so it must run on simulated bar time instead.
        sim_now = [0.0]
        engine.circuit_breaker = CircuitBreaker(clock=lambda: sim_now[0])
        now = datetime.now(timezone.utc)
        engine.initialize_new_session(SessionInitialization(
            approvers=[
                InitializerApproval("backtest-engine", now.isoformat()),
                InitializerApproval("replay-runner", now.isoformat()),
            ],
            rationale="ReplayEngine explicitly arms its fresh in-memory session (ADR-020)",
            issued_at=now.isoformat(),
            expiry=(now + timedelta(minutes=30)).isoformat(),
            nonce=_init_nonce("backtest"),
        ))
        engine.start()

        result = BacktestResult()

        # Active exit levels per instrument, set when an accepted intent carries
        # stops. The engine enforces them as a hard floor for strategies that do
        # not self-manage exits (a strategy with update_bar self-manages and its
        # own exit signal flattens first — this only fires when the strategy
        # returned no exit signal this bar). Gap handling: bar.open pierce fills
        # at open; intrabar pierce fills at the stop level; stop wins tie-breaks.
        open_exits: dict[str, dict] = {}

        def _equity() -> float:
            """Cash plus mark-to-market value of every open position."""
            equity = float(engine.portfolio.get_cash_balance().amount)
            for instr_id in instrument_ids:
                p = engine.portfolio.get_position(instr_id)
                if p is None or p.quantity == 0:
                    continue
                last = engine._last_prices.get(instr_id)
                if last is None:
                    continue
                # Position.quantity is unsigned; the side carries the direction.
                signed = -p.quantity if "short" in str(getattr(p, "side", "")).lower() else p.quantity
                equity += signed * float(last)
            return equity

        equity_curve = [_equity()]

        def _mark(instr_id: str, price) -> None:
            """Update the portfolio's mark for one instrument.

            Every bar must mark the book. Previously only signal-bearing bars
            did, so a quiet holding period left equity frozen at the entry price
            and any drawdown computed from it was silently wrong.
            """
            engine._last_prices[instr_id] = str(price)
            try:
                engine.portfolio.update_market_price(instr_id, str(price))
            except Exception:
                pass

        for bar in bars:
            sim_now[0] = _bar_epoch(bar.get("timestamp"), sim_now[0])
            adapter.advance_to(bar)
            engine._check_adapter_health()
            # Sampled on entry to each bar; the marks were set by the previous
            # iteration (including any forced-exit price), so this sees every
            # bar-close valuation even on paths that `continue` early.
            equity_curve.append(_equity())

            # 1) Protective-exit enforcement BEFORE the strategy's next signal
            # (only for strategies that cannot self-manage exits — see record).
            ex = open_exits.get(bar["instrument_id"])
            if ex is not None:
                pos = engine.portfolio.get_position(bar["instrument_id"])
                if pos is None or pos.quantity == 0:
                    open_exits.pop(bar["instrument_id"], None)
                    ex = None
            if ex is not None:
                forced = self._check_exits(bar, ex)
                if forced is not None:
                    side_str, exit_price = forced
                    fill_price = float(exit_price)
                    # Close the whole open position, not a fixed intent size: a
                    # partial exit would leave residual units exposed after
                    # open_exits is popped below, i.e. permanently unprotected.
                    exit_qty = int(pos.quantity)
                    intent = TradeIntent(
                        strategy_id=getattr(self._strategy, "strategy_id", "replay-exit"),
                        strategy_package_digest="",
                        account_id=self._config.account_id,
                        instrument_id=bar["instrument_id"],
                        side=side_str,
                        quantity=str(exit_qty),
                        order_type="MARKET",
                        time_in_force="DAY",
                        risk_profile_version="1.0",
                        market_data_timestamp=bar["timestamp"] if "T" in str(bar["timestamp"]) else bar["timestamp"] + "T00:00:00Z",
                        price=self._price_str(fill_price),
                    )
                    order_result = engine.submit_replay_intent(intent)
                    if order_result.accepted:
                        result.trades += 1
                        result.bars_processed += 1
                    else:
                        result.rejected_intents += 1
                    open_exits.pop(bar["instrument_id"], None)
                    _mark(bar["instrument_id"], fill_price)
                    continue  # exit consumed this bar; do not double-signal

            # Prefer the full-OHLC path when the strategy supports it (intrabar
            # stop/trail), so replay and live execution use the same bar shape.
            # Deliberately exclusive (update XOR update_bar) — otherwise an
            # OHLC-aware strategy would consume each bar twice.
            if hasattr(self._strategy, "update_bar"):
                side_str = self._strategy.update_bar(bar)
            else:
                side_str = self._strategy.update(bar["close"])
            if not side_str:
                result.bars_processed += 1
                _mark(bar["instrument_id"], bar["close"])
                continue

            intent_qty = self._intent_qty
            if self._slippage_bps or self._fill_model.commission_bps:
                fill_result = self._fill_model.fill(bar, side_str.lower(), intent_qty)
                fill_price = fill_result.fill_price
                result.total_commission = str(float(result.total_commission) + fill_result.commission)
            else:
                fill_price = bar["close"]

            intent = TradeIntent(
                strategy_id=getattr(self._strategy, "strategy_id", "replay"),
                strategy_package_digest="",
                account_id=self._config.account_id,
                instrument_id=bar["instrument_id"],
                side=side_str.upper(),
                quantity=str(intent_qty),
                order_type="LIMIT",
                time_in_force="DAY",
                risk_profile_version="1.0",
                market_data_timestamp=bar["timestamp"] if "T" in str(bar["timestamp"]) else bar["timestamp"] + "T00:00:00Z",
                price=self._price_str(fill_price),
            )

            order_result = engine.submit_replay_intent(intent)

            if order_result.accepted:
                result.trades += 1
                fill_qty = 0
                fill_price = "0"
                if order_result.fills:
                    fill_qty = sum(int(f.quantity) for f in order_result.fills)
                    fill_price = order_result.fills[0].price
                # Record exit levels for ENGINE enforcement — only for strategies
                # that cannot self-manage exits (no update_bar). Self-managing
                # strategies (e.g. traderdev-ema9-vwap) ratchet their own trail
                # in update_bar and must not be double-exited by a stale static.
                if not hasattr(self._strategy, "update_bar"):
                    # Read the levels from the strategy, the source of truth per
                    # the bridge convention (strategies/bridge.py:152). Reading
                    # them off `intent` below is always None: this engine builds
                    # that intent itself and deliberately does not populate
                    # broker-facing stop/TP legs (see TestBrokerSemanticsUnchanged).
                    declared = getattr(self._strategy, "current_exits", None) or {}
                    attr_exits = {
                        "stop_price": declared.get("stop_price"),
                        "take_profit_price": declared.get("take_profit_price"),
                        "trailing": declared.get("trailing"),
                    }
                    if any(v is not None for v in attr_exits.values()):
                        open_exits[bar["instrument_id"]] = {
                            "side": side_str.upper(),
                            "stop_price": attr_exits["stop_price"],
                            "take_profit_price": attr_exits["take_profit_price"],
                            "trailing": attr_exits["trailing"],
                        }
                pos = engine.portfolio.get_position(bar["instrument_id"])
                pos_qty = pos.quantity if pos else 0
                cash = engine.portfolio.get_cash_balance()
                result.bar_results.append(BarResult(
                    timestamp=bar["timestamp"],
                    instrument_id=bar["instrument_id"],
                    signal=side_str,
                    accepted=True,
                    fill_qty=fill_qty,
                    fill_price=fill_price,
                    position_qty=pos_qty,
                    cash=str(cash.amount),
                ))
            else:
                result.rejected_intents += 1
                result.bar_results.append(BarResult(
                    timestamp=bar["timestamp"],
                    instrument_id=bar["instrument_id"],
                    signal=side_str,
                    accepted=False,
                    fill_qty=0,
                    fill_price="0",
                    position_qty=0,
                    cash="0",
                ))

            result.bars_processed += 1

            _mark(bar["instrument_id"], bar["close"])

        # Sampled before stop(): stop() clears the mark-to-market prices, and the
        # final bar's close has already been applied to the portfolio above.
        final_marks = dict(engine._last_prices)
        equity_curve.append(_equity())
        engine.stop()

        cash = engine.portfolio.get_cash_balance()
        result.final_cash = str(cash.amount)
        result.total_pnl = str(float(cash.amount) - float(self._config.starting_capital))
        if Decimal(str(engine.portfolio.total_fees.amount)) > Decimal("0"):
            result.total_commission = str(engine.portfolio.total_fees.amount)

        # Same running-peak convention as backtest/results.py so the two
        # drawdown figures in the repo mean the same thing.
        peak = equity_curve[0]
        max_dd = 0.0
        for eq in equity_curve:
            if eq > peak:
                peak = eq
            if peak > 0:
                max_dd = max(max_dd, (peak - eq) / peak * 100)
        result.max_drawdown = str(round(max_dd, 4))
        result.final_equity = str(equity_curve[-1])
        # Cost-basis arithmetic belongs to the core ledger, not to a replay
        # layer re-deriving average entry prices.
        unrealized = 0.0
        for instr_id in instrument_ids:
            p = engine.portfolio.get_position(instr_id)
            if p is None or p.quantity == 0:
                continue
            last = final_marks.get(instr_id)
            if last is None:
                continue
            unrealized += float(engine.portfolio.get_unrealized_pnl(
                instr_id, Money(str(last), self._config.currency)).amount)
        result.unrealized_pnl = str(round(unrealized, 4))

        return result
