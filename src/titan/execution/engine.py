import hashlib
import hmac
import json
import math
import os
import time
import uuid
import threading
from collections import Counter, deque

from dataclasses import dataclass, field
from decimal import Decimal
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from titan._core import (
    ApprovedOrderIntent,
    BrokerPosition,
    ContractType,
    EventEnvelope,
    EventStore,
    Instrument,
    KillSwitchState,
    Money,
    OrderState,
    OrderStateMachine,
    PortfolioEngine,
    Position,
    ReconciliationConfig,
    ReconciliationDriftSeverity,
    ReconciliationEngine,
    ReconciliationResult,
    RiskConfig,
    RiskGate,
    RiskReasonCode,
    RiskVerdict,
    TradeIntent,
    TradingState,
)

from titan.operations.logging import StructuredLogger, LogSeverity
from titan.data.feed_health import FeedHealthVerdict
from titan.risk.release_authorization import (
    ReleaseAuthorization,
    validate as validate_release_auth,
)
from titan.risk.session_initialization import (
    SessionInitialization,
    validate as validate_initialization,
)
from titan.research.promotion_certificate import (
    Certificate,
    CertificateRevocationError,
    PromotionCertificateRegistry,
    _validate_positive_finite,
)
from titan.risk.circuit_breaker import CircuitBreaker, CircuitBreakerConfig

# Broker status -> terminal order state. Cancellation, rejection and expiry are
# three different outcomes and must stay distinguishable in the audit trail;
# the dead-status set is derived from this map so the two cannot drift.
_TERMINAL_TARGETS = {
    "Expired": OrderState.Expired,
    "Cancelled": OrderState.Cancelled,
    "ApiCancelled": OrderState.Cancelled,
    "Rejected": OrderState.Rejected,
    "ApiRejected": OrderState.Rejected,
    "Inactive": OrderState.Rejected,
}
# Terminal statuses where the broker will take no further action.
_DEAD_ORDER_STATUSES = frozenset(_TERMINAL_TARGETS) | {"Filled"}
# Canonicalization: brokers report statuses in different vocabularies (TWS
# "Filled"/"PreSubmitted", Alpaca "filled"/"canceled", sim "partially_filled").
# Everything is normalized HERE so engine logic compares one vocabulary only.
_CANONICAL_STATUS_MAP = {
    "filled": "Filled",
    "partiallyfilled": "PartiallyFilled",
    "partially_filled": "PartiallyFilled",
    "cancelled": "Cancelled",
    "canceled": "Cancelled",
    "rejected": "Rejected",
    "expired": "Expired",
    "apicancelled": "ApiCancelled",
    "apirejected": "ApiRejected",
    "inactive": "Inactive",
    "submitted": "Submitted",
    "pendingsubmit": "PendingSubmit",
    "presubmitted": "PreSubmitted",
    "pendingcancel": "PendingCancel",
    "pending_new": "Submitted",
    "new": "Submitted",
    "accepted": "Submitted",
    "done_for_day": "Expired",
}


def _canonical_status(status: str) -> str:
    s = (status or "").strip()
    return _CANONICAL_STATUS_MAP.get(s.lower(), s)


def _is_uuid(value: str | None) -> bool:
    """True when value is a parseable UUID string."""
    if not value:
        return False
    try:
        uuid.UUID(str(value))
        return True
    except (ValueError, AttributeError, TypeError):
        return False


def _parse_qty(value) -> int:
    """Parse a broker filled-quantity ("3", "3.0", "3.5") as an integer share
    count. Unparseable values parse as 0 — never raise into the fill path."""
    try:
        return int(float(str(value)))
    except (TypeError, ValueError):
        return 0
from titan.operations._metrics_integration import (
    adapter_health,
    blocked_orders_total,
    certificate_rejections,
    broker_truth_freshness_rejections,
    drift_count_critical,
    drift_count_warning,
    event_store_errors,
    event_store_health,
    execution_fill_delta_bps,
    execution_mode_state,
    intents_evaluated,
    intents_rejected,
    last_reconciliation_age_seconds,
    orders_filled,
    orders_submitted,
    orders_rejected,
    orders_unknown,
    kill_switch_triggered,
    risk_kill_switch_state,
    trading_state_changed,
    positions_open,
    cash_balance,
    gross_exposure,
    drawdown_fraction,
    fill_price_basis_fallbacks,
)
from titan.operations._logging_integration import log_risk_decision, log_adapter_event

from ._broker_adapter import BrokerAdapter
from ._broker_types import (
    AdapterHealth,
    BrokerFill,
    BrokerOrderAcknowledgement,
    BrokerOrderId,
    BrokerTruthFreshness,
    OrderResult,
    Session,
)


@dataclass
class PaperConfig:
    risk_config: RiskConfig
    reconciliation_config: Optional[ReconciliationConfig] = None
    currency: str = "USD"
    starting_capital: str = "100000"
    account_id: str = "paper-1"
    client_order_prefix: str = "tit-paper-"
    state_path: str = ".titan_state.json"
    # None preserves legacy behavior for non-runner callers. The canonical
    # paper runner requires an explicit positive age bound and supplies it here.
    broker_truth_max_age_seconds: Optional[float] = None
    # Authorized approver identities (init/release two-person gate). When
    # non-empty, every asserted approver must be a member (ADR-020).
    authorized_approvers: tuple[str, ...] = ()
    use_twap: bool = False
    twap_slice_count: int = 5
    twap_duration_seconds: int = 60
    # Transaction cost in basis points of fill notional, charged on EVERY fill.
    # Both default to "0", which means a cost-free session. That is retained for
    # backward compatibility, but it is no longer silent: see
    # PaperTradingEngine.cost_model_configured, which callers MUST surface.
    # A paper session with cost_model_configured == False cannot produce net PnL
    # and must not be reported as an economic result.
    # Audit: engine.py:736 previously hardcoded fees=Money("0") regardless of config.
    commission_bps: str = "0"
    spread_bps: str = "0"
    revocation_list_path: Optional[str] = None
    revocation_public_key_hex: Optional[str] = None
    revocation_max_age_seconds: Optional[float] = None
    require_revocation_source: bool = False

    def __post_init__(self) -> None:
        self.broker_truth_max_age_seconds = _validate_positive_finite(
            self.broker_truth_max_age_seconds, "broker_truth_max_age_seconds"
        )
        self.revocation_max_age_seconds = _validate_positive_finite(
            self.revocation_max_age_seconds, "revocation_max_age_seconds"
        )


@dataclass
class EngineStatus:
    trading_state: TradingState
    kill_switch: KillSwitchState
    positions: list[Position]
    cash_balance: Money
    portfolio_value: Money
    open_orders: int
    adapter_health: Optional[AdapterHealth] = None
    circuit_breaker_stage: Optional[str] = None
    circuit_breaker_consecutive_errors: int = 0


class PaperTradingEngine:
    """End-to-end paper trading engine.

    Wires together: Strategy → RiskGate → Adapter → PortfolioEngine → ReconciliationEngine.
    """

    def __init__(self, config: PaperConfig, adapter: BrokerAdapter,
                 logger: Optional[StructuredLogger] = None,
                 feed_health: Optional[Callable[[], FeedHealthVerdict]] = None):
        self.config = config
        self.adapter = adapter
        self.logger = logger
        # Read-only market-data health provider for the release gate (ADR-019).
        # None => release fails closed with feed_health_absent.
        self._feed_health = feed_health
        store_path = config.state_path.replace(".json", ".db") if config.state_path else ":memory:"
        self._event_store = EventStore(store_path)
        # Fail-closed restore: missing/unreadable/deleted risk state restores
        # Triggered/Halted - a session must never silently restart trading.
        # There is NO automatic bootstrap here: a genuinely new environment
        # reaches Armed only via the explicit, audited initialize_new_session
        # command. (restore_state is fail-open and must not be used here.)
        self.risk_gate = RiskGate.load_or_default(config.risk_config, self._event_store)
        self.portfolio = PortfolioEngine(config.currency, Money(config.starting_capital, config.currency))

        recon_config = config.reconciliation_config or ReconciliationConfig()
        self.reconciler = ReconciliationEngine(recon_config)
        self.circuit_breaker = CircuitBreaker()

        self.order_states: dict[str, OrderStateMachine] = {}
        self.instruments: dict[str, Instrument] = {}
        self._session: Optional[Session] = None
        self._intent_counter: int = 0
        self._health_cache: Optional[tuple[float, bool]] = None
        self._health_cache_ttl = 5.0
        self._broker_label = type(adapter).__name__ if adapter is not None else "none"
        
        # Load registry for certificate verification
        pub_key = os.environ.get("TITAN_EXEC_PUBKEY", None)
        if config.revocation_list_path is not None:
            rev_path = config.revocation_list_path
        else:
            env_rev_path = os.environ.get("TITAN_EXEC_REVOCATION_PATH")
            rev_path = env_rev_path.strip() if (env_rev_path and env_rev_path.strip()) else None

        if config.revocation_public_key_hex is not None:
            rev_pub = config.revocation_public_key_hex
        else:
            env_rev_pub = os.environ.get("TITAN_EXEC_REVOCATION_PUBKEY")
            rev_pub = env_rev_pub.strip() if (env_rev_pub and env_rev_pub.strip()) else None

        if config.revocation_max_age_seconds is not None:
            rev_max_age = config.revocation_max_age_seconds
        else:
            raw_rev_max_age = os.environ.get("TITAN_EXEC_REVOCATION_MAX_AGE_SECONDS")
            if raw_rev_max_age is not None and raw_rev_max_age.strip():
                try:
                    parsed_rev_max_age = float(raw_rev_max_age.strip())
                except ValueError as exc:
                    raise ValueError(
                        "TITAN_EXEC_REVOCATION_MAX_AGE_SECONDS must be finite and positive"
                    ) from exc
                rev_max_age = _validate_positive_finite(
                    parsed_rev_max_age, "TITAN_EXEC_REVOCATION_MAX_AGE_SECONDS"
                )
            else:
                rev_max_age = None

        env_req_rev = os.environ.get("TITAN_REQUIRE_CERT_REVOCATION", "").strip().lower()
        req_rev = bool(
            config.require_revocation_source
            or env_req_rev in ("1", "true", "yes", "on")
        )
        self.certificate_registry = PromotionCertificateRegistry(
            public_key_hex=pub_key,
            revocation_list_path=rev_path,
            revocation_public_key_hex=rev_pub,
            revocation_max_age_seconds=rev_max_age,
            require_revocation_source=req_rev,
        )
        
        self._seen_init_nonces: set[str] = set()
        # A nonce-bearing certificate authorizes one broker submission attempt.
        # Reservations serialize concurrent submits; consumed values persist in
        # the OrderSubmitted event before the adapter is contacted.
        self._cert_nonce_lock = threading.Lock()
        self._seen_cert_nonces: set[str] = set()
        self._reserved_cert_nonces: set[str] = set()
        # Reconstruct replay protection from durable events: a restart must
        # not allow a previously-used initialization nonce to be replayed
        # (nonce replay protection survives process restarts, ADR-020).
        try:
            for _ev in self._event_store.replay_by_type("SessionInitialized"):
                try:
                    _payload = json.loads(_ev.payload)
                    if _payload.get("nonce"):
                        self._seen_init_nonces.add(_payload["nonce"])
                except Exception:
                    continue
        except Exception:
            pass
        self._last_prices: dict[str, str] = {}
        self._price_history: dict[str, deque[float]] = {}
        self._order_metadata: dict[str, dict] = {}
        self._order_filled_quantity: dict[str, int] = {}
        # Applied cost notional per order: Σ(delta × incremental price). Fed by
        # cumulative-average broker reports to derive the next delta's price.
        self._order_filled_notional: dict[str, Decimal] = {}
        self._decision_traces: dict[str, list[dict]] = {}
        self.intents_by_instrument: Counter = Counter()
        self.fills_by_instrument: Counter = Counter()
        self.rejections_by_instrument: Counter = Counter()
        
        self._lock = threading.RLock()
        self._poller_thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        # Kill-switch release gate state (ADR-019): correlation of the current
        # trigger, nonces of already-consumed authorizations (replay protection),
        # and the durable refusal ledger (kept separate from the kill reason).
        self._kill_correlation: Optional[str] = None
        self._seen_release_nonces: set[str] = set()
        # Broker-truth verification flags (ADR-019): reconciliation is only a
        # valid release predicate when broker positions/cash were actually
        # fetched. Written by reconcile() under self._lock; default fail-closed.
        self._broker_positions_verified = False
        self._broker_cash_verified = False
        self._broker_positions_timestamp: Optional[str] = None
        self._broker_cash_timestamp: Optional[str] = None
        self._release_refusals: list[dict] = []
        self._idempotency_lock = threading.RLock()
        self._submitted_payload_digests: dict[str, str] = {}
        self._in_flight_idempotency_keys: dict[str, str] = {}
        self._order_broker_ids: dict[str, BrokerOrderId] = {}
        self._idempotency_replay_failed: bool = False
        self._revocation_watermark_lock = threading.Lock()
        self._revocation_high_water_seq: int = 0
        self._revocation_replay_failed: bool = False
        self._submit_tls = threading.local()

        self._restore_idempotency_state()
        self._restore_revocation_watermark()
        self._restore_order_states()
        event_store_health.set(1.0)
        self._publish_control_state_metrics()

    def _publish_control_state_metrics(self) -> None:
        ks = self.risk_gate.kill_switch
        if ks.blocks_routing():
            ks_val = 2.0
        elif ks == KillSwitchState.Released:
            ks_val = 0.0
        else:
            ks_val = 1.0
        risk_kill_switch_state.set(ks_val)

        if ks.blocks_routing() or self.risk_gate.trading_state != TradingState.Active:
            mode_val = 2.0
        elif self.adapter is None:
            mode_val = 0.0
        else:
            mode_val = 1.0
        execution_mode_state.set(mode_val)

    def _set_adapter_health(self, healthy: bool) -> None:
        """Publish ``execution.adapter_health`` for the currently bound provider."""
        adapter_health.set(1.0 if healthy else 0.0, tags={"broker": self._broker_label})

    def _probe_adapter_health(self) -> bool:
        """Live heartbeat read used at lifecycle boundaries (start, stop, status)."""
        if self.adapter is None:
            self._set_adapter_health(True)
            return True
        try:
            health = self.adapter.heartbeat()
            healthy = bool(health and health.connected)
        except Exception:
            healthy = False
        self._health_cache = (time.monotonic(), healthy)
        self._set_adapter_health(healthy)
        return healthy


    def _restore_order_states(self) -> None:
        try:
            events = self._event_store.replay_by_type("OrderTransition")
        except Exception as e:
            if self.logger:
                self.logger.error("engine", f"Failed to replay OrderTransition events: {e}")
            return

        state_map = {
            "New": OrderState.New,
            "Validated": OrderState.Validated,
            "Submitted": OrderState.Submitted,
            "Acknowledged": OrderState.Acknowledged,
            "PartiallyFilled": OrderState.PartiallyFilled,
            "Filled": OrderState.Filled,
            "Cancelled": OrderState.Cancelled,
            "Rejected": OrderState.Rejected,
            "Expired": OrderState.Expired,
            "Unknown": OrderState.Unknown,
        }
        for ev in events:
            try:
                payload = json.loads(ev.payload)
            except Exception as e:
                if self.logger:
                    self.logger.error("engine", f"Failed to parse OrderTransition payload: {e}")
                continue
            order_id = payload.get("order_id")
            to_state_str = payload.get("to_state")
            if not order_id or not to_state_str:
                continue
            if order_id not in self.order_states:
                self.order_states[order_id] = OrderStateMachine()
            target = state_map.get(to_state_str)
            if target is not None:
                self.order_states[order_id].reset_to(target)

    def _restore_certificate_nonces(self) -> None:
        """Restore one-use nonce state from durable order-submission events."""
        try:
            events = self._event_store.replay_by_type("OrderSubmitted")
        except Exception as exc:
            if self.logger:
                self.logger.error("engine", f"Failed to replay certificate nonce events: {exc}")
            self.trigger_kill_switch(reason="certificate_nonce_replay_failed")
            return
        for event in events:
            try:
                event_payload = json.loads(event.payload)
                if not isinstance(event_payload, dict):
                    raise ValueError("OrderSubmitted payload must be an object")
                nonce = event_payload.get("certificate_nonce")
            except Exception as exc:
                if self.logger:
                    self.logger.error("engine", f"Malformed OrderSubmitted nonce payload: {exc}")
                self.trigger_kill_switch(reason="certificate_nonce_replay_failed")
                return
            if nonce is not None and (not isinstance(nonce, str) or not nonce):
                if self.logger:
                    self.logger.error("engine", "Malformed OrderSubmitted certificate nonce")
                self.trigger_kill_switch(reason="certificate_nonce_replay_failed")
                return
            if isinstance(nonce, str) and nonce:
                with self._cert_nonce_lock:
                    self._seen_cert_nonces.add(nonce)

    def _restore_revocation_watermark(self) -> None:
        """Restore the persisted revocation sequence high-water mark from durable events."""
        try:
            events = self._event_store.replay_by_type("RevocationWatermarkUpdated")
        except Exception as exc:
            self._revocation_replay_failed = True
            if self.logger:
                self.logger.error("engine", f"Failed to replay RevocationWatermarkUpdated events: {exc}")
            self.trigger_kill_switch(reason="revocation_watermark_replay_failed")
            return

        max_seq = 0
        for event in events:
            try:
                payload = json.loads(event.payload)
                if not isinstance(payload, dict):
                    raise ValueError("RevocationWatermarkUpdated payload must be an object")
                seq = payload.get("sequence")
                if type(seq) is not int or seq < 1:
                    raise ValueError("RevocationWatermarkUpdated sequence must be a positive int")
                if seq > max_seq:
                    max_seq = seq
            except Exception as exc:
                self._revocation_replay_failed = True
                if self.logger:
                    self.logger.error("engine", f"Malformed RevocationWatermarkUpdated payload: {exc}")
                self.trigger_kill_switch(reason="revocation_watermark_replay_failed")
                return

        with self._revocation_watermark_lock:
            self._revocation_replay_failed = False
            if max_seq > self._revocation_high_water_seq:
                self._revocation_high_water_seq = max_seq
            if self._revocation_high_water_seq > 0:
                current_min = self.certificate_registry._min_revocation_sequence
                if current_min is None or self._revocation_high_water_seq > current_min:
                    self.certificate_registry._min_revocation_sequence = self._revocation_high_water_seq

    def start(self, sync_from_broker: bool = False) -> Session:
        # Dry-run mode: no adapter → no broker contact, create a synthetic session.
        if self.adapter is None:
            import uuid
            from titan.execution._broker_types import AdapterSessionState
            session_id = str(uuid.uuid4())
            created_at = datetime.now(timezone.utc).isoformat()
            self._session = type('Session', (), dict(
                session_id=session_id,
                state=AdapterSessionState.DISCONNECTED,
                created_at=created_at,
            ))()
            if self.logger:
                self.logger.info("engine", "Session started (dry-run, no adapter)",
                                 payload={"account_id": self.config.account_id,
                                          "state_loaded": "n/a"})
        else:
            self._session = self.adapter.authenticate()
        self._probe_adapter_health()
        loaded = self._replay_state_from_events() or self._load_state()
        self._restore_certificate_nonces()
        self._restore_revocation_watermark()
        self._restore_order_states()
        # P0 U1/T8: resolve orders persisted non-terminally by a crash — the
        # broker is queried by idempotency key; nothing is resent or guessed.
        self._recover_unresolved_orders()
        if sync_from_broker:
            self._sync_from_broker()
        self._save_state()
        if self.logger:
            self.logger.info("engine", "Session started",
                             payload={"account_id": self.config.account_id,
                                      "state_loaded": "synced" if sync_from_broker else str(loaded)})
        self._stop_event.clear()
        self._poller_thread = threading.Thread(target=self._poll_loop, daemon=True)
        self._poller_thread.start()
        return self._session

    def _poll_loop(self):
        while not self._stop_event.is_set():
            try:
                self.poll_fills()
            except Exception as e:
                if self.logger:
                    self.logger.error("engine", f"Background poll failed: {e}")
            self._stop_event.wait(1.0)

    def _sync_from_broker(self) -> None:
        self._broker_positions_verified = False
        self._broker_cash_verified = False
        self._broker_positions_timestamp = None
        self._broker_cash_timestamp = None
        broker_cash = None
        broker_positions = []
        snapshot_fetch_failed = False
        try:
            bal = self.adapter.holdings(self.config.account_id)
            broker_cash = bal.cash
            self._broker_cash_verified = True
            self._broker_cash_timestamp = getattr(bal, "timestamp", None)
        except Exception as exc:
            snapshot_fetch_failed = True
            self._broker_cash_verified = False
            if self.logger:
                self.logger.warning("engine", f"Startup sync: holdings fetch failed: {exc}")
        try:
            pos_snap = self.adapter.positions(self.config.account_id)
            broker_positions = pos_snap.positions
            self._broker_positions_verified = True
            self._broker_positions_timestamp = getattr(pos_snap, "timestamp", None)
        except Exception as exc:
            snapshot_fetch_failed = True
            self._broker_positions_verified = False
            if self.logger:
                self.logger.warning("engine", f"Startup sync: position fetch failed: {exc}")

        if snapshot_fetch_failed:
            self.trigger_kill_switch(reason="startup_broker_sync_failed")
            return

        if broker_cash is not None:
            self.portfolio = PortfolioEngine(
                self.config.currency,
                broker_cash,
            )
        for bp in broker_positions:
            qty = int(str(bp.quantity)) if bp.quantity else 0
            if qty <= 0:
                continue
            entry_price = str(bp.avg_entry_price) if hasattr(bp, 'avg_entry_price') and bp.avg_entry_price else "0"
            self.portfolio.apply_fill(
                instrument_id=str(bp.instrument_id),
                side=bp.side.lower() if hasattr(bp, 'side') else "buy",
                quantity=qty,
                price=Money(entry_price, self.config.currency),
            )

    def _restore_idempotency_state(self) -> None:
        """Restore persisted (client_order_id -> intent_payload_digest) mappings."""
        try:
            submitted_events = self._event_store.replay_by_type("OrderSubmitted")
        except Exception as exc:
            self._idempotency_replay_failed = True
            if self.logger:
                self.logger.error("engine", f"Failed to replay OrderSubmitted events: {exc}")
            self.trigger_kill_switch(reason="order_idempotency_replay_failed")
            return

        restored_digests: dict[str, str] = {}
        for event in submitted_events:
            try:
                payload = json.loads(event.payload)
                if not isinstance(payload, dict):
                    raise ValueError("OrderSubmitted payload must be an object")
            except Exception as exc:
                self._idempotency_replay_failed = True
                if self.logger:
                    self.logger.error("engine", f"Malformed OrderSubmitted payload: {exc}")
                self.trigger_kill_switch(reason="order_idempotency_replay_failed")
                return

            coid = payload.get("client_order_id")
            digest = payload.get("intent_payload_digest")
            if digest is not None:
                if (
                    not isinstance(coid, str)
                    or not coid
                    or not isinstance(digest, str)
                    or len(digest) != 64
                    or any(ch not in "0123456789abcdef" for ch in digest)
                ):
                    self._idempotency_replay_failed = True
                    if self.logger:
                        self.logger.error("engine", "Malformed OrderSubmitted idempotency metadata")
                    self.trigger_kill_switch(reason="order_idempotency_replay_failed")
                    return
                existing = restored_digests.get(coid)
                if existing is not None and not hmac.compare_digest(existing, digest):
                    self._idempotency_replay_failed = True
                    if self.logger:
                        self.logger.error(
                            "engine",
                            f"Conflicting OrderSubmitted payload digests for {coid}",
                        )
                    self.trigger_kill_switch(reason="order_idempotency_conflict_on_replay")
                    return
                restored_digests[coid] = digest

        restored_broker_ids: dict[str, BrokerOrderId] = {}
        try:
            ack_events = self._event_store.replay_by_type("OrderAcknowledged")
        except Exception:
            ack_events = []
        for event in ack_events:
            try:
                payload = json.loads(event.payload)
                if not isinstance(payload, dict):
                    continue
                coid = payload.get("client_order_id")
                bid = payload.get("broker_order_id")
                if isinstance(coid, str) and coid and isinstance(bid, str) and bid:
                    restored_broker_ids[coid] = BrokerOrderId(id=bid)
            except Exception:
                continue

        with self._idempotency_lock:
            self._submitted_payload_digests.update(restored_digests)
            self._order_broker_ids.update(restored_broker_ids)

    def _derive_client_order_id(self, intent: TradeIntent, correlation_id: str) -> str:
        prefix = self.config.client_order_prefix or ""
        if correlation_id:
            key_material = json.dumps(
                [
                    str(correlation_id),
                    str(intent.strategy_id),
                    str(intent.account_id),
                    str(intent.instrument_id),
                    str(intent.side).upper(),
                ],
                separators=(",", ":"),
            ).encode("utf-8")
            digest = hashlib.sha256(key_material).hexdigest()
            max_digest_len = max(8, 48 - len(prefix))
            digest_slice = digest[: min(24, max_digest_len)]
            return f"{prefix}{digest_slice}"[:48]
        with self._idempotency_lock:
            self._intent_counter += 1
            counter = self._intent_counter
        ts = datetime.now(timezone.utc).strftime("%y%m%d%H%M%S")
        return f"{prefix}{ts}-{counter}"

    @staticmethod
    def _intent_payload_digest(intent: TradeIntent) -> str:
        trailing = getattr(intent, "trailing", None)
        if trailing is not None:
            if isinstance(trailing, dict):
                trailing_val = {
                    "activation_distance": str(trailing.get("activation_distance", "")),
                    "trail_distance": str(trailing.get("trail_distance", "")),
                }
            else:
                trailing_val = {
                    "activation_distance": str(trailing.activation_distance),
                    "trail_distance": str(trailing.trail_distance),
                }
        else:
            trailing_val = None
        canonical = {
            "strategy_id": str(intent.strategy_id),
            "strategy_package_digest": str(intent.strategy_package_digest),
            "account_id": str(intent.account_id),
            "instrument_id": str(intent.instrument_id),
            "side": str(intent.side).upper(),
            "quantity": str(intent.quantity),
            "order_type": str(intent.order_type).upper(),
            "time_in_force": str(intent.time_in_force).upper(),
            "price": str(intent.price) if getattr(intent, "price", None) is not None else None,
            "stop_price": str(intent.stop_price) if getattr(intent, "stop_price", None) is not None else None,
            "take_profit_price": (
                str(intent.take_profit_price)
                if getattr(intent, "take_profit_price", None) is not None
                else None
            ),
            "trailing": trailing_val,
        }
        return hashlib.sha256(
            json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

    def _record_idempotency_conflict(
        self,
        intent: TradeIntent,
        *,
        correlation_id: str,
        client_order_id: str,
        expected_digest: str,
        actual_digest: str,
    ) -> OrderResult:
        instr_str = str(intent.instrument_id)
        corr_uuid = correlation_id if _is_uuid(correlation_id) else str(uuid.uuid4())
        self._event_store.append(EventEnvelope(
            "OrderIdempotencyConflict",
            "Execution",
            client_order_id,
            "titan_python",
            json.dumps({
                "correlation_id": str(correlation_id),
                "client_order_id": client_order_id,
                "expected_digest": expected_digest,
                "actual_digest": actual_digest,
                "instrument_id": instr_str,
                "strategy_id": str(intent.strategy_id),
            }),
            correlation_id=corr_uuid,
        ))
        self.rejections_by_instrument[instr_str] += 1
        intents_rejected.inc(tags={"reason": "idempotency_conflict"})
        orders_rejected.inc()
        reason = (
            f"Idempotency conflict for client_order_id {client_order_id}: "
            "payload digest mismatch"
        )
        if self.logger:
            self.logger.warning(
                "engine",
                reason,
                correlation_id=correlation_id,
                payload={"client_order_id": client_order_id, "instrument_id": instr_str},
            )
        return OrderResult(accepted=False, rejection_reason=reason)

    def _deduplicated_order_result(
        self, intent: TradeIntent, *, client_order_id: str
    ) -> OrderResult:
        with self._lock:
            sm = self.order_states.get(client_order_id)
            state = sm.current if sm is not None else OrderState.Unknown
        if state in (
            OrderState.Acknowledged,
            OrderState.PartiallyFilled,
            OrderState.Filled,
        ):
            return OrderResult(
                accepted=True,
                broker_order_id=self._order_broker_ids.get(client_order_id),
                fills=[],
                position=self.portfolio.get_position(str(intent.instrument_id)),
                cash_balance=self.portfolio.get_cash_balance(),
            )
        if state in (
            OrderState.Rejected,
            OrderState.Cancelled,
            OrderState.Expired,
        ):
            return OrderResult(
                accepted=False,
                rejection_reason=(
                    f"Duplicate submission suppressed for terminal order "
                    f"{client_order_id} (state={state})"
                ),
            )
        return OrderResult(
            accepted=False,
            rejection_reason=(
                f"Order {client_order_id} already exists with unresolved state "
                f"{state}; never resending"
            ),
            ambiguous=True,
        )

    def _replay_state_from_events(self) -> bool:
        self._restore_idempotency_state()
        try:
            all_events = self._event_store.replay_all()
        except Exception:
            return False
        if not all_events:
            return False
        all_events.sort(key=lambda e: e.occurred_at)

        has_position_data = False
        for ev in all_events:
            if ev.message_type in ("PositionOpened", "PositionChanged", "PositionClosed"):
                has_position_data = True
                try:
                    payload = json.loads(ev.payload)
                    instr = payload.get("instrument_id", "")
                    side = payload.get("side", "buy")
                    qty = int(payload.get("quantity", 0))
                    price = Money(str(payload.get("price", "0")), self.config.currency)
                    raw_fees = payload.get("fees")
                    fees_arg = (
                        Money(str(raw_fees), self.config.currency)
                        if raw_fees not in (None, "", "0")
                        else None
                    )
                    self.portfolio.apply_fill(instr, side, qty, price, fees=fees_arg)
                except Exception:
                    continue

        for ev in all_events:
            try:
                payload = json.loads(ev.payload)
            except Exception:
                continue
            if ev.message_type == "OrderSubmitted":
                coid = payload.get("client_order_id", "")
                self._order_metadata[coid] = {
                    "instrument_id": payload.get("instrument_id", ""),
                    "side": payload.get("side", ""),
                    "quantity": int(payload.get("quantity", 0)),
                }
            elif ev.message_type in ("OrderFilled", "OrderPartiallyFilled"):
                coid = payload.get("client_order_id", "")
                instr = payload.get("instrument_id", "")
                price = payload.get("fill_price", "")
                qty = int(payload.get("filled_quantity", 0))
                if coid:
                    # filled_quantity is the applied delta under both event
                    # types (pre-split logs labelled partials "OrderFilled").
                    # Sum the deltas; assigning the last one understates the
                    # ledger and makes a restarted order re-book quantity.
                    self._order_filled_quantity[coid] = (
                        self._order_filled_quantity.get(coid, 0) + qty
                    )
                    # Rebuild applied notional exactly as the portfolio booked
                    # it. Legacy events priced at a cumulative average replay
                    # at that average, and the next cumulative report absorbs
                    # the resulting difference.
                    if price:
                        try:
                            self._order_filled_notional[coid] = (
                                self._order_filled_notional.get(coid, Decimal(0))
                                + Decimal(str(price)) * Decimal(qty)
                            )
                        except (ArithmeticError, ValueError):
                            pass
                if instr and price:
                    self._last_prices[instr] = price
                    try:
                        self.portfolio.update_market_price(instr, price)
                    except Exception:
                        pass

        for ev in reversed(all_events):
            if ev.message_type == "PortfolioState":
                try:
                    payload = json.loads(ev.payload)
                    self._intent_counter = payload.get("intent_counter", 0)
                    oc = payload.get("order_count")
                    if isinstance(oc, dict):
                        self.adapter.restore_order_count_state(oc)
                except Exception:
                    pass
                break

        return has_position_data

    def _build_state_dict(self) -> dict:
        with self._cert_nonce_lock:
            cert_nonce_state = sorted(self._seen_cert_nonces)
        return {
            "version": 1,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "portfolio": {
                "cash": {
                    "amount": self.portfolio.cash_balance.amount,
                    "currency": self.portfolio.cash_balance.currency,
                },
                "realized_pnl": {
                    "amount": self.portfolio.realized_pnl.amount,
                    "currency": self.portfolio.realized_pnl.currency,
                },
                "total_fees": {
                    "amount": self.portfolio.total_fees.amount,
                    "currency": self.portfolio.total_fees.currency,
                },
                "positions": {
                    instr: {
                        "instrument_id": pos.instrument_id,
                        "side": str(pos.side),
                        "quantity": pos.quantity,
                        "cost_basis": {
                            "amount": pos.cost_basis.amount,
                            "currency": pos.cost_basis.currency,
                        },
                    }
                    for instr, pos in self.portfolio.positions.items()
                },
            },
            "intent_counter": self._intent_counter,
            "last_prices": dict(self._last_prices),
            "order_count": (self.adapter.save_order_count_state()
                            if hasattr(self.adapter, "save_order_count_state") else None),
            "cert_nonces": cert_nonce_state,
        }

    def _append_state_snapshot(self) -> None:
        state = self._build_state_dict()
        self._event_store.append(EventEnvelope(
            "PortfolioState", "Portfolio", "system", "titan_python",
            json.dumps(state),
        ))

    def _read_latest_portfolio_snapshot(self) -> dict | None:
        try:
            events = self._event_store.replay_by_type("PortfolioState")
            if events:
                return json.loads(events[-1].payload)
        except Exception:
            pass
        return None

    def _apply_state_snapshot(self, state: dict) -> None:
        pf = state["portfolio"]
        self.portfolio = PortfolioEngine(
            pf["cash"]["currency"],
            Money(pf["cash"]["amount"], pf["cash"]["currency"]),
        )
        for instr, pos_data in pf.get("positions", {}).items():
            qty = pos_data.get("quantity", 0)
            if qty <= 0:
                continue
            side = pos_data.get("side", "")
            fill_side = "buy" if side == "Long" else "sell"
            cost = pos_data.get("cost_basis", {})
            self.portfolio.apply_fill(
                instrument_id=pos_data["instrument_id"],
                side=fill_side,
                quantity=qty,
                price=Money(cost.get("amount", "0"), cost.get("currency", pf["cash"]["currency"])),
            )

        self._intent_counter = state.get("intent_counter", 0)
        self._last_prices = {k: str(v) for k, v in state.get("last_prices", {}).items()}
        self._seen_cert_nonces = set(state.get("cert_nonces", []))
        for instr, price in self._last_prices.items():
            try:
                self.portfolio.update_market_price(instr, price)
            except Exception:
                pass

        oc = state.get("order_count")
        if oc is not None:
            if isinstance(oc, dict):
                if hasattr(self.adapter, "restore_order_count_state"):
                    self.adapter.restore_order_count_state(oc)
            else:
                if self.logger:
                    self.logger.error("engine", "Corrupt order_count state — halting routing")
                self.trigger_kill_switch(reason="corrupt_order_count_state")

        saved_pnl = pf.get("realized_pnl", {})
        if saved_pnl and saved_pnl["amount"] != self.portfolio.realized_pnl.amount:
            self.portfolio.set_realized_pnl(
                Money(saved_pnl["amount"], saved_pnl["currency"])
            )

    def _save_state(self, raise_on_error: bool = False) -> None:
        """Persist portfolio + risk state. Default suppresses write errors
        (best-effort for routine saves); pass raise_on_error=True from paths
        that MUST be durable (e.g. session initialization) so a failed write
        fails closed instead of silently leaving an Armed gate without its
        durable risk snapshot (ADR-020)."""
        if not self.config.state_path:
            return

        state = self._build_state_dict()
        path = Path(self.config.state_path)
        try:
            with self._lock:
                path.write_text(json.dumps(state, indent=2), encoding="utf-8")
        except Exception:
            if raise_on_error:
                raise

        try:
            self._append_state_snapshot()
        except Exception:
            event_store_health.set(0.0)
            event_store_errors.inc()
            raise
        try:
            self.risk_gate.persist_state(self._event_store)
        except Exception:
            event_store_health.set(0.0)
            event_store_errors.inc()
            if raise_on_error:
                raise
        else:
            event_store_health.set(1.0)

    def _load_state(self) -> bool:
        if not self.config.state_path:
            return False

        path = Path(self.config.state_path)
        if path.exists():
            try:
                state = json.loads(path.read_text(encoding="utf-8"))
                self._apply_state_snapshot(state)
                return True
            except Exception:
                if self.logger:
                    self.logger.error("engine", "Corrupt state file — halting routing")
                # Fail closed, but idempotently: with strict recovery the gate is
                # ALREADY Triggered/Halted here (empty/corrupt store restored
                # fail-closed), so only trigger when routing is not yet blocked.
                self.trigger_kill_switch(reason="corrupt_portfolio_snapshot")
                return True

        snapshot = self._read_latest_portfolio_snapshot()
        if snapshot is not None:
            self._apply_state_snapshot(snapshot)
            return True

        return False


    def stop(self) -> None:
        if self._poller_thread:
            self._stop_event.set()
            self._poller_thread.join(timeout=2.0)
        self._save_state()
        if self.adapter is not None:
            try:
                self.adapter.heartbeat()
            except Exception:
                pass
        self._set_adapter_health(False)
        self._session = None
        if self.logger:
            self.logger.info("engine", "Session stopped")
        try:
            self._event_store.close()
        except Exception:
            pass

    def register_instrument(self, instrument: Instrument, instrument_id: str | None = None) -> None:
        key = instrument_id or instrument.instrument_id.symbol
        self.instruments[key] = instrument

    def _check_adapter_health(self, force: bool = False) -> bool:
        """Check adapter health. Returns True if healthy, False if down.

        On first failure, auto-triggers kill switch (fail-closed). Pass
        force=True to bypass the short TTL cache (used by the release gate's
        TOCTOU re-check so it reads live state, not a cached verdict).
        """
        # Dry-run mode: no adapter = no broker contact, treat as healthy
        # so the pipeline can evaluate certificates and risk gates without
        # requiring a live broker connection.
        if self.adapter is None:
            self._set_adapter_health(True)
            return True
        now = time.monotonic()
        if not force and self._health_cache and (now - self._health_cache[0]) < self._health_cache_ttl:
            return self._health_cache[1]
        try:
            health = self.adapter.heartbeat()
            healthy = bool(health and health.connected)
            self._health_cache = (now, healthy)
            self._set_adapter_health(healthy)
            if healthy:
                return True
            raise ConnectionError(f"Adapter heartbeat returned disconnected: {health}")
        except Exception as e:
            self._health_cache = (now, False)
            self._set_adapter_health(False)
            if self.logger:
                self.logger.error("engine", f"Adapter health check failed: {e}")
            if not self.risk_gate.kill_switch.blocks_routing():
                self.trigger_kill_switch()
                if self.logger:
                    self.logger.warning("engine", "Auto-halt: kill switch triggered due to broker disconnect")
            return False

    def _trace_decision(self, correlation_id: str, stage: str, details: dict | None = None) -> None:
        if not correlation_id:
            return
        if correlation_id not in self._decision_traces:
            self._decision_traces[correlation_id] = []
        self._decision_traces[correlation_id].append(
            {"stage": stage, **(details or {})}
        )

    def update_price(self, instrument_id: str, price: str | float) -> None:
        """Update market price for an instrument and trigger portfolio M2M valuation."""
        price_str = str(price)
        self._last_prices[instrument_id] = price_str
        price_f = float(price_str)
        if instrument_id not in self._price_history:
            self._price_history[instrument_id] = deque(maxlen=60)
        self._price_history[instrument_id].append(price_f)
        try:
            self.portfolio.update_market_price(instrument_id, price_str)
        except Exception:
            pass

    def update_market_price(self, instrument_id: str, price: str | float) -> None:
        """Alias for update_price."""
        self.update_price(instrument_id, price)

    def set_feed_health(self, feed_health: Optional[Callable[[], FeedHealthVerdict]]) -> None:
        """Set or update the feed health provider callable."""
        self._feed_health = feed_health

    def _rejection_payload(self, intent: TradeIntent, reason: str) -> dict:
        return {
            "side": intent.side,
            "reason": reason,
            "mode": "paper",
            "strategy": intent.strategy_id,
            "manifest": intent.strategy_package_digest,
            "instrument": str(intent.instrument_id),
            "account": str(intent.account_id),
        }

    def _record_certificate_rejection(
        self, intent: TradeIntent, correlation_id: str, reason_code: str
    ) -> None:
        """Persist a reason-coded certificate rejection before failing closed.

        Never calls the broker adapter. The certificate_ref itself is
        deliberately excluded from the payload — it is untrusted input and
        must not be written to the durable audit trail. The envelope's
        correlation_id is set explicitly so the durable record is addressable
        by the caller's deterministic rebalance cycle correlation ID.
        """
        canonical_intent = json.loads(intent.to_json())
        canonical_intent.pop("certificate_ref", None)
        intent_digest = hashlib.sha256(
            json.dumps(canonical_intent, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        corr = correlation_id or ""
        # Keep the rejection event's correlation UUID-valid: a caller-supplied
        # correlation ID that is missing or not a parseable UUID is replaced
        # with a fresh one so the durable record is always addressable by UUID.
        # A valid caller correlation ID (e.g. a deterministic rebalance cycle
        # ID) is preserved so rejection and submission stay correlated.
        if not _is_uuid(corr):
            corr = str(uuid.uuid4())
        try:
            self._event_store.append(EventEnvelope(
                "CertificateRejected", "Execution", corr, "titan_python",
                json.dumps({
                    "reason_code": reason_code,
                    "correlation_id": corr,
                    "instrument_id": str(intent.instrument_id),
                    "strategy_id": str(intent.strategy_id),
                    "account_id": str(intent.account_id),
                    "intent_digest": intent_digest,
                }),
                correlation_id=corr,
            ))
        except Exception:
            event_store_health.set(0.0)
            event_store_errors.inc()
            raise
        certificate_rejections.inc(tags={"reason_code": reason_code})
        intents_rejected.inc(tags={"reason": reason_code})
        blocked_orders_total.inc(tags={"reason": reason_code})

    # ------------------------------------------------------------------
    # Authoritative fill accounting (P0 U4/R1/C4).
    #
    # Invariant, per broker order:
    #   broker cumulative filled qty
    #     -> delta = cumulative - self._order_filled_quantity[order_id]
    #     -> apply delta exactly once, under self._lock.
    #
    # There is exactly ONE application path (_absorb_broker_fill). Both the
    # submit thread and the background poller route through it; neither does
    # its own portfolio math.
    # ------------------------------------------------------------------

    @property
    def cost_model_configured(self) -> bool:
        """True when this session charges non-zero transaction cost.

        Audit finding: engine.py:736 hardcoded fees=Money("0") for every fill, so a
        paper session silently overstate results by the full cost. A caller that
        reports PnL from a session where this is False is reporting a gross
        number and saying it is net.
        """
        return (Decimal(self.config.commission_bps) > 0
                or Decimal(self.config.spread_bps) > 0)

    def _fill_fee(self, quantity: int, price: str) -> Money:
        """Transaction cost for one fill, in the ledger currency (ADR-044).

        Computed from ``commission_bps + spread_bps`` and passed directly into
        ``PortfolioEngine.apply_fill(..., fees=...)`` so portfolio cash and
        realized PnL reflect net execution proceeds.
        """
        notional = Decimal(str(quantity)) * Decimal(str(price))
        bps = Decimal(self.config.commission_bps) + Decimal(self.config.spread_bps)
        fee = (notional * bps) / Decimal(10000)
        return Money(str(fee.quantize(Decimal("0.00000001"))), self.config.currency)

    def _absorb_broker_fill(
        self,
        order_id: str,
        sm: OrderStateMachine,
        cumulative_filled: int,
        fill_price: Optional[str],
        update_sm: bool = True,
        price_is_cumulative_avg: bool = False,
    ) -> Optional[BrokerFill]:
        """Apply (cumulative_filled - already_applied) to the portfolio.

        Caller MUST hold self._lock. Returns the applied BrokerFill, or None
        when the delta is zero/non-positive or tracking metadata is absent.
        update_sm=False lets a caller absorb a fill before moving the order to
        a terminal state it computes itself (e.g. Cancelled-with-partial-fill).

        price_is_cumulative_avg=True means fill_price is the broker's average
        over ALL fills so far (IBKR/Alpaca), not this fill's price. Booking that
        average against the delta would corrupt cost basis and PnL, so the
        incremental price is derived from the change in cumulative notional:

            (cumulative × avg) − previously_applied_notional
            ─────────────────────────────────────────────────
                              delta

        If the derivation is unusable (non-positive), the reported price is
        booked as-is and fill_price_basis_fallbacks counts the event.
        """
        meta = self._order_metadata.get(order_id)
        if meta is None:
            return None
        cumulative = _parse_qty(cumulative_filled)
        already = int(self._order_filled_quantity.get(order_id, 0))
        delta = cumulative - already
        if delta <= 0:
            return None

        instrument_id = meta["instrument_id"]
        side = str(meta["side"])
        reported = str(fill_price) if fill_price not in (None, "") else (
            self._last_prices.get(instrument_id, "0"))
        price = reported
        prev_notional = self._order_filled_notional.get(order_id)
        if prev_notional is None:
            prev_notional = Decimal(already) * Decimal(reported)
        applied_notional = prev_notional + Decimal(delta) * Decimal(price)

        if price_is_cumulative_avg:
            reported_price = Decimal(reported)
            if reported_price > 0 and cumulative > 0:
                broker_notional = Decimal(cumulative) * reported_price
                incremental = (broker_notional - prev_notional) / Decimal(delta)
                if incremental > 0:
                    price = str(incremental)
                    applied_notional = broker_notional
                else:
                    fill_price_basis_fallbacks.inc()
                    if self.logger:
                        self.logger.warning(
                            "engine",
                            f"Cumulative-average fill price unusable for {order_id} "
                            f"(avg={reported}, cumulative={cumulative}, "
                            f"applied_notional={prev_notional}); booking reported price",
                        )

        old_pos = self.portfolio.get_position(instrument_id)
        old_side = str(old_pos.side) if old_pos else "None"
        old_qty = old_pos.quantity if old_pos else 0
        ref_price_raw = self._last_prices.get(instrument_id)
        fill_fee = self._fill_fee(delta, price)

        self.portfolio.apply_fill(
            instrument_id=instrument_id,
            side=side.lower(),
            quantity=delta,
            price=Money(price, self.config.currency),
            fees=fill_fee,
        )
        self._last_prices[instrument_id] = price
        try:
            fill_f = float(price)
            ref_f = float(ref_price_raw) if ref_price_raw is not None else 0.0
            if (
                math.isfinite(fill_f)
                and math.isfinite(ref_f)
                and fill_f > 0.0
                and ref_f > 0.0
            ):
                delta_bps = abs(fill_f - ref_f) / ref_f * 10000.0
                execution_fill_delta_bps.observe(delta_bps)
        except (TypeError, ValueError):
            pass
        orders_filled.inc()
        self.fills_by_instrument[instrument_id] += 1

        new_pos = self.portfolio.get_position(instrument_id)
        if old_pos is None or old_pos.quantity == 0:
            evt_type = "PositionOpened"
        elif new_pos is not None and new_pos.quantity == 0:
            evt_type = "PositionClosed"
        else:
            evt_type = "PositionChanged"
        self._event_store.append(EventEnvelope(
            evt_type, "Portfolio", instrument_id, "titan_python",
            json.dumps({
                "instrument_id": instrument_id,
                "old_side": old_side,
                "old_quantity": old_qty,
                "side": side,
                "quantity": delta,
                "price": price,
                "fees": fill_fee.amount,
            }),
        ))
        # One event type per fill outcome (Order.spec.md:28): a delta that
        # reaches the ordered quantity completes the order, anything less is a
        # partial. Both payloads carry the applied delta in filled_quantity.
        total_qty = int(meta.get("quantity", 0))
        fill_complete = total_qty > 0 and cumulative >= total_qty
        self._event_store.append(EventEnvelope(
            "OrderFilled" if fill_complete else "OrderPartiallyFilled",
            "Execution", order_id, "titan_python",
            json.dumps({
                "client_order_id": order_id,
                "instrument_id": instrument_id,
                "side": side,
                "filled_quantity": delta,
                "fill_price": price,
                "fees": fill_fee.amount,
            }),
        ))

        # Ledger updated AFTER successful application — it IS the applied qty.
        self._order_filled_quantity[order_id] = cumulative
        self._order_filled_notional[order_id] = applied_notional

        if update_sm and not sm.current.is_terminal():
            from_state = sm.current
            try:
                if fill_complete:
                    sm.transition(OrderState.Filled)
                    sm.persist_transition(self._event_store, order_id,
                                          from_state, OrderState.Filled, "full_fill")
                elif from_state == OrderState.Acknowledged:
                    sm.transition(OrderState.PartiallyFilled)
                    sm.persist_transition(self._event_store, order_id,
                                          from_state, OrderState.PartiallyFilled, "partial_fill")
            except ValueError as e:
                if self.logger:
                    self.logger.error("engine", f"Fill SM transition failed for {order_id}: {e}")

        return BrokerFill(
            execution_id=str(uuid.uuid4()),
            order_id=BrokerOrderId(id=order_id),
            instrument_id=instrument_id,
            side=side.upper(),
            quantity=str(delta),
            price=price,
            fees=fill_fee,
            currency=self.config.currency,
            timestamp=datetime.now(timezone.utc).isoformat(),
        )

    def _resolve_unknown_order(self, order_id: str) -> bool:
        """Resolve an order in Unknown state by querying the broker by its
        idempotency key. NEVER resends. Resolution outcomes: Filled / Partial /
        Open (still working) / Cancelled / Rejected. Returns True if resolved.

        P0 U1: an uncertain broker outcome must never be treated as rejection;
        the order stays tracked until the broker's truth is known.
        """
        query = getattr(self.adapter, "query_order", None)
        if query is None:
            return False
        try:
            result = query(order_id)
        except Exception as e:
            if self.logger:
                log_adapter_event(self.logger, "unknown_resolution_error", order_id,
                                  payload={"error": str(e)})
            return False
        if result is None:
            return False
        status = _canonical_status(str(getattr(result, "status", "") or ""))
        cumulative = _parse_qty(getattr(result, "filled_quantity", 0))
        price = getattr(result, "price", None)
        price_is_cum_avg = bool(getattr(result, "price_is_cumulative_avg", False))

        with self._lock:
            sm = self.order_states.get(order_id)
            if sm is None or sm.current != OrderState.Unknown:
                return False
            dead_no_fill = status in (_DEAD_ORDER_STATUSES - {"Filled"})
            if status == "Filled" or (not dead_no_fill):
                # Working or filled: adopt into Acknowledged, then let the one
                # authoritative path apply any cumulative fill delta.
                try:
                    sm.transition(OrderState.Acknowledged)
                    sm.persist_transition(self._event_store, order_id,
                                          OrderState.Unknown, OrderState.Acknowledged,
                                          "broker_outcome_resolved")
                except ValueError:
                    return False
                self._absorb_broker_fill(order_id, sm, cumulative, price,
                                         price_is_cumulative_avg=price_is_cum_avg)
                return True
            # Dead without further fills possible (Cancelled/Rejected/...):
            # preserve any partial fill FIRST, then take the terminal state.
            self._absorb_broker_fill(order_id, sm, cumulative, price, update_sm=False,
                                     price_is_cumulative_avg=price_is_cum_avg)
            target = _TERMINAL_TARGETS[status]
            from_state = sm.current
            try:
                sm.transition(target)
                sm.persist_transition(self._event_store, order_id, from_state, target,
                                      f"broker_outcome_{status.lower()}")
            except ValueError as e:
                if self.logger:
                    self.logger.error("engine", f"Unknown-resolution transition failed for {order_id}: {e}")
                return False
            self._order_metadata.pop(order_id, None)
            self._order_filled_quantity.pop(order_id, None)
            self._order_filled_notional.pop(order_id, None)
        if self.logger:
            log_adapter_event(self.logger, "unknown_resolved", order_id,
                              payload={"status": status, "filled": cumulative})
        return True

    def _recover_unresolved_orders(self) -> None:
        """Startup crash recovery for non-terminal persisted orders.

        New/Validated: the send path persists these strictly BEFORE contacting
        the broker, so they were never sent — reject locally (deterministic).

        Submitted: ambiguous (crash between persist and send, or lost broker
        response). Query the broker by idempotency key: found -> adopt into
        Unknown and resolve; definitively not found -> rejected locally; query
        capability absent -> FAIL CLOSED (kill switch), never guess.
        """
        with self._lock:
            unresolved = [(oid, sm.current) for oid, sm in self.order_states.items()
                          if sm.current in (OrderState.New, OrderState.Validated,
                                            OrderState.Submitted)]
        query = getattr(self.adapter, "query_order", None)
        unresolvable = False
        for oid, from_current in unresolved:
            if from_current in (OrderState.New, OrderState.Validated):
                with self._lock:
                    sm = self.order_states.get(oid)
                    if sm is None or sm.current != from_current:
                        continue
                    try:
                        sm.transition(OrderState.Rejected)
                        sm.persist_transition(self._event_store, oid, from_current,
                                              OrderState.Rejected, "never_submitted_to_broker")
                    except ValueError:
                        continue
                continue
            # Submitted at startup: resolve against broker truth.
            if query is None:
                # Adapter cannot answer "does this order exist?" (e.g. IBKR).
                # Never guess — fail closed.
                unresolvable = True
                continue
            try:
                found = query(oid)
            except Exception:
                found = None
            adopted = False
            with self._lock:
                sm = self.order_states.get(oid)
                if sm is None or sm.current != from_current:
                    continue
                if found is not None:
                    if oid not in self._order_metadata:
                        self._order_metadata[oid] = {
                            "instrument_id": getattr(found, "instrument_id", "") or "",
                            "side": getattr(found, "side", "") or "",
                            "quantity": int(str(getattr(found, "quantity", "0") or "0") or 0),
                        }
                        self._order_filled_quantity.setdefault(oid, 0)
                    try:
                        sm.transition(OrderState.Unknown)
                        sm.persist_transition(self._event_store, oid, from_current,
                                              OrderState.Unknown, "startup_outcome_unknown")
                        orders_unknown.inc()
                        adopted = True
                    except ValueError:
                        continue
            if adopted:
                self._resolve_unknown_order(oid)
            else:
                with self._lock:
                    sm2 = self.order_states.get(oid)
                    if sm2 is not None and sm2.current == OrderState.Submitted:
                        try:
                            sm2.transition(OrderState.Rejected)
                            sm2.persist_transition(self._event_store, oid,
                                                   OrderState.Submitted, OrderState.Rejected,
                                                   "not_found_at_broker")
                        except ValueError:
                            pass
        if unresolvable:
            if self.logger:
                self.logger.warning("engine",
                                    "Startup recovery: unresolved Submitted orders with no "
                                    "broker query capability — failing closed")
            self.trigger_kill_switch(reason="unresolved_orders_at_startup")

    def submit_intent(self, intent: TradeIntent, *, correlation_id: str = "") -> OrderResult:
        """Verify one signed intent, then submit it through the canonical core."""
        cert_nonce = self.validate_intent_certificate(
            intent, correlation_id=correlation_id
        )
        if cert_nonce:
            self._reserve_certificate_nonce(intent, correlation_id, cert_nonce)
        self._submit_tls.reached_broker_boundary = True
        try:
            return self._submit_intent_core(
                intent, correlation_id=correlation_id, cert_nonce=cert_nonce
            )
        except Exception:
            # An unexpected exception may follow a broker side effect. Burn the
            # single-use nonce conservatively if we reached the submission boundary.
            if cert_nonce and getattr(self._submit_tls, "reached_broker_boundary", True):
                self._consume_certificate_nonce(cert_nonce)
                try:
                    self._save_state()
                except Exception:
                    pass
            raise
        finally:
            self._submit_tls.reached_broker_boundary = True
            if cert_nonce:
                with self._cert_nonce_lock:
                    self._reserved_cert_nonces.discard(cert_nonce)

    def _reserve_certificate_nonce(
        self, intent: TradeIntent, correlation_id: str, nonce: Optional[str]
    ) -> None:
        """Atomically reserve a single-use certificate for one submit attempt."""
        if not nonce:
            return
        with self._cert_nonce_lock:
            if nonce in self._seen_cert_nonces or nonce in self._reserved_cert_nonces:
                self._record_certificate_rejection(
                    intent, correlation_id, "CERTIFICATE_NONCE_REPLAYED"
                )
                raise ValueError("Certificate nonce replayed or concurrently reserved.")
            self._reserved_cert_nonces.add(nonce)

    def _consume_certificate_nonce(self, nonce: Optional[str]) -> None:
        if not nonce:
            return
        with self._cert_nonce_lock:
            self._seen_cert_nonces.add(nonce)

    def validate_intent_batch(
        self,
        intents: list[TradeIntent] | tuple[TradeIntent, ...],
        *,
        correlation_id: str = "",
    ) -> None:
        """Read-only certificate preflight; never consumes nonces or routes.

        Certificate and scope failures are durably recorded by the same
        verifier used by ``submit_intent``. The method only catches errors to
        identify duplicate single-use nonces within this proposed batch.
        """
        seen_nonces: set[str] = set()
        first_error: Optional[ValueError] = None
        for intent in intents:
            try:
                nonce = self.validate_intent_certificate(
                    intent, correlation_id=correlation_id
                )
            except ValueError as exc:
                if first_error is None:
                    first_error = exc
                continue
            if nonce and nonce in seen_nonces:
                self._record_certificate_rejection(
                    intent, correlation_id, "CERTIFICATE_NONCE_REPLAYED"
                )
                if first_error is None:
                    first_error = ValueError("Certificate nonce reused within batch.")
                continue
            if nonce:
                seen_nonces.add(nonce)
        if first_error is not None:
            raise first_error

    def validate_intent_certificate(
        self, intent: TradeIntent, *, correlation_id: str = ""
    ) -> Optional[str]:
        """Verify signature, package provenance, scope, and nonce without routing.

        This preflight does not authorize an order and does not consume a
        single-use nonce. ``submit_intent`` always calls it again immediately
        before risk admission and adapter routing.
        """
        if getattr(intent, "producer_kind", "") == "shadow" or "shadow" in str(getattr(intent, "strategy_id", "")).lower():
            intents_rejected.inc(tags={"reason": "shadow_intent"})
            blocked_orders_total.inc(tags={"reason": "shadow_intent"})
            raise ValueError("Shadow intents are strictly forbidden in the execution engine.")

        if self._revocation_replay_failed:
            self._record_certificate_rejection(
                intent, correlation_id, "CERTIFICATE_REVOCATION_INVALID"
            )
            raise CertificateRevocationError(
                "CERTIFICATE_REVOCATION_INVALID",
                "Revocation watermark replay failed; refusing certificate validation.",
            )

        cert_json = getattr(intent, "certificate_ref", None)
        if not cert_json:
            self._record_certificate_rejection(intent, correlation_id, "CERTIFICATE_MISSING")
            raise ValueError("Missing execution certificate (certificate_ref is None). Unauthorized intent.")

        try:
            cert_data = json.loads(cert_json)
            cert = Certificate(**cert_data)
            self.certificate_registry.verify(cert)
            cert_nonce = getattr(cert, "nonce", None)
            if cert_nonce is not None and (
                not isinstance(cert_nonce, str) or not cert_nonce
            ):
                raise ValueError("Invalid certificate nonce")
        except CertificateRevocationError as e:
            self._record_certificate_rejection(intent, correlation_id, e.reason_code)
            raise
        except Exception as e:
            self._record_certificate_rejection(intent, correlation_id, "CERTIFICATE_INVALID")
            raise ValueError(f"Execution certificate verification failed: {str(e)}")

        if self.config.require_revocation_source or getattr(
            self.certificate_registry, "_revocation_required", False
        ):
            with self._revocation_watermark_lock:
                try:
                    rev_list = self.certificate_registry.check_certificate_revocation(
                        cert,
                        min_sequence=self._revocation_high_water_seq or None,
                    )
                except CertificateRevocationError as e:
                    self._record_certificate_rejection(intent, correlation_id, e.reason_code)
                    raise
                if rev_list is not None and rev_list.sequence > self._revocation_high_water_seq:
                    try:
                        self._event_store.append(EventEnvelope(
                            "RevocationWatermarkUpdated",
                            "Execution",
                            str(uuid.uuid4()),
                            "titan_python",
                            json.dumps({
                                "sequence": rev_list.sequence,
                                "issued_at": rev_list.issued_at,
                            }),
                        ))
                    except Exception as exc:
                        event_store_health.set(0.0)
                        event_store_errors.inc()
                        try:
                            self._record_certificate_rejection(
                                intent,
                                correlation_id,
                                "CERTIFICATE_REVOCATION_UNAVAILABLE",
                            )
                        except Exception:
                            certificate_rejections.inc(
                                tags={"reason_code": "CERTIFICATE_REVOCATION_UNAVAILABLE"}
                            )
                            intents_rejected.inc(
                                tags={"reason": "CERTIFICATE_REVOCATION_UNAVAILABLE"}
                            )
                            blocked_orders_total.inc(
                                tags={"reason": "CERTIFICATE_REVOCATION_UNAVAILABLE"}
                            )
                        raise CertificateRevocationError(
                            "CERTIFICATE_REVOCATION_UNAVAILABLE",
                            f"Failed to persist revocation watermark update: {exc}",
                        ) from exc
                    self._revocation_high_water_seq = rev_list.sequence
                    self.certificate_registry._min_revocation_sequence = rev_list.sequence

        # A valid signature is not sufficient if it authorizes another package
        # (or does not bind a package at all). The resolver supplies the
        # manifest digest; only the signed equality check grants provenance.
        cert_digest = getattr(cert, "content_digest", None)
        intent_digest = getattr(intent, "strategy_package_digest", None)
        if (
            not isinstance(cert_digest, str)
            or not isinstance(intent_digest, str)
            or len(cert_digest) != 64
            or len(intent_digest) != 64
            or any(char not in "0123456789abcdef" for char in cert_digest)
            or any(char not in "0123456789abcdef" for char in intent_digest)
            or not hmac.compare_digest(cert_digest, intent_digest)
        ):
            self._record_certificate_rejection(
                intent, correlation_id, "CERTIFICATE_PROVENANCE_MISMATCH"
            )
            raise ValueError(
                "Execution certificate package digest is missing, invalid, or mismatched."
            )

        # P0 A1: a promotion certificate authorizes a bounded execution SCOPE,
        # not merely a strategy identity. The signature already covers
        # strategy_id/expiry/digest/parameters; here we bind the actual intent
        # to that scope. Any mismatch is a hard rejection.
        def reject_certificate_scope(reason_code: str, message: str) -> None:
            self._record_certificate_rejection(intent, correlation_id, reason_code)
            raise ValueError(message)

        if str(cert.strategy_id) != str(intent.strategy_id):
            reject_certificate_scope(
                "CERTIFICATE_STRATEGY_MISMATCH",
                f"Certificate scope violation: strategy mismatch "
                f"(cert={cert.strategy_id}, intent={intent.strategy_id})",
            )
        scope = cert.parameters or {}
        missing = [k for k in ("instrument", "side", "max_quantity", "account")
                   if k not in scope]
        if missing:
            reject_certificate_scope(
                "CERTIFICATE_SCOPE_INCOMPLETE",
                f"Certificate scope incomplete (missing: {missing}) — unauthorized intent")
        if str(intent.instrument_id) != str(scope["instrument"]):
            reject_certificate_scope(
                "CERTIFICATE_INSTRUMENT_MISMATCH",
                f"Certificate scope violation: instrument mismatch "
                f"(cert={scope['instrument']}, intent={intent.instrument_id})",
            )
        allowed_side = str(scope["side"]).upper()
        intent_side = str(intent.side).upper()
        if allowed_side not in ("BOTH", "ANY") and intent_side != allowed_side:
            reject_certificate_scope(
                "CERTIFICATE_SIDE_MISMATCH",
                f"Certificate scope violation: side mismatch "
                f"(cert={allowed_side}, intent={intent_side})",
            )
        try:
            max_quantity = int(str(scope["max_quantity"]))
            intent_quantity = int(str(intent.quantity))
        except (TypeError, ValueError):
            reject_certificate_scope(
                "CERTIFICATE_SCOPE_INVALID",
                f"Certificate scope invalid: max_quantity={scope['max_quantity']!r}",
            )
        if intent_quantity > max_quantity:
            reject_certificate_scope(
                "CERTIFICATE_QUANTITY_EXCEEDED",
                f"Certificate scope violation: quantity {intent.quantity} exceeds "
                f"max_quantity {scope['max_quantity']}",
            )
        if str(intent.account_id) != str(scope["account"]):
            reject_certificate_scope(
                "CERTIFICATE_ACCOUNT_MISMATCH",
                f"Certificate scope violation: account mismatch "
                f"(cert={scope['account']}, intent={intent.account_id})",
            )
        if "order_types" in scope:
            if not isinstance(scope["order_types"], (list, tuple)):
                reject_certificate_scope(
                    "CERTIFICATE_SCOPE_INVALID",
                    "Certificate scope invalid: order_types must be a list",
                )
            allowed_types = [str(t).upper() for t in scope["order_types"]]
            if str(intent.order_type).upper() not in allowed_types:
                reject_certificate_scope(
                    "CERTIFICATE_ORDER_TYPE_MISMATCH",
                    f"Certificate scope violation: order_type "
                    f"{intent.order_type} not in {allowed_types}",
                )
        if getattr(cert, "nonce", None):
            with self._cert_nonce_lock:
                nonce_unavailable = (
                    cert.nonce in self._seen_cert_nonces
                    or cert.nonce in self._reserved_cert_nonces
                )
            if nonce_unavailable:
                reject_certificate_scope(
                    "CERTIFICATE_NONCE_REPLAYED",
                    "Certificate nonce replayed or concurrently reserved — unauthorized intent",
                )

        return cert_nonce

    def submit_replay_intent(self, intent: TradeIntent, *, correlation_id: str = "") -> OrderResult:
        """Historical-replay entry point (ADR-035): no promotion certificate required.

        Authorization comes from the adapter, not from a token: the exact
        BacktestAdapter type fills only against caller-supplied bars and has no
        route to a venue. Subclasses are refused because one could override
        place_order. Risk checks in _submit_intent_core still apply.
        """
        from .backtest_adapter import BacktestAdapter

        if type(self.adapter) is not BacktestAdapter:
            raise ValueError(
                "Replay authorization refused: submit_replay_intent requires a "
                f"BacktestAdapter, got {type(self.adapter).__name__}. Paper and live "
                "intents must go through submit_intent with a signed certificate.")
        if getattr(intent, "producer_kind", "") == "shadow" or "shadow" in str(getattr(intent, "strategy_id", "")).lower():
            intents_rejected.inc(tags={"reason": "shadow_intent"})
            blocked_orders_total.inc(tags={"reason": "shadow_intent"})
            raise ValueError("Shadow intents are strictly forbidden in the execution engine.")
        return self._submit_intent_core(intent, correlation_id=correlation_id)

    def _submit_intent_core(self, intent: TradeIntent, *, correlation_id: str = "",
                            cert_nonce: Optional[str] = None) -> OrderResult:
        self._submit_tls.reached_broker_boundary = False
        instr_str = str(intent.instrument_id)
        self.intents_by_instrument[instr_str] += 1

        if self._idempotency_replay_failed:
            self.rejections_by_instrument[instr_str] += 1
            intents_rejected.inc(tags={"reason": "idempotency_replay_failed"})
            orders_rejected.inc()
            return OrderResult(
                accepted=False,
                rejection_reason="Order idempotency replay failed — routing blocked",
            )

        payload_digest = self._intent_payload_digest(intent)
        client_order_id: Optional[str] = None
        reserved_in_flight = False

        if correlation_id:
            client_order_id = self._derive_client_order_id(intent, correlation_id)
            with self._idempotency_lock:
                existing_digest = self._submitted_payload_digests.get(client_order_id)
                in_flight_digest = self._in_flight_idempotency_keys.get(client_order_id)

                if existing_digest is not None:
                    if not hmac.compare_digest(existing_digest, payload_digest):
                        return self._record_idempotency_conflict(
                            intent,
                            correlation_id=correlation_id,
                            client_order_id=client_order_id,
                            expected_digest=existing_digest,
                            actual_digest=payload_digest,
                        )
                    return self._deduplicated_order_result(
                        intent, client_order_id=client_order_id
                    )

                if in_flight_digest is not None:
                    if not hmac.compare_digest(in_flight_digest, payload_digest):
                        return self._record_idempotency_conflict(
                            intent,
                            correlation_id=correlation_id,
                            client_order_id=client_order_id,
                            expected_digest=in_flight_digest,
                            actual_digest=payload_digest,
                        )
                    return OrderResult(
                        accepted=False,
                        rejection_reason=(
                            f"Order {client_order_id} is currently in flight; never resending"
                        ),
                        ambiguous=True,
                    )

                self._in_flight_idempotency_keys[client_order_id] = payload_digest
                reserved_in_flight = True

        try:
            return self._execute_submit_pipeline(
                intent,
                correlation_id=correlation_id,
                cert_nonce=cert_nonce,
                client_order_id=client_order_id,
                payload_digest=payload_digest,
            )
        finally:
            if reserved_in_flight and client_order_id is not None:
                with self._idempotency_lock:
                    self._in_flight_idempotency_keys.pop(client_order_id, None)

    def _execute_submit_pipeline(
        self,
        intent: TradeIntent,
        *,
        correlation_id: str = "",
        cert_nonce: Optional[str] = None,
        client_order_id: Optional[str] = None,
        payload_digest: Optional[str] = None,
    ) -> OrderResult:
        instr_str = str(intent.instrument_id)
        if payload_digest is None:
            payload_digest = self._intent_payload_digest(intent)

        if self.config.broker_truth_max_age_seconds is not None:
            freshness = self.broker_truth_freshness()
            if not freshness.fresh:
                self.rejections_by_instrument[instr_str] += 1
                intents_rejected.inc(tags={"reason": "broker_truth_stale"})
                reason = "Broker truth freshness gate: " + ", ".join(
                    freshness.reason_codes
                )
                for reason_code in freshness.reason_codes:
                    broker_truth_freshness_rejections.inc(
                        tags={"reason_code": reason_code}
                    )
                if self.logger:
                    self.logger.warning(
                        "engine", f"{intent.side} rejected — {reason}",
                        correlation_id=correlation_id,
                    )
                return OrderResult(accepted=False, rejection_reason=reason)

        with self._lock:
            if not self._check_adapter_health():
                self.rejections_by_instrument[instr_str] += 1
                intents_rejected.inc(tags={"reason": "ADAPTER_UNHEALTHY"})
                blocked_orders_total.inc(tags={"reason": "ADAPTER_UNHEALTHY"})
                payload = self._rejection_payload(intent, "ADAPTER_UNHEALTHY")
                if self.logger:
                    self.logger.warning("engine", f"{intent.side} rejected — routing prevented",
                                        correlation_id=correlation_id, payload=payload)
                return OrderResult(accepted=False, rejection_reason=f"Adapter unhealthy — trading halted")

        if not TradingState.Active.accepts_intents():
            self.rejections_by_instrument[instr_str] += 1
            intents_rejected.inc(tags={"reason": "TRADING_HALTED"})
            blocked_orders_total.inc(tags={"reason": "TRADING_HALTED"})
            payload = self._rejection_payload(intent, "TRADING_HALTED")
            if self.logger:
                self.logger.warning("engine", f"{intent.side} rejected — routing prevented",
                                    correlation_id=correlation_id, payload=payload)
            return OrderResult(accepted=False, rejection_reason="Trading state is not active")

        if self.risk_gate.kill_switch.blocks_routing():
            self.rejections_by_instrument[instr_str] += 1
            intents_rejected.inc(tags={"reason": "SAFETY_KILL_SWITCH"})
            blocked_orders_total.inc(tags={"reason": "SAFETY_KILL_SWITCH"})
            payload = self._rejection_payload(intent, "SAFETY_KILL_SWITCH")
            if self.logger:
                self.logger.warning("engine", f"{intent.side} rejected — routing prevented",
                                    correlation_id=correlation_id, payload=payload)
            return OrderResult(accepted=False, rejection_reason="Kill switch is blocking routing")

        instr_id = str(intent.instrument_id)
        instrument = self.instruments.get(instr_id)
        if instrument is None:
            self.rejections_by_instrument[instr_str] += 1
            intents_rejected.inc(tags={"reason": "instrument_not_registered"})
            return OrderResult(accepted=False, rejection_reason=f"Instrument is not registered: {instr_id}")
        raw = instrument.validate_order(intent.side or "BUY", int(intent.quantity), intent.price or "0")
        if raw is not None:
            self.rejections_by_instrument[instr_str] += 1
            intents_rejected.inc(tags={"reason": "instrument_validation_failed"})
            if self.logger:
                self.logger.warning("engine", f"Intent rejected: instrument validation: {raw}")
            return OrderResult(accepted=False, rejection_reason=f"Instrument validation failed: {raw}")

        intents_evaluated.inc()

        # Circuit breaker: rate-limit and consecutive-error trip gate.
        # Checked AFTER instrument validation (so we don't count malformed
        # intents against the rate limit) and BEFORE the Rust RiskGate
        # (so a tripped breaker prevents all downstream evaluation).
        cb_ok, cb_reason = self.circuit_breaker.record_intent()
        if not cb_ok:
            self.rejections_by_instrument[instr_str] += 1
            intents_rejected.inc(tags={"reason": "circuit_breaker"})
            if self.logger:
                self.logger.warning("engine", f"{intent.side} rejected — circuit breaker: {cb_reason}",
                                    correlation_id=correlation_id)
            return OrderResult(accepted=False, rejection_reason=f"Circuit breaker: {cb_reason}")

        for instr, price in self._last_prices.items():
            try:
                self.portfolio.update_market_price(instr, price)
            except Exception:
                pass

        snapshot = self.portfolio.get_snapshot()
        pos = self.portfolio.get_position(str(intent.instrument_id))
        pos_side = str(pos.side) if pos is not None else None

        # Correlation check — compute pairwise Pearson r with held positions
        correlation_scores = None
        cand_prices = self._price_history.get(str(intent.instrument_id))
        if cand_prices and len(cand_prices) >= 10:
            scores = []
            for held_id in self.portfolio.positions:
                held_prices = self._price_history.get(held_id)
                if held_prices and len(held_prices) >= 10:
                    r = _pearson_correlation(list(cand_prices), list(held_prices))
                    if r is not None:
                        scores.append(r)
            if scores:
                correlation_scores = scores

        verdict = self.risk_gate.evaluate(
            intent,
            self._current_position_size(intent.instrument_id),
            self._current_gross_exposure(),
            snapshot.drawdown_fraction,
            snapshot.daily_realized_loss,
            pos_side,
            correlation_scores,
        )

        if not verdict.accepted:
            self.rejections_by_instrument[instr_str] += 1
            reason = verdict.reason_detail or str(verdict.reason)
            self._trace_decision(correlation_id, "RiskDecision",
                                 {"accepted": False, "reason": reason})
            intents_rejected.inc(tags={"reason": str(verdict.reason)})
            if self.logger:
                log_risk_decision(self.logger, str(intent.instrument_id), False, reason,
                                  instrument_id=str(intent.instrument_id))
            return OrderResult(accepted=False, rejection_reason=reason)

        self._trace_decision(correlation_id, "RiskDecision",
                             {"accepted": True})

        # P2 (architecture freeze): TWAP is DISABLED. The slice executor called
        # the adapter directly — bypassing risk gating, event ordering, and fill
        # accounting — and imported a nonexistent module. It stays unavailable
        # until reimplemented ON the engine pipeline. Rejected BEFORE any
        # durable order artifact is created.
        if self.config.use_twap:
            self.rejections_by_instrument[instr_str] += 1
            intents_rejected.inc(tags={"reason": "twap_disabled"})
            blocked_orders_total.inc(tags={"reason": "twap_disabled"})
            return OrderResult(
                accepted=False,
                rejection_reason="TWAP disabled (execution-integrity freeze)",
            )

        if client_order_id is None:
            client_order_id = self._derive_client_order_id(intent, "")

        approved = ApprovedOrderIntent(
            risk_decision_id=str(uuid.uuid4()),
            intent_id=str(uuid.uuid4()),
            client_order_id=client_order_id,
            instrument_id=str(intent.instrument_id),
            side=str(intent.side),
            quantity=str(intent.quantity),
            order_type=str(intent.order_type),
            time_in_force=str(intent.time_in_force),
            risk_profile_version="1.0",
            price=str(intent.price) if intent.price else None,
            stop_price=str(intent.stop_price) if hasattr(intent, 'stop_price') and intent.stop_price else None,
            take_profit_price=str(intent.take_profit_price) if hasattr(intent, 'take_profit_price') and intent.take_profit_price else None,
            trailing=intent.trailing if hasattr(intent, 'trailing') else None,
        )

        secret_key = getattr(self.config, 'risk_secret_key', 'TITAN_RISK_SECRET_KEY')
        if hasattr(approved, 'attach_risk_token'):
            approved.attach_risk_token(secret_key)

        # Fail closed verification
        if hasattr(approved, 'verify_risk_token') and not approved.verify_risk_token(secret_key):
            self.rejections_by_instrument[instr_str] += 1
            intents_rejected.inc(tags={"reason": "invalid_risk_token"})
            blocked_orders_total.inc(tags={"reason": "invalid_risk_token"})
            return OrderResult(accepted=False, rejection_reason="Unsigned or invalid risk token")

        self._trace_decision(correlation_id, "ApprovedOrderIntent",
                             {"client_order_id": client_order_id,
                              "risk_decision_id": approved.risk_decision_id,
                              "instrument_id": str(intent.instrument_id)})

        sm = OrderStateMachine()
        sm.transition(OrderState.Validated)
        sm.persist_transition(self._event_store, client_order_id, OrderState.New, OrderState.Validated, "order_validated")
        sm.transition(OrderState.Submitted)
        sm.persist_transition(self._event_store, client_order_id, OrderState.Validated, OrderState.Submitted, "order_submitted_to_broker")
        self.order_states[client_order_id] = sm

        # The event is durable before the adapter call. Persisting the nonce and
        # payload digest in this record makes restart recovery and idempotent
        # deduplication fail closed even if the process exits before ack.
        envelope_corr = correlation_id if _is_uuid(correlation_id) else None
        self._event_store.append(EventEnvelope(
            "OrderSubmitted", "Execution", client_order_id, "titan_python",
            json.dumps({
                "client_order_id": client_order_id,
                "correlation_id": correlation_id,
                "intent_payload_digest": payload_digest,
                "instrument_id": str(intent.instrument_id),
                "side": str(intent.side),
                "quantity": str(intent.quantity),
                "price": str(intent.price) if intent.price else "0",
                "certificate_nonce": cert_nonce,
            }),
            correlation_id=envelope_corr,
        ))
        self._submit_tls.reached_broker_boundary = True
        if cert_nonce:
            self._consume_certificate_nonce(cert_nonce)
        with self._idempotency_lock:
            self._submitted_payload_digests[client_order_id] = payload_digest

        orders_submitted.inc()

        try:
            acknowledgement = self.adapter.place_order(approved)
        except Exception as e:
            # P0 U1: a broker exception means the outcome is UNKNOWN — the
            # request may have failed before the broker saw it, OR the broker
            # may have created the order and lost the response. We must NOT
            # declare it Rejected (it may be live) and must NOT resend.
            # Fail safe: park the order in Unknown (tracked, resolvable),
            # halt routing, and resolve against broker truth by idempotency key.
            orders_rejected.inc()
            self.circuit_breaker.record_error(str(e))
            with self._lock:
                try:
                    sm.transition(OrderState.Unknown)
                    sm.persist_transition(self._event_store, client_order_id,
                                          OrderState.Submitted, OrderState.Unknown,
                                          f"broker_error_unknown_outcome: {e}")
                    orders_unknown.inc()
                    self._order_metadata[client_order_id] = {
                        "instrument_id": str(intent.instrument_id),
                        "side": str(intent.side),
                        "quantity": int(str(approved.quantity)),
                    }
                    self._order_filled_quantity.setdefault(client_order_id, 0)
                except ValueError:
                    pass
            if self.logger:
                self.logger.error("engine",
                                  f"Broker submit outcome UNKNOWN (order parked, not resent): {e}")
            if not self.risk_gate.kill_switch.blocks_routing():
                self.trigger_kill_switch(reason="broker_outcome_unknown")
            self._resolve_unknown_order(client_order_id)
            self._save_state()
            return OrderResult(
                accepted=False,
                rejection_reason=f"Broker outcome UNKNOWN (order parked, not resent): {e}",
                ambiguous=True,
            )
        if not acknowledgement.accepted:
            self.rejections_by_instrument[instr_str] += 1
            sm.transition(OrderState.Rejected)
            sm.persist_transition(self._event_store, client_order_id, OrderState.Submitted, OrderState.Rejected, f"broker_rejected: {acknowledgement.rejection_reason}")
            orders_rejected.inc()
            if self.logger:
                log_adapter_event(self.logger, "rejected", client_order_id,
                                  instrument_id=str(intent.instrument_id),
                                  payload={"reason": acknowledgement.rejection_reason})
            return OrderResult(
                accepted=False,
                rejection_reason=acknowledgement.rejection_reason,
            )

        broker_id = acknowledgement.broker_order_id
        if broker_id is not None:
            with self._idempotency_lock:
                self._order_broker_ids[client_order_id] = broker_id
        self.circuit_breaker.record_success()
        fills: list[BrokerFill] = []
        with self._lock:
            sm.transition(OrderState.Acknowledged)
            sm.persist_transition(self._event_store, client_order_id, OrderState.Submitted, OrderState.Acknowledged, "order_acknowledged_by_broker")
            self._event_store.append(EventEnvelope(
                "OrderAcknowledged", "Execution", client_order_id, "titan_python",
                json.dumps({
                    "client_order_id": client_order_id,
                    "broker_order_id": str(broker_id.id) if broker_id else "",
                    "instrument_id": str(intent.instrument_id),
                }),
            ))
            self._trace_decision(correlation_id, "BrokerAcknowledgement",
                                 {"broker_order_id": str(broker_id.id) if broker_id else None,
                                  "client_order_id": client_order_id,
                                  "accepted": True})

            # Register poll tracking UNDER THE LOCK before any fill absorption.
            # The poller can therefore never observe an Acknowledged order that
            # lacks its ledger entry — this closes the old R1 double-apply race.
            self._order_metadata[client_order_id] = {
                "instrument_id": str(intent.instrument_id),
                "side": str(intent.side),
                "quantity": int(str(approved.quantity)),
            }
            self._order_filled_quantity.setdefault(client_order_id, 0)

            # P0 U4/R1: single authoritative fill-application path. Any fill
            # already present on the acknowledgement goes through the SAME
            # locked delta function the poller uses — never separate math.
            if acknowledgement.fill_quantity:
                applied = self._absorb_broker_fill(
                    client_order_id, sm,
                    acknowledgement.fill_quantity,
                    acknowledgement.fill_price or approved.price,
                    price_is_cumulative_avg=acknowledgement.fill_price_is_cumulative_avg)
                if applied is not None:
                    fills.append(applied)

        self._save_state()
        if self.logger:
            log_adapter_event(self.logger,
                              "filled" if fills else "order_working",
                              client_order_id,
                              instrument_id=str(intent.instrument_id),
                              payload={"fills": len(fills),
                                       "qty": str(intent.quantity)})

        position = self.portfolio.get_position(str(intent.instrument_id))
        cash = self.portfolio.get_cash_balance()
        return OrderResult(
            accepted=True,
            broker_order_id=broker_id,
            fills=fills,
            position=position,
            cash_balance=cash,
        )

    def poll_fills(self) -> None:
        """Check all open orders (Acknowledged/PartiallyFilled/Unknown) against
        the adapter and absorb broker truth. Runs on the background poller and
        can also be invoked synchronously; all state changes go through the
        single authoritative absorption path under self._lock.
        """
        with self._lock:
            open_orders = [(oid, sm.current) for oid, sm in self.order_states.items()
                           if sm.current in (OrderState.Acknowledged,
                                             OrderState.PartiallyFilled,
                                             OrderState.Unknown)]

        for order_id, from_current in open_orders:
            if from_current == OrderState.Unknown:
                # Uncertain outcome: resolve by querying the broker — never
                # guess, never resend (P0 U1).
                try:
                    self._resolve_unknown_order(order_id)
                except Exception as e:
                    log_adapter_event(self.logger, "unknown_resolution_warning",
                                      order_id, payload={"error": str(e)})
                continue

            with self._lock:
                sm = self.order_states.get(order_id)
                if sm is None or sm.current != from_current:
                    continue
                meta = self._order_metadata.get(order_id)
                already_filled = self._order_filled_quantity.get(order_id, 0)
            if meta is None:
                continue

            try:
                result = self.adapter.tick(order_id)
            except AttributeError as e:
                log_adapter_event(self.logger, "fill_poll_error", order_id, payload={"error": f"Adapter missing tick method: {e}"})
                continue
            except Exception as e:
                log_adapter_event(self.logger, "fill_poll_warning", order_id, payload={"error": str(e)})
                continue
            if result is None:
                continue

            status = _canonical_status(str(getattr(result, "status", "") or ""))
            cumulative = _parse_qty(getattr(result, "filled_quantity", 0))
            price = getattr(result, "price", None)
            price_is_cum_avg = bool(getattr(result, "price_is_cumulative_avg", False))

            dead_no_fill = status in (_DEAD_ORDER_STATUSES - {"Filled"})

            with self._lock:
                sm = self.order_states.get(order_id)
                if sm is None or sm.current != from_current or \
                        self._order_metadata.get(order_id) != meta:
                    continue

                if dead_no_fill:
                    # P0 C4: cancellation/rejection is an order-state outcome,
                    # NOT proof that zero shares filled. Absorb any fill delta
                    # BEFORE taking the terminal state, then drop tracking.
                    if cumulative > already_filled:
                        self._absorb_broker_fill(order_id, sm, cumulative, price,
                                                 update_sm=False,
                                                 price_is_cumulative_avg=price_is_cum_avg)
                    target = _TERMINAL_TARGETS[status]
                    try:
                        sm.transition(target)
                        sm.persist_transition(self._event_store, order_id, from_current,
                                              target, f"broker_{status.lower()}")
                    except ValueError as e:
                        if self.logger:
                            self.logger.error("engine",
                                              f"Dead-order transition failed for {order_id}: {e}")
                    self._order_metadata.pop(order_id, None)
                    self._order_filled_quantity.pop(order_id, None)
                    self._order_filled_notional.pop(order_id, None)
                    log_adapter_event(self.logger, "broker_dead_order", order_id,
                                      payload={"status": status,
                                               "instrument_id": result.instrument_id,
                                               "absorbed_qty": cumulative})
                    continue

                # Broker fill truth is cumulative and authoritative regardless
                # of whether the order is still working: a working order can
                # carry a partial fill. Book the delta now so positions,
                # exposure, risk and reconciliation match the broker during the
                # working window. _absorb_broker_fill is a no-op when the delta
                # is zero/negative and derives PartiallyFilled/Filled from the
                # cumulative quantity, not from the status label.
                self._absorb_broker_fill(order_id, sm, cumulative, price,
                                         price_is_cumulative_avg=price_is_cum_avg)

    def reconcile(self) -> ReconciliationResult:
        with self._lock:
            self._broker_positions_verified = False
            self._broker_cash_verified = False
            self._broker_positions_timestamp = None
            self._broker_cash_timestamp = None
            broker_positions = []
            positions_unavailable = False
            try:
                pos_snapshot = self.adapter.positions(self.config.account_id)
                broker_positions = pos_snapshot.positions
                self._broker_positions_verified = True
                self._broker_positions_timestamp = getattr(pos_snapshot, "timestamp", None)
            except Exception as e:
                # One retry: transient API hiccups (TWS overload, reconnect window)
                # must not halt a healthy session. A second failure fails closed —
                # the compare below will flag the empty set and trip the kill switch
                # with a clear reason in the log.
                if self.logger:
                    self.logger.warning("engine", f"Reconcile: position fetch failed ({e}); retrying once")
                time.sleep(1.0)
                try:
                    pos_snapshot = self.adapter.positions(self.config.account_id)
                    broker_positions = pos_snapshot.positions
                    self._broker_positions_verified = True
                    self._broker_positions_timestamp = getattr(pos_snapshot, "timestamp", None)
                except Exception as e2:
                    # Two consecutive failures: likely the TWS "API wedge"
                    # (account queries stall while market data flows). Force a
                    # fresh connection and try once more before failing closed.
                    if self.logger:
                        self.logger.warning("engine", f"Reconcile: position fetch failed after retry ({e2}); forcing reconnect")
                    if hasattr(self.adapter, "ensure_connected"):
                        try:
                            self.adapter.ensure_connected(force=True)
                        except Exception:
                            pass
                    try:
                        pos_snapshot = self.adapter.positions(self.config.account_id)
                        broker_positions = pos_snapshot.positions
                        self._broker_positions_verified = True
                        self._broker_positions_timestamp = getattr(pos_snapshot, "timestamp", None)
                    except Exception as e3:
                        positions_unavailable = True
                        if self.logger:
                            self.logger.warning("engine", f"Reconcile: position fetch failed after reconnect: {e3}")

            broker_cash = None
            try:
                bal_snapshot = self.adapter.holdings(self.config.account_id)
                broker_cash = bal_snapshot.cash
                self._broker_cash_verified = True
                self._broker_cash_timestamp = getattr(bal_snapshot, "timestamp", None)
            except Exception as e:
                if self.logger:
                    self.logger.warning("engine", f"Reconcile: holdings fetch failed: {e}")
            if broker_cash is None:
                # Broker cash unavailable — skip cash verification rather than
                # comparing against a zero balance (which would read as a 100%
                # phantom cash drift and trip the kill switch on a hiccup).
                broker_cash = self.portfolio.get_cash_balance()
                if self.logger:
                    self.logger.warning("engine", "Reconcile: cash verification skipped (broker cash unavailable)")

            if positions_unavailable:
                # Fail closed (ADR-019 / Risk.spec "risk unavailable -> fail
                # closed"): an empty broker set is indistinguishable from a
                # flat broker account, so comparing against [] could report
                # InSync for a flat local portfolio. Compare against a
                # sentinel instead, which forces Critical severity so both the
                # periodic poll (trip the kill switch) and the release gate
                # (refuse) fail closed.
                broker_positions = [
                    BrokerPosition("__BROKER_POSITIONS_UNAVAILABLE__", "BUY", 1)
                ]

            result = self.reconciler.compare(
                self.portfolio,
                broker_positions,
                broker_cash,
            )
            recon_cfg = self.config.reconciliation_config or ReconciliationConfig()
            critical_drifts = 0
            warning_drifts = 0
            if result.severity != ReconciliationDriftSeverity.InSync:
                for pd in result.position_drifts:
                    qty_drift = abs(int(getattr(pd, "quantity_drift", 0) or 0))
                    if qty_drift <= 0:
                        continue
                    max_qty = max(
                        abs(int(getattr(pd, "expected_quantity", 0) or 0)),
                        abs(int(getattr(pd, "actual_quantity", 0) or 0)),
                        1,
                    )
                    drift_fraction = qty_drift / max_qty
                    if drift_fraction > recon_cfg.critical_drift_fraction:
                        critical_drifts += 1
                    elif drift_fraction > recon_cfg.warning_drift_fraction:
                        warning_drifts += 1
                if result.severity == ReconciliationDriftSeverity.Critical and critical_drifts == 0:
                    critical_drifts = 1
                elif result.severity == ReconciliationDriftSeverity.Warning and warning_drifts == 0:
                    warning_drifts = 1
            drift_count_critical.set(float(critical_drifts))
            drift_count_warning.set(float(warning_drifts))
            last_reconciliation_age_seconds.set(0.0)
            if result.severity is not None and result.severity == ReconciliationDriftSeverity.Critical:
                if self.logger:
                    from titan.operations._logging_integration import log_reconciliation
                    log_reconciliation(self.logger, {"has_drift": len(result.position_drifts) > 0,
                                                      "drift_count": len(result.position_drifts),
                                                      "severity": str(result.severity),
                                                      "action": "trigger_kill_switch"})
                self.trigger_kill_switch(reason="release_re_trigger_causal_condition")
                self._save_state()
            elif self.logger:
                from titan.operations._logging_integration import log_reconciliation
                drift_count = len(result.position_drifts)
                log_reconciliation(self.logger, {"has_drift": drift_count > 0,
                                                  "drift_count": drift_count,
                                                  "severity": str(result.severity)})
            return result

    def broker_truth_freshness(
        self, *, now: Optional[datetime] = None
    ) -> BrokerTruthFreshness:
        """Return a fail-closed freshness verdict for the latest verified snapshots.

        Snapshot timestamps must be timezone-aware ISO-8601 observation times.
        Broker adapters currently timestamp account snapshots at retrieval, so
        this bounds the age of the observation and does not claim vendor-native
        source-data age.
        """
        maximum_age = self.config.broker_truth_max_age_seconds
        if maximum_age is None:
            return BrokerTruthFreshness(
                None, None, ("broker_snapshot_age_policy_unconfigured",)
            )
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None or current.utcoffset() is None:
            raise ValueError("freshness comparison time must be timezone-aware")
        current = current.astimezone(timezone.utc)

        reasons: list[str] = []

        def age_for(label: str, verified: bool, timestamp: Optional[str]) -> Optional[float]:
            if not verified:
                reasons.append(f"{label}_snapshot_unverified")
                return None
            if not isinstance(timestamp, str) or not timestamp.strip():
                reasons.append(f"{label}_snapshot_timestamp_missing")
                return None
            try:
                parsed = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
            except (TypeError, ValueError):
                reasons.append(f"{label}_snapshot_timestamp_invalid")
                return None
            if parsed.tzinfo is None or parsed.utcoffset() is None:
                reasons.append(f"{label}_snapshot_timestamp_invalid")
                return None
            age_seconds = (current - parsed.astimezone(timezone.utc)).total_seconds()
            if age_seconds < 0:
                reasons.append(f"{label}_snapshot_timestamp_in_future")
            elif age_seconds > maximum_age:
                reasons.append(f"{label}_snapshot_stale")
            return age_seconds

        with self._lock:
            positions_age = age_for(
                "positions", self._broker_positions_verified,
                self._broker_positions_timestamp,
            )
            cash_age = age_for(
                "cash", self._broker_cash_verified, self._broker_cash_timestamp
            )
        return BrokerTruthFreshness(
            positions_age_seconds=positions_age,
            cash_age_seconds=cash_age,
            reason_codes=tuple(reasons),
        )

    def status(self) -> EngineStatus:
        with self._lock:
            positions = []
            for instr in self.config.risk_config.instrument_eligibility:
                pos = self.portfolio.get_position(instr)
                if pos is not None:
                    positions.append(pos)

            cash = self.portfolio.get_cash_balance()
            pv = self._calculate_portfolio_value(positions, cash)
            open_count = len(self.order_states)

            positions_open.set(float(len(positions)))
            cash_balance.set(float(cash.amount))
            gross_exposure.set(float(self.portfolio.total_gross_exposure().amount))
            drawdown_fraction.set(self.portfolio.drawdown_fraction())

            health = None
            try:
                health = self.adapter.heartbeat()
            except Exception:
                pass
            self._set_adapter_health(
                True if self.adapter is None else bool(health and health.connected)
            )

            cb_status = self.circuit_breaker.get_status()
            return EngineStatus(
                trading_state=self.risk_gate.trading_state,
                kill_switch=self.risk_gate.kill_switch,
                positions=positions,
                cash_balance=cash,
                portfolio_value=pv,
                open_orders=open_count,
                adapter_health=health,
                circuit_breaker_stage=cb_status.stage.value,
                circuit_breaker_consecutive_errors=cb_status.consecutive_errors,
            )

    def get_per_instrument_stats(self) -> dict[str, dict]:
        with self._lock:
            stats = {}
            all_instruments = (
                set(self.intents_by_instrument.keys())
                | set(self.fills_by_instrument.keys())
                | set(self.rejections_by_instrument.keys())
                | set(self.instruments.keys())
            )
            for instr in sorted(all_instruments):
                pos = self.portfolio.get_position(instr)
                stats[instr] = {
                    "intents": self.intents_by_instrument[instr],
                    "fills": self.fills_by_instrument[instr],
                    "rejections": self.rejections_by_instrument[instr],
                    "position": pos.quantity if pos else 0,
                    "side": str(pos.side) if pos else "NONE",
                    "price": self._last_prices.get(instr, "0.00"),
                }
            return stats

    def trigger_kill_switch(self, reason: str = "operator_or_system_trigger") -> None:
        if self._kill_correlation is None:
            self._kill_correlation = f"ks-{uuid.uuid4().hex[:12]}"
        if not self.risk_gate.kill_switch.is_triggered():
            self.risk_gate.trigger_kill_switch()
            # Durable audit event: recorded ONLY on a real transition, so a
            # held/restored gate (fail-closed) never mints spurious triggers.
            try:
                self._event_store.append(EventEnvelope(
                    "KillSwitchTriggered", "RiskControl", self._kill_correlation,
                    "titan_python",
                    json.dumps({
                        "ts": datetime.now(timezone.utc).isoformat(),
                        "reason": reason,
                        "correlation_id": self._kill_correlation,
                    }),
                ))
            except Exception as e:
                event_store_health.set(0.0)
                event_store_errors.inc()
                if self.logger:
                    self.logger.error("engine", f"KillSwitchTriggered append failed: {e}")
        # Snapshot save is best-effort here: the durable event is already
        # appended above, and a save failure must not mask the trigger outcome
        # (e.g. the init-persistence-failure path re-raises its own error).
        try:
            self._save_state()
        except Exception as e:
            if self.logger:
                self.logger.error("engine", f"KillSwitchTriggered state save failed: {e}")
        kill_switch_triggered.inc()
        self._publish_control_state_metrics()
        if self.logger:
            self.logger.warning("engine", f"Kill switch triggered: reason={reason}")


    def _record_init_refusal(self, reason: str) -> None:
        """Durable audit record for a refused initialization.

        Durability is mandatory (ADR-020): if the refusal event cannot be
        persisted, fail loudly instead of silently dropping the audit trail.
        """
        try:
            self._event_store.append(EventEnvelope(
                "InitializationRefused", "SessionInitialization", "system",
                "titan_python",
                json.dumps({"ts": datetime.now(timezone.utc).isoformat(),
                            "reason": reason}),
            ))
        except Exception as e:
            event_store_health.set(0.0)
            event_store_errors.inc()
            if self.logger:
                self.logger.error(
                    "engine",
                    f"InitializationRefused NOT persisted (reason={reason}): {e}")
            raise RuntimeError(
                "initialization refusal not durably recorded "
                f"(reason={reason}): {e}") from e
        if self.logger:
            self.logger.warning("engine", f"Session initialization refused: {reason}")

    def initialize_new_session(self,
                               initialization: Optional[SessionInitialization] = None) -> None:
        """Explicit, operator-controlled initialization of a NEW session.

        Distinct from ordinary startup and NEVER triggered by an empty store.
        Same authorization discipline as release: missing / incomplete /
        expired / replayed initialization refuses, durably recorded. Refuses
        when risk state already exists (initialization must not be usable to
        bypass the release discipline on an existing session). On success the
        gate is armed (Triggered/Halted -> Armed/Active) and an Armed risk
        snapshot is persisted so later restarts restore Armed.
        """
        # One locked transaction: validation, existing-state detection, the
        # durable audit event, the state transition, and the nonce commit are
        # all serialized so two concurrent callers cannot double-initialize.
        with self._lock:
            reason = validate_initialization(
                initialization, self._seen_init_nonces,
                authorized_approvers=self.config.authorized_approvers,
            )
            if reason:
                self._record_init_refusal(reason)
                raise RuntimeError(f"Cannot initialize session: kill_reason={reason}")
            if self._event_store.replay_by_type("RiskStateSnapshot"):
                self._record_init_refusal("initialization_conflicts_with_existing_state")
                raise RuntimeError(
                    "Cannot initialize session: kill_reason="
                    "initialization_conflicts_with_existing_state")

            # Durable audit FIRST: never arm a gate without its audit trail.
            # If the audit event cannot be persisted, refuse while the gate
            # is still fail-closed held and no nonce has been consumed.
            try:
                self._event_store.append(EventEnvelope(
                    "SessionInitialized", "SessionInitialization", "system",
                    "titan_python",
                    json.dumps({
                        "ts": datetime.now(timezone.utc).isoformat(),
                        "approvers": [a.approver for a in initialization.approvers],
                        "rationale": initialization.rationale,
                        "nonce": initialization.nonce,
                    }),
                ))
            except Exception as e:
                event_store_health.set(0.0)
                event_store_errors.inc()
                if self.logger:
                    self.logger.error("engine", f"SessionInitialized append failed: {e}")
                raise RuntimeError(
                    f"Cannot initialize session: kill_reason="
                    f"initialization_audit_write_failed ({e})") from e

            # Arm, then persist the Armed snapshot. On persistence failure,
            # restore the held state so an Armed in-memory gate can never
            # outlive a failed initialization.
            self.risk_gate._initialize_armed()
            self._publish_control_state_metrics()
            try:
                self._save_state(raise_on_error=True)
            except Exception as e:
                self.trigger_kill_switch(reason="initialization_persistence_failed")
                raise RuntimeError(
                    f"Cannot initialize session: kill_reason="
                    f"initialization_persistence_failed ({e})") from e

            # Nonce committed LAST — only a fully-durable init consumes it.
            self._seen_init_nonces.add(initialization.nonce)
            event_store_health.set(1.0)
            self._publish_control_state_metrics()
            if self.logger:
                self.logger.info("engine", "Session initialized (explicit, audited)")

    def _evaluate_feed_health(self) -> FeedHealthVerdict:
        """Fail-closed feed-health verdict. No provider => feed_health_absent."""
        if self._feed_health is None:
            return FeedHealthVerdict(False, "feed_health_absent", {},
                                     datetime.now(timezone.utc).isoformat())
        try:
            verdict = self._feed_health()
        except Exception:
            return FeedHealthVerdict(False, "feed_health_error", {},
                                     datetime.now(timezone.utc).isoformat())
        return verdict if verdict is not None else FeedHealthVerdict(
            False, "feed_health_error", {}, datetime.now(timezone.utc).isoformat())

    def _record_release_refusal(self, reason: str, details: Optional[dict] = None) -> None:
        """Durable release-refusal audit entry, kept separate from the kill reason."""
        entry = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "correlation": self._kill_correlation,
            "reason": reason,
            "details": details or {},
        }
        self._release_refusals.append(entry)
        try:
            self._event_store.append(EventEnvelope(
                "ReleaseRefusal", "KillSwitchRelease", "system", "titan_python",
                json.dumps(entry),
            ))
        except Exception:
            pass
        if self.logger:
            self.logger.warning("engine", f"Kill switch release refused: {reason}")

    def _require_release_authorization(
        self, authorization: Optional[ReleaseAuthorization]
    ) -> None:
        """Enforce the RISK_POLICY release authority model (ADR-019)."""
        code = validate_release_auth(
            authorization,
            self._kill_correlation,
            seen_nonces=self._seen_release_nonces,
        )
        if code:
            self._record_release_refusal(code)
            raise RuntimeError(f"Cannot release kill switch: kill_reason={code}")
        # NOTE: the nonce is NOT consumed here. It is marked seen only on a
        # successful release commit, so a refusal (transient feed/adapter/
        # reconcile hiccup) does not burn a still-valid authorization record.

    def release_kill_switch(
        self, authorization: Optional[ReleaseAuthorization] = None
    ) -> None:
        """Release the kill switch under the ADR-019 / RISK_POLICY gate.

        Sequence: not-held no-op -> authorization (two approved humans,
        correlation, assessment+remediation, expiry, nonce) -> reconcile
        (refuse on Critical drift) -> adapter health -> data-feed health
        (fail-closed) -> TOCTOU re-verification -> Released -> Active commit.
        Original kill trigger cause is preserved; every refusal is recorded
        separately in the durable ledger. The gate + commit run under
        self._lock so the TOCTOU re-checks and the transition are atomic
        against the background poller thread.
        """
        if not self.risk_gate.kill_switch.blocks_routing():
            if self.logger:
                self.logger.info("engine", "Kill switch release: not held (no-op)")
            return

        with self._lock:
            # 0a) Authorization authority model (two approved humans, etc.).
            self._require_release_authorization(authorization)

            # 1) Held: refuse on genuine critical drift, with a reason code.
            result = self.reconcile()
            # 1a) Reconciliation is satisfied only when broker truth was
            #     actually verified: a skipped fetch compares the portfolio
            #     against itself, which is not reconciliation (ADR-019 /
            #     Risk.spec "risk unavailable -> fail closed").
            if not (self._broker_positions_verified and self._broker_cash_verified):
                self._record_release_refusal("broker_truth_unavailable", {
                    "positions_verified": self._broker_positions_verified,
                    "cash_verified": self._broker_cash_verified,
                })
                raise RuntimeError(
                    "Cannot release kill switch: kill_reason=broker_truth_unavailable")
            if result.severity is not None and result.severity == ReconciliationDriftSeverity.Critical:
                self._record_release_refusal("critical_reconcile_drift", {
                    "position_drifts": len(result.position_drifts),
                    "cash_drift": result.cash_drift,
                })
                raise RuntimeError(
                    f"Cannot release kill switch: "
                    f"kill_reason=critical_reconcile_drift "
                    f"({len(result.position_drifts)} position drifts, "
                    f"cash drift {result.cash_drift})"
                )

            # 2) Broker adapter health — an ADDITIONAL predicate, not the fix.
            if not self._check_adapter_health():
                self._record_release_refusal("adapter_down")
                raise RuntimeError("Cannot release kill switch: kill_reason=adapter_down")

            # 3) Verified control health (ADR-019): data-feed snapshot, fail-closed.
            verdict = self._evaluate_feed_health()
            if not verdict.healthy:
                self._record_release_refusal(verdict.reason, {"watermarks": verdict.watermarks})
                raise RuntimeError(f"Cannot release kill switch: kill_reason={verdict.reason}")

            # 4) TOCTOU: re-verify everything immediately before the commit,
            #    bypassing caches so the re-check is a fresh live read.
            if not self.risk_gate.kill_switch.is_triggered():
                self._record_release_refusal("state_changed")
                raise RuntimeError("Cannot release kill switch: kill_reason=state_changed")
            result2 = self.reconcile()
            if not (self._broker_positions_verified and self._broker_cash_verified):
                self._record_release_refusal("broker_truth_unavailable_toctou", {
                    "positions_verified": self._broker_positions_verified,
                    "cash_verified": self._broker_cash_verified,
                })
                raise RuntimeError(
                    "Cannot release kill switch: kill_reason=broker_truth_unavailable_toctou")
            if result2.severity is not None and result2.severity == ReconciliationDriftSeverity.Critical:
                self._record_release_refusal("critical_reconcile_drift_toctou")
                raise RuntimeError("Cannot release kill switch: kill_reason=critical_reconcile_drift_toctou")
            if not self._check_adapter_health(force=True):
                self._record_release_refusal("adapter_down_toctou")
                raise RuntimeError("Cannot release kill switch: kill_reason=adapter_down_toctou")
            verdict2 = self._evaluate_feed_health()
            if not verdict2.healthy:
                self._record_release_refusal(verdict2.reason, {"watermarks": verdict2.watermarks})
                raise RuntimeError(f"Cannot release kill switch: kill_reason={verdict2.reason}")

            # 5) Commit the transition: Triggered -> Releasing -> Released -> Active.
            #    Consume the nonce ONLY on success so a refusal (transient feed /
            #    adapter / reconcile hiccup) does not burn a still-valid record.
            if self.risk_gate.kill_switch.is_triggered():
                self.risk_gate.release_initiated()
            self.risk_gate.release_completed()
            if self.risk_gate.trading_state != TradingState.Active:
                self.risk_gate.set_trading_state(TradingState.Active)
            if authorization is not None and authorization.nonce:
                self._seen_release_nonces.add(authorization.nonce)
            self._save_state()
            try:
                self._event_store.append(EventEnvelope(
                    "KillSwitchReleased", "KillSwitchRelease", "system", "titan_python",
                    json.dumps({
                        "ts": datetime.now(timezone.utc).isoformat(),
                        "correlation": self._kill_correlation,
                        "authorization_nonce": authorization.nonce if authorization else "",
                    }),
                ))
            except Exception:
                event_store_health.set(0.0)
                event_store_errors.inc()
            self._publish_control_state_metrics()
            if self.logger:
                self.logger.info("engine", "Kill switch released")

    def _current_position_size(self, instrument_id: str) -> Optional[int]:
        pos = self.portfolio.get_position(instrument_id)
        return pos.quantity if pos is not None else None

    def _current_gross_exposure(self) -> Money:
        return self.portfolio.total_gross_exposure()

    def _calculate_portfolio_value(self, positions: list[Position], cash: Money) -> Money:
        from decimal import Decimal
        total = Decimal(cash.amount)
        for pos in positions:
            price_str = self._last_prices.get(pos.instrument_id)
            if not price_str:
                continue
            try:
                price = Decimal(price_str)
                if pos.side.__str__() == "Long":
                    total += Decimal(str(pos.quantity)) * price
                else:
                    total -= Decimal(str(pos.quantity)) * price
            except (Exception):
                pass
        return Money(str(total), self.config.currency)


def _pearson_correlation(a: list[float], b: list[float]) -> float | None:
    if len(a) != len(b) or len(a) < 3:
        return None
    ra = [(a[i] - a[i-1]) / a[i-1] for i in range(1, len(a))]
    rb = [(b[i] - b[i-1]) / b[i-1] for i in range(1, len(b))]
    n = len(ra)
    sum_x = sum(ra)
    sum_y = sum(rb)
    sum_xy = sum(x * y for x, y in zip(ra, rb))
    sum_x2 = sum(x * x for x in ra)
    sum_y2 = sum(y * y for y in rb)
    denom = math.sqrt((n * sum_x2 - sum_x * sum_x) * (n * sum_y2 - sum_y * sum_y))
    if abs(denom) < 1e-15:
        return None
    return max(-1.0, min(1.0, (n * sum_xy - sum_x * sum_y) / denom))
