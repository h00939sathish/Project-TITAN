"""Golden-path certification of the paper execution pipeline (test-only evidence).

Task 4 of the 2026-12-04 remediation plan. This suite drives the REAL
``PaperTradingEngine``, the REAL Rust ``RiskGate``, the REAL durable
``EventStore``, the REAL ``DailyRebalanceOrchestrator`` and the REAL
``run_live_paper_rebalance`` entry point against one deterministic fake broker
adapter, and asserts what the canonical order path
(``certificate -> compliance policy -> RiskGate -> adapter -> events -> portfolio
-> reconciliation``) does for every broker outcome it can meet.

Governance limits — read before citing anything from this file:

* ``CAN_QUALIFY`` is ``False``. The fills are scripted, the signing material is
  generated per test, and no canonical cost model is attached, so under ADR-031
  nothing here can qualify a strategy for live or broker-paper capital. This is
  plumbing certification, not performance evidence.
* ``EQ-009`` (``point_in_time_pead_sue_42d``) stays an absorbing
  ``negative_result`` with ``failure_mode == "mechanism_failure"``
  (ADR-029/ADR-030), and no registration in ``titan.strategies.registrations``
  is ``QUALIFIED``. The release gate remains ``HOLD``. Tests below assert that;
  they do not create that state.
* Zero production credentials and zero repo state are touched: ``load_dotenv`` is
  patched to a no-op, every ``APCA_*`` variable is removed, and each engine
  writes its state under ``tmp_path``.
"""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
from cryptography.hazmat.primitives.asymmetric import ed25519
from fixtures.session_init import initialize_fresh
from scripts import run_live_paper_session as runner
from titan._core import (
    BrokerPosition,
    ContractType,
    EventEnvelope,
    Instrument,
    InstrumentId,
    Money,
    OrderState,
    ReconciliationConfig,
    ReconciliationDriftSeverity,
    RiskConfig,
    TradeIntent,
    TradingState,
)

from titan.data.feed_health import FeedHealthVerdict
from titan.execution._broker_adapter import BrokerAdapter
from titan.execution._broker_types import (
    AdapterError,
    AdapterHealth,
    AdapterSessionState,
    BrokerBalanceSnapshot,
    BrokerOrderAcknowledgement,
    BrokerOrderId,
    BrokerOrderStatus,
    BrokerPositionSnapshot,
    CancellationAcknowledgement,
    Session,
)
from titan.execution.engine import PaperConfig, PaperTradingEngine
from titan.execution.provider_factory import build_execution_providers
from titan.operations._metrics_integration import orders_unknown
from titan.operations.daily_rebalance import DailyRebalanceOrchestrator
from titan.research.promotion_certificate import (
    CertificateRevocationError,
    create_signed_certificate,
    create_signed_revocation_list,
    execution_scope_parameters,
)
from titan.risk.alpaca_compliance import AlpacaComplianceGate
from titan.risk.release_authorization import (
    ReleaseApproval,
    ReleaseAuthorization,
    new_nonce,
)
from titan.strategies.registry import get_registry

STRATEGY_ID = "daily-rebalance"
# >= top_k + bottom_k (5 + 5) so the orchestrator emits a non-empty basket.
SYMBOLS = [
    "AAPL",
    "MSFT",
    "NVDA",
    "GOOGL",
    "AMZN",
    "META",
    "JPM",
    "XOM",
    "JNJ",
    "PG",
    "UNH",
    "HD",
]
PRICE = "100.00"
QUANTITY = 10
ACCOUNT_ID = "acct-golden"
STARTING_CASH = "120000"
MAX_AGE_SECONDS = 30.0

# ADR-031: scripted fills, ephemeral keys, no calibrated cost model.
CAN_QUALIFY = False
RELEASE_GATE = "HOLD"

# Live operator state this suite must never write to.
REPO_STATE_FILES = (".titan_state.db", ".titan_state.json", ".titan_scheduler_state.json")


def _digest(path: Path) -> str:
    if not path.is_file():
        return "<absent>"
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _now_iso(offset_seconds: float = 0.0) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=offset_seconds)).isoformat()


def _expected_coid(
    cycle_id: str,
    strategy_id: str,
    account_id: str,
    symbol: str,
    side: str,
    prefix: str = "tit-paper-",
) -> str:
    material = json.dumps(
        [cycle_id, strategy_id, account_id, symbol, side.upper()],
        separators=(",", ":"),
    ).encode("utf-8")
    return f"{prefix}{hashlib.sha256(material).hexdigest()[:24]}"


def _payloads(engine, event_type: str) -> list[dict]:
    return [json.loads(e.payload) for e in engine._event_store.replay_by_type(event_type)]


def _quantity(engine, symbol: str) -> int:
    position = engine.portfolio.positions.get(symbol)
    return int(str(getattr(position, "quantity", 0) or 0)) if position else 0


def _cash(engine) -> Decimal:
    return Decimal(str(engine.portfolio.get_cash_balance().amount))


def _healthy_feed():
    return lambda: FeedHealthVerdict(
        True, "", {}, datetime.now(timezone.utc).isoformat()
    )


@pytest.fixture(autouse=True)
def isolate_environment(monkeypatch):
    """Remove every path to a real broker: no .env, no credentials, no repo state."""

    monkeypatch.setattr(runner, "load_dotenv", lambda *args, **kwargs: False)
    for name in (
        "APCA_API_KEY_ID",
        "APCA_API_SECRET_KEY",
        "APCA_API_BASE_URL",
        "APCA_DATA_FEED",
        "TITAN_STATE_PATH",
        "TITAN_ACCOUNT_ID",
        "TITAN_ETB_SYMBOLS",
        "TITAN_BROKER_TRUTH_MAX_AGE_SECONDS",
        "TITAN_MAX_GROSS_EXPOSURE_USD",
        "TITAN_PIT_MAX_STALE_TRADING_DAYS",
        "TITAN_EXEC_CERT_REF",
        "TITAN_EXEC_CERT_REFS",
        "TITAN_EXEC_REVOCATION_PATH",
        "TITAN_EXEC_REVOCATION_PUBKEY",
        "TITAN_EXEC_REVOCATION_MAX_AGE_SECONDS",
        "TITAN_DRY_RUN_EQUITY",
    ):
        monkeypatch.delenv(name, raising=False)
    assert runner.load_dotenv() is False, "the runner must not read a .env file"
    assert not {"APCA_API_KEY_ID", "APCA_API_SECRET_KEY", "APCA_API_BASE_URL"} & set(
        os.environ
    )

    guarded = [Path(name) for name in REPO_STATE_FILES]
    before = {path: _digest(path) for path in guarded}
    yield
    for path in guarded:
        assert _digest(path) == before[path], f"{path} must stay untouched by this suite"


class _FakeOrder:
    """Broker-side truth for one order, keyed by the engine idempotency key."""

    def __init__(self, client_order_id, instrument_id, side, quantity, price, broker_order_id):
        self.client_order_id = client_order_id
        self.instrument_id = instrument_id
        self.side = side
        self.quantity = quantity
        self.price = price
        self.broker_order_id = broker_order_id
        self.status = "new"
        self.filled = 0
        self.polls = 0
        self.created_at = _now_iso()
        self.updated_at = self.created_at

    def status_object(self) -> BrokerOrderStatus:
        return BrokerOrderStatus(
            order_id=BrokerOrderId(id=self.broker_order_id),
            instrument_id=self.instrument_id,
            side=self.side,
            quantity=str(self.quantity),
            filled_quantity=str(self.filled),
            price=self.price,
            status=self.status,
            created_at=self.created_at,
            updated_at=self.updated_at,
            price_is_cumulative_avg=False,
        )


class GoldenBroker(BrokerAdapter):
    """Deterministic broker fake for the seven outcomes a paper session can meet.

    ``outcome`` scripts ``place_order``; the order ledger is keyed by
    ``client_order_id`` so ``query_order`` can answer "does this order exist?"
    after an UNKNOWN submit, which is the only way the engine resolves one.
    Positions and cash are derived from the ledger, so a run with no injected
    drift reconciles InSync by construction.
    """

    OUTCOMES = (
        "accept_full",
        "reject",
        "partial_then_full",
        "never_fill",
        "timeout",
    )

    def __init__(
        self,
        *,
        outcome: str = "accept_full",
        starting_cash: str = STARTING_CASH,
        connected: bool = True,
        timeout_creates_order: bool = True,
    ):
        if outcome not in self.OUTCOMES:
            raise ValueError(f"unknown outcome {outcome!r}; expected {self.OUTCOMES}")
        self.outcome = outcome
        self.starting_cash = Decimal(starting_cash)
        self.connected = connected
        self.timeout_creates_order = timeout_creates_order
        self.placements: list = []
        self.cancellations: list = []
        self.queries: list = []
        self.orders: dict[str, _FakeOrder] = {}
        self.snapshot_reads = {"positions": 0, "holdings": 0}
        self.snapshot_time: str | None = None
        self.extra_positions: tuple[str, int] | None = None
        self.fail_snapshots = False

    # -- scripted knobs ---------------------------------------------------
    def disconnect(self) -> None:
        self.connected = False

    def reconnect(self) -> None:
        self.connected = True

    def age_snapshots(self, seconds: float) -> None:
        self.snapshot_time = _now_iso(-seconds)

    def cancel_externally(self, client_order_id: str, *, filled: int = 0) -> None:
        order = self.orders[client_order_id]
        order.filled = filled
        order.status = "cancelled"
        order.updated_at = _now_iso()

    def inject_drift(self, instrument_id: str, quantity: int) -> None:
        self.extra_positions = (instrument_id, quantity)

    def _stamp(self) -> str:
        return self.snapshot_time or _now_iso()

    # -- BrokerAdapter ----------------------------------------------------
    def authenticate(self) -> Session:
        return Session(
            session_id="golden-session",
            state=AdapterSessionState.CONNECTED,
            created_at=_now_iso(),
        )

    def heartbeat(self) -> AdapterHealth:
        return AdapterHealth(
            connected=self.connected,
            session_state=(
                AdapterSessionState.CONNECTED
                if self.connected
                else AdapterSessionState.DISCONNECTED
            ),
        )

    def place_order(self, intent) -> BrokerOrderAcknowledgement:
        self.placements.append(intent)
        order = _FakeOrder(
            client_order_id=intent.client_order_id,
            instrument_id=str(intent.instrument_id),
            side=str(intent.side).upper(),
            quantity=int(str(intent.quantity)),
            price=str(intent.price or "0"),
            broker_order_id=f"golden-{len(self.placements)}",
        )
        if self.outcome == "timeout":
            if self.timeout_creates_order:
                order.status = "accepted"
                self.orders[order.client_order_id] = order
            raise AdapterError(
                "Broker response timeout during order submission", "timeout"
            )
        self.orders[order.client_order_id] = order
        broker_id = BrokerOrderId(id=order.broker_order_id)
        if self.outcome == "reject":
            order.status = "rejected"
            order.updated_at = _now_iso()
            return BrokerOrderAcknowledgement(
                accepted=False,
                broker_order_id=broker_id,
                rejection_reason="market_closed",
                order_status="rejected",
            )
        if self.outcome == "accept_full":
            order.status = "filled"
            order.filled = order.quantity
            order.updated_at = _now_iso()
            return BrokerOrderAcknowledgement(
                accepted=True,
                broker_order_id=broker_id,
                fill_price=order.price,
                fill_quantity=str(order.quantity),
                order_status="filled",
            )
        order.status = "accepted"
        return BrokerOrderAcknowledgement(
            accepted=True, broker_order_id=broker_id, order_status="new"
        )

    def tick(self, order_id: str):
        order = self.orders.get(order_id)
        if order is None:
            return None
        if order.status in ("cancelled", "rejected", "expired", "filled"):
            return order.status_object()
        if self.outcome == "partial_then_full":
            order.polls += 1
            if order.polls == 1:
                order.filled = max(1, order.quantity // 2)
                order.status = "partially_filled"
            else:
                order.filled = order.quantity
                order.status = "filled"
            order.updated_at = _now_iso()
        return order.status_object()

    def query_order(self, client_order_id: str):
        self.queries.append(client_order_id)
        order = self.orders.get(client_order_id)
        return order.status_object() if order is not None else None

    def cancel(self, order_id: BrokerOrderId) -> CancellationAcknowledgement:
        self.cancellations.append(order_id)
        for order in self.orders.values():
            if order.broker_order_id == order_id.id:
                order.status = "cancelled"
                order.updated_at = _now_iso()
        return CancellationAcknowledgement(accepted=True, broker_order_id=order_id)

    def positions(self, account_id: str) -> BrokerPositionSnapshot:
        self.snapshot_reads["positions"] += 1
        if self.fail_snapshots:
            raise ConnectionError("golden broker positions unavailable")
        net: dict[str, int] = {}
        for order in self.orders.values():
            if order.filled <= 0:
                continue
            signed = order.filled if order.side == "BUY" else -order.filled
            net[order.instrument_id] = net.get(order.instrument_id, 0) + signed
        positions = [
            BrokerPosition(
                instrument_id=instrument_id,
                side="LONG" if qty > 0 else "SHORT",
                quantity=abs(qty),
            )
            for instrument_id, qty in net.items()
            if qty
        ]
        if self.extra_positions is not None:
            instrument_id, qty = self.extra_positions
            positions.append(
                BrokerPosition(instrument_id=instrument_id, side="LONG", quantity=qty)
            )
        return BrokerPositionSnapshot(
            account_id=account_id, positions=positions, timestamp=self._stamp()
        )

    def holdings(self, account_id: str) -> BrokerBalanceSnapshot:
        self.snapshot_reads["holdings"] += 1
        if self.fail_snapshots:
            raise ConnectionError("golden broker holdings unavailable")
        cash = self.starting_cash
        for order in self.orders.values():
            if order.filled <= 0:
                continue
            notional = Decimal(order.price) * order.filled
            cash += -notional if order.side == "BUY" else notional
        money = Money(str(cash), "USD")
        return BrokerBalanceSnapshot(
            account_id=account_id,
            currency="USD",
            cash=money,
            portfolio_value=money,
            buying_power=money,
            equity=money,
            timestamp=self._stamp(),
        )


class Harness:
    """Ephemeral signing material, synthetic package, and real engines per test."""

    def __init__(self, tmp_path: Path, monkeypatch):
        self.tmp_path = Path(tmp_path)
        self.monkeypatch = monkeypatch
        self.exec_priv = ed25519.Ed25519PrivateKey.generate()
        self.rev_priv = ed25519.Ed25519PrivateKey.generate()
        self.exec_pubkey = self.exec_priv.public_key().public_bytes_raw().hex()
        self.rev_pubkey = self.rev_priv.public_key().public_bytes_raw().hex()
        # The engine reads this in __init__, so it must be set before construction.
        monkeypatch.setenv("TITAN_EXEC_PUBKEY", self.exec_pubkey)
        self.engines: list[PaperTradingEngine] = []
        self._seq = 0
        self.package_digest = self._write_synthetic_package()
        self.revocation_path = self.write_revocation_bundle()

    def tag(self) -> str:
        self._seq += 1
        return f"{self._seq:02d}"

    def _write_synthetic_package(self) -> str:
        root = self.tmp_path / "package"
        (root / "src").mkdir(parents=True, exist_ok=True)
        content = b"STRATEGY = 'synthetic golden-path fixture (not a strategy)'\n"
        (root / "src" / "rebalance.py").write_bytes(content)
        body = {
            "schema_version": 1,
            "strategy_id": STRATEGY_ID,
            "package_version": "golden-fixture-1",
            "files": [
                {"path": "src/rebalance.py", "sha256": hashlib.sha256(content).hexdigest()}
            ],
        }
        digest = hashlib.sha256(
            json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        self.package_root = root
        self.package_manifest_path = root / "manifest.json"
        self.package_manifest_path.write_text(
            json.dumps({**body, "package_digest": digest}), encoding="utf-8"
        )
        self.package_file = root / "src" / "rebalance.py"
        return digest

    def write_revocation_bundle(
        self,
        *,
        sequence: int = 1,
        revoked_nonces=(),
        revoked_content_digests=(),
        issued_in_seconds: float = -10.0,
        expires_in_seconds: float = 3600.0,
        path: Path | None = None,
    ) -> Path:
        bundle = create_signed_revocation_list(
            self.rev_priv,
            sequence=sequence,
            issued_at=_now_iso(issued_in_seconds),
            expires_at=_now_iso(expires_in_seconds),
            revoked_nonces=list(revoked_nonces),
            revoked_content_digests=list(revoked_content_digests),
        )
        if path is None:
            path = self.tmp_path / f"revocation-{sequence}-{self.tag()}.json"
        path.write_text(bundle.to_json(), encoding="utf-8")
        return path

    def alpaca_policy(self, broker: GoldenBroker) -> AlpacaComplianceGate:
        """Build the adapter+policy through the single canonical construction point."""
        adapter, feed, policy, resolved = build_execution_providers(
            broker="alpaca",
            data_provider="replay",
            adapter_factory=lambda _broker: broker,
        )
        assert adapter is broker, "the seam must hand the runner the injected adapter"
        assert feed is None, "replay data must not open a realtime feed"
        assert isinstance(policy, AlpacaComplianceGate)
        assert resolved.broker == "alpaca" and resolved.data_provider == "replay"
        return policy

    def engine(
        self,
        *,
        outcome: str = "accept_full",
        connected: bool = True,
        timeout_creates_order: bool = True,
        initialize: bool = True,
        state_path: str | None = None,
        max_age_seconds: float | None = MAX_AGE_SECONDS,
        require_revocation: bool = True,
        starting_cash: str = STARTING_CASH,
        account_id: str = ACCOUNT_ID,
        broker: GoldenBroker | None = None,
    ) -> PaperTradingEngine:
        if broker is None:
            broker = GoldenBroker(
                outcome=outcome,
                starting_cash=starting_cash,
                connected=connected,
                timeout_creates_order=timeout_creates_order,
            )
        # Exercise the canonical construction seam for every engine in the suite.
        self.alpaca_policy(broker)
        path = state_path or str(self.tmp_path / f"state-{self.tag()}.json")
        config = PaperConfig(
            risk_config=RiskConfig(
                list(SYMBOLS),
                Money("50000", "USD"),
                1000,
                5000,
                Money("150000", "USD"),
                0.10,
                Money("5000", "USD"),
                5000,
                100,
            ),
            reconciliation_config=ReconciliationConfig(),
            currency="USD",
            starting_capital=starting_cash,
            account_id=account_id,
            state_path=path,
            broker_truth_max_age_seconds=max_age_seconds,
            revocation_list_path=str(self.revocation_path) if require_revocation else None,
            revocation_public_key_hex=self.rev_pubkey if require_revocation else None,
            revocation_max_age_seconds=3600.0 if require_revocation else None,
            require_revocation_source=require_revocation,
        )
        engine = PaperTradingEngine(config, broker, feed_health=_healthy_feed())
        self.engines.append(engine)
        if initialize:
            initialize_fresh(engine)
        for symbol in SYMBOLS:
            engine.register_instrument(
                Instrument(
                    InstrumentId(symbol, "STOCK"),
                    "0.01",
                    1,
                    "1.0",
                    ContractType.Stock,
                    "USD",
                    2,
                )
            )
            engine.update_price(symbol, PRICE)
        if max_age_seconds is not None:
            engine.reconcile()
        return engine

    def reopen(
        self,
        state_path: str,
        *,
        outcome: str = "accept_full",
        broker: GoldenBroker | None = None,
    ) -> PaperTradingEngine:
        """Rebuild a session over the same durable store, as a process restart would.

        ``start()`` is the production recovery entry point: it loads the portfolio
        snapshot, replays certificate nonces, the revocation watermark, and order
        states, then resolves anything left non-terminal against broker truth.
        """
        engine = self.engine(
            outcome=outcome, state_path=state_path, initialize=False, broker=broker
        )
        engine.start(sync_from_broker=False)
        return engine

    def cycle_id(self, label: str, account_id: str = ACCOUNT_ID) -> str:
        return str(uuid.uuid5(uuid.NAMESPACE_URL, f"{account_id}:{STRATEGY_ID}:{label}"))

    def certificate(
        self,
        *,
        symbol: str = "AAPL",
        side: str = "BUY",
        account_id: str = ACCOUNT_ID,
        nonce: str | None = None,
        max_quantity: int = 1000,
        package_digest: str | None = None,
        strategy_id: str = STRATEGY_ID,
        signing_key=None,
    ):
        return create_signed_certificate(
            signing_key or self.exec_priv,
            strategy_id,
            "2099-01-01T00:00:00Z",
            content_digest=self.package_digest if package_digest is None else package_digest,
            parameters=execution_scope_parameters(
                instrument=symbol,
                side=side,
                max_quantity=max_quantity,
                account=account_id,
                order_types=["LIMIT"],
            ),
            nonce=nonce or f"nonce-{self.tag()}",
        )

    def intent(
        self,
        *,
        symbol: str = "AAPL",
        side: str = "BUY",
        quantity: int = QUANTITY,
        price: str = PRICE,
        account_id: str = ACCOUNT_ID,
        cert=None,
        certificate_ref: str | None = None,
        package_digest: str | None = None,
        strategy_id: str = STRATEGY_ID,
        market_data_timestamp: str | None = None,
    ) -> TradeIntent:
        if certificate_ref is None and cert is not None:
            certificate_ref = json.dumps(cert.__dict__)
        return TradeIntent(
            strategy_id,
            self.package_digest if package_digest is None else package_digest,
            account_id,
            symbol,
            side,
            str(quantity),
            "LIMIT",
            "DAY",
            "1.0",
            market_data_timestamp or _now_iso(),
            price=price,
            certificate_ref=certificate_ref,
        )


@pytest.fixture
def harness(tmp_path, monkeypatch):
    built = Harness(tmp_path, monkeypatch)
    yield built
    for engine in built.engines:
        try:
            engine.stop()
        except RuntimeError:
            pass  # already stopped inside the test -- nothing left to persist


def route(engine, policy, intent, *, cycle_id, symbol="AAPL", compliance_side="buy"):
    """Walk the canonical chain: compliance policy, then engine -> RiskGate -> adapter."""
    notional = Decimal(str(intent.price)) * int(str(intent.quantity))
    allowed, reason = policy.validate_entry(
        symbol,
        compliance_side,
        int(str(intent.quantity)),
        notional,
        Decimal(STARTING_CASH),
        is_etb=True if compliance_side == "short" else None,
    )
    assert allowed, f"fixture must clear compliance: {reason}"
    return engine.submit_intent(intent, correlation_id=cycle_id)


# --------------------------------------------------------------------------- #
# Isolation and governance anchors
# --------------------------------------------------------------------------- #


def test_provider_construction_needs_zero_credentials_and_returns_alpaca_policy(harness):
    """The canonical construction point runs with every APCA_* variable absent."""
    import os

    broker = GoldenBroker()
    policy = harness.alpaca_policy(broker)
    assert isinstance(policy, AlpacaComplianceGate)
    assert not [name for name in os.environ if name.startswith("APCA_")]


def test_canonical_package_digest_resolves_and_synthetic_package_verifies(harness):
    from titan.strategies.package_manifest import StrategyPackageManifest

    resolved = runner.resolve_daily_rebalance_package_digest()
    assert len(resolved) == 64
    assert all(char in "0123456789abcdef" for char in resolved)

    manifest = StrategyPackageManifest.load_verified(
        harness.package_manifest_path,
        repository_root=harness.package_root,
        expected_strategy_id=STRATEGY_ID,
    )
    assert manifest.package_digest == harness.package_digest
    harness.package_file.write_bytes(b"tampered after manifest creation\n")
    with pytest.raises(ValueError, match="(?i)file digest mismatch"):
        StrategyPackageManifest.load_verified(
            harness.package_manifest_path,
            repository_root=harness.package_root,
            expected_strategy_id=STRATEGY_ID,
        )


def test_release_gate_stays_hold_and_no_strategy_is_qualified():
    """Plumbing evidence must not be read as alpha: EQ-009 absorbs, nothing qualifies."""
    assert CAN_QUALIFY is False
    assert RELEASE_GATE == "HOLD"

    bundle = json.loads(
        Path("research/equities/results/EQ-009-evidence-bundle.json").read_text(
            encoding="utf-8"
        )
    )
    assert bundle["hypothesis_id"] == "EQ-009"
    assert bundle["factor_name"] == "point_in_time_pead_sue_42d"
    assert bundle["gates"]["verdict"] == "negative_result"
    assert bundle["gates"]["failure_mode"] == "mechanism_failure"
    assert len(bundle["manifest_digest"]) == 64

    # Importing the registrations module is what populates the registry.
    import titan.strategies.registrations  # noqa: F401

    registry = get_registry()
    registered = registry.list_ids()
    assert registered, "the registry should be populated by the import above"
    assert not [
        sid for sid in registered if registry.get(sid).qualified_variants
    ], "registrations stay gate-only: no strategy self-declares a qualified variant"


# --------------------------------------------------------------------------- #
# Outcome 1 -- accepted with an immediate full fill
# --------------------------------------------------------------------------- #


def test_outcome_1_full_fill_routes_books_ledger_and_persists_events(harness):
    engine = harness.engine(outcome="accept_full")
    policy = harness.alpaca_policy(engine.adapter)
    cycle_id = harness.cycle_id("day-1")
    nonce = "nonce-fill-1"
    cert = harness.certificate(nonce=nonce)
    before_unknown = orders_unknown.value

    result = route(
        engine, policy, harness.intent(cert=cert), cycle_id=cycle_id
    )

    assert result.accepted is True
    assert result.ambiguous is False
    assert result.rejection_reason is None
    assert result.broker_order_id.id == "golden-1"
    assert len(result.fills) == 1
    assert str(result.fills[0].quantity) == str(QUANTITY)
    assert str(result.fills[0].price) == PRICE

    assert len(engine.adapter.placements) == 1
    approved = engine.adapter.placements[0]
    assert approved.client_order_id.startswith("tit-paper-")
    assert len(approved.client_order_id) <= 48
    assert engine.order_states[approved.client_order_id].current is OrderState.Filled
    assert _quantity(engine, "AAPL") == QUANTITY
    assert _cash(engine) == Decimal(STARTING_CASH) - Decimal(PRICE) * QUANTITY
    assert engine.risk_gate.kill_switch.blocks_routing() is False
    assert engine.risk_gate.trading_state is TradingState.Active
    assert orders_unknown.value == before_unknown

    coid = approved.client_order_id
    submitted = _payloads(engine, "OrderSubmitted")
    assert [row["client_order_id"] for row in submitted] == [coid]
    assert submitted[0]["certificate_nonce"] == nonce
    assert _payloads(engine, "OrderFilled")[0]["filled_quantity"] == QUANTITY
    assert [
        row["to_state"]
        for row in _payloads(engine, "OrderTransition")
        if row["order_id"] == coid
    ] == ["Validated", "Submitted", "Acknowledged", "Filled"]
    assert _payloads(engine, "OrderAcknowledged")[0]["broker_order_id"] == "golden-1"


def test_outcome_1_client_order_id_is_deterministic_from_the_cycle_key(harness):
    engine = harness.engine(outcome="accept_full")
    policy = harness.alpaca_policy(engine.adapter)
    cycle_id = harness.cycle_id("day-determinism")

    first = route(engine, policy, harness.intent(cert=harness.certificate()), cycle_id=cycle_id)
    assert first.accepted is True
    observed = engine.adapter.placements[0].client_order_id
    assert observed == _expected_coid(cycle_id, STRATEGY_ID, ACCOUNT_ID, "AAPL", "BUY")

    # A second engine on the same cycle key derives the identical key.
    other = harness.engine(outcome="accept_full")
    other_policy = harness.alpaca_policy(other.adapter)
    route(other, other_policy, harness.intent(cert=harness.certificate()), cycle_id=cycle_id)
    assert other.adapter.placements[0].client_order_id == observed


# --------------------------------------------------------------------------- #
# Outcome 2 -- broker rejection
# --------------------------------------------------------------------------- #


def test_outcome_2_broker_rejection_leaves_ledger_and_cash_untouched(harness):
    engine = harness.engine(outcome="reject")
    policy = harness.alpaca_policy(engine.adapter)
    cycle_id = harness.cycle_id("day-reject")

    result = route(engine, policy, harness.intent(cert=harness.certificate()), cycle_id=cycle_id)

    assert result.accepted is False
    assert result.ambiguous is False
    assert result.rejection_reason == "market_closed"
    assert result.fills == []
    assert len(engine.adapter.placements) == 1
    coid = engine.adapter.placements[0].client_order_id
    assert engine.order_states[coid].current is OrderState.Rejected
    assert _quantity(engine, "AAPL") == 0
    assert _cash(engine) == Decimal(STARTING_CASH)
    assert _payloads(engine, "OrderFilled") == []
    assert _payloads(engine, "PositionOpened") == []
    # The submission intent is durable even though the broker said no.
    assert [row["client_order_id"] for row in _payloads(engine, "OrderSubmitted")] == [coid]
    assert engine.risk_gate.kill_switch.blocks_routing() is False


# --------------------------------------------------------------------------- #
# Outcome 3 -- partial fill that completes on polling
# --------------------------------------------------------------------------- #


def test_outcome_3_partial_then_full_completes_through_poll_fills(harness):
    engine = harness.engine(outcome="partial_then_full")
    policy = harness.alpaca_policy(engine.adapter)
    cycle_id = harness.cycle_id("day-partial")

    result = route(engine, policy, harness.intent(cert=harness.certificate()), cycle_id=cycle_id)
    assert result.accepted is True
    assert result.fills == [], "a working acknowledgement books nothing"
    coid = engine.adapter.placements[0].client_order_id
    assert engine.order_states[coid].current is OrderState.Acknowledged
    assert _quantity(engine, "AAPL") == 0

    engine.poll_fills()
    assert engine.order_states[coid].current is OrderState.PartiallyFilled
    assert _quantity(engine, "AAPL") == QUANTITY // 2
    assert _cash(engine) == Decimal(STARTING_CASH) - Decimal(PRICE) * (QUANTITY // 2)
    assert [row["filled_quantity"] for row in _payloads(engine, "OrderPartiallyFilled")] == [
        QUANTITY // 2
    ]

    engine.poll_fills()
    assert engine.order_states[coid].current is OrderState.Filled
    assert _quantity(engine, "AAPL") == QUANTITY
    assert _cash(engine) == Decimal(STARTING_CASH) - Decimal(PRICE) * QUANTITY
    # Cumulative broker truth yields exactly two booked deltas, never a double count.
    assert [row["filled_quantity"] for row in _payloads(engine, "OrderFilled")] == [
        QUANTITY - QUANTITY // 2
    ]
    assert len(engine.adapter.placements) == 1
    assert engine.adapter.tick(coid) is not None  # broker still reports the fill


# --------------------------------------------------------------------------- #
# Outcome 4 -- disconnected adapter
# --------------------------------------------------------------------------- #


def test_outcome_4_disconnect_blocks_routing_before_the_adapter(harness):
    engine = harness.engine(outcome="accept_full", connected=False)
    policy = harness.alpaca_policy(engine.adapter)
    cycle_id = harness.cycle_id("day-disconnect")

    assert engine.risk_gate.kill_switch.blocks_routing() is False
    result = route(
        engine, policy, harness.intent(cert=harness.certificate()), cycle_id=cycle_id
    )

    assert result.accepted is False
    assert "Adapter unhealthy" in result.rejection_reason
    assert engine.adapter.placements == [], "a down adapter must never be called"
    assert engine.risk_gate.kill_switch.blocks_routing() is True
    assert _quantity(engine, "AAPL") == 0
    assert _payloads(engine, "OrderSubmitted") == []

    # Reconnecting alone does not resume routing: the gate needs an authorization.
    engine.adapter.reconnect()
    engine._health_cache = None
    with pytest.raises(RuntimeError, match="(?i)cannot release kill switch"):
        engine.release_kill_switch(None)
    assert engine.risk_gate.kill_switch.blocks_routing() is True
    assert engine.adapter.placements == []


def test_outcome_4_reconnect_and_authorized_release_resume_routing(harness):
    engine = harness.engine(outcome="accept_full", connected=False)
    policy = harness.alpaca_policy(engine.adapter)
    cycle_id = harness.cycle_id("day-resume")

    blocked = route(engine, policy, harness.intent(cert=harness.certificate()), cycle_id=cycle_id)
    assert blocked.accepted is False

    engine.adapter.reconnect()
    engine._health_cache = None
    correlation = engine._kill_correlation
    assert correlation and correlation.startswith("ks-")

    unauthorized = ReleaseAuthorization(
        correlation_id="some-other-incident",
        assessment="docs/runbooks/incident.md",
        remediation="adapter reconnect",
        approvers=[ReleaseApproval("alice", _now_iso()), ReleaseApproval("bob", _now_iso())],
        issued_at=_now_iso(),
        expiry=_now_iso(900),
        nonce=new_nonce("wrong-correlation"),
    )
    with pytest.raises(RuntimeError, match="(?i)cannot release kill switch"):
        engine.release_kill_switch(unauthorized)
    assert engine.risk_gate.kill_switch.blocks_routing() is True

    authorized = ReleaseAuthorization(
        correlation_id=correlation,
        assessment="docs/runbooks/incident.md",
        remediation="adapter reconnect and reconcile",
        approvers=[ReleaseApproval("alice", _now_iso()), ReleaseApproval("bob", _now_iso())],
        issued_at=_now_iso(),
        expiry=_now_iso(900),
        nonce=new_nonce("resume"),
    )
    engine.release_kill_switch(authorized)
    assert engine.risk_gate.kill_switch.blocks_routing() is False

    resumed = route(engine, policy, harness.intent(cert=harness.certificate()), cycle_id=cycle_id)
    assert resumed.accepted is True
    assert len(engine.adapter.placements) == 1


# --------------------------------------------------------------------------- #
# Outcome 5 -- duplicate submission
# --------------------------------------------------------------------------- #


def test_outcome_5_duplicate_submission_deduplicates_without_second_place_order(harness):
    engine = harness.engine(outcome="accept_full")
    policy = harness.alpaca_policy(engine.adapter)
    cycle_id = harness.cycle_id("day-dup")
    intent = harness.intent(cert=harness.certificate(nonce="nonce-dup-a"))

    first = route(engine, policy, intent, cycle_id=cycle_id)
    assert first.accepted is True
    assert len(engine.adapter.placements) == 1

    # A fresh nonce isolates idempotency from certificate replay: the dedup branch
    # is what must stop the second placement.
    repeat = harness.intent(cert=harness.certificate(nonce="nonce-dup-b"))
    second = route(engine, policy, repeat, cycle_id=cycle_id)

    assert second.accepted is True
    assert second.fills == [], "a deduplicated order must not re-book its fill"
    assert second.broker_order_id.id == "golden-1"
    assert len(engine.adapter.placements) == 1, "zero second place_order"
    assert _quantity(engine, "AAPL") == QUANTITY
    assert _cash(engine) == Decimal(STARTING_CASH) - Decimal(PRICE) * QUANTITY
    assert len(_payloads(engine, "OrderSubmitted")) == 1


def test_outcome_5_conflicting_payload_for_same_key_is_durably_rejected(harness):
    engine = harness.engine(outcome="accept_full")
    policy = harness.alpaca_policy(engine.adapter)
    cycle_id = harness.cycle_id("day-conflict")

    first = route(
        engine,
        policy,
        harness.intent(quantity=QUANTITY, cert=harness.certificate(nonce="nonce-conf-a")),
        cycle_id=cycle_id,
    )
    assert first.accepted is True
    coid = engine.adapter.placements[0].client_order_id

    conflicting = harness.intent(
        quantity=QUANTITY + 5, cert=harness.certificate(nonce="nonce-conf-b")
    )
    result = route(engine, policy, conflicting, cycle_id=cycle_id)

    assert result.accepted is False
    assert result.ambiguous is False
    assert "Idempotency conflict" in result.rejection_reason
    assert engine.adapter.placements[0].client_order_id == coid
    assert len(engine.adapter.placements) == 1, "conflict must not reach the broker"
    assert _quantity(engine, "AAPL") == QUANTITY
    conflicts = [
        row
        for row in _payloads(engine, "OrderIdempotencyConflict")
        if row.get("client_order_id") == coid
    ]
    assert conflicts, "the conflict must be recorded durably"


# --------------------------------------------------------------------------- #
# Outcome 6 -- timeout with an UNKNOWN broker outcome
# --------------------------------------------------------------------------- #


def test_outcome_6_timeout_parks_unknown_halts_and_resolves_from_broker_truth(harness):
    engine = harness.engine(outcome="timeout", timeout_creates_order=True)
    policy = harness.alpaca_policy(engine.adapter)
    cycle_id = harness.cycle_id("day-timeout")
    before_unknown = orders_unknown.value

    result = route(engine, policy, harness.intent(cert=harness.certificate()), cycle_id=cycle_id)

    assert result.accepted is False
    assert result.ambiguous is True
    assert "UNKNOWN" in result.rejection_reason
    assert len(engine.adapter.placements) == 1
    coid = engine.adapter.placements[0].client_order_id
    # Broker truth says the order exists, so it is adopted and resolved -- not
    # declared rejected and never resent.
    assert engine.order_states[coid].current is OrderState.Acknowledged
    assert orders_unknown.value == before_unknown + 1
    assert engine.adapter.queries == [coid]
    reasons = [
        row["reason"]
        for row in _payloads(engine, "OrderTransition")
        if row["order_id"] == coid
    ]
    assert any(
        reason.startswith("broker_error_unknown_outcome") for reason in reasons
    ), reasons
    assert "broker_outcome_resolved" in reasons

    # Routing stays halted until an operator releases. The same idempotency key is
    # answered from durable state (never resent), and any other proposal in the
    # halted session is blocked before it reaches the adapter.
    assert engine.risk_gate.kill_switch.blocks_routing() is True
    same_key = route(
        engine,
        policy,
        harness.intent(cert=harness.certificate(nonce="nonce-after-timeout")),
        cycle_id=cycle_id,
    )
    assert same_key.accepted is True, "a resolved key replays durable state"
    assert same_key.broker_order_id is None
    assert len(engine.adapter.placements) == 1, "the resolved order is never resent"

    blocked = route(
        engine,
        policy,
        harness.intent(
            symbol="MSFT",
            cert=harness.certificate(
                symbol="MSFT", nonce="nonce-other-after-timeout"
            ),
        ),
        cycle_id=cycle_id,
        symbol="MSFT",
    )
    assert blocked.accepted is False
    assert "Kill switch" in blocked.rejection_reason
    assert len(engine.adapter.placements) == 1

    engine.poll_fills()
    assert engine.order_states[coid].current is OrderState.Acknowledged
    assert len(engine.adapter.placements) == 1


def test_outcome_6_timeout_with_no_broker_record_stays_unknown(harness):
    engine = harness.engine(outcome="timeout", timeout_creates_order=False)
    policy = harness.alpaca_policy(engine.adapter)
    cycle_id = harness.cycle_id("day-timeout-missing")

    result = route(engine, policy, harness.intent(cert=harness.certificate()), cycle_id=cycle_id)
    assert result.accepted is False and result.ambiguous is True
    coid = engine.adapter.placements[0].client_order_id
    assert engine.order_states[coid].current is OrderState.Unknown
    assert engine.risk_gate.kill_switch.blocks_routing() is True
    assert _quantity(engine, "AAPL") == 0

    engine.poll_fills()
    assert engine.order_states[coid].current is OrderState.Unknown
    assert len(engine.adapter.placements) == 1, "an unresolved order is never resent"

    # Late broker truth arriving on a later poll resolves the parked order.
    engine.adapter.orders[coid] = _FakeOrder(
        coid, "AAPL", "BUY", QUANTITY, PRICE, "golden-late"
    )
    engine.adapter.orders[coid].status = "accepted"
    engine.poll_fills()
    assert engine.order_states[coid].current is OrderState.Acknowledged
    assert len(engine.adapter.placements) == 1


# --------------------------------------------------------------------------- #
# Outcome 7 -- externally cancelled order
# --------------------------------------------------------------------------- #


def test_outcome_7_external_cancel_is_discovered_without_phantom_fill(harness):
    engine = harness.engine(outcome="never_fill")
    policy = harness.alpaca_policy(engine.adapter)
    cycle_id = harness.cycle_id("day-cancel")

    result = route(engine, policy, harness.intent(cert=harness.certificate()), cycle_id=cycle_id)
    assert result.accepted is True
    coid = engine.adapter.placements[0].client_order_id
    assert engine.order_states[coid].current is OrderState.Acknowledged

    engine.adapter.cancel_externally(coid, filled=0)
    engine.poll_fills()

    assert engine.order_states[coid].current is OrderState.Cancelled
    assert _quantity(engine, "AAPL") == 0
    assert _cash(engine) == Decimal(STARTING_CASH)
    assert _payloads(engine, "OrderFilled") == []
    assert _payloads(engine, "PositionOpened") == []
    final = [
        row["to_state"]
        for row in _payloads(engine, "OrderTransition")
        if row["order_id"] == coid
    ]
    assert final[-1] == "Cancelled"

    # Cancelled is terminal: a later cycle resubmits under a new key, and the
    # cancelled order itself is never resent or re-polled into a fill.
    engine.poll_fills()
    assert len(engine.adapter.placements) == 1
    assert engine.order_states[coid].current is OrderState.Cancelled


def test_outcome_7_external_cancel_preserves_the_partial_fill(harness):
    engine = harness.engine(outcome="partial_then_full")
    policy = harness.alpaca_policy(engine.adapter)
    cycle_id = harness.cycle_id("day-cancel-partial")

    route(engine, policy, harness.intent(cert=harness.certificate()), cycle_id=cycle_id)
    coid = engine.adapter.placements[0].client_order_id
    engine.poll_fills()
    assert engine.order_states[coid].current is OrderState.PartiallyFilled
    filled = QUANTITY // 2
    assert _quantity(engine, "AAPL") == filled

    engine.adapter.cancel_externally(coid, filled=filled)
    engine.poll_fills()

    assert engine.order_states[coid].current is OrderState.Cancelled
    assert _quantity(engine, "AAPL") == filled, "a cancel must not erase a real fill"
    assert _cash(engine) == Decimal(STARTING_CASH) - Decimal(PRICE) * filled
    assert _payloads(engine, "OrderFilled") == []


# --------------------------------------------------------------------------- #
# Restart recovery and fail-closed startup
# --------------------------------------------------------------------------- #


def test_restart_recovers_orders_ledger_and_single_use_certificate_nonces(harness):
    engine = harness.engine(outcome="accept_full")
    policy = harness.alpaca_policy(engine.adapter)
    cycle_id = harness.cycle_id("day-restart")
    nonce = "nonce-restart-1"

    result = route(
        engine, policy, harness.intent(cert=harness.certificate(nonce=nonce)), cycle_id=cycle_id
    )
    assert result.accepted is True
    coid = engine.adapter.placements[0].client_order_id
    state_path = engine.config.state_path
    engine.stop()

    restarted = harness.reopen(state_path, outcome="accept_full")
    assert restarted.order_states[coid].current is OrderState.Filled
    assert _quantity(restarted, "AAPL") == QUANTITY
    assert _cash(restarted) == Decimal(STARTING_CASH) - Decimal(PRICE) * QUANTITY
    assert restarted.risk_gate.kill_switch.blocks_routing() is False
    assert nonce in restarted._seen_cert_nonces
    assert restarted._revocation_high_water_seq >= 1

    # The consumed nonce stays consumed across the restart: replay cannot route.
    with pytest.raises(ValueError, match="(?i)nonce"):
        route(
            restarted,
            harness.alpaca_policy(restarted.adapter),
            harness.intent(cert=harness.certificate(nonce=nonce)),
            cycle_id=harness.cycle_id("day-replay"),
        )
    assert len(restarted.adapter.placements) == 0, "replay must not reach the broker"
    assert _quantity(restarted, "AAPL") == QUANTITY


def test_unarmed_engine_fail_closes_with_zero_routing(harness):
    """A durable store nobody initialized is Halted; the session must be armed."""
    engine = harness.engine(outcome="accept_full", initialize=False)
    assert engine._session is None
    assert engine.risk_gate.kill_switch.blocks_routing() is True

    result = route(engine, harness.alpaca_policy(engine.adapter), harness.intent(
        cert=harness.certificate()
    ), cycle_id=harness.cycle_id("day-unarmed"))

    assert result.accepted is False
    assert "Kill switch" in result.rejection_reason
    assert engine.adapter.placements == []
    assert _payloads(engine, "OrderSubmitted") == []


def test_malformed_certificate_nonce_event_halts_engine_on_restart(harness):
    engine = harness.engine(outcome="accept_full")
    state_path = engine.config.state_path
    engine._event_store.append(
        EventEnvelope(
            "OrderSubmitted",
            "Execution",
            "coid-corrupt",
            "titan_python",
            json.dumps({"client_order_id": "coid-corrupt", "certificate_nonce": 4242}),
        )
    )
    engine.stop()

    restarted = harness.reopen(state_path, outcome="accept_full")
    assert restarted.risk_gate.kill_switch.blocks_routing() is True

    result = route(
        restarted,
        harness.alpaca_policy(restarted.adapter),
        harness.intent(cert=harness.certificate()),
        cycle_id=harness.cycle_id("day-corrupt"),
    )
    assert result.accepted is False
    assert restarted.adapter.placements == []
    triggers = _payloads(restarted, "KillSwitchTriggered")
    assert any(
        row["reason"] == "certificate_nonce_replay_failed" for row in triggers
    ), "the halt cause must be recorded durably"


def test_unreadable_event_store_fail_closes_with_zero_routing(tmp_path, monkeypatch):
    """An engine over an unreadable store cannot rebuild a tradeable session."""
    harness = Harness(tmp_path, monkeypatch)
    engine = harness.engine(outcome="accept_full")
    state_path = Path(engine.config.state_path)
    event_db = state_path.with_suffix(".db")
    engine.stop()
    assert event_db.is_file()
    event_db.write_bytes(b"titan: this is not an event store")

    broker = GoldenBroker(outcome="accept_full")
    try:
        rebuilt = harness.engine(
            state_path=str(state_path),
            initialize=False,
            max_age_seconds=None,
            broker=broker,
        )
    except Exception:
        assert broker.placements == []
        assert broker.snapshot_reads == {"positions": 0, "holdings": 0}
        return
    assert rebuilt.risk_gate.kill_switch.blocks_routing() is True
    result = rebuilt.submit_intent(
        harness.intent(cert=harness.certificate()),
        correlation_id=harness.cycle_id("unreadable"),
    )
    assert result.accepted is False
    assert broker.placements == []


# --------------------------------------------------------------------------- #
# Reconciliation drift
# --------------------------------------------------------------------------- #


def test_critical_drift_halts_routing_and_preserves_durable_state(harness):
    engine = harness.engine(outcome="accept_full")
    policy = harness.alpaca_policy(engine.adapter)
    cycle_id = harness.cycle_id("day-drift")

    first = route(engine, policy, harness.intent(cert=harness.certificate()), cycle_id=cycle_id)
    assert first.accepted is True
    coid = engine.adapter.placements[0].client_order_id
    placed_before = len(engine.adapter.placements)

    engine.adapter.inject_drift("TSLA", 500)
    result = engine.reconcile()

    assert result.severity is ReconciliationDriftSeverity.Critical
    assert engine.risk_gate.kill_switch.blocks_routing() is True
    triggers = _payloads(engine, "KillSwitchTriggered")
    assert any(
        row["reason"] == "release_re_trigger_causal_condition" for row in triggers
    )

    blocked = route(
        engine,
        policy,
        harness.intent(symbol="MSFT", cert=harness.certificate(symbol="MSFT")),
        cycle_id=harness.cycle_id("day-after-drift"),
        symbol="MSFT",
    )
    assert blocked.accepted is False
    assert "Kill switch" in blocked.rejection_reason
    assert len(engine.adapter.placements) == placed_before, "no routing after critical drift"
    assert engine.order_states[coid].current is OrderState.Filled, "ledger kept"

    state_json = Path(engine.config.state_path)
    event_db = state_json.with_suffix(".db")
    assert state_json.is_file() and state_json.stat().st_size > 0
    assert event_db.is_file() and event_db.stat().st_size > 0
    assert engine.adapter.orders[coid].filled == QUANTITY, "broker snapshot untouched"
    assert engine.adapter.snapshot_reads["positions"] >= 2

    restarted = harness.reopen(
        str(state_json), outcome="accept_full", broker=engine.adapter
    )
    assert restarted.risk_gate.kill_switch.blocks_routing() is True
    assert _quantity(restarted, "AAPL") == QUANTITY
    restarted.stop()
    harness.engines.remove(restarted)


# --------------------------------------------------------------------------- #
# Certificate, revocation, freshness, PIT provenance
# --------------------------------------------------------------------------- #


def test_missing_certificate_blocks_before_any_routing(harness):
    engine = harness.engine(outcome="accept_full")
    with pytest.raises(ValueError, match="(?i)missing execution certificate"):
        engine.submit_intent(harness.intent(), correlation_id=harness.cycle_id("no-cert"))
    assert engine.adapter.placements == []
    assert _payloads(engine, "OrderSubmitted") == []
    reasons = [row["reason_code"] for row in _payloads(engine, "CertificateRejected")]
    assert "CERTIFICATE_MISSING" in reasons


def test_certificate_from_untrusted_key_is_rejected(harness):
    engine = harness.engine(outcome="accept_full")
    stranger = ed25519.Ed25519PrivateKey.generate()
    cert = harness.certificate(signing_key=stranger, nonce="nonce-stranger")
    with pytest.raises(ValueError, match="(?i)certificate verification failed"):
        engine.submit_intent(
            harness.intent(cert=cert), correlation_id=harness.cycle_id("bad-key")
        )
    assert engine.adapter.placements == []
    assert _payloads(engine, "OrderSubmitted") == []


def test_certificate_provenance_mismatch_is_rejected(harness):
    engine = harness.engine(outcome="accept_full")
    cert = harness.certificate(package_digest=hashlib.sha256(b"other-package").hexdigest())
    with pytest.raises(ValueError, match="(?i)package digest is missing, invalid, or mismatched"):
        engine.submit_intent(
            harness.intent(cert=cert), correlation_id=harness.cycle_id("bad-prov")
        )
    assert engine.adapter.placements == []
    reasons = [row["reason_code"] for row in _payloads(engine, "CertificateRejected")]
    assert "CERTIFICATE_PROVENANCE_MISMATCH" in reasons


@pytest.mark.parametrize(
    "field,value,expected",
    [
        ("instrument", "MSFT", "CERTIFICATE_INSTRUMENT_MISMATCH"),
        ("account", "other-account", "CERTIFICATE_ACCOUNT_MISMATCH"),
        ("max_quantity", 1, "CERTIFICATE_QUANTITY_EXCEEDED"),
        ("strategy_id", "another-strategy", "CERTIFICATE_STRATEGY_MISMATCH"),
    ],
)
def test_certificate_scope_mismatch_is_rejected(harness, field, value, expected):
    engine = harness.engine(outcome="accept_full")
    kwargs = {"strategy_id": value} if field == "strategy_id" else {}
    scope_kwargs = {"symbol": "AAPL", "account_id": ACCOUNT_ID, "max_quantity": 1000}
    if field == "instrument":
        scope_kwargs["symbol"] = value
    elif field == "account":
        scope_kwargs["account_id"] = value
    elif field == "max_quantity":
        scope_kwargs["max_quantity"] = value
    cert = harness.certificate(nonce=f"nonce-scope-{field}", **scope_kwargs, **kwargs)
    with pytest.raises(ValueError):
        engine.submit_intent(
            harness.intent(cert=cert), correlation_id=harness.cycle_id(f"scope-{field}")
        )
    assert engine.adapter.placements == []
    assert _payloads(engine, "OrderSubmitted") == []
    reasons = [row["reason_code"] for row in _payloads(engine, "CertificateRejected")]
    assert expected in reasons


def test_certificate_nonce_is_single_use_within_a_session(harness):
    engine = harness.engine(outcome="accept_full")
    policy = harness.alpaca_policy(engine.adapter)
    cert = harness.certificate(nonce="nonce-once")

    first = route(
        engine, policy, harness.intent(cert=cert), cycle_id=harness.cycle_id("nonce-a")
    )
    assert first.accepted is True
    assert len(engine.adapter.placements) == 1

    with pytest.raises(ValueError, match="(?i)nonce"):
        engine.submit_intent(
            harness.intent(cert=cert), correlation_id=harness.cycle_id("nonce-b")
        )
    assert len(engine.adapter.placements) == 1, "a replayed nonce never re-routes"


def test_revoked_certificate_nonce_is_rejected(harness):
    nonce = "nonce-to-revoke"
    harness.revocation_path = harness.write_revocation_bundle(
        sequence=2, revoked_nonces=[nonce]
    )
    engine = harness.engine(outcome="accept_full")
    cert = harness.certificate(nonce=nonce)
    with pytest.raises(CertificateRevocationError) as excinfo:
        engine.submit_intent(
            harness.intent(cert=cert), correlation_id=harness.cycle_id("revoked")
        )
    assert excinfo.value.reason_code == "CERTIFICATE_REVOKED"
    assert engine.adapter.placements == []
    assert _payloads(engine, "OrderSubmitted") == []


def test_stale_revocation_source_blocks_validation(harness):
    harness.revocation_path = harness.write_revocation_bundle(
        sequence=3, issued_in_seconds=-7200.0, expires_in_seconds=-60.0
    )
    engine = harness.engine(outcome="accept_full")
    with pytest.raises(CertificateRevocationError) as excinfo:
        engine.submit_intent(
            harness.intent(cert=harness.certificate()),
            correlation_id=harness.cycle_id("stale-revocation"),
        )
    assert excinfo.value.reason_code in {
        "CERTIFICATE_REVOCATION_STALE",
        "CERTIFICATE_REVOCATION_INVALID",
    }
    assert engine.adapter.placements == []


def test_older_revocation_sequence_cannot_roll_back_the_watermark(harness):
    """A stale published bundle may never lower the persisted high-water mark."""
    harness.revocation_path = harness.write_revocation_bundle(sequence=5)
    engine = harness.engine(outcome="accept_full")
    policy = harness.alpaca_policy(engine.adapter)
    assert engine._revocation_high_water_seq == 0

    first = route(
        engine,
        policy,
        harness.intent(cert=harness.certificate(nonce="nonce-watermark-5")),
        cycle_id=harness.cycle_id("watermark-5"),
    )
    assert first.accepted is True
    assert engine._revocation_high_water_seq == 5
    assert [
        row["sequence"] for row in _payloads(engine, "RevocationWatermarkUpdated")
    ] == [5], "the watermark advance is durable"

    # Rotate an OLDER bundle onto the same path, as a rollback attempt would.
    harness.write_revocation_bundle(sequence=1, path=harness.revocation_path)
    with pytest.raises(CertificateRevocationError) as excinfo:
        engine.submit_intent(
            harness.intent(cert=harness.certificate(nonce="nonce-watermark-1")),
            correlation_id=harness.cycle_id("rollback"),
        )
    assert excinfo.value.reason_code == "CERTIFICATE_REVOCATION_ROLLBACK"
    assert engine._revocation_high_water_seq == 5, "the watermark never regresses"
    assert len(engine.adapter.placements) == 1, "the rollback attempt routes nothing"


def test_stale_broker_truth_blocks_submission(harness):
    engine = harness.engine(outcome="accept_full")
    policy = harness.alpaca_policy(engine.adapter)
    # Age the snapshots, then let the engine observe them: the gate judges the age
    # of the stored observation, so reconciliation is what makes it stale.
    engine.adapter.age_snapshots(MAX_AGE_SECONDS * 4)
    engine.reconcile()
    assert "positions_snapshot_stale" in engine.broker_truth_freshness().reason_codes

    result = route(engine, policy, harness.intent(cert=harness.certificate()),
                   cycle_id=harness.cycle_id("stale-truth"))

    assert result.accepted is False
    assert "Broker truth freshness gate" in result.rejection_reason
    assert "positions_snapshot_stale" in result.rejection_reason
    assert engine.adapter.placements == []
    assert _payloads(engine, "OrderSubmitted") == []

    engine.adapter.age_snapshots(0.0)
    engine.reconcile()
    fresh = route(
        engine,
        policy,
        harness.intent(symbol="MSFT", cert=harness.certificate(symbol="MSFT")),
        cycle_id=harness.cycle_id("fresh-truth"),
        symbol="MSFT",
    )
    assert fresh.accepted is True
    assert len(engine.adapter.placements) == 1


def test_missing_broker_truth_snapshot_blocks_submission(harness):
    engine = harness.engine(outcome="accept_full")
    engine._broker_positions_verified = False
    result = engine.submit_intent(
        harness.intent(cert=harness.certificate()),
        correlation_id=harness.cycle_id("unverified"),
    )
    assert result.accepted is False
    assert "positions_snapshot_unverified" in result.rejection_reason
    assert engine.adapter.placements == []


def test_pit_provenance_failure_yields_zero_intents_and_zero_adapter_calls(harness):
    dates = pd.date_range("2024-01-02", periods=80, freq="B")
    rng = np.random.default_rng(7)
    prices = pd.DataFrame(
        100.0 * np.exp(np.cumsum(rng.normal(0.0004, 0.01, size=(80, len(SYMBOLS))), axis=0)),
        index=dates,
        columns=SYMBOLS,
    )
    events = pd.DataFrame(
        [
            {
                "symbol": symbol,
                "effective_trade_date": dates[3].strftime("%Y-%m-%d"),
                "sue_price_deflated": 0.05 - idx * 0.01,
            }
            for idx, symbol in enumerate(SYMBOLS)
        ]
    )
    events_path = harness.tmp_path / "pit_events.parquet"
    events.to_parquet(events_path)
    tampered_manifest = SimpleNamespaceManifest(
        universe=list(SYMBOLS),
        coverage_to=dates[-1].strftime("%Y-%m-%d"),
        checksums={events_path.name: "0" * 64},
    )

    engine = harness.engine(outcome="accept_full")
    broker = engine.adapter
    orchestrator = DailyRebalanceOrchestrator(
        engine=engine,
        account_id=ACCOUNT_ID,
        strategy_package_digest=harness.package_digest,
        certificate_refs=None,
        compliance_gate=harness.alpaca_policy(broker),
    )

    summary = orchestrator.execute_daily_cycle(
        prices_df=prices,
        current_positions={},
        current_prices={symbol: float(prices.iloc[-1][symbol]) for symbol in SYMBOLS},
        account_equity=float(STARTING_CASH),
        events_df=events,
        pit_manifest=tampered_manifest,
        pit_events_path=events_path,
        max_pit_stale_trading_days=5,
        reference_date=dates[-1].date(),
    )

    assert summary.compliance_approved is False
    assert summary.orders_authorized == 0
    assert summary.orders_dispatched == 0
    assert summary.planned_orders == ()
    assert any("PIT_DIGEST_MISMATCH" in reason for reason in summary.rejection_reasons)
    assert broker.placements == []
    assert _payloads(engine, "OrderSubmitted") == []


# --------------------------------------------------------------------------- #
# Runner level: dry-run isolation, fail-closed session, armed golden path
# --------------------------------------------------------------------------- #


@pytest.fixture
def prices_df() -> pd.DataFrame:
    dates = pd.date_range("2024-01-02", periods=120, freq="B")
    rng = np.random.default_rng(11)
    returns = rng.normal(0.0004, 0.012, size=(len(dates), len(SYMBOLS)))
    return pd.DataFrame(
        100.0 * np.exp(np.cumsum(returns, axis=0)), index=dates, columns=SYMBOLS
    )


class SimpleNamespaceManifest:
    """Minimal PIT manifest stand-in: only the fields the verifier reads."""

    def __init__(self, *, universe, coverage_to, checksums):
        self.universe = list(universe)
        self.coverage_to = coverage_to
        self.checksums = dict(checksums)

    @classmethod
    def load(cls, _path):
        return cls(universe=SYMBOLS, coverage_to="2024-06-01", checksums={})


@pytest.fixture
def prime_runner(monkeypatch, tmp_path, prices_df):
    """Patch only the runner's data loaders; credentials stay absent by design."""
    cache = tmp_path / "intraday_5m"
    cache.mkdir()
    event_date = prices_df.index[5].strftime("%Y-%m-%d")
    events = pd.DataFrame(
        [
            {
                "symbol": symbol,
                "effective_trade_date": event_date,
                "sue_price_deflated": 0.06 - idx * 0.012,
            }
            for idx, symbol in enumerate(SYMBOLS)
        ]
    )
    events_path = tmp_path / "us_sp50_earnings_events_v1.parquet"
    events.to_parquet(events_path)
    digest = hashlib.sha256(events_path.read_bytes()).hexdigest()

    class _Manifest:
        universe = list(SYMBOLS)
        coverage_to = prices_df.index[-1].strftime("%Y-%m-%d")
        checksums = {events_path.name: digest}

        @classmethod
        def load(cls, _path):
            return cls()

    monkeypatch.setattr(runner, "EquitiesUniverseManifest", _Manifest)
    monkeypatch.setattr(runner, "CACHE_DIR", cache)
    monkeypatch.setattr(runner, "EVENTS_PATH", events_path)
    monkeypatch.setattr(
        runner, "load_pit_earnings_events", lambda path: pd.read_parquet(path)
    )
    monkeypatch.setattr(
        runner,
        "build_equities_universe",
        lambda series_map, manifest: SimpleNamespace(prices=prices_df),
    )
    monkeypatch.setenv("TITAN_STATE_PATH", str(tmp_path / "runner_state.json"))
    monkeypatch.setenv("TITAN_ACCOUNT_ID", ACCOUNT_ID)
    monkeypatch.setenv("TITAN_BROKER_TRUTH_MAX_AGE_SECONDS", "30")
    monkeypatch.setenv("TITAN_MAX_GROSS_EXPOSURE_USD", "150000")
    return SimpleNamespace(
        state_path=tmp_path / "runner_state.json",
        events_path=events_path,
        prices=prices_df,
    )


def _prime_revocation(monkeypatch, tmp_path, *, sequence=1):
    from titan.research.promotion_certificate import create_signed_revocation_list

    private_key = ed25519.Ed25519PrivateKey.generate()
    bundle = create_signed_revocation_list(
        private_key,
        sequence=sequence,
        issued_at=_now_iso(-10),
        expires_at=_now_iso(3600),
    )
    path = tmp_path / f"runner-revocation-{sequence}.json"
    path.write_text(bundle.to_json(), encoding="utf-8")
    monkeypatch.setenv("TITAN_EXEC_REVOCATION_PATH", str(path))
    monkeypatch.setenv(
        "TITAN_EXEC_REVOCATION_PUBKEY", private_key.public_key().public_bytes_raw().hex()
    )
    monkeypatch.setenv("TITAN_EXEC_REVOCATION_MAX_AGE_SECONDS", "3600")
    return private_key


def test_dry_run_builds_zero_adapters_and_zero_engines(monkeypatch, tmp_path, prime_runner):
    """Even with certificates configured, dry-run must not touch the broker seam."""
    monkeypatch.setenv("TITAN_EXEC_CERT_REF", json.dumps({"strategy_id": STRATEGY_ID}))
    monkeypatch.setenv(
        "TITAN_EXEC_CERT_REFS", json.dumps({"AAPL|BUY": {"strategy_id": STRATEGY_ID}})
    )

    def _no_providers(**kwargs):
        raise AssertionError(f"dry run must not build providers, got {kwargs}")

    class _NoEngine:
        def __init__(self, *args, **kwargs):
            raise AssertionError("dry run must not construct a PaperTradingEngine")

    monkeypatch.setattr(runner, "build_execution_providers", _no_providers)
    monkeypatch.setattr(runner, "PaperTradingEngine", _NoEngine)

    def _forbidden_factory(_api_key, _secret_key):
        raise AssertionError("dry run must not build a broker adapter")

    summary = runner.run_live_paper_rebalance(dry_run=True, adapter_factory=_forbidden_factory)

    assert summary.orders_authorized == 0
    assert summary.orders_dispatched == 0
    assert summary.dispatched_orders == ()


def test_real_runner_unarmed_session_fails_closed_with_zero_credentials(prime_runner, monkeypatch):
    """The real runner refuses to route on an uninitialized store, keys or no keys."""
    _prime_revocation(monkeypatch, prime_runner.state_path.parent)
    broker = GoldenBroker(outcome="accept_full")
    with pytest.raises(RuntimeError, match="(?i)risk state is halted"):
        runner.run_live_paper_rebalance(
            dry_run=False, adapter_factory=lambda key, secret: broker
        )
    assert broker.placements == [], "an unarmed session never reaches place_order"
    assert broker.cancellations == []


def test_real_runner_armed_golden_path_dispatches_every_proposal_to_fake_broker(
    prime_runner, monkeypatch, tmp_path
):
    """Full runner chain: real orchestrator + real engine + fake broker, zero keys."""
    exec_priv = ed25519.Ed25519PrivateKey.generate()
    monkeypatch.setenv(
        "TITAN_EXEC_PUBKEY", exec_priv.public_key().public_bytes_raw().hex()
    )
    _prime_revocation(monkeypatch, tmp_path)
    package_digest = runner.resolve_daily_rebalance_package_digest()
    state_path = str(prime_runner.state_path)

    init_broker = GoldenBroker(outcome="accept_full", starting_cash="120000")
    init_engine = PaperTradingEngine(
        PaperConfig(
            risk_config=RiskConfig(
                list(SYMBOLS),
                Money("50000", "USD"),
                1000,
                5000,
                Money("150000", "USD"),
                0.10,
                Money("5000", "USD"),
                5000,
                100,
            ),
            reconciliation_config=ReconciliationConfig(),
            currency="USD",
            starting_capital="120000",
            account_id=ACCOUNT_ID,
            state_path=state_path,
            broker_truth_max_age_seconds=MAX_AGE_SECONDS,
        ),
        init_broker,
    )
    initialize_fresh(init_engine)
    init_engine.stop()

    def cert_map(nonce_tag: str) -> str:
        refs = {}
        for symbol in SYMBOLS:
            for side in ("BUY", "SELL"):
                cert = create_signed_certificate(
                    exec_priv,
                    STRATEGY_ID,
                    "2099-01-01T00:00:00Z",
                    content_digest=package_digest,
                    parameters=execution_scope_parameters(
                        instrument=symbol,
                        side=side,
                        max_quantity=1000,
                        account=ACCOUNT_ID,
                        order_types=["LIMIT"],
                    ),
                    nonce=f"{nonce_tag}-{symbol}-{side}",
                )
                refs[f"{symbol}|{side}"] = cert.__dict__
        return json.dumps(refs)

    monkeypatch.setenv("TITAN_EXEC_CERT_REFS", cert_map("golden-run-1"))
    broker = GoldenBroker(outcome="accept_full", starting_cash="120000")
    summary = runner.run_live_paper_rebalance(
        dry_run=False, adapter_factory=lambda key, secret: broker
    )

    assert summary.compliance_approved is True
    assert summary.orders_rejected == 0
    assert len(summary.planned_orders) > 1
    assert summary.orders_dispatched == len(summary.planned_orders)
    assert len(broker.placements) == summary.orders_dispatched

    today = datetime.now(timezone.utc).date().isoformat()
    cycle_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{ACCOUNT_ID}:{STRATEGY_ID}:{today}"))
    for approved in broker.placements:
        assert approved.client_order_id == _expected_coid(
            cycle_id, STRATEGY_ID, ACCOUNT_ID, str(approved.instrument_id), str(approved.side)
        )
        assert len(approved.client_order_id) <= 48
    assert Path(state_path).is_file() and tmp_path in Path(state_path).parents

    # Re-running the same trading-day cycle deduplicates: zero second placement.
    monkeypatch.setenv("TITAN_EXEC_CERT_REFS", cert_map("golden-run-2"))
    retry_broker = GoldenBroker(outcome="accept_full", starting_cash="120000")
    retry = runner.run_live_paper_rebalance(
        dry_run=False, adapter_factory=lambda key, secret: retry_broker
    )
    assert retry.orders_dispatched == summary.orders_dispatched
    assert retry_broker.placements == [], "the same cycle must never reach the broker twice"
