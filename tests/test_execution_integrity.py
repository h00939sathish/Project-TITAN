import hashlib
import json
import uuid

import pytest
from datetime import datetime, timezone
from titan.execution.engine import PaperTradingEngine, PaperConfig
from titan._core import TradeIntent, Money, InstrumentId, RiskConfig

def test_engine_rejects_intent_without_certificate():
    risk_config = RiskConfig(
        ["EURUSD"],
        Money("50000", "USD"),
        1000, 5000,
        Money("100000", "USD"),
        0.10,
        Money("5000", "USD"),
        5000, 100,
    )

    paper_config = PaperConfig(
        risk_config=risk_config,
        reconciliation_config=None,
        currency="USD",
        starting_capital="100000",
        account_id="paper-1",
        state_path="dummy_state.json",
    )
    class DummyAdapter:
        pass
    engine = PaperTradingEngine(paper_config, DummyAdapter())
    
    intent = TradeIntent(
        strategy_id="test-strategy",
        strategy_package_digest="",
        account_id="paper-1",
        instrument_id="EURUSD",
        side="BUY",
        quantity="10",
        order_type="MARKET",
        time_in_force="DAY",
        risk_profile_version="1.0",
        market_data_timestamp=datetime.now(timezone.utc).isoformat(),
        price="1.0500",
    )
    
    with pytest.raises(Exception, match="(?i)certificate"):
        engine.submit_intent(
            intent,
            correlation_id=str(uuid.uuid5(uuid.NAMESPACE_URL, "test:missing-certificate")),
        )


@pytest.mark.parametrize(
    ("certificate_ref", "reason_code"),
    [(None, "CERTIFICATE_MISSING"), ("not-json", "CERTIFICATE_INVALID")],
)
def test_certificate_rejection_is_durable_and_never_calls_adapter(
    tmp_path, certificate_ref, reason_code
):
    class RecordingAdapter:
        def __init__(self):
            self.submissions = []

        def place_order(self, intent):
            self.submissions.append(intent)

    risk_config = RiskConfig(
        ["EURUSD"],
        Money("50000", "USD"),
        1000,
        5000,
        Money("100000", "USD"),
        0.10,
        Money("5000", "USD"),
        5000,
        100,
    )
    state_path = tmp_path / "execution_state.json"
    adapter = RecordingAdapter()
    engine = PaperTradingEngine(
        PaperConfig(
            risk_config=risk_config,
            account_id="paper-1",
            state_path=str(state_path),
        ),
        adapter,
    )
    intent = TradeIntent(
        strategy_id="test-strategy",
        strategy_package_digest="test-digest",
        account_id="paper-1",
        instrument_id="EURUSD",
        side="BUY",
        quantity="10",
        order_type="MARKET",
        time_in_force="DAY",
        risk_profile_version="1.0",
        market_data_timestamp=datetime.now(timezone.utc).isoformat(),
        price="1.0500",
        certificate_ref=certificate_ref,
    )

    cycle_correlation_id = str(
        uuid.uuid5(uuid.NAMESPACE_URL, "daily-rebalance:2026-11-24")
    )
    with pytest.raises(ValueError, match="(?i)certificate"):
        engine.submit_intent(intent, correlation_id=cycle_correlation_id)

    assert adapter.submissions == []
    events = engine._event_store.replay_by_type("CertificateRejected")
    assert len(events) == 1
    payload = json.loads(events[0].payload)
    assert payload["reason_code"] == reason_code
    assert events[0].correlation_id == cycle_correlation_id
    assert payload["correlation_id"] == cycle_correlation_id
    assert payload["strategy_id"] == "test-strategy"
    assert payload["account_id"] == "paper-1"
    assert payload["instrument_id"] == "EURUSD"
    canonical_intent = json.loads(intent.to_json())
    canonical_intent.pop("certificate_ref", None)
    expected_digest = hashlib.sha256(
        json.dumps(canonical_intent, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    assert payload["intent_digest"] == expected_digest
    assert "certificate_ref" not in payload
    if certificate_ref is not None:
        assert certificate_ref not in json.dumps(payload)

    from titan.operations._metrics_integration import get_registry

    assert any(
        metric.name == "execution.certificate_rejections"
        and metric.tags == {"reason_code": reason_code}
        for metric in get_registry().snapshot_metrics()
    )


def test_certificate_rejection_event_store_failure_never_calls_adapter(tmp_path):
    class RecordingAdapter:
        def __init__(self):
            self.submissions = []

        def place_order(self, intent):
            self.submissions.append(intent)

    class FailingEventStore:
        def append(self, event):
            raise RuntimeError("event store unavailable")

    risk_config = RiskConfig(
        ["EURUSD"],
        Money("50000", "USD"),
        1000,
        5000,
        Money("100000", "USD"),
        0.10,
        Money("5000", "USD"),
        5000,
        100,
    )
    adapter = RecordingAdapter()
    engine = PaperTradingEngine(
        PaperConfig(
            risk_config=risk_config,
            account_id="paper-1",
            state_path=str(tmp_path / "execution_state.json"),
        ),
        adapter,
    )
    engine._event_store = FailingEventStore()
    intent = TradeIntent(
        strategy_id="test-strategy",
        strategy_package_digest="test-digest",
        account_id="paper-1",
        instrument_id="EURUSD",
        side="BUY",
        quantity="10",
        order_type="MARKET",
        time_in_force="DAY",
        risk_profile_version="1.0",
        market_data_timestamp=datetime.now(timezone.utc).isoformat(),
        price="1.0500",
    )

    with pytest.raises(RuntimeError, match="event store unavailable"):
        engine.submit_intent(
            intent,
            correlation_id=str(uuid.uuid5(uuid.NAMESPACE_URL, "test:event-store-failure")),
        )

    assert adapter.submissions == []


@pytest.mark.parametrize(
    "certificate_digest", [None, "b" * 64, "A" * 64, "", "a" * 63]
)
def test_certificate_package_digest_must_match_intent_durably(
    tmp_path, certificate_digest
):
    class RecordingAdapter:
        def __init__(self):
            self.submissions = []

        def place_order(self, intent):
            self.submissions.append(intent)

    risk_config = RiskConfig(
        ["EURUSD"],
        Money("50000", "USD"),
        1000,
        5000,
        Money("100000", "USD"),
        0.10,
        Money("5000", "USD"),
        5000,
        100,
    )
    adapter = RecordingAdapter()
    engine = PaperTradingEngine(
        PaperConfig(
            risk_config=risk_config,
            account_id="paper-1",
            state_path=str(tmp_path / "execution_state.json"),
        ),
        adapter,
    )
    # This stub represents a signature verifier that succeeded. The test does
    # not create or sign a PromotionCertificate; it exercises the subsequent
    # deterministic binding between the signed digest and the intent digest.
    engine.certificate_registry.verify = lambda cert: True
    intent_digest = "a" * 64
    intent = TradeIntent(
        strategy_id="test-strategy",
        strategy_package_digest=intent_digest,
        account_id="paper-1",
        instrument_id="EURUSD",
        side="BUY",
        quantity="10",
        order_type="MARKET",
        time_in_force="DAY",
        risk_profile_version="1.0",
        market_data_timestamp=datetime.now(timezone.utc).isoformat(),
        price="1.0500",
        certificate_ref=json.dumps({
            "strategy_id": "test-strategy",
            "expires_at": "2099-01-01T00:00:00Z",
            "signature": "test-verifier-stub",
            "content_digest": certificate_digest,
            "parameters": {},
        }),
    )
    correlation_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "test:package-digest-mismatch"))

    with pytest.raises(ValueError, match="(?i)package digest"):
        engine.submit_intent(intent, correlation_id=correlation_id)

    assert adapter.submissions == []
    events = engine._event_store.replay_by_type("CertificateRejected")
    assert len(events) == 1
    payload = json.loads(events[0].payload)
    assert payload["reason_code"] == "CERTIFICATE_PROVENANCE_MISMATCH"
    assert events[0].correlation_id == correlation_id


def test_matching_signed_package_digest_passes_provenance_gate(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from cryptography.hazmat.primitives.asymmetric import ed25519
    from titan.research.promotion_certificate import (
        create_signed_certificate,
        execution_scope_parameters,
    )

    private_key = ed25519.Ed25519PrivateKey.from_private_bytes(
        b"TITAN_TEST_ED25519_KEY_32_BYTES!"
    )
    monkeypatch.setenv(
        "TITAN_EXEC_PUBKEY", private_key.public_key().public_bytes_raw().hex()
    )

    class RecordingAdapter:
        def __init__(self):
            self.submissions = []

        def heartbeat(self):
            return SimpleNamespace(connected=True)

        def place_order(self, intent):
            self.submissions.append(intent)

    digest = "a" * 64
    scope = execution_scope_parameters(
        instrument="EURUSD", side="BUY", max_quantity=1, account="paper-1"
    )
    cert = create_signed_certificate(
        private_key,
        "test-strategy",
        "2099-01-01T00:00:00Z",
        content_digest=digest,
        parameters=scope,
    )
    adapter = RecordingAdapter()
    engine = PaperTradingEngine(
        PaperConfig(
            risk_config=RiskConfig(
                ["EURUSD"], Money("50000", "USD"), 1000, 5000,
                Money("100000", "USD"), 0.10, Money("5000", "USD"), 5000, 100,
            ),
            account_id="paper-1",
            state_path=str(tmp_path / "execution_state.json"),
        ),
        adapter,
    )
    intent = TradeIntent(
        strategy_id="test-strategy",
        strategy_package_digest=digest,
        account_id="paper-1",
        instrument_id="EURUSD",
        side="BUY",
        quantity="1",
        order_type="MARKET",
        time_in_force="DAY",
        risk_profile_version="1.0",
        market_data_timestamp=datetime.now(timezone.utc).isoformat(),
        price="1.05",
        certificate_ref=json.dumps(cert.__dict__),
    )

    # Batch preflight is read-only; submit re-verifies the same valid signature.
    engine.validate_intent_batch([intent])
    assert engine._seen_cert_nonces == set()

    # The engine's default risk state is halted. A rejected risk verdict proves
    # the matching signed digest passed certificate admission without routing.
    result = engine.submit_intent(intent)
    assert not result.accepted
    assert "package digest" not in (result.rejection_reason or "").lower()
    assert engine._event_store.replay_by_type("CertificateRejected") == []
    assert adapter.submissions == []


def test_duplicate_nonce_in_batch_is_rejected_before_routing(tmp_path):
    class RecordingAdapter:
        def __init__(self):
            self.submissions = []

        def place_order(self, intent):
            self.submissions.append(intent)

    engine = PaperTradingEngine(
        PaperConfig(
            risk_config=RiskConfig(
                ["EURUSD"], Money("50000", "USD"), 1000, 5000,
                Money("100000", "USD"), 0.10, Money("5000", "USD"), 5000, 100,
            ),
            account_id="paper-1",
            state_path=str(tmp_path / "execution_state.json"),
        ),
        RecordingAdapter(),
    )
    engine.certificate_registry.verify = lambda cert: True
    digest = "a" * 64

    def _intent(instrument):
        return TradeIntent(
            strategy_id="test-strategy",
            strategy_package_digest=digest,
            account_id="paper-1",
            instrument_id=instrument,
            side="BUY",
            quantity="1",
            order_type="MARKET",
            time_in_force="DAY",
            risk_profile_version="1.0",
            market_data_timestamp=datetime.now(timezone.utc).isoformat(),
            price="1.05",
            certificate_ref=json.dumps({
                "strategy_id": "test-strategy",
                "expires_at": "2099-01-01T00:00:00Z",
                "signature": "test-verifier-stub",
                "content_digest": digest,
                "nonce": "one-use-batch-token",
                "parameters": {
                    "instrument": instrument, "side": "BUY",
                    "max_quantity": 1, "account": "paper-1",
                },
            }),
        )

    first = _intent("EURUSD")
    second = _intent("EURUSD")
    with pytest.raises(ValueError, match="nonce.*batch"):
        engine.validate_intent_batch([first, second])

    events = engine._event_store.replay_by_type("CertificateRejected")
    assert len(events) == 1
    assert json.loads(events[0].payload)["reason_code"] == "CERTIFICATE_NONCE_REPLAYED"
    assert engine._seen_cert_nonces == set()
    assert engine.adapter.submissions == []


def test_concurrent_nonce_reservations_allow_only_one_submission_attempt(tmp_path):
    from threading import Event, Thread
    from titan.execution._broker_types import OrderResult

    engine = PaperTradingEngine(
        PaperConfig(
            risk_config=RiskConfig(
                ["EURUSD"], Money("50000", "USD"), 1000, 5000,
                Money("100000", "USD"), 0.10, Money("5000", "USD"), 5000, 100,
            ),
            account_id="paper-1",
            state_path=str(tmp_path / "execution_state.json"),
        ),
        object(),
    )
    engine.certificate_registry.verify = lambda cert: True
    digest = "a" * 64
    intent = TradeIntent(
        strategy_id="test-strategy",
        strategy_package_digest=digest,
        account_id="paper-1",
        instrument_id="EURUSD",
        side="BUY",
        quantity="1",
        order_type="MARKET",
        time_in_force="DAY",
        risk_profile_version="1.0",
        market_data_timestamp=datetime.now(timezone.utc).isoformat(),
        price="1.05",
        certificate_ref=json.dumps({
            "strategy_id": "test-strategy",
            "expires_at": "2099-01-01T00:00:00Z",
            "signature": "test-verifier-stub",
            "content_digest": digest,
            "nonce": "concurrent-single-use-nonce",
            "parameters": {
                "instrument": "EURUSD", "side": "BUY",
                "max_quantity": 1, "account": "paper-1",
            },
        }),
    )
    entered_core = Event()
    release_core = Event()
    core_calls = []
    first_results = []

    def _blocked_core(intent, *, correlation_id="", cert_nonce=None):
        core_calls.append(cert_nonce)
        entered_core.set()
        assert release_core.wait(timeout=5)
        engine._consume_certificate_nonce(cert_nonce)
        return OrderResult(accepted=True)

    engine._submit_intent_core = _blocked_core

    first = Thread(target=lambda: first_results.append(engine.submit_intent(intent)))
    first.start()
    assert entered_core.wait(timeout=5)
    try:
        with pytest.raises(ValueError, match="nonce replayed"):
            engine.submit_intent(intent)
    finally:
        release_core.set()
        first.join(timeout=5)

    assert not first.is_alive()
    assert len(core_calls) == 1
    assert first_results and first_results[0].accepted
    assert engine._seen_cert_nonces == {"concurrent-single-use-nonce"}
    assert engine._reserved_cert_nonces == set()
    events = engine._event_store.replay_by_type("CertificateRejected")
    assert len(events) == 1
    assert json.loads(events[0].payload)["reason_code"] == "CERTIFICATE_NONCE_REPLAYED"


def test_submitted_certificate_nonce_is_restored_from_durable_event(tmp_path):
    from titan._core import EventEnvelope

    engine = PaperTradingEngine(
        PaperConfig(
            risk_config=RiskConfig(
                ["EURUSD"], Money("50000", "USD"), 1000, 5000,
                Money("100000", "USD"), 0.10, Money("5000", "USD"), 5000, 100,
            ),
            account_id="paper-1",
            state_path=str(tmp_path / "execution_state.json"),
        ),
        object(),
    )
    nonce = "persisted-single-use-nonce"
    engine._event_store.append(EventEnvelope(
        "OrderSubmitted", "Execution", "client-order-1", "test",
        json.dumps({"client_order_id": "client-order-1", "certificate_nonce": nonce}),
    ))
    engine._restore_certificate_nonces()
    engine.certificate_registry.verify = lambda cert: True
    digest = "a" * 64
    intent = TradeIntent(
        strategy_id="test-strategy",
        strategy_package_digest=digest,
        account_id="paper-1",
        instrument_id="EURUSD",
        side="BUY",
        quantity="1",
        order_type="MARKET",
        time_in_force="DAY",
        risk_profile_version="1.0",
        market_data_timestamp=datetime.now(timezone.utc).isoformat(),
        price="1.05",
        certificate_ref=json.dumps({
            "strategy_id": "test-strategy",
            "expires_at": "2099-01-01T00:00:00Z",
            "signature": "test-verifier-stub",
            "content_digest": digest,
            "nonce": nonce,
            "parameters": {
                "instrument": "EURUSD", "side": "BUY",
                "max_quantity": 1, "account": "paper-1",
            },
        }),
    )

    with pytest.raises(ValueError, match="nonce replayed"):
        engine.validate_intent_certificate(intent)
    events = engine._event_store.replay_by_type("CertificateRejected")
    assert len(events) == 1
    assert json.loads(events[0].payload)["reason_code"] == "CERTIFICATE_NONCE_REPLAYED"


def test_certificate_registry_rejects_non_string_nonce_even_when_signed():
    from cryptography.hazmat.primitives.asymmetric import ed25519
    from titan.research.promotion_certificate import (
        Certificate,
        PromotionCertificateRegistry,
    )

    private_key = ed25519.Ed25519PrivateKey.from_private_bytes(
        b"TITAN_TEST_ED25519_KEY_32_BYTES!"
    )
    payload = {
        "strategy_id": "test-strategy",
        "expires_at": "2099-01-01T00:00:00Z",
        "content_digest": "a" * 64,
        "parameters": {},
        "nonce": 7,
    }
    certificate = Certificate(
        strategy_id=payload["strategy_id"],
        expires_at=payload["expires_at"],
        signature=private_key.sign(
            PromotionCertificateRegistry._canonical_json(payload)
        ).hex(),
        content_digest=payload["content_digest"],
        parameters=payload["parameters"],
        nonce=payload["nonce"],
    )
    registry = PromotionCertificateRegistry(
        public_key_hex=private_key.public_key().public_bytes_raw().hex()
    )

    with pytest.raises(ValueError, match="nonce"):
        registry.verify(certificate)


def test_malformed_persisted_certificate_nonce_triggers_kill_switch(tmp_path):
    from titan._core import EventEnvelope

    engine = PaperTradingEngine(
        PaperConfig(
            risk_config=RiskConfig(
                ["EURUSD"], Money("50000", "USD"), 1000, 5000,
                Money("100000", "USD"), 0.10, Money("5000", "USD"), 5000, 100,
            ),
            account_id="paper-1",
            state_path=str(tmp_path / "execution_state.json"),
        ),
        object(),
    )
    engine._event_store.append(EventEnvelope(
        "OrderSubmitted", "Execution", "client-order-1", "test",
        json.dumps({"client_order_id": "client-order-1", "certificate_nonce": 7}),
    ))
    kill_reasons = []
    engine.trigger_kill_switch = lambda reason: kill_reasons.append(reason)

    engine._restore_certificate_nonces()

    assert kill_reasons == ["certificate_nonce_replay_failed"]
    assert engine._seen_cert_nonces == set()


def test_scope_mismatch_is_durably_rejected_before_adapter(tmp_path):
    class RecordingAdapter:
        def __init__(self):
            self.submissions = []

        def place_order(self, intent):
            self.submissions.append(intent)

    adapter = RecordingAdapter()
    engine = PaperTradingEngine(
        PaperConfig(
            risk_config=RiskConfig(
                ["EURUSD"], Money("50000", "USD"), 1000, 5000,
                Money("100000", "USD"), 0.10, Money("5000", "USD"), 5000, 100,
            ),
            account_id="paper-1",
            state_path=str(tmp_path / "execution_state.json"),
        ),
        adapter,
    )
    engine.certificate_registry.verify = lambda cert: True
    digest = "a" * 64
    intent = TradeIntent(
        strategy_id="test-strategy",
        strategy_package_digest=digest,
        account_id="paper-1",
        instrument_id="EURUSD",
        side="BUY",
        quantity="1",
        order_type="MARKET",
        time_in_force="DAY",
        risk_profile_version="1.0",
        market_data_timestamp=datetime.now(timezone.utc).isoformat(),
        price="1.05",
        certificate_ref=json.dumps({
            "strategy_id": "test-strategy",
            "expires_at": "2099-01-01T00:00:00Z",
            "signature": "test-verifier-stub",
            "content_digest": digest,
            "parameters": {
                "instrument": "GBPUSD", "side": "BUY",
                "max_quantity": 1, "account": "paper-1",
            },
        }),
    )

    with pytest.raises(ValueError, match="instrument mismatch"):
        engine.submit_intent(intent)

    events = engine._event_store.replay_by_type("CertificateRejected")
    assert len(events) == 1
    assert json.loads(events[0].payload)["reason_code"] == "CERTIFICATE_INSTRUMENT_MISMATCH"
    assert adapter.submissions == []


@pytest.mark.parametrize("correlation_id", [None, "c-1"])
def test_certificate_rejection_envelope_always_has_uuid_correlation(
    tmp_path, correlation_id
):
    class RecordingAdapter:
        def __init__(self):
            self.submissions = []

        def place_order(self, intent):
            self.submissions.append(intent)

    risk_config = RiskConfig(
        ["EURUSD"],
        Money("50000", "USD"),
        1000,
        5000,
        Money("100000", "USD"),
        0.10,
        Money("5000", "USD"),
        5000,
        100,
    )
    adapter = RecordingAdapter()
    engine = PaperTradingEngine(
        PaperConfig(
            risk_config=risk_config,
            account_id="paper-1",
            state_path=str(tmp_path / "execution_state.json"),
        ),
        adapter,
    )
    intent = TradeIntent(
        strategy_id="test-strategy",
        strategy_package_digest="test-digest",
        account_id="paper-1",
        instrument_id="EURUSD",
        side="BUY",
        quantity="10",
        order_type="MARKET",
        time_in_force="DAY",
        risk_profile_version="1.0",
        market_data_timestamp=datetime.now(timezone.utc).isoformat(),
        price="1.0500",
    )

    with pytest.raises(ValueError, match="(?i)certificate"):
        if correlation_id is None:
            engine.submit_intent(intent)
        else:
            engine.submit_intent(intent, correlation_id=correlation_id)

    events = engine._event_store.replay_by_type("CertificateRejected")
    assert len(events) == 1
    event_correlation_id = events[0].correlation_id
    uuid.UUID(event_correlation_id)
    payload = json.loads(events[0].payload)
    assert payload["correlation_id"] == event_correlation_id
    assert adapter.submissions == []


def test_certificate_validation_failures():
    from cryptography.hazmat.primitives.asymmetric import ed25519
    from titan.research.promotion_certificate import PromotionCertificateRegistry, Certificate, create_signed_certificate
    
    priv = ed25519.Ed25519PrivateKey.generate()
    pub_hex = priv.public_key().public_bytes_raw().hex()
    registry = PromotionCertificateRegistry(public_key_hex=pub_hex)
    
    # 0. Authentic valid certificate
    cert_valid = create_signed_certificate(priv, "test", "2099-01-01T00:00:00Z")
    assert registry.verify(cert_valid) is True
    
    # 1. Missing certificate
    with pytest.raises(Exception, match="(?i)missing"):
        registry.verify(None)
    
    # 2. Forged signature (invalid signature bytes)
    cert_forged = Certificate(strategy_id="test", expires_at="2099-01-01T00:00:00Z", signature="00" * 64)
    with pytest.raises(Exception, match="(?i)forged|signature"):
        registry.verify(cert_forged)

    # 2b. Forged signature (signed with mismatched private key)
    priv_mismatch = ed25519.Ed25519PrivateKey.generate()
    cert_wrong_key = create_signed_certificate(priv_mismatch, "test", "2099-01-01T00:00:00Z")
    with pytest.raises(Exception, match="(?i)forged|signature"):
        registry.verify(cert_wrong_key)
        
    # 3. Expired
    cert_expired = create_signed_certificate(priv, "test", "2000-01-01T00:00:00Z")
    with pytest.raises(Exception, match="(?i)expired"):
        registry.verify(cert_expired)


def test_migration_legacy_qualifications():
    from scripts.migrations.migrate_legacy_qualifications import migrate
    import sqlite3
    import tempfile
    import os
    
    tmp = tempfile.NamedTemporaryFile(delete=False)
    tmp.close()
    try:
        # setup dummy DB
        conn = sqlite3.connect(tmp.name)
        conn.execute("CREATE TABLE qualifications (strategy_id TEXT, status TEXT, backtest_sharpe REAL, wf_sharpe REAL, paper_trades INTEGER, backtest_return REAL, wf_return REAL, max_dd_pct REAL)")
        conn.execute("INSERT INTO qualifications VALUES ('strat1', 'QUALIFIED', 1.5, 1.2, 50, 0.1, 0.05, 0.02)")
        conn.commit()
        
        # dry run
        res = migrate(tmp.name, apply=False)
        assert res.modified == 1
        
        # apply
        res = migrate(tmp.name, apply=True)
        assert res.modified == 1
        
        cur = conn.cursor()
        cur.execute("SELECT status, reason FROM qualifications_audit")
        row = cur.fetchone()
        assert row[0] == "RETIRED/INVALIDATED"
        assert "Terminal report" in row[1]
    finally:
        try:
            conn.close()
        except Exception:
            pass
        try:
            os.unlink(tmp.name)
        except Exception:
            pass

def test_sizer_parity():
    from titan.strategies.sizing import Sizer
    
    # Missing conversion rate
    res = Sizer.size(100000, 10, 1.05, None, None, 1, 1)
    assert not res.is_tradable
    assert "missing" in res.reason
    
    # Insufficient allocation for min lot
    # 100k equity, 0.1% alloc = 100 notional. At 1.05 price = 95 shares. Step 100 -> 0.
    res = Sizer.size(100000, 0.1, 1.05, 1.0, None, 100, 100)
    assert not res.is_tradable
    assert "minimum" in res.reason
    
    # Step size floor
    # 100k equity, 10% alloc = 10k notional. At 1.0 price = 10,000 shares.
    res = Sizer.size(100000, 10.0, 1.0, 1.0, None, 3000, 1)
    assert res.is_tradable
    assert res.quantity == 9000  # Floor(10000/3000)*3000 = 9000

def test_engine_rejects_shadow_intent():
    risk_config = RiskConfig(
        ["EURUSD"],
        Money("50000", "USD"),
        1000, 5000,
        Money("100000", "USD"),
        0.10,
        Money("5000", "USD"),
        5000, 100,
    )
    paper_config = PaperConfig(
        risk_config=risk_config,
        reconciliation_config=None,
        currency="USD",
        starting_capital="100000",
        account_id="paper-1",
        state_path="dummy_state.json",
    )
    class DummyAdapter:
        pass
    engine = PaperTradingEngine(paper_config, DummyAdapter())
    
    intent = TradeIntent(
        strategy_id="shadow-test-strategy",
        strategy_package_digest="",
        account_id="paper-1",
        instrument_id="EURUSD",
        side="BUY",
        quantity="10",
        order_type="MARKET",
        time_in_force="DAY",
        risk_profile_version="1.0",
        market_data_timestamp=datetime.now(timezone.utc).isoformat(),
        price="1.0500",
    )
    
    # Normally this intent would fail due to other reasons or be accepted.
    with pytest.raises(ValueError, match="(?i)shadow.*forbidden"):
        engine.submit_intent(intent, correlation_id="test-123")


def _armed_idempotency_engine(tmp_path, adapter, *, instruments=("EURUSD",)):
    from fixtures.session_init import initialize_fresh
    from titan._core import ContractType, Instrument

    risk_config = RiskConfig(
        list(instruments),
        Money("50000", "USD"),
        1000,
        5000,
        Money("100000", "USD"),
        0.10,
        Money("5000", "USD"),
        5000,
        100,
    )
    engine = PaperTradingEngine(
        PaperConfig(
            risk_config=risk_config,
            account_id="paper-1",
            state_path=str(tmp_path / "idempotency_state.json"),
        ),
        adapter,
    )
    for symbol in instruments:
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
    initialize_fresh(engine)
    return engine


def _signed_intent(
    *,
    strategy_id: str = "test-strategy",
    package_digest: str = "a" * 64,
    account_id: str = "paper-1",
    instrument_id: str = "EURUSD",
    side: str = "BUY",
    quantity: str = "10",
    order_type: str = "LIMIT",
    time_in_force: str = "DAY",
    price: str = "10.00",
    nonce: str | None = None,
    market_data_timestamp: str | None = None,
) -> TradeIntent:
    from cryptography.hazmat.primitives.asymmetric import ed25519
    from titan.research.promotion_certificate import (
        create_signed_certificate,
        execution_scope_parameters,
    )

    private_key = ed25519.Ed25519PrivateKey.from_private_bytes(
        b"TITAN_TEST_ED25519_KEY_32_BYTES!"
    )
    scope = execution_scope_parameters(
        instrument=instrument_id,
        side=side,
        max_quantity=max(100, int(quantity)),
        account=account_id,
        order_types=[order_type],
    )
    cert = create_signed_certificate(
        private_key,
        strategy_id,
        "2099-01-01T00:00:00Z",
        content_digest=package_digest,
        parameters=scope,
        nonce=nonce,
    )
    return TradeIntent(
        strategy_id=strategy_id,
        strategy_package_digest=package_digest,
        account_id=account_id,
        instrument_id=instrument_id,
        side=side,
        quantity=quantity,
        order_type=order_type,
        time_in_force=time_in_force,
        risk_profile_version="1.0",
        market_data_timestamp=market_data_timestamp or datetime.now(timezone.utc).isoformat(),
        price=price,
        certificate_ref=json.dumps(cert.__dict__),
    )


def test_deterministic_client_order_id_and_dedup_across_retry_and_restart(tmp_path):
    from titan.execution._broker_types import (
        AdapterHealth,
        AdapterSessionState,
        BrokerOrderAcknowledgement,
        BrokerOrderId,
        Session,
    )

    class RecordingAdapter:
        def __init__(self):
            self.submissions = []

        def authenticate(self):
            return Session(
                session_id="s-1",
                state=AdapterSessionState.CONNECTED,
                created_at=datetime.now(timezone.utc).isoformat(),
            )

        def heartbeat(self):
            return AdapterHealth(connected=True, session_state=AdapterSessionState.CONNECTED)

        def place_order(self, approved):
            self.submissions.append(approved)
            return BrokerOrderAcknowledgement(
                accepted=True,
                broker_order_id=BrokerOrderId(id=f"broker-{len(self.submissions)}"),
                order_status="new",
            )

    adapter = RecordingAdapter()
    engine = _armed_idempotency_engine(tmp_path, adapter)
    cycle_corr = str(uuid.uuid5(uuid.NAMESPACE_URL, "paper-1:daily-rebalance:2026-11-28"))

    first_intent = _signed_intent(nonce="nonce-first")
    first_result = engine.submit_intent(first_intent, correlation_id=cycle_corr)
    assert first_result.accepted is True
    assert len(adapter.submissions) == 1

    key_hash = hashlib.sha256(
        json.dumps(
            [cycle_corr, "test-strategy", "paper-1", "EURUSD", "BUY"],
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    expected_client_order_id = f"tit-paper-{key_hash[:24]}"
    assert adapter.submissions[0].client_order_id == expected_client_order_id
    assert len(expected_client_order_id) <= 48

    submitted_events = engine._event_store.replay_by_type("OrderSubmitted")
    assert len(submitted_events) == 1
    submitted_payload = json.loads(submitted_events[0].payload)
    assert submitted_payload["client_order_id"] == expected_client_order_id
    assert submitted_payload["correlation_id"] == cycle_corr
    assert len(submitted_payload["intent_payload_digest"]) == 64

    # In-process retry with volatile timestamp & fresh certificate nonce: deduped.
    retry_intent = _signed_intent(
        nonce="nonce-retry-unused",
        market_data_timestamp="2099-01-01T00:00:00+00:00",
    )
    retry_result = engine.submit_intent(retry_intent, correlation_id=cycle_corr)
    assert retry_result.accepted is True
    assert retry_result.broker_order_id == BrokerOrderId(id="broker-1")
    assert len(adapter.submissions) == 1
    assert "nonce-retry-unused" not in engine._seen_cert_nonces
    engine.stop()

    # Restart over the same durable store: still deduplicated with zero adapter call.
    adapter_after_restart = RecordingAdapter()
    restarted = PaperTradingEngine(
        PaperConfig(
            risk_config=RiskConfig(
                ["EURUSD"],
                Money("50000", "USD"),
                1000,
                5000,
                Money("100000", "USD"),
                0.10,
                Money("5000", "USD"),
                5000,
                100,
            ),
            account_id="paper-1",
            state_path=str(tmp_path / "idempotency_state.json"),
        ),
        adapter_after_restart,
    )
    restarted.start(sync_from_broker=False)
    try:
        restarted_result = restarted.submit_intent(retry_intent, correlation_id=cycle_corr)
        assert restarted_result.accepted is True
        assert restarted_result.broker_order_id == BrokerOrderId(id="broker-1")
        assert adapter_after_restart.submissions == []
        assert "nonce-retry-unused" not in restarted._seen_cert_nonces
    finally:
        restarted.stop()


def test_idempotency_conflict_persists_durable_event_and_never_calls_adapter(tmp_path):
    from titan.execution._broker_types import (
        AdapterHealth,
        AdapterSessionState,
        BrokerOrderAcknowledgement,
        BrokerOrderId,
    )
    from titan.operations._metrics_integration import orders_rejected

    class RecordingAdapter:
        def __init__(self):
            self.submissions = []

        def heartbeat(self):
            return AdapterHealth(connected=True, session_state=AdapterSessionState.CONNECTED)

        def place_order(self, approved):
            self.submissions.append(approved)
            return BrokerOrderAcknowledgement(
                accepted=True,
                broker_order_id=BrokerOrderId(id="broker-1"),
                order_status="new",
            )

    adapter = RecordingAdapter()
    engine = _armed_idempotency_engine(tmp_path, adapter)
    cycle_corr = str(uuid.uuid5(uuid.NAMESPACE_URL, "paper-1:daily-rebalance:2026-11-28"))

    assert engine.submit_intent(_signed_intent(quantity="10", nonce="n-1"), correlation_id=cycle_corr).accepted

    before_rejected = orders_rejected.value
    conflicting = _signed_intent(quantity="15", nonce="n-conflict-unused")
    conflict_result = engine.submit_intent(conflicting, correlation_id=cycle_corr)

    assert conflict_result.accepted is False
    assert "conflict" in (conflict_result.rejection_reason or "").lower()
    assert len(adapter.submissions) == 1
    assert "n-conflict-unused" not in engine._seen_cert_nonces
    assert orders_rejected.value == before_rejected + 1
    assert engine.rejections_by_instrument["EURUSD"] >= 1

    conflicts = engine._event_store.replay_by_type("OrderIdempotencyConflict")
    assert len(conflicts) == 1
    payload = json.loads(conflicts[0].payload)
    assert payload["correlation_id"] == cycle_corr
    assert payload["client_order_id"] == adapter.submissions[0].client_order_id
    assert payload["instrument_id"] == "EURUSD"
    assert payload["strategy_id"] == "test-strategy"
    assert payload["expected_digest"] != payload["actual_digest"]
    engine.stop()


def test_unknown_order_never_resends_on_retry(tmp_path):
    from titan._core import OrderState
    from titan.execution._broker_types import AdapterHealth, AdapterSessionState

    class TimeoutAdapter:
        def __init__(self):
            self.submissions = []

        def heartbeat(self):
            return AdapterHealth(connected=True, session_state=AdapterSessionState.CONNECTED)

        def place_order(self, approved):
            self.submissions.append(approved)
            raise TimeoutError("broker timeout")

    adapter = TimeoutAdapter()
    engine = _armed_idempotency_engine(tmp_path, adapter)
    cycle_corr = str(uuid.uuid5(uuid.NAMESPACE_URL, "paper-1:daily-rebalance:unknown-retry"))

    first_res = engine.submit_intent(_signed_intent(nonce="n-timeout-1"), correlation_id=cycle_corr)
    assert first_res.accepted is False
    assert first_res.ambiguous is True
    assert len(adapter.submissions) == 1
    coid = adapter.submissions[0].client_order_id
    assert engine.order_states[coid].current == OrderState.Unknown

    retry_res = engine.submit_intent(_signed_intent(nonce="n-timeout-retry"), correlation_id=cycle_corr)
    assert retry_res.accepted is False
    assert retry_res.ambiguous is True
    assert len(adapter.submissions) == 1
    assert "n-timeout-retry" not in engine._seen_cert_nonces
    engine.stop()


def test_terminal_rejected_order_never_resends_on_retry(tmp_path):
    from titan._core import OrderState
    from titan.execution._broker_types import (
        AdapterHealth,
        AdapterSessionState,
        BrokerOrderAcknowledgement,
    )

    class RejectingAdapter:
        def __init__(self):
            self.submissions = []

        def heartbeat(self):
            return AdapterHealth(connected=True, session_state=AdapterSessionState.CONNECTED)

        def place_order(self, approved):
            self.submissions.append(approved)
            return BrokerOrderAcknowledgement(
                accepted=False,
                rejection_reason="insufficient margin",
            )

    adapter = RejectingAdapter()
    engine = _armed_idempotency_engine(tmp_path, adapter)
    cycle_corr = str(uuid.uuid5(uuid.NAMESPACE_URL, "paper-1:daily-rebalance:rejected-retry"))

    first_res = engine.submit_intent(_signed_intent(nonce="n-rej-1"), correlation_id=cycle_corr)
    assert first_res.accepted is False
    assert len(adapter.submissions) == 1
    coid = adapter.submissions[0].client_order_id
    assert engine.order_states[coid].current == OrderState.Rejected

    retry_res = engine.submit_intent(_signed_intent(nonce="n-rej-retry"), correlation_id=cycle_corr)
    assert retry_res.accepted is False
    assert retry_res.ambiguous is False
    assert len(adapter.submissions) == 1
    assert "n-rej-retry" not in engine._seen_cert_nonces
    engine.stop()


def test_concurrent_same_idempotency_key_submits_once(tmp_path):
    from threading import Event, Thread
    from titan.execution._broker_types import (
        AdapterHealth,
        AdapterSessionState,
        BrokerOrderAcknowledgement,
        BrokerOrderId,
    )

    entered = Event()
    release = Event()

    class BlockingAdapter:
        def __init__(self):
            self.submissions = []

        def heartbeat(self):
            return AdapterHealth(connected=True, session_state=AdapterSessionState.CONNECTED)

        def place_order(self, approved):
            self.submissions.append(approved)
            entered.set()
            assert release.wait(timeout=5)
            return BrokerOrderAcknowledgement(
                accepted=True,
                broker_order_id=BrokerOrderId(id="broker-concurrent"),
                order_status="new",
            )

    adapter = BlockingAdapter()
    engine = _armed_idempotency_engine(tmp_path, adapter)
    cycle_corr = str(uuid.uuid5(uuid.NAMESPACE_URL, "paper-1:daily-rebalance:concurrent-key"))
    first_results = []

    t = Thread(
        target=lambda: first_results.append(
            engine.submit_intent(_signed_intent(nonce="n-conc-1"), correlation_id=cycle_corr)
        )
    )
    t.start()
    assert entered.wait(timeout=5)
    try:
        second_res = engine.submit_intent(
            _signed_intent(nonce="n-conc-2"), correlation_id=cycle_corr
        )
    finally:
        release.set()
        t.join(timeout=5)

    assert not t.is_alive()
    assert len(adapter.submissions) == 1
    assert first_results and first_results[0].accepted is True
    assert second_res.accepted is False
    assert second_res.ambiguous is True
    assert "n-conc-2" not in engine._seen_cert_nonces
    engine.stop()


def test_idempotency_conflict_persistence_failure_remains_blocked(tmp_path):
    from titan.execution._broker_types import (
        AdapterHealth,
        AdapterSessionState,
        BrokerOrderAcknowledgement,
        BrokerOrderId,
    )

    class RecordingAdapter:
        def __init__(self):
            self.submissions = []

        def heartbeat(self):
            return AdapterHealth(connected=True, session_state=AdapterSessionState.CONNECTED)

        def place_order(self, approved):
            self.submissions.append(approved)
            return BrokerOrderAcknowledgement(
                accepted=True,
                broker_order_id=BrokerOrderId(id="broker-1"),
                order_status="new",
            )

    adapter = RecordingAdapter()
    engine = _armed_idempotency_engine(tmp_path, adapter)
    cycle_corr = str(uuid.uuid5(uuid.NAMESPACE_URL, "paper-1:daily-rebalance:persist-fail"))
    assert engine.submit_intent(_signed_intent(quantity="10", nonce="n-ok"), correlation_id=cycle_corr).accepted

    real_store = engine._event_store

    class _FailingConflictStore:
        def append(self, event):
            if getattr(event, "message_type", "") == "OrderIdempotencyConflict":
                raise RuntimeError("event store write failed")
            return real_store.append(event)

        def __getattr__(self, name):
            return getattr(real_store, name)

    engine._event_store = _FailingConflictStore()
    with pytest.raises(RuntimeError, match="event store write failed"):
        engine.submit_intent(
            _signed_intent(quantity="20", nonce="n-conflict-unconsumed"),
            correlation_id=cycle_corr,
        )

    assert len(adapter.submissions) == 1
    assert "n-conflict-unconsumed" not in engine._seen_cert_nonces
    engine.stop()


def test_conflicting_persisted_order_submitted_digests_fail_closed_on_init(tmp_path):
    from titan._core import EventEnvelope
    from titan.execution._broker_types import AdapterHealth, AdapterSessionState

    class DummyAdapter:
        def __init__(self):
            self.submissions = []

        def heartbeat(self):
            return AdapterHealth(connected=True, session_state=AdapterSessionState.CONNECTED)

        def place_order(self, approved):
            self.submissions.append(approved)

    engine = _armed_idempotency_engine(tmp_path, DummyAdapter())
    coid = "tit-paper-" + ("0" * 24)
    engine._event_store.append(EventEnvelope(
        "OrderSubmitted", "Execution", coid, "test",
        json.dumps({"client_order_id": coid, "intent_payload_digest": "a" * 64}),
    ))
    engine._event_store.append(EventEnvelope(
        "OrderSubmitted", "Execution", coid, "test",
        json.dumps({"client_order_id": coid, "intent_payload_digest": "b" * 64}),
    ))
    engine.stop()

    restarted = PaperTradingEngine(
        PaperConfig(
            risk_config=RiskConfig(
                ["EURUSD"],
                Money("50000", "USD"),
                1000,
                5000,
                Money("100000", "USD"),
                0.10,
                Money("5000", "USD"),
                5000,
                100,
            ),
            account_id="paper-1",
            state_path=str(tmp_path / "idempotency_state.json"),
        ),
        DummyAdapter(),
    )
    assert restarted.risk_gate.kill_switch.blocks_routing()
    res = restarted.submit_intent(_signed_intent(nonce="n-blocked"))
    assert res.accepted is False
    assert restarted.adapter.submissions == []
    restarted.stop()


def test_broker_submit_exception_is_flagged_ambiguous_and_not_resent(
    tmp_path, sign_uncertified_intents
):
    """A broker submit exception has an unknown outcome: flagged, parked, not resent.

    The rebalance orchestrator halts a cycle on ``OrderResult.ambiguous``; that flag
    must come from the engine's real UNKNOWN path, not from string matching.
    """
    from types import SimpleNamespace

    from titan._core import ContractType, Instrument, OrderState
    from tests.fixtures.session_init import initialize_fresh

    class TimeoutAdapter:
        def __init__(self):
            self.placements = 0

        def authenticate(self):
            from titan.execution._broker_types import AdapterSessionState

            return SimpleNamespace(
                session_id=str(uuid.uuid4()),
                state=AdapterSessionState.DISCONNECTED,
                created_at=datetime.now(timezone.utc).isoformat(),
            )

        def place_order(self, intent):
            self.placements += 1
            raise TimeoutError("broker submit timeout")

        def heartbeat(self):
            return SimpleNamespace(connected=True)

        def positions(self, account_id):
            return SimpleNamespace(positions=[])

        def holdings(self, account_id):
            return SimpleNamespace(cash=Money("100000", "USD"))

        def query_order(self, order_id):
            return None

        def save_order_count_state(self):
            return {"count": 0, "last_client_order_id": ""}

    adapter = TimeoutAdapter()
    engine = PaperTradingEngine(
        PaperConfig(
            risk_config=RiskConfig(
                ["AAPL"],
                Money("50000", "USD"),
                1000, 5000,
                Money("100000", "USD"),
                0.10,
                Money("5000", "USD"),
                5000, 100,
            ),
            currency="USD",
            starting_capital="100000",
            account_id="paper-1",
            state_path=str(tmp_path / "ambiguous.json"),
        ),
        adapter,
    )
    engine.register_instrument(
        Instrument(InstrumentId("AAPL", "STOCK"), "0.01", 1, "1.0", ContractType.Stock, "USD", 2)
    )
    initialize_fresh(engine)
    engine.start(sync_from_broker=False)

    intent = TradeIntent(
        strategy_id="test-strategy",
        strategy_package_digest="test-digest",
        account_id="paper-1",
        instrument_id="AAPL",
        side="BUY",
        quantity="100",
        order_type="MARKET",
        time_in_force="DAY",
        risk_profile_version="1.0",
        market_data_timestamp=datetime.now(timezone.utc).isoformat(),
        price="150.0",
        certificate_ref=None,
    )
    cycle_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "paper-1:daily-rebalance:2026-11-25"))

    result = engine.submit_intent(intent, correlation_id=cycle_id)
    assert result.accepted is False
    assert result.ambiguous is True
    assert adapter.placements == 1
    assert engine.risk_gate.kill_switch.blocks_routing() is True
    assert any(sm.current == OrderState.Unknown for sm in engine.order_states.values())

    # A retry must never resend into a possibly live order.
    again = engine.submit_intent(intent, correlation_id=cycle_id)
    assert again.accepted is False
    assert adapter.placements == 1
    engine.stop()


def _make_revocation_engine_setup(tmp_path, monkeypatch, *, rev_path=None, rev_pub_hex=None, max_age=3600.0):
    from datetime import timedelta
    from types import SimpleNamespace
    from cryptography.hazmat.primitives.asymmetric import ed25519
    from tests.fixtures.session_init import initialize_fresh
    from titan._core import ContractType, Instrument
    from titan.execution._broker_types import (
        AdapterSessionState,
        BrokerOrderAcknowledgement,
        BrokerOrderId,
    )
    from titan.research.promotion_certificate import (
        create_signed_certificate,
        execution_scope_parameters,
    )

    class RecordingPaperAdapter:
        def __init__(self):
            self.submissions = []
            self._order_num = 0

        def authenticate(self):
            return SimpleNamespace(
                session_id=str(uuid.uuid4()),
                state=AdapterSessionState.DISCONNECTED,
                created_at=datetime.now(timezone.utc).isoformat(),
            )

        def place_order(self, intent):
            self.submissions.append(intent)
            self._order_num += 1
            return BrokerOrderAcknowledgement(
                broker_order_id=BrokerOrderId(f"brk-{self._order_num}"),
                accepted=True,
            )

        def heartbeat(self):
            return SimpleNamespace(connected=True)

        def positions(self, account_id):
            return SimpleNamespace(positions=[])

        def holdings(self, account_id):
            return SimpleNamespace(cash=Money("100000", "USD"))

        def query_order(self, order_id):
            return None

        def save_order_count_state(self):
            return {"count": len(self.submissions), "last_client_order_id": ""}

    cert_priv = ed25519.Ed25519PrivateKey.generate()
    rev_priv = ed25519.Ed25519PrivateKey.generate()
    monkeypatch.setenv("TITAN_EXEC_PUBKEY", cert_priv.public_key().public_bytes_raw().hex())

    state_path = tmp_path / "revocation_state.json"
    adapter = RecordingPaperAdapter()
    cfg = PaperConfig(
        risk_config=RiskConfig(
            ["AAPL"],
            Money("50000", "USD"),
            1000,
            5000,
            Money("100000", "USD"),
            0.10,
            Money("5000", "USD"),
            5000,
            100,
        ),
        currency="USD",
        starting_capital="100000",
        account_id="paper-1",
        state_path=str(state_path),
        revocation_list_path=str(rev_path) if rev_path is not None else None,
        revocation_public_key_hex=(
            rev_pub_hex
            if rev_pub_hex is not None
            else rev_priv.public_key().public_bytes_raw().hex()
        ),
        revocation_max_age_seconds=max_age,
        require_revocation_source=True,
    )
    engine = PaperTradingEngine(cfg, adapter)
    engine.register_instrument(
        Instrument(InstrumentId("AAPL", "STOCK"), "0.01", 1, "1.0", ContractType.Stock, "USD", 2)
    )
    initialize_fresh(engine)
    engine.start(sync_from_broker=False)

    pkg_digest = hashlib.sha256(b"pkg-v1").hexdigest()

    def build_intent(*, strategy_id="strat-rev-test", nonce="nonce-1", digest=pkg_digest):
        cert = create_signed_certificate(
            cert_priv,
            strategy_id,
            (datetime.now(timezone.utc) + timedelta(days=30)).isoformat(),
            content_digest=digest,
            parameters=execution_scope_parameters(
                instrument="AAPL",
                side="BUY",
                max_quantity=100,
                account="paper-1",
                order_types=["LIMIT"],
            ),
            nonce=nonce,
        )
        intent = TradeIntent(
            strategy_id=strategy_id,
            strategy_package_digest=digest,
            account_id="paper-1",
            instrument_id="AAPL",
            side="BUY",
            quantity="10",
            order_type="LIMIT",
            time_in_force="DAY",
            risk_profile_version="1.0",
            market_data_timestamp=datetime.now(timezone.utc).isoformat(),
            price="150.00",
            certificate_ref=json.dumps(cert.__dict__),
        )
        return cert, intent

    return engine, adapter, cert_priv, rev_priv, cfg, build_intent


@pytest.mark.parametrize(
    "match_axis",
    ["certificate_digest", "nonce", "content_digest", "strategy_id"],
)
def test_revoked_certificate_rejected_across_all_match_axes(tmp_path, monkeypatch, match_axis):
    from datetime import timedelta
    from titan.operations._metrics_integration import get_registry
    from titan.research.promotion_certificate import (
        CertificateRevocationError,
        certificate_digest,
        create_signed_revocation_list,
    )

    rev_file = tmp_path / "revocations.json"
    engine, adapter, _, rev_priv, _, build_intent = _make_revocation_engine_setup(
        tmp_path, monkeypatch, rev_path=rev_file
    )
    try:
        cert, intent = build_intent(nonce=f"nonce-{match_axis}")
        now = datetime.now(timezone.utc)
        kwargs = {
            "sequence": 1,
            "issued_at": (now - timedelta(seconds=5)).isoformat(),
            "expires_at": (now + timedelta(hours=1)).isoformat(),
        }
        if match_axis == "certificate_digest":
            kwargs["revoked_certificate_digests"] = (certificate_digest(cert),)
        elif match_axis == "nonce":
            kwargs["revoked_nonces"] = (cert.nonce,)
        elif match_axis == "content_digest":
            kwargs["revoked_content_digests"] = (cert.content_digest,)
        elif match_axis == "strategy_id":
            kwargs["revoked_strategy_ids"] = (cert.strategy_id,)

        rev_list = create_signed_revocation_list(rev_priv, **kwargs)
        rev_file.write_text(rev_list.to_json(), encoding="utf-8")

        corr_id = str(uuid.uuid4())
        with pytest.raises(CertificateRevocationError) as exc_info:
            engine.submit_intent(intent, correlation_id=corr_id)

        assert exc_info.value.reason_code == "CERTIFICATE_REVOKED"
        assert adapter.submissions == []

        rejected_events = engine._event_store.replay_by_type("CertificateRejected")
        assert len(rejected_events) == 1
        assert json.loads(rejected_events[0].payload)["reason_code"] == "CERTIFICATE_REVOKED"

        assert any(
            m.name == "execution.certificate_rejections"
            and m.tags == {"reason_code": "CERTIFICATE_REVOKED"}
            for m in get_registry().snapshot_metrics()
        )
    finally:
        engine.stop()


def test_revocation_unavailable_invalid_and_stale_fail_closed(tmp_path, monkeypatch):
    from datetime import timedelta
    from cryptography.hazmat.primitives.asymmetric import ed25519
    from titan.research.promotion_certificate import (
        CertificateRevocationError,
        create_signed_revocation_list,
    )

    # 1. Missing revocation file -> CERTIFICATE_REVOCATION_UNAVAILABLE
    missing_path = tmp_path / "missing_rev.json"
    engine, adapter, _, rev_priv, _, build_intent = _make_revocation_engine_setup(
        tmp_path, monkeypatch, rev_path=missing_path, max_age=30.0
    )
    try:
        _, intent = build_intent(nonce="n-missing")
        with pytest.raises(CertificateRevocationError) as exc_info:
            engine.submit_intent(intent)
        assert exc_info.value.reason_code == "CERTIFICATE_REVOCATION_UNAVAILABLE"

        # 2. Tampered / forged / unknown-field / future-dated -> CERTIFICATE_REVOCATION_INVALID
        now = datetime.now(timezone.utc)
        valid_rev = create_signed_revocation_list(
            rev_priv,
            sequence=1,
            issued_at=(now - timedelta(seconds=5)).isoformat(),
            expires_at=(now + timedelta(hours=1)).isoformat(),
        )
        tampered = valid_rev.to_dict()
        tampered["sequence"] = 2
        missing_path.write_text(json.dumps(tampered), encoding="utf-8")
        with pytest.raises(CertificateRevocationError) as exc_info:
            engine.submit_intent(intent)
        assert exc_info.value.reason_code == "CERTIFICATE_REVOCATION_INVALID"

        forged = create_signed_revocation_list(
            ed25519.Ed25519PrivateKey.generate(),
            sequence=1,
            issued_at=(now - timedelta(seconds=5)).isoformat(),
            expires_at=(now + timedelta(hours=1)).isoformat(),
        )
        missing_path.write_text(forged.to_json(), encoding="utf-8")
        with pytest.raises(CertificateRevocationError) as exc_info:
            engine.submit_intent(intent)
        assert exc_info.value.reason_code == "CERTIFICATE_REVOCATION_INVALID"

        with_unknown = valid_rev.to_dict()
        with_unknown["unexpected"] = "field"
        missing_path.write_text(json.dumps(with_unknown), encoding="utf-8")
        with pytest.raises(CertificateRevocationError) as exc_info:
            engine.submit_intent(intent)
        assert exc_info.value.reason_code == "CERTIFICATE_REVOCATION_INVALID"

        future_rev = create_signed_revocation_list(
            rev_priv,
            sequence=1,
            issued_at=(now + timedelta(seconds=30)).isoformat(),
            expires_at=(now + timedelta(hours=1)).isoformat(),
        )
        missing_path.write_text(future_rev.to_json(), encoding="utf-8")
        with pytest.raises(CertificateRevocationError) as exc_info:
            engine.submit_intent(intent)
        assert exc_info.value.reason_code == "CERTIFICATE_REVOCATION_INVALID"

        # 3. Expired list -> CERTIFICATE_REVOCATION_STALE
        expired_rev = create_signed_revocation_list(
            rev_priv,
            sequence=1,
            issued_at=(now - timedelta(seconds=20)).isoformat(),
            expires_at=(now - timedelta(seconds=5)).isoformat(),
        )
        missing_path.write_text(expired_rev.to_json(), encoding="utf-8")
        with pytest.raises(CertificateRevocationError) as exc_info:
            engine.submit_intent(intent)
        assert exc_info.value.reason_code == "CERTIFICATE_REVOCATION_STALE"

        # 4. Exceeded max age -> CERTIFICATE_REVOCATION_STALE
        old_rev = create_signed_revocation_list(
            rev_priv,
            sequence=1,
            issued_at=(now - timedelta(seconds=120)).isoformat(),
            expires_at=(now + timedelta(hours=1)).isoformat(),
        )
        missing_path.write_text(old_rev.to_json(), encoding="utf-8")
        with pytest.raises(CertificateRevocationError) as exc_info:
            engine.submit_intent(intent)
        assert exc_info.value.reason_code == "CERTIFICATE_REVOCATION_STALE"

        assert adapter.submissions == []
        reasons = [
            json.loads(ev.payload)["reason_code"]
            for ev in engine._event_store.replay_by_type("CertificateRejected")
        ]
        assert reasons == [
            "CERTIFICATE_REVOCATION_UNAVAILABLE",
            "CERTIFICATE_REVOCATION_INVALID",
            "CERTIFICATE_REVOCATION_INVALID",
            "CERTIFICATE_REVOCATION_INVALID",
            "CERTIFICATE_REVOCATION_INVALID",
            "CERTIFICATE_REVOCATION_STALE",
            "CERTIFICATE_REVOCATION_STALE",
        ]
    finally:
        engine.stop()

    # 5. Missing revocation pubkey -> CERTIFICATE_REVOCATION_UNAVAILABLE
    no_key_dir = tmp_path / "no_pubkey"
    no_key_dir.mkdir()
    rev_file = no_key_dir / "rev.json"
    rev_file.write_text("{}", encoding="utf-8")
    engine2, adapter2, _, _, _, build_intent2 = _make_revocation_engine_setup(
        no_key_dir, monkeypatch, rev_path=rev_file, rev_pub_hex=""
    )
    try:
        _, intent2 = build_intent2(nonce="n-nokey")
        with pytest.raises(CertificateRevocationError) as exc_info:
            engine2.submit_intent(intent2)
        assert exc_info.value.reason_code == "CERTIFICATE_REVOCATION_UNAVAILABLE"
        assert adapter2.submissions == []
    finally:
        engine2.stop()


def test_revocation_hot_reload_mid_session_without_restart(tmp_path, monkeypatch):
    from datetime import timedelta
    from titan.research.promotion_certificate import (
        CertificateRevocationError,
        create_signed_revocation_list,
    )

    rev_file = tmp_path / "hot_reload_rev.json"
    engine, adapter, _, rev_priv, _, build_intent = _make_revocation_engine_setup(
        tmp_path, monkeypatch, rev_path=rev_file
    )
    try:
        now = datetime.now(timezone.utc)
        rev_file.write_text(
            create_signed_revocation_list(
                rev_priv,
                sequence=1,
                issued_at=(now - timedelta(seconds=5)).isoformat(),
                expires_at=(now + timedelta(hours=1)).isoformat(),
            ).to_json(),
            encoding="utf-8",
        )
        _, intent1 = build_intent(nonce="hot-n1")
        res1 = engine.submit_intent(intent1)
        assert res1.accepted is True
        assert len(adapter.submissions) == 1

        # Update revocation list on disk mid-session without restarting engine
        rev_file.write_text(
            create_signed_revocation_list(
                rev_priv,
                sequence=2,
                issued_at=(now - timedelta(seconds=2)).isoformat(),
                expires_at=(now + timedelta(hours=1)).isoformat(),
                revoked_nonces=("hot-n2",),
                reason="mid-session-revoke",
            ).to_json(),
            encoding="utf-8",
        )
        _, intent2 = build_intent(nonce="hot-n2")
        with pytest.raises(CertificateRevocationError) as exc_info:
            engine.submit_intent(intent2)
        assert exc_info.value.reason_code == "CERTIFICATE_REVOKED"
        assert len(adapter.submissions) == 1
    finally:
        engine.stop()


def test_revocation_anti_rollback_persists_across_restart_and_corrupt_watermark_triggers_kill_switch(
    tmp_path, monkeypatch
):
    from datetime import timedelta
    from titan._core import ContractType, EventEnvelope, Instrument, InstrumentId
    from titan.research.promotion_certificate import (
        CertificateRevocationError,
        create_signed_revocation_list,
    )

    rev_file = tmp_path / "rollback_rev.json"
    engine1, adapter1, _, rev_priv, cfg, build_intent = _make_revocation_engine_setup(
        tmp_path, monkeypatch, rev_path=rev_file
    )
    now = datetime.now(timezone.utc)
    rev_file.write_text(
        create_signed_revocation_list(
            rev_priv,
            sequence=5,
            issued_at=(now - timedelta(seconds=5)).isoformat(),
            expires_at=(now + timedelta(hours=1)).isoformat(),
        ).to_json(),
        encoding="utf-8",
    )
    _, intent1 = build_intent(nonce="rb-n1")
    assert engine1.submit_intent(intent1).accepted is True
    assert len(adapter1.submissions) == 1
    engine1.stop()

    # Replace file on disk with an older sequence (4 < 5)
    rev_file.write_text(
        create_signed_revocation_list(
            rev_priv,
            sequence=4,
            issued_at=(now - timedelta(seconds=3)).isoformat(),
            expires_at=(now + timedelta(hours=1)).isoformat(),
        ).to_json(),
        encoding="utf-8",
    )

    # Restart engine on the same durable state/event store
    adapter2 = type(adapter1)()
    engine2 = PaperTradingEngine(cfg, adapter2)
    engine2.register_instrument(
        Instrument(InstrumentId("AAPL", "STOCK"), "0.01", 1, "1.0", ContractType.Stock, "USD", 2)
    )
    engine2.start(sync_from_broker=False)
    try:
        assert engine2._revocation_high_water_seq == 5
        _, intent2 = build_intent(nonce="rb-n2")
        with pytest.raises(CertificateRevocationError) as exc_info:
            engine2.submit_intent(intent2)
        assert exc_info.value.reason_code == "CERTIFICATE_REVOCATION_ROLLBACK"
        assert adapter2.submissions == []

        # Stubbing verify() still enforces revocation + watermark checks
        engine2.certificate_registry.verify = lambda cert: True
        with pytest.raises(CertificateRevocationError) as exc_info:
            engine2.submit_intent(intent2)
        assert exc_info.value.reason_code == "CERTIFICATE_REVOCATION_ROLLBACK"

        # Inject corrupt RevocationWatermarkUpdated event -> restart triggers kill switch
        engine2._event_store.append(
            EventEnvelope(
                "RevocationWatermarkUpdated",
                "Execution",
                str(uuid.uuid4()),
                "titan_python",
                json.dumps({"sequence": "corrupt"}),
            )
        )
    finally:
        engine2.stop()

    adapter3 = type(adapter1)()
    engine3 = PaperTradingEngine(cfg, adapter3)
    try:
        assert engine3._revocation_replay_failed is True
        assert engine3.risk_gate.kill_switch.blocks_routing() is True
        _, intent3 = build_intent(nonce="rb-n3")
        with pytest.raises(CertificateRevocationError) as exc_info:
            engine3.submit_intent(intent3)
        assert exc_info.value.reason_code == "CERTIFICATE_REVOCATION_INVALID"
        assert adapter3.submissions == []
    finally:
        engine3.stop()


def test_revocation_watermark_append_failure_and_config_validation(tmp_path, monkeypatch):
    from datetime import timedelta
    from types import SimpleNamespace
    from titan.research.promotion_certificate import (
        CertificateRevocationError,
        create_signed_revocation_list,
    )

    with pytest.raises(ValueError, match="revocation_max_age_seconds"):
        PaperConfig(
            risk_config=RiskConfig(
                ["AAPL"], Money("50000", "USD"), 1000, 5000, Money("100000", "USD"),
                0.10, Money("5000", "USD"), 5000, 100,
            ),
            revocation_max_age_seconds=True,
        )

    monkeypatch.setenv("TITAN_EXEC_REVOCATION_MAX_AGE_SECONDS", "not-a-float")
    with pytest.raises(ValueError, match="TITAN_EXEC_REVOCATION_MAX_AGE_SECONDS"):
        PaperTradingEngine(
            PaperConfig(
                risk_config=RiskConfig(
                    ["AAPL"], Money("50000", "USD"), 1000, 5000, Money("100000", "USD"),
                    0.10, Money("5000", "USD"), 5000, 100,
                ),
                state_path=str(tmp_path / "bad_env_state.json"),
            ),
            SimpleNamespace(),
        )
    monkeypatch.delenv("TITAN_EXEC_REVOCATION_MAX_AGE_SECONDS", raising=False)

    rev_file = tmp_path / "append_fail_rev.json"
    engine, adapter, _, rev_priv, _, build_intent = _make_revocation_engine_setup(
        tmp_path, monkeypatch, rev_path=rev_file
    )
    try:
        now = datetime.now(timezone.utc)
        rev_file.write_text(
            create_signed_revocation_list(
                rev_priv,
                sequence=1,
                issued_at=(now - timedelta(seconds=5)).isoformat(),
                expires_at=(now + timedelta(hours=1)).isoformat(),
            ).to_json(),
            encoding="utf-8",
        )
        real_store = engine._event_store

        class _FailWatermarkStore:
            def append(self, envelope):
                if envelope.event_type == "RevocationWatermarkUpdated":
                    raise OSError("disk full")
                return real_store.append(envelope)

            def __getattr__(self, name):
                return getattr(real_store, name)

        engine._event_store = _FailWatermarkStore()
        _, intent = build_intent(nonce="wm-fail-1")
        with pytest.raises(CertificateRevocationError) as exc_info:
            engine.submit_intent(intent)
        assert exc_info.value.reason_code == "CERTIFICATE_REVOCATION_UNAVAILABLE"
        assert engine._revocation_high_water_seq == 0
        assert adapter.submissions == []
    finally:
        engine._event_store = real_store  # restore before stop
        engine.stop()


