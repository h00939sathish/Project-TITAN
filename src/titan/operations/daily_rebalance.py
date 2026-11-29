"""Daily Rebalance Pipeline for Project TITAN Alpaca Retail Engine.

Generates :class:`TradeIntent` proposals for canonical certified execution
via :class:`PaperTradingEngine`. The orchestrator never submits to a broker
directly: it emits proposals and, when an engine is attached, routes them
through ``PaperTradingEngine.submit_intent``, which enforces certificate,
risk gate, and adapter admission before any paper order.

Without an attached engine, proposals are generated but never submitted —
fail closed (default to no-order when admission is unavailable).

Admission counts are observed, never assumed: an ambiguous engine result (or an
unexpected engine error, whose outcome is equally unknown) halts the cycle so
no later proposal is sent into a possibly open position.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Callable, Mapping, Optional, Sequence

import pandas as pd

from titan._core import TradeIntent
from titan.execution._broker_types import OrderResult
from titan.operations._metrics_integration import pit_provenance_rejections
from titan.research.pead_factor import (
    PitDataProvenanceError,
    calculate_pead_factor,
    calculate_quality_lowbeta_factor,
    composite_alpha_scores,
    generate_target_weights,
    verify_pit_earnings_provenance,
)
from titan.risk.alpaca_compliance import AlpacaAccountTier, AlpacaComplianceGate


@dataclass(frozen=True)
class RebalanceSummary:
    """Immutable audit trail of a daily rebalance cycle."""

    timestamp_utc: str
    account_equity: float
    tier: int
    gross_exposure: float
    net_exposure: float
    compliance_approved: bool
    rejection_reasons: tuple[str, ...]
    orders_authorized: int
    orders_rejected: int
    orders_dispatched: int
    dispatched_orders: tuple[dict[str, Any], ...]
    planned_orders: tuple[dict[str, Any], ...] = ()


class DailyRebalanceOrchestrator:
    """Coordinates daily factor evaluation and TradeIntent proposal generation.

    Proposals are routed through an attached ``PaperTradingEngine`` (certified
    execution). Without an engine, proposals are generated but never submitted
    — fail closed.
    """

    def __init__(
        self,
        compliance_gate: Optional[AlpacaComplianceGate] = None,
        engine: Any = None,
        certificate_ref: Optional[str] = None,
        account_id: str = "paper-1",
        clock: Optional[Callable[[], float]] = None,
        strategy_package_digest: Optional[str] = None,
        strategy_id: str = "daily-rebalance",
        certificate_refs: Optional[Mapping[tuple[str, str], str]] = None,
    ):
        self.compliance_gate = compliance_gate or AlpacaComplianceGate()
        self.engine = engine
        self.certificate_ref = certificate_ref
        self.account_id = account_id
        self._clock = clock or time.time
        self.strategy_package_digest = strategy_package_digest or ""
        self.strategy_id = strategy_id
        self.certificate_refs = (
            dict(certificate_refs) if certificate_refs is not None else None
        )

    def execute_daily_cycle(
        self,
        prices_df: pd.DataFrame,
        current_positions: Mapping[str, int],
        current_prices: Mapping[str, float],
        account_equity: float,
        *,
        events_df: Optional[pd.DataFrame] = None,
        etb_symbols: Optional[Sequence[str]] = None,
        top_k: int = 5,
        bottom_k: int = 5,
        correlation_id: Optional[str] = None,
        pit_manifest: Any = None,
        pit_events_path: Any = None,
        max_pit_stale_trading_days: Optional[int] = None,
        reference_date: Any = None,
    ) -> RebalanceSummary:
        """Executes a single daily rebalance evaluation and dispatch cycle.

        Timestamps and the default correlation ID are derived from the
        injectable clock so a cycle is deterministic: same inputs + same clock
        => same outputs. Fail closed when admission is unavailable.
        """
        now_ts = self._clock()
        now_utc = datetime.fromtimestamp(now_ts, tz=timezone.utc).isoformat()
        equity_dec = Decimal(str(account_equity))
        trading_date = datetime.fromtimestamp(now_ts, tz=timezone.utc).date().isoformat()
        if correlation_id:
            cycle_id = correlation_id
        else:
            cycle_id = str(
                uuid.uuid5(
                    uuid.NAMESPACE_URL,
                    f"{self.account_id}:{self.strategy_id}:{trading_date}",
                )
            )

        # 1. Pre-execution PDT Capital Compliance Check
        tier = self.compliance_gate.get_account_tier(equity_dec)
        if tier == AlpacaAccountTier.RESTRICTED:
            reason = (
                f"REJECTED: Account equity (${account_equity:.2f}) is within 5% PDT buffer "
                f"(${self.compliance_gate.config.pdt_buffer_equity:.2f}). Rebalance frozen."
            )
            return RebalanceSummary(
                timestamp_utc=now_utc,
                account_equity=account_equity,
                tier=2,
                gross_exposure=0.0,
                net_exposure=0.0,
                compliance_approved=False,
                rejection_reasons=(reason,),
                orders_authorized=0,
                orders_rejected=0,
                orders_dispatched=0,
                dispatched_orders=(),
            )

        # 2. Fail-closed PIT Provenance Gate & Factor Signal Generation
        try:
            verified_events = verify_pit_earnings_provenance(
                prices_df,
                events_df,
                manifest=pit_manifest,
                events_path=pit_events_path,
                max_stale_trading_days=max_pit_stale_trading_days,
                reference_date=reference_date,
            )
        except PitDataProvenanceError as exc:
            pit_provenance_rejections.inc(tags={"reason_code": exc.reason_code})
            return RebalanceSummary(
                timestamp_utc=now_utc,
                account_equity=account_equity,
                tier=2 if tier == AlpacaAccountTier.LONG_ONLY_HEDGED else 1,
                gross_exposure=0.0,
                net_exposure=0.0,
                compliance_approved=False,
                rejection_reasons=(f"{exc.reason_code}: {exc}",),
                orders_authorized=0,
                orders_rejected=0,
                orders_dispatched=0,
                dispatched_orders=(),
                planned_orders=(),
            )

        pead_scores = calculate_pead_factor(prices_df, events_df=verified_events)
        quality_scores = calculate_quality_lowbeta_factor(prices_df)
        composite = composite_alpha_scores(pead_scores, quality_scores)
        latest_scores = composite.iloc[-1]

        # 3. Quantile Target Portfolio Weights
        portfolio = generate_target_weights(
            scores_slice=latest_scores,
            capital_usd=account_equity,
            etb_symbols=etb_symbols,
            top_k=top_k,
            bottom_k=bottom_k,
            gross_exposure=1.0,
        )

        # 4. Build TradeIntent proposals (no broker contact here)
        proposal_records = self._build_proposal_records(
            portfolio.weights,
            current_positions,
            current_prices,
            account_equity,
        )
        proposals = [intent for intent, _ in proposal_records]
        planned_orders = tuple(self._describe(intent) for intent in proposals)

        # 5. Route through certified engine admission, or fail closed.
        orders_authorized = 0
        orders_rejected = 0
        orders_dispatched = 0
        dispatched_orders = []
        rejection_reasons: list[str] = []

        if self.engine is not None:
            if not self.strategy_package_digest:
                # Fail closed: strategy package provenance must be non-empty and
                # verified before any executable intent is submitted.
                orders_rejected = len(proposals)
                for intent in proposals:
                    rejection_reasons.append(
                        f"{intent.instrument_id}: missing or unverified strategy package digest"
                    )
            else:
                etb_set = (
                    {sym.upper() for sym in etb_symbols}
                    if etb_symbols is not None
                    else None
                )
                executable_proposals: list[TradeIntent] = []
                for intent, compliance_side in proposal_records:
                    symbol = str(intent.instrument_id)
                    shares = int(Decimal(str(intent.quantity)))
                    price_dec = Decimal(str(intent.price)) if intent.price else Decimal("0")
                    notional_usd = price_dec * Decimal(shares)
                    is_etb = None if etb_set is None else (symbol.upper() in etb_set)
                    ok, reason = self.compliance_gate.validate_entry(
                        symbol=symbol,
                        side=compliance_side,
                        shares=shares,
                        notional_usd=notional_usd,
                        current_equity=equity_dec,
                        is_etb=is_etb,
                        order_type=str(intent.order_type).lower(),
                        time_in_force=str(intent.time_in_force).lower(),
                    )
                    if not ok:
                        orders_rejected += 1
                        rejection_reasons.append(f"{symbol}: {reason}")
                        continue
                    executable_proposals.append(intent)

                preflight_failed = False
                batch_validator = getattr(self.engine, "validate_intent_batch", None)
                if callable(batch_validator) and executable_proposals:
                    try:
                        batch_validator(executable_proposals, correlation_id=cycle_id)
                    except Exception as exc:
                        # Certificate/scope errors must be found before the first
                        # order. This is only a read-only certificate preflight;
                        # submit_intent must repeat all checks and consume a nonce
                        # only after broker acceptance. Risk and broker failures
                        # can still leave a partially executed rebalance.
                        preflight_failed = True
                        orders_rejected += len(executable_proposals)
                        rejection_reasons.append(
                            f"{executable_proposals[0].instrument_id}: certificate preflight failed "
                            f"({type(exc).__name__}); no proposals submitted"
                        )

                if not preflight_failed:
                    for intent in executable_proposals:
                        orders_authorized += 1
                        try:
                            result: OrderResult = self.engine.submit_intent(
                                intent, correlation_id=cycle_id
                            )
                        except Exception as exc:
                            # An exception's type cannot prove that failure was
                            # pre-admission; a ValueError may follow a broker side
                            # effect. Stop before sending another proposal.
                            orders_rejected += 1
                            rejection_reasons.append(
                                f"{intent.instrument_id}: submission error "
                                f"({type(exc).__name__}); cycle halted"
                            )
                            break
                        if result.accepted:
                            orders_dispatched += 1
                            dispatched_orders.append(self._describe(intent))
                        else:
                            orders_rejected += 1
                            rejection_reasons.append(
                                f"{intent.instrument_id}: {result.rejection_reason}"
                            )
                            if getattr(result, "ambiguous", False):
                                rejection_reasons[-1] += "; cycle halted"
                                break
        else:
            # No engine admission available: default to no-order (fail closed).
            pass

        compliance_approved = (orders_rejected == 0) and (
            orders_dispatched > 0 or len(portfolio.weights) == 0
        )

        return RebalanceSummary(
            timestamp_utc=now_utc,
            account_equity=account_equity,
            tier=portfolio.tier,
            gross_exposure=portfolio.gross_exposure,
            net_exposure=portfolio.net_exposure,
            compliance_approved=compliance_approved,
            rejection_reasons=tuple(rejection_reasons),
            orders_authorized=orders_authorized,
            orders_rejected=orders_rejected,
            orders_dispatched=orders_dispatched,
            dispatched_orders=tuple(dispatched_orders),
            planned_orders=planned_orders,
        )

    @staticmethod
    def _describe(intent: TradeIntent) -> dict[str, Any]:
        """Report a proposal/order as an immutable audit record."""
        price = Decimal(str(intent.price)) if intent.price else Decimal("0")
        quantity = Decimal(str(intent.quantity))
        return {
            "symbol": str(intent.instrument_id),
            "side": str(intent.side),
            "shares": int(quantity),
            "price": float(price),
            "notional": float(quantity * price),
        }

    def _build_proposals(
        self,
        weights: dict[str, float],
        current_positions: Mapping[str, int],
        current_prices: Mapping[str, float],
        total_equity: float,
    ) -> list[TradeIntent]:
        """Convert target weights into TradeIntent proposals."""
        return [
            intent
            for intent, _ in self._build_proposal_records(
                weights, current_positions, current_prices, total_equity
            )
        ]

    def _build_proposal_records(
        self,
        weights: dict[str, float],
        current_positions: Mapping[str, int],
        current_prices: Mapping[str, float],
        total_equity: float,
    ) -> list[tuple[TradeIntent, str]]:
        """Convert target weights into (TradeIntent, compliance_side) proposals.

        Sides are Alpaca-native ``BUY`` / ``SELL`` (shorts are opened by
        selling). Compliance validation maps short entries/increases
        (where target position < 0 and side is ``SELL``) to ``"short"``.
        No broker SDK is imported and no order is submitted here.
        """
        now_utc = datetime.fromtimestamp(self._clock(), tz=timezone.utc).isoformat()
        equity_dec = Decimal(str(total_equity))
        records: list[tuple[TradeIntent, str]] = []

        for symbol, target_weight in sorted(weights.items()):
            if target_weight == 0:
                continue

            price = Decimal(str(current_prices.get(symbol, 0.0)))
            if price <= Decimal("0"):
                continue

            current_shares = current_positions.get(symbol, 0)
            target_notional = equity_dec * Decimal(str(target_weight))
            target_shares = int(target_notional / price)
            delta_shares = target_shares - current_shares
            if delta_shares == 0:
                continue

            # Alpaca-native sides: BUY opens a long / covers a short; SELL
            # opens a short / reduces a long.
            side = "BUY" if delta_shares > 0 else "SELL"
            compliance_side = (
                "short" if (side == "SELL" and target_shares < 0) else side.lower()
            )
            abs_shares = abs(delta_shares)
            certificate_ref = self.certificate_ref
            if self.certificate_refs is not None:
                certificate_ref = self.certificate_refs.get((symbol, side))

            records.append((
                TradeIntent(
                    strategy_id=self.strategy_id,
                    strategy_package_digest=self.strategy_package_digest,
                    account_id=self.account_id,
                    instrument_id=symbol,
                    side=side,
                    quantity=str(abs_shares),
                    order_type="LIMIT",
                    time_in_force="DAY",
                    risk_profile_version="1.0",
                    market_data_timestamp=now_utc,
                    price=str(price),
                    certificate_ref=certificate_ref,
                ),
                compliance_side,
            ))

        return records
