"""Runner-level (P2a) acceptance tests for ``run_live_paper_rebalance``.

These tests invoke the real runner entry point and patch only its data loaders
and broker seams (an adapter factory and, for lifecycle tests, the engine
constructor). No broker network, credentials, or live orders are involved.

Covered invariants (specifications/Execution.spec.md "Paper runner (P2a)"):
- dry-run is strictly non-executable, even with a certificate reference set;
- paper mode needs durable state and verified strategy provenance before any
  broker contact;
- unverified/stale broker truth and failed startup sync stop the cycle before
  proposal submission and still tear the engine down;
- instrument-registration failures propagate and teardown still runs;
- an ambiguous submission outcome halts the cycle;
- counts reflect the engine results actually observed.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from titan._core import Money
from titan.execution._broker_types import (
    BrokerBalanceSnapshot,
    BrokerOrderAcknowledgement,
    BrokerOrderId,
    BrokerPositionSnapshot,
    OrderResult,
)
from scripts import run_live_paper_session as runner

SYMBOLS = ["AAPL", "MSFT", "NVDA", "GOOGL", "AMZN", "META", "JPM", "XOM", "INTC", "F"]


@pytest.fixture
def prices_df() -> pd.DataFrame:
    dates = pd.date_range("2023-01-01", periods=100, freq="B")
    rng = np.random.default_rng(42)
    rets = rng.normal(0.0005, 0.015, size=(100, len(SYMBOLS)))
    return pd.DataFrame(100.0 * np.exp(np.cumsum(rets, axis=0)), index=dates, columns=SYMBOLS)


@pytest.fixture
def patched_runner(monkeypatch, tmp_path, prices_df):
    """Patch the runner's data loaders so a cycle runs entirely offline."""
    calls = {"events": 0, "universe": 0}
    cache = tmp_path / "intraday_5m"
    cache.mkdir()

    event_date = prices_df.index[5].strftime("%Y-%m-%d")
    valid_events = pd.DataFrame([
        {
            "symbol": sym,
            "effective_trade_date": event_date,
            "sue_price_deflated": 0.05 - idx * 0.01,
        }
        for idx, sym in enumerate(SYMBOLS)
    ])
    events_path = tmp_path / "us_sp50_earnings_events_v1.parquet"
    valid_events.to_parquet(events_path)
    events_digest = hashlib.sha256(events_path.read_bytes()).hexdigest()
    last_price_date = prices_df.index[-1].strftime("%Y-%m-%d")

    class _FakeManifest:
        universe = list(SYMBOLS)
        coverage_to = last_price_date
        checksums = {events_path.name: events_digest}

        @classmethod
        def load(cls, path):
            return cls()

    def _load_events(path):
        calls["events"] += 1
        return pd.read_parquet(path)

    def _build_universe(series_map, manifest):
        calls["universe"] += 1
        return SimpleNamespace(prices=prices_df)

    monkeypatch.setattr(runner, "EquitiesUniverseManifest", _FakeManifest)
    monkeypatch.setattr(runner, "CACHE_DIR", cache)
    monkeypatch.setattr(runner, "EVENTS_PATH", events_path)
    monkeypatch.setattr(runner, "load_pit_earnings_events", _load_events)
    monkeypatch.setattr(runner, "build_equities_universe", _build_universe)
    monkeypatch.setenv("APCA_API_KEY_ID", "test-key")
    monkeypatch.setenv("APCA_API_SECRET_KEY", "test-secret")
    monkeypatch.setenv("TITAN_STATE_PATH", str(tmp_path / "paper_state.json"))
    monkeypatch.setenv("TITAN_BROKER_TRUTH_MAX_AGE_SECONDS", "30")

    from cryptography.hazmat.primitives.asymmetric import ed25519
    from titan.research.promotion_certificate import create_signed_revocation_list

    rev_priv = ed25519.Ed25519PrivateKey.generate()
    rev_now = datetime.now(timezone.utc)
    rev_list = create_signed_revocation_list(
        rev_priv,
        sequence=1,
        issued_at=(rev_now - timedelta(seconds=5)).isoformat(),
        expires_at=(rev_now + timedelta(hours=1)).isoformat(),
    )
    rev_path = tmp_path / "revocation_list.json"
    rev_path.write_text(rev_list.to_json(), encoding="utf-8")
    monkeypatch.setenv("TITAN_EXEC_REVOCATION_PATH", str(rev_path))
    monkeypatch.setenv(
        "TITAN_EXEC_REVOCATION_PUBKEY",
        rev_priv.public_key().public_bytes_raw().hex(),
    )
    monkeypatch.setenv("TITAN_EXEC_REVOCATION_MAX_AGE_SECONDS", "3600")

    monkeypatch.delenv("TITAN_PIT_MAX_STALE_TRADING_DAYS", raising=False)
    monkeypatch.delenv("TITAN_EXEC_CERT_REFS", raising=False)
    monkeypatch.delenv("TITAN_EXEC_CERT_REF", raising=False)
    return calls


@pytest.fixture
def fake_engines(monkeypatch):
    """Install a recording stand-in engine class and reset the created list."""
    created: list = []

    class FakeEngine:
        def __init__(self, config, adapter):
            self.config = config
            self.adapter = adapter
            self.submitted: list = []
            self.registered: list = []
            self.started = False
            self.stopped = False
            self._broker_positions_verified = True
            self._broker_cash_verified = True
            self.reconciled = False
            self.kill_switch_blocked = False
            self.risk_gate = SimpleNamespace(
                kill_switch=SimpleNamespace(blocks_routing=lambda: self.kill_switch_blocked)
            )
            self.portfolio = SimpleNamespace(positions={})
            created.append(self)

        def start(self, sync_from_broker: bool = False):
            self.started = True
            return "session"

        def reconcile(self):
            self.reconciled = True
            return SimpleNamespace(severity=None, position_drifts=[])

        def broker_truth_freshness(self):
            reasons = []
            if not self._broker_positions_verified:
                reasons.append("positions_snapshot_unverified")
            if not self._broker_cash_verified:
                reasons.append("cash_snapshot_unverified")
            return SimpleNamespace(fresh=not reasons, reason_codes=tuple(reasons))

        def register_instrument(self, instrument):
            self.registered.append(instrument)

        def status(self):
            return SimpleNamespace(portfolio_value=Money("100000", "USD"))

        def submit_intent(self, intent, *, correlation_id: str = ""):
            self.submitted.append((intent, correlation_id))
            return OrderResult(accepted=True, broker_order_id=BrokerOrderId(id="fake-order"))

        def stop(self):
            self.stopped = True

    monkeypatch.setattr(runner, "PaperTradingEngine", FakeEngine)
    return created


class RecordingAdapter:
    """Broker adapter fake: records placements, never touches a network."""

    def __init__(self, cash: str = "100000"):
        self.placed: list = []
        self.cash = Money(cash, "USD")
        self.fail_snapshots = False

    def authenticate(self):
        import uuid
        from datetime import datetime, timezone
        from titan.execution._broker_types import AdapterSessionState

        return SimpleNamespace(
            session_id=str(uuid.uuid4()),
            state=AdapterSessionState.DISCONNECTED,
            created_at=datetime.now(timezone.utc).isoformat(),
        )

    def heartbeat(self):
        from titan.execution._broker_types import AdapterHealth, AdapterSessionState

        return AdapterHealth(
            connected=True,
            session_state=AdapterSessionState.CONNECTED,
        )

    def holdings(self, account_id: str):
        if self.fail_snapshots:
            raise ConnectionError("holdings unavailable")
        return BrokerBalanceSnapshot(
            account_id=account_id,
            currency="USD",
            cash=self.cash,
            portfolio_value=self.cash,
            buying_power=self.cash,
            equity=self.cash,
            timestamp=datetime.now(timezone.utc).isoformat(),
        )

    def positions(self, account_id: str):
        if self.fail_snapshots:
            raise ConnectionError("positions unavailable")
        return BrokerPositionSnapshot(
            account_id=account_id,
            positions=[],
            timestamp=datetime.now(timezone.utc).isoformat(),
        )

    def place_order(self, intent):
        self.placed.append(intent)
        return BrokerOrderAcknowledgement(
            accepted=True,
            broker_order_id=BrokerOrderId(id=f"fake-{len(self.placed)}"),
            rejection_reason=None,
            fill_price=None,
            fill_quantity=None,
            order_status="new",
        )


def _write_package_manifest(root, *, strategy_id="daily-rebalance", content=b"strategy-code"):
    package_file = root / "src" / "strategy.py"
    package_file.parent.mkdir(parents=True, exist_ok=True)
    package_file.write_bytes(content)
    body = {
        "schema_version": 1,
        "strategy_id": strategy_id,
        "package_version": "test-1",
        "files": [{
            "path": "src/strategy.py",
            "sha256": hashlib.sha256(content).hexdigest(),
        }],
    }
    package_digest = hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    manifest_path = root / "manifest.json"
    manifest_path.write_text(
        json.dumps({**body, "package_digest": package_digest}), encoding="utf-8"
    )
    return manifest_path, package_digest, package_file


def test_strategy_package_manifest_verifies_files_and_digest(tmp_path):
    from titan.strategies.package_manifest import StrategyPackageManifest

    manifest_path, expected_digest, package_file = _write_package_manifest(tmp_path)
    manifest = StrategyPackageManifest.load_verified(
        manifest_path,
        repository_root=tmp_path,
        expected_strategy_id="daily-rebalance",
    )
    assert manifest.package_digest == expected_digest

    package_file.write_bytes(b"changed after manifest creation")
    with pytest.raises(ValueError, match="(?i)file digest mismatch"):
        StrategyPackageManifest.load_verified(
            manifest_path,
            repository_root=tmp_path,
            expected_strategy_id="daily-rebalance",
        )


def test_strategy_package_manifest_requires_complete_file_set(tmp_path):
    from titan.strategies.package_manifest import StrategyPackageManifest

    manifest_path, _, _ = _write_package_manifest(tmp_path)
    with pytest.raises(ValueError, match="incomplete.*missing required files"):
        StrategyPackageManifest.load_verified(
            manifest_path,
            repository_root=tmp_path,
            expected_strategy_id="daily-rebalance",
            required_paths=("src/strategy.py", "src/risk.py"),
        )


def test_shadow_analysis_only_prints_proposals_without_execution(
    monkeypatch, prices_df, tmp_path, capsys
):
    from scripts import run_alpaca_shadow_session as shadow

    event_date = prices_df.index[5].strftime("%Y-%m-%d")
    valid_events = pd.DataFrame([
        {
            "symbol": sym,
            "effective_trade_date": event_date,
            "sue_price_deflated": 0.05 - idx * 0.01,
        }
        for idx, sym in enumerate(SYMBOLS)
    ])
    events_path = tmp_path / "shadow_events.parquet"
    valid_events.to_parquet(events_path)
    events_digest = hashlib.sha256(events_path.read_bytes()).hexdigest()

    class _FakeManifest:
        universe = list(SYMBOLS)
        coverage_to = prices_df.index[-1].strftime("%Y-%m-%d")
        checksums = {events_path.name: events_digest}

        @classmethod
        def load(cls, path):
            return cls()

    monkeypatch.setattr(shadow, "EquitiesUniverseManifest", _FakeManifest)
    monkeypatch.setattr(shadow, "EVENTS_PATH", events_path)
    monkeypatch.setattr(shadow, "load_pit_earnings_events", lambda path: pd.read_parquet(path))
    monkeypatch.setattr(shadow, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(
        shadow, "build_equities_universe",
        lambda series_map, manifest: SimpleNamespace(prices=prices_df),
    )

    shadow.main()
    output = capsys.readouterr().out
    assert "Orders Planned:" in output
    assert "NO ORDERS SUBMITTED" in output
    assert "Orders Dispatched:" not in output


def test_engine_submit_rechecks_broker_truth_freshness(tmp_path):
    from titan._core import RiskConfig, TradeIntent
    from titan.execution.engine import PaperConfig, PaperTradingEngine

    class _Adapter(RecordingAdapter):
        pass

    now = datetime.now(timezone.utc)
    adapter = _Adapter()
    engine = PaperTradingEngine(
        PaperConfig(
            risk_config=RiskConfig(
                ["EURUSD"], Money("50000", "USD"), 1000, 5000,
                Money("100000", "USD"), 0.10, Money("5000", "USD"), 5000, 100,
            ),
            account_id="paper-1",
            state_path=str(tmp_path / "state.json"),
            broker_truth_max_age_seconds=30,
        ),
        adapter,
    )
    engine.start(sync_from_broker=True)
    try:
        engine._broker_positions_timestamp = (now - timedelta(seconds=31)).isoformat()
        digest = "a" * 64
        engine.certificate_registry.verify = lambda cert: True
        intent = TradeIntent(
            strategy_id="freshness-test",
            strategy_package_digest=digest,
            account_id="paper-1",
            instrument_id="EURUSD",
            side="BUY",
            quantity="1",
            order_type="MARKET",
            time_in_force="DAY",
            risk_profile_version="1.0",
            market_data_timestamp=now.isoformat(),
            price="1.05",
            certificate_ref=json.dumps({
                "strategy_id": "freshness-test",
                "expires_at": "2099-01-01T00:00:00Z",
                "signature": "test-only-verifier-stub",
                "content_digest": digest,
                "parameters": {
                    "instrument": "EURUSD", "side": "BUY",
                    "max_quantity": 1, "account": "paper-1",
                },
            }),
        )
        result = engine.submit_intent(intent)
        assert not result.accepted
        assert "positions_snapshot_stale" in result.rejection_reason
        assert adapter.placed == []
    finally:
        engine.stop()


def test_strategy_package_manifest_rejects_wrong_strategy_and_traversal(tmp_path):
    from titan.strategies.package_manifest import StrategyPackageManifest

    manifest_path, _, _ = _write_package_manifest(tmp_path, strategy_id="other")
    with pytest.raises(ValueError, match="(?i)strategy id"):
        StrategyPackageManifest.load_verified(
            manifest_path,
            repository_root=tmp_path,
            expected_strategy_id="daily-rebalance",
        )

    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    payload["strategy_id"] = "daily-rebalance"
    payload["files"][0]["path"] = "../outside.py"
    package_body = {key: payload[key] for key in (
        "schema_version", "strategy_id", "package_version", "files"
    )}
    payload["package_digest"] = hashlib.sha256(
        json.dumps(package_body, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    manifest_path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError, match="(?i)unsafe package path"):
        StrategyPackageManifest.load_verified(
            manifest_path,
            repository_root=tmp_path,
            expected_strategy_id="daily-rebalance",
        )


def test_checked_in_daily_rebalance_manifest_resolves_sha256_digest():
    digest = runner.resolve_daily_rebalance_package_digest()
    assert len(digest) == 64
    assert all(char in "0123456789abcdef" for char in digest)


def test_paper_mode_requires_explicit_broker_truth_max_age(
    patched_runner, fake_engines, monkeypatch
):
    monkeypatch.delenv("TITAN_BROKER_TRUTH_MAX_AGE_SECONDS", raising=False)
    adapter_calls = []

    with pytest.raises(RuntimeError, match="TITAN_BROKER_TRUTH_MAX_AGE_SECONDS"):
        runner.run_live_paper_rebalance(
            dry_run=False,
            adapter_factory=lambda *args: adapter_calls.append(args),
        )

    assert adapter_calls == []
    assert fake_engines == []


def test_paper_certificate_map_is_normalized_per_symbol_and_side(monkeypatch):
    certificate_a = {"strategy_id": "daily-rebalance", "signature": "signed-a"}
    certificate_b = {"strategy_id": "daily-rebalance", "signature": "signed-b"}
    monkeypatch.setenv(
        "TITAN_EXEC_CERT_REFS",
        json.dumps({"aapl|buy": certificate_a, "MSFT|SELL": certificate_b}),
    )
    assert runner._daily_rebalance_certificate_refs() == {
        ("AAPL", "BUY"): json.dumps(certificate_a, sort_keys=True, separators=(",", ":")),
        ("MSFT", "SELL"): json.dumps(certificate_b, sort_keys=True, separators=(",", ":")),
    }


def test_paper_certificate_map_malformed_fails_before_adapter(
    patched_runner, fake_engines, monkeypatch
):
    monkeypatch.setenv("TITAN_EXEC_CERT_REFS", "not-json")
    adapters = []

    with pytest.raises(ValueError, match="TITAN_EXEC_CERT_REFS"):
        runner.run_live_paper_rebalance(
            dry_run=False,
            adapter_factory=lambda *args: adapters.append(args),
        )

    assert adapters == []
    assert fake_engines == []


def test_stale_broker_truth_blocks_runner_before_strategy_or_submission(
    patched_runner, fake_engines, monkeypatch
):
    original = runner.PaperTradingEngine

    class _StaleBrokerTruth(original):
        def broker_truth_freshness(self):
            return SimpleNamespace(
                fresh=False, reason_codes=("positions_snapshot_stale",)
            )

    monkeypatch.setattr(runner, "PaperTradingEngine", _StaleBrokerTruth)
    adapter = RecordingAdapter()

    with pytest.raises(RuntimeError, match="positions_snapshot_stale"):
        runner.run_live_paper_rebalance(
            dry_run=False, adapter_factory=lambda *args: adapter
        )

    engine = fake_engines[-1]
    assert engine.reconciled
    assert engine.stopped
    assert engine.submitted == []
    assert adapter.placed == []
    assert patched_runner["universe"] == 0


@pytest.mark.parametrize(
    ("positions_timestamp", "cash_timestamp", "reason"),
    [
        ("stale", "fresh", "positions_snapshot_stale"),
        ("fresh", "", "cash_snapshot_timestamp_missing"),
        ("future", "fresh", "positions_snapshot_timestamp_in_future"),
        ("fresh", "invalid", "cash_snapshot_timestamp_invalid"),
    ],
)
def test_engine_broker_truth_freshness_rejects_bad_snapshot_times(
    tmp_path, positions_timestamp, cash_timestamp, reason
):
    from titan.execution.engine import PaperConfig, PaperTradingEngine
    from titan._core import RiskConfig

    now = datetime.now(timezone.utc)
    timestamp_values = {
        "": "",
        "fresh": now.isoformat(),
        "stale": (now - timedelta(seconds=31)).isoformat(),
        "future": (now + timedelta(seconds=1)).isoformat(),
        "invalid": "not-a-timestamp",
    }

    class _TimestampAdapter(RecordingAdapter):
        def holdings(self, account_id):
            snapshot = super().holdings(account_id)
            snapshot.timestamp = timestamp_values[cash_timestamp]
            return snapshot

        def positions(self, account_id):
            snapshot = super().positions(account_id)
            snapshot.timestamp = timestamp_values[positions_timestamp]
            return snapshot

    risk_config = RiskConfig(
        [], Money("100000", "USD"), 1000, 5000,
        Money("100000", "USD"), 0.10, Money("5000", "USD"), 5000, 100,
    )
    engine = PaperTradingEngine(
        PaperConfig(
            risk_config=risk_config,
            account_id="paper-1",
            state_path=str(tmp_path / "state.json"),
            broker_truth_max_age_seconds=30,
        ),
        _TimestampAdapter(),
    )
    engine.start(sync_from_broker=True)
    try:
        verdict = engine.broker_truth_freshness(now=now)
        assert not verdict.fresh
        assert reason in verdict.reason_codes
    finally:
        engine.stop()


def test_dry_run_with_certificate_builds_no_adapter_or_engine(patched_runner, monkeypatch, fake_engines):
    """A configured certificate must not make dry-run executable."""
    monkeypatch.setenv("TITAN_EXEC_CERT_REF", '{"strategy_id": "daily-rebalance"}')

    def _no_adapter(*args, **kwargs):
        raise AssertionError("dry-run must not construct a broker adapter")

    summary = runner.run_live_paper_rebalance(dry_run=True, adapter_factory=_no_adapter)

    assert fake_engines == [], "dry-run must not construct an execution engine"
    assert summary.orders_dispatched == 0
    assert summary.orders_authorized == 0
    assert summary.dispatched_orders == ()
    assert len(summary.planned_orders) > 0, "dry-run must still preview the rebalance"


def test_paper_mode_rejects_empty_durable_state_path(patched_runner, monkeypatch, fake_engines):
    """An empty state path is not durable: fail closed before broker contact."""
    monkeypatch.setenv("TITAN_STATE_PATH", "")

    def _no_adapter(*args, **kwargs):
        raise AssertionError("state validation must precede adapter construction")

    with pytest.raises(ValueError, match="(?i)state_path"):
        runner.run_live_paper_rebalance(dry_run=False, adapter_factory=_no_adapter)


def test_paper_mode_invalid_manifest_fails_before_adapter(
    patched_runner, fake_engines, monkeypatch, tmp_path
):
    """Malformed source provenance blocks before credentials reach an adapter."""
    manifest_path = tmp_path / "invalid_manifest.json"
    manifest_path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(runner, "DAILY_REBALANCE_PACKAGE_MANIFEST_PATH", manifest_path)
    built: list = []

    def _factory(api_key, secret_key):
        built.append((api_key, secret_key))
        return RecordingAdapter()

    with pytest.raises(RuntimeError, match="(?i)manifest"):
        runner.run_live_paper_rebalance(dry_run=False, adapter_factory=_factory)

    assert built == [], "provenance must be resolved before broker contact"
    assert fake_engines == []


def test_paper_mode_startup_sync_failure_blocks_submission_and_stops(patched_runner, fake_engines):
    """Failed startup sync: no strategy evaluation, no submission, still teardown."""
    original = runner.PaperTradingEngine

    class _Failing(original):
        def start(self, sync_from_broker: bool = False):
            super().start(sync_from_broker=sync_from_broker)
            self.kill_switch_blocked = True
            return "session"

    runner.PaperTradingEngine = _Failing
    try:
        adapter = RecordingAdapter()
        with pytest.raises(RuntimeError, match="(?i)risk state is halted"):
            runner.run_live_paper_rebalance(
                dry_run=False,
                adapter_factory=lambda k, s: adapter,
            )
    finally:
        runner.PaperTradingEngine = original

    engine = fake_engines[-1]
    assert engine.started and engine.stopped
    assert engine.submitted == [], "no proposal may reach the engine after a failed sync"
    assert patched_runner["universe"] == 0, "strategy evaluation must not run after a failed sync"


def test_paper_mode_unverified_broker_truth_fails_closed(patched_runner, fake_engines):
    """Missing broker positions/cash truth stops the cycle before submission."""
    original = runner.PaperTradingEngine

    class _Unverified(original):
        def start(self, sync_from_broker: bool = False):
            super().start(sync_from_broker=sync_from_broker)
            self._broker_positions_verified = False

    runner.PaperTradingEngine = _Unverified
    try:
        with pytest.raises(RuntimeError, match="(?i)broker"):
            runner.run_live_paper_rebalance(
                dry_run=False,
                adapter_factory=lambda k, s: RecordingAdapter(),
            )
    finally:
        runner.PaperTradingEngine = original

    engine = fake_engines[-1]
    assert engine.stopped
    assert engine.submitted == []


def test_runner_error_after_start_still_stops_engine(patched_runner, fake_engines, monkeypatch):
    """A failure after engine construction and startup still tears the engine down."""
    def _boom(series_map, manifest):
        raise RuntimeError("factor data unavailable")

    monkeypatch.setattr(runner, "build_equities_universe", _boom)

    with pytest.raises(RuntimeError, match="factor data unavailable"):
        runner.run_live_paper_rebalance(
            dry_run=False,
            adapter_factory=lambda k, s: RecordingAdapter(),
        )

    engine = fake_engines[-1]
    assert engine.started and engine.stopped
    assert engine.submitted == []


def test_instrument_registration_failure_propagates_and_stops(patched_runner, fake_engines):
    """Registration errors must not be swallowed: propagate and still teardown."""
    original = runner.PaperTradingEngine

    class _BadRegistration(original):
        def register_instrument(self, instrument):
            raise ValueError("instrument rejected by registry")

    runner.PaperTradingEngine = _BadRegistration
    try:
        with pytest.raises(ValueError, match="instrument rejected"):
            runner.run_live_paper_rebalance(
                dry_run=False,
                adapter_factory=lambda k, s: RecordingAdapter(),
            )
    finally:
        runner.PaperTradingEngine = original

    engine = fake_engines[-1]
    assert engine.stopped
    assert engine.submitted == []


def test_ambiguous_submission_outcome_halts_the_cycle(patched_runner, fake_engines):
    """The first ambiguous outcome must prevent every later proposal."""
    original = runner.PaperTradingEngine

    class _Ambiguous(original):
        def submit_intent(self, intent, *, correlation_id: str = ""):
            self.submitted.append((intent, correlation_id))
            return OrderResult(
                accepted=False,
                rejection_reason="Broker outcome UNKNOWN (order parked, not resent)",
                ambiguous=True,
            )

    runner.PaperTradingEngine = _Ambiguous
    try:
        summary = runner.run_live_paper_rebalance(
            dry_run=False,
            adapter_factory=lambda k, s: RecordingAdapter(),
        )
    finally:
        runner.PaperTradingEngine = original

    engine = fake_engines[-1]
    assert len(engine.submitted) == 1, "later proposals must not be sent"
    assert len(summary.planned_orders) > 1, "the fixture must produce several proposals"
    assert summary.orders_dispatched == 0
    assert summary.orders_rejected == 1
    assert any("unknown" in reason.lower() for reason in summary.rejection_reasons)


def test_paper_counts_match_observed_engine_results(patched_runner, fake_engines):
    """Counts reflect the engine results actually observed, not proposals assumed."""
    summary = runner.run_live_paper_rebalance(
        dry_run=False,
        adapter_factory=lambda k, s: RecordingAdapter(),
    )

    engine = fake_engines[-1]
    assert len(summary.planned_orders) > 0
    assert summary.orders_authorized == len(engine.submitted)
    assert summary.orders_dispatched == sum(1 for _ in engine.submitted)
    assert summary.orders_dispatched + summary.orders_rejected == summary.orders_authorized
    assert len(summary.dispatched_orders) == summary.orders_dispatched
    assert engine.stopped


def test_real_engine_unarmed_session_fails_closed_before_submission(patched_runner):
    """The real engine restores fail-closed until an operator arms the session."""
    adapter = RecordingAdapter()
    engines: list = []
    original = runner.PaperTradingEngine

    class _Tracked(original):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            engines.append(self)

    runner.PaperTradingEngine = _Tracked
    try:
        with pytest.raises(RuntimeError, match="(?i)risk state is halted"):
            runner.run_live_paper_rebalance(
                dry_run=False,
                adapter_factory=lambda k, s: adapter,
            )
    finally:
        runner.PaperTradingEngine = original

    assert adapter.placed == [], "an unarmed session must not reach the adapter"
    assert engines and engines[0]._session is None, "teardown must run"


def test_real_engine_armed_e2e_pipeline_submits_with_deterministic_client_order_ids(
    patched_runner, monkeypatch, tmp_path
):
    from datetime import datetime, timezone
    from cryptography.hazmat.primitives.asymmetric import ed25519
    from fixtures.session_init import initialize_fresh
    from titan._core import Money, ReconciliationConfig, RiskConfig
    from titan.execution.engine import PaperConfig, PaperTradingEngine
    from titan.research.promotion_certificate import (
        create_signed_certificate,
        create_signed_revocation_list,
        execution_scope_parameters,
    )
    import uuid

    private_key = ed25519.Ed25519PrivateKey.from_private_bytes(
        b"TITAN_TEST_ED25519_KEY_32_BYTES!"
    )
    monkeypatch.setenv(
        "TITAN_EXEC_PUBKEY", private_key.public_key().public_bytes_raw().hex()
    )
    rev_key = ed25519.Ed25519PrivateKey.from_private_bytes(
        b"TITAN_TEST_REVOCATION_32_BYTES!!"
    )
    now = datetime.now(timezone.utc)
    rev_bundle = create_signed_revocation_list(
        rev_key,
        sequence=1,
        issued_at=(now - timedelta(seconds=10)).isoformat(),
        expires_at=(now + timedelta(hours=1)).isoformat(),
    )
    rev_bundle_path = tmp_path / "e2e_revocation_list.json"
    rev_bundle_path.write_text(rev_bundle.to_json(), encoding="utf-8")
    monkeypatch.setenv("TITAN_EXEC_REVOCATION_PATH", str(rev_bundle_path))
    monkeypatch.setenv(
        "TITAN_EXEC_REVOCATION_PUBKEY",
        rev_key.public_key().public_bytes_raw().hex(),
    )
    monkeypatch.setenv("TITAN_EXEC_REVOCATION_MAX_AGE_SECONDS", "3600")
    state_path = tmp_path / "armed_paper_state.json"
    account_id = "acct-e2e"
    monkeypatch.setenv("TITAN_STATE_PATH", str(state_path))
    monkeypatch.setenv("TITAN_ACCOUNT_ID", account_id)
    monkeypatch.setenv("TITAN_MAX_GROSS_EXPOSURE_USD", "150000")
    monkeypatch.delenv("TITAN_ETB_SYMBOLS", raising=False)

    # Pre-initialize the durable risk state (operator-audited session init).
    init_adapter = RecordingAdapter(cash="120000")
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
            account_id=account_id,
            state_path=str(state_path),
            broker_truth_max_age_seconds=30.0,
        ),
        init_adapter,
    )
    initialize_fresh(init_engine)
    init_engine.stop()

    package_digest = runner.resolve_daily_rebalance_package_digest()

    def _cert_map(nonce_tag: str) -> str:
        refs = {}
        for symbol in SYMBOLS:
            for side in ("BUY", "SELL"):
                cert = create_signed_certificate(
                    private_key,
                    "daily-rebalance",
                    "2099-01-01T00:00:00Z",
                    content_digest=package_digest,
                    parameters=execution_scope_parameters(
                        instrument=symbol,
                        side=side,
                        max_quantity=1000,
                        account=account_id,
                        order_types=["LIMIT"],
                    ),
                    nonce=f"{nonce_tag}-{symbol}-{side}",
                )
                refs[f"{symbol}|{side}"] = cert.__dict__
        return json.dumps(refs)

    monkeypatch.setenv("TITAN_EXEC_CERT_REFS", _cert_map("run-1"))
    adapter = RecordingAdapter(cash="120000")

    summary = runner.run_live_paper_rebalance(
        dry_run=False,
        adapter_factory=lambda k, s: adapter,
    )

    assert summary.compliance_approved is True
    assert summary.orders_rejected == 0
    assert len(summary.planned_orders) > 1
    assert summary.orders_dispatched == len(summary.planned_orders)
    assert len(adapter.placed) == summary.orders_dispatched

    today = datetime.now(timezone.utc).date().isoformat()
    expected_cycle_id = str(
        uuid.uuid5(uuid.NAMESPACE_URL, f"{account_id}:daily-rebalance:{today}")
    )
    for approved in adapter.placed:
        key_hash = hashlib.sha256(
            json.dumps(
                [
                    expected_cycle_id,
                    "daily-rebalance",
                    account_id,
                    str(approved.instrument_id),
                    str(approved.side).upper(),
                ],
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        expected_coid = f"tit-paper-{key_hash[:24]}"
        assert approved.client_order_id == expected_coid
        assert len(approved.client_order_id) <= 48

    # Re-running the same trading-day cycle deduplicates without a second adapter call.
    monkeypatch.setenv("TITAN_EXEC_CERT_REFS", _cert_map("run-2"))
    adapter_retry = RecordingAdapter(cash="120000")
    retry_summary = runner.run_live_paper_rebalance(
        dry_run=False,
        adapter_factory=lambda k, s: adapter_retry,
    )
    assert retry_summary.orders_dispatched == summary.orders_dispatched
    assert adapter_retry.placed == []


def test_runner_etb_symbols_and_account_config_wiring(
    patched_runner, fake_engines, monkeypatch
):
    monkeypatch.setenv("TITAN_ACCOUNT_ID", "custom-acct")
    monkeypatch.setenv("TITAN_ETB_SYMBOLS", "aapl, msft")
    summary = runner.run_live_paper_rebalance(
        dry_run=False,
        adapter_factory=lambda k, s: RecordingAdapter(cash="200000"),
    )

    engine = fake_engines[-1]
    assert engine.config.account_id == "custom-acct"
    assert len(summary.planned_orders) > 1
    assert all(
        order["symbol"] in ("AAPL", "MSFT")
        for order in summary.planned_orders
        if order["side"] == "SELL"
    )


def test_paper_mode_pit_failures_block_before_adapter(
    patched_runner, fake_engines, monkeypatch, tmp_path
):
    adapter_calls = []

    def _no_adapter(*args):
        adapter_calls.append(args)
        return RecordingAdapter()

    # 1. Missing events file
    monkeypatch.setattr(runner, "EVENTS_PATH", tmp_path / "missing_events.parquet")
    with pytest.raises(RuntimeError, match="PIT_EVENTS_MISSING"):
        runner.run_live_paper_rebalance(dry_run=False, adapter_factory=_no_adapter)

    # 2. Checksum mismatch
    bad_file = tmp_path / "tampered.parquet"
    pd.DataFrame([{"symbol": "AAPL", "effective_trade_date": "2023-01-09", "sue_price_deflated": 0.1}]).to_parquet(bad_file)
    monkeypatch.setattr(runner, "EVENTS_PATH", bad_file)
    with pytest.raises(RuntimeError, match="PIT_DIGEST_MISMATCH"):
        runner.run_live_paper_rebalance(dry_run=False, adapter_factory=_no_adapter)

    # 3. Empty events DataFrame
    empty_file = tmp_path / "us_sp50_earnings_events_v1.parquet"
    pd.DataFrame(columns=["symbol", "effective_trade_date", "sue_price_deflated"]).to_parquet(empty_file)
    empty_digest = hashlib.sha256(empty_file.read_bytes()).hexdigest()
    monkeypatch.setattr(runner, "EVENTS_PATH", empty_file)
    monkeypatch.setattr(
        runner.EquitiesUniverseManifest,
        "checksums",
        {empty_file.name: empty_digest},
        raising=False,
    )
    with pytest.raises(RuntimeError, match="PIT_EVENTS_EMPTY"):
        runner.run_live_paper_rebalance(dry_run=False, adapter_factory=_no_adapter)

    # 4. Malformed schema
    bad_schema_file = tmp_path / "us_sp50_earnings_events_v1.parquet"
    pd.DataFrame([{"symbol": "AAPL", "effective_trade_date": "2023-01-09"}]).to_parquet(bad_schema_file)
    bad_schema_digest = hashlib.sha256(bad_schema_file.read_bytes()).hexdigest()
    monkeypatch.setattr(
        runner.EquitiesUniverseManifest,
        "checksums",
        {bad_schema_file.name: bad_schema_digest},
        raising=False,
    )
    with pytest.raises(RuntimeError, match="PIT_EVENTS_MALFORMED"):
        runner.run_live_paper_rebalance(dry_run=False, adapter_factory=_no_adapter)

    assert adapter_calls == []
    assert fake_engines == []


def test_paper_mode_pit_max_stale_trading_days_enforced_before_adapter(
    patched_runner, fake_engines, monkeypatch
):
    adapter_calls = []

    def _no_adapter(*args):
        adapter_calls.append(args)
        return RecordingAdapter()

    for bad_val in ("0", "-1", "abc", "true"):
        monkeypatch.setenv("TITAN_PIT_MAX_STALE_TRADING_DAYS", bad_val)
        with pytest.raises(RuntimeError, match="TITAN_PIT_MAX_STALE_TRADING_DAYS"):
            runner.run_live_paper_rebalance(dry_run=False, adapter_factory=_no_adapter)

    # Valid positive bound against 2023 coverage_to in patched_runner -> stale in 2026
    monkeypatch.setenv("TITAN_PIT_MAX_STALE_TRADING_DAYS", "5")
    with pytest.raises(RuntimeError, match="PIT_DATA_STALE"):
        runner.run_live_paper_rebalance(dry_run=False, adapter_factory=_no_adapter)

    assert adapter_calls == []
    assert fake_engines == []


def test_paper_mode_revocation_preflight_blocks_before_adapter(
    patched_runner, fake_engines, monkeypatch, tmp_path
):
    from cryptography.hazmat.primitives.asymmetric import ed25519
    from titan.operations._metrics_integration import get_registry
    from titan.research.promotion_certificate import create_signed_revocation_list

    adapter_calls = []

    def _no_adapter(*args):
        adapter_calls.append(args)
        return RecordingAdapter()

    rev_priv = ed25519.Ed25519PrivateKey.generate()
    rev_pub_hex = rev_priv.public_key().public_bytes_raw().hex()
    now = datetime.now(timezone.utc)

    # 1. Missing revocation path
    monkeypatch.delenv("TITAN_EXEC_REVOCATION_PATH", raising=False)
    with pytest.raises(RuntimeError, match="MISSING_REVOCATION_SOURCE"):
        runner.run_live_paper_rebalance(dry_run=False, adapter_factory=_no_adapter)

    # 2. Missing and invalid revocation pubkey
    valid_path = tmp_path / "valid_rev.json"
    valid_path.write_text(
        create_signed_revocation_list(
            rev_priv,
            sequence=1,
            issued_at=(now - timedelta(seconds=5)).isoformat(),
            expires_at=(now + timedelta(hours=1)).isoformat(),
        ).to_json(),
        encoding="utf-8",
    )
    monkeypatch.setenv("TITAN_EXEC_REVOCATION_PATH", str(valid_path))
    monkeypatch.delenv("TITAN_EXEC_REVOCATION_PUBKEY", raising=False)
    with pytest.raises(RuntimeError, match="MISSING_REVOCATION_PUBKEY"):
        runner.run_live_paper_rebalance(dry_run=False, adapter_factory=_no_adapter)

    monkeypatch.setenv("TITAN_EXEC_REVOCATION_PUBKEY", "not-valid-hex")
    with pytest.raises(RuntimeError, match="INVALID_REVOCATION_PUBKEY"):
        runner.run_live_paper_rebalance(dry_run=False, adapter_factory=_no_adapter)

    monkeypatch.setenv("TITAN_EXEC_REVOCATION_PUBKEY", rev_pub_hex)

    # 3. Missing and invalid max age
    monkeypatch.delenv("TITAN_EXEC_REVOCATION_MAX_AGE_SECONDS", raising=False)
    with pytest.raises(RuntimeError, match="TITAN_EXEC_REVOCATION_MAX_AGE_SECONDS"):
        runner.run_live_paper_rebalance(dry_run=False, adapter_factory=_no_adapter)

    for bad_age in ("0", "-5", "abc", "nan"):
        monkeypatch.setenv("TITAN_EXEC_REVOCATION_MAX_AGE_SECONDS", bad_age)
        with pytest.raises(RuntimeError, match="TITAN_EXEC_REVOCATION_MAX_AGE_SECONDS"):
            runner.run_live_paper_rebalance(dry_run=False, adapter_factory=_no_adapter)

    monkeypatch.setenv("TITAN_EXEC_REVOCATION_MAX_AGE_SECONDS", "60")

    # 4. Unreadable/missing revocation file
    monkeypatch.setenv("TITAN_EXEC_REVOCATION_PATH", str(tmp_path / "does_not_exist.json"))
    with pytest.raises(RuntimeError, match="CERTIFICATE_REVOCATION_UNAVAILABLE"):
        runner.run_live_paper_rebalance(dry_run=False, adapter_factory=_no_adapter)

    # 5. Tampered/invalid revocation file
    tampered_path = tmp_path / "tampered_rev.json"
    tampered_payload = json.loads(valid_path.read_text(encoding="utf-8"))
    tampered_payload["sequence"] = 99
    tampered_path.write_text(json.dumps(tampered_payload), encoding="utf-8")
    monkeypatch.setenv("TITAN_EXEC_REVOCATION_PATH", str(tampered_path))
    with pytest.raises(RuntimeError, match="CERTIFICATE_REVOCATION_INVALID"):
        runner.run_live_paper_rebalance(dry_run=False, adapter_factory=_no_adapter)

    # 6. Stale revocation file (expired and exceeded max age)
    stale_path = tmp_path / "stale_rev.json"
    stale_path.write_text(
        create_signed_revocation_list(
            rev_priv,
            sequence=2,
            issued_at=(now - timedelta(hours=2)).isoformat(),
            expires_at=(now + timedelta(hours=1)).isoformat(),
        ).to_json(),
        encoding="utf-8",
    )
    monkeypatch.setenv("TITAN_EXEC_REVOCATION_PATH", str(stale_path))
    with pytest.raises(RuntimeError, match="CERTIFICATE_REVOCATION_STALE"):
        runner.run_live_paper_rebalance(dry_run=False, adapter_factory=_no_adapter)

    assert adapter_calls == []
    assert fake_engines == []
    snapshot = get_registry().snapshot_metrics()
    for reason in (
        "MISSING_REVOCATION_SOURCE",
        "MISSING_REVOCATION_PUBKEY",
        "INVALID_REVOCATION_PUBKEY",
        "MISSING_REVOCATION_MAX_AGE",
        "INVALID_REVOCATION_MAX_AGE",
        "CERTIFICATE_REVOCATION_UNAVAILABLE",
        "CERTIFICATE_REVOCATION_INVALID",
        "CERTIFICATE_REVOCATION_STALE",
    ):
        assert any(
            m.name == "execution.paper_runner_preflight_rejections"
            and m.tags == {"reason_code": reason}
            for m in snapshot
        )


def test_real_engine_armed_e2e_revoked_certificate_blocks_submission(
    patched_runner, monkeypatch, tmp_path
):
    from cryptography.hazmat.primitives.asymmetric import ed25519
    from fixtures.session_init import initialize_fresh
    from titan._core import Money, ReconciliationConfig, RiskConfig
    from titan.execution.engine import PaperConfig, PaperTradingEngine
    from titan.research.promotion_certificate import (
        create_signed_certificate,
        create_signed_revocation_list,
        execution_scope_parameters,
    )

    cert_key = ed25519.Ed25519PrivateKey.generate()
    rev_key = ed25519.Ed25519PrivateKey.generate()
    monkeypatch.setenv(
        "TITAN_EXEC_PUBKEY", cert_key.public_key().public_bytes_raw().hex()
    )
    monkeypatch.setenv(
        "TITAN_EXEC_REVOCATION_PUBKEY", rev_key.public_key().public_bytes_raw().hex()
    )
    monkeypatch.setenv("TITAN_EXEC_REVOCATION_MAX_AGE_SECONDS", "3600")

    state_path = tmp_path / "revoked_e2e_state.json"
    account_id = "acct-revoked-e2e"
    monkeypatch.setenv("TITAN_STATE_PATH", str(state_path))
    monkeypatch.setenv("TITAN_ACCOUNT_ID", account_id)
    monkeypatch.setenv("TITAN_MAX_GROSS_EXPOSURE_USD", "150000")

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
            account_id=account_id,
            state_path=str(state_path),
            broker_truth_max_age_seconds=30.0,
        ),
        RecordingAdapter(cash="120000"),
    )
    initialize_fresh(init_engine)
    init_engine.stop()

    now = datetime.now(timezone.utc)
    rev_list = create_signed_revocation_list(
        rev_key,
        sequence=1,
        issued_at=(now - timedelta(seconds=5)).isoformat(),
        expires_at=(now + timedelta(hours=1)).isoformat(),
        revoked_strategy_ids=("daily-rebalance",),
        reason="emergency_revoke",
    )
    rev_path = tmp_path / "revoked_list.json"
    rev_path.write_text(rev_list.to_json(), encoding="utf-8")
    monkeypatch.setenv("TITAN_EXEC_REVOCATION_PATH", str(rev_path))

    package_digest = runner.resolve_daily_rebalance_package_digest()
    refs = {}
    for symbol in SYMBOLS:
        for side in ("BUY", "SELL"):
            cert = create_signed_certificate(
                cert_key,
                "daily-rebalance",
                "2099-01-01T00:00:00Z",
                content_digest=package_digest,
                parameters=execution_scope_parameters(
                    instrument=symbol,
                    side=side,
                    max_quantity=1000,
                    account=account_id,
                    order_types=["LIMIT"],
                ),
                nonce=f"rev-e2e-{symbol}-{side}",
            )
            refs[f"{symbol}|{side}"] = cert.__dict__
    monkeypatch.setenv("TITAN_EXEC_CERT_REFS", json.dumps(refs))

    adapter = RecordingAdapter(cash="120000")
    summary = runner.run_live_paper_rebalance(
        dry_run=False,
        adapter_factory=lambda k, s: adapter,
    )
    assert summary.orders_dispatched == 0
    assert summary.orders_rejected > 0
    assert adapter.placed == []

# --- ADR-045: opt-in live IEX price refresh -------------------------------

class _FakeIexFeed:
    """Offline stand-in for AlpacaDataFeed's intraday fetch."""

    def __init__(self, bars_by_symbol):
        self._bars = bars_by_symbol
        self.calls: list[str] = []

    def fetch_intraday_bars(self, symbol, **kwargs):
        self.calls.append(symbol)
        return self._bars.get(symbol, [])


def _iex_bar(close: float, age_seconds: float = 30.0):
    ts = datetime.now(timezone.utc) - timedelta(seconds=age_seconds)
    return SimpleNamespace(symbol="X", timestamp=ts.isoformat(), close=close)


def test_live_prices_refresh_current_prices_but_keep_cached_history(
    patched_runner, monkeypatch, prices_df
):
    feed = _FakeIexFeed({sym: [_iex_bar(999.0)] for sym in SYMBOLS})
    monkeypatch.setattr(runner, "AlpacaDataFeed", lambda **kwargs: feed)
    manifest = SimpleNamespace(universe=list(SYMBOLS))

    _, loaded_prices, current_prices = runner._load_universe_prices(
        manifest, live_prices=True
    )

    assert set(feed.calls) == set(SYMBOLS)
    assert current_prices == {sym: 999.0 for sym in SYMBOLS}
    assert loaded_prices.iloc[-1].round(2).to_dict() == (
        prices_df.iloc[-1].round(2).to_dict()
    )


def test_live_prices_fail_closed_when_a_symbol_is_uncovered(
    patched_runner, monkeypatch
):
    feed = _FakeIexFeed({sym: [_iex_bar(10.0)] for sym in SYMBOLS[:-1]})
    monkeypatch.setattr(runner, "AlpacaDataFeed", lambda **kwargs: feed)
    manifest = SimpleNamespace(universe=list(SYMBOLS))

    with pytest.raises(RuntimeError, match="live_prices_uncovered"):
        runner._load_universe_prices(manifest, live_prices=True)


def test_live_prices_fail_closed_when_the_last_bar_is_stale(
    patched_runner, monkeypatch
):
    feed = _FakeIexFeed(
        {sym: [_iex_bar(10.0, age_seconds=runner.LIVE_PRICE_MAX_STALENESS_SECONDS + 60)] for sym in SYMBOLS}
    )
    monkeypatch.setattr(runner, "AlpacaDataFeed", lambda **kwargs: feed)
    manifest = SimpleNamespace(universe=list(SYMBOLS))

    with pytest.raises(RuntimeError, match="live_prices_stale"):
        runner._load_universe_prices(manifest, live_prices=True)


def test_dry_run_with_live_prices_stays_non_executable(
    patched_runner, monkeypatch, fake_engines
):
    feed = _FakeIexFeed({sym: [_iex_bar(123.0)] for sym in SYMBOLS})
    monkeypatch.setattr(runner, "AlpacaDataFeed", lambda **kwargs: feed)

    def _no_adapter(*args, **kwargs):
        raise AssertionError("live prices must not construct a broker adapter")

    summary = runner.run_live_paper_rebalance(
        dry_run=True, adapter_factory=_no_adapter, live_prices=True
    )

    assert set(feed.calls) == set(SYMBOLS)
    assert fake_engines == []
    assert summary.orders_dispatched == 0
    assert summary.dispatched_orders == ()
    assert len(summary.planned_orders) > 0


# --- ADR-045 remediation Task 3: provider construction is centralized -------


def test_dry_run_never_builds_providers_via_factory(
    patched_runner, monkeypatch, fake_engines
):
    """Dry-run is non-executable: it must not even reach the provider factory.

    A dry run must never construct a broker adapter or engine, so routing it
    through ``build_execution_providers`` at all would be a capital-authority
    leak. The factory is present on the module (Task 3) but stays untouched.
    """

    def _boom(**kwargs):
        raise AssertionError("dry-run must not call build_execution_providers")

    monkeypatch.setattr(runner, "build_execution_providers", _boom)

    summary = runner.run_live_paper_rebalance(dry_run=True)
    assert fake_engines == []
    assert summary.orders_dispatched == 0

    feed = _FakeIexFeed({sym: [_iex_bar(123.0)] for sym in SYMBOLS})
    monkeypatch.setattr(runner, "AlpacaDataFeed", lambda **kwargs: feed)
    summary2 = runner.run_live_paper_rebalance(dry_run=True, live_prices=True)
    assert fake_engines == []
    assert summary2.orders_dispatched == 0


def test_paper_mode_routes_adapter_and_compliance_gate_through_factory(
    patched_runner, fake_engines, monkeypatch
):
    """Non-dry paper mode builds its adapter only via the factory and forwards the
    resolved compliance policy into the orchestrator (single construction point)."""
    from titan.execution.provider_factory import ResolvedProviderConfig
    from titan.risk.alpaca_compliance import AlpacaComplianceGate

    policy = AlpacaComplianceGate()
    sentinel_adapter = RecordingAdapter()
    seam_calls: list[tuple] = []
    calls: list[dict] = []

    def _spy_build(**kwargs):
        calls.append(kwargs)
        built = kwargs["adapter_factory"]("alpaca")
        cfg = ResolvedProviderConfig(
            broker="alpaca", data_provider="replay", instruments=(), bar_size="5 mins"
        )
        return built, None, policy, cfg

    monkeypatch.setattr(runner, "build_execution_providers", _spy_build)

    captured: dict = {}
    real_orchestrator = runner.DailyRebalanceOrchestrator

    class _RecordingOrchestrator(real_orchestrator):
        def __init__(self, *args, compliance_gate=None, **kwargs):
            captured["gate"] = compliance_gate
            super().__init__(*args, compliance_gate=compliance_gate, **kwargs)

    monkeypatch.setattr(runner, "DailyRebalanceOrchestrator", _RecordingOrchestrator)

    def _seam(api_key, secret_key):
        seam_calls.append((api_key, secret_key))
        return sentinel_adapter

    runner.run_live_paper_rebalance(dry_run=False, adapter_factory=_seam)

    assert len(calls) == 1
    assert calls[0]["broker"] == "alpaca"
    assert calls[0].get("data_provider") == "replay"
    assert calls[0].get("feed_factory") is None
    # The 2-arg test seam is preserved: it is invoked from inside the factory.
    assert seam_calls == [("test-key", "test-secret")]
    assert fake_engines[-1].adapter is sentinel_adapter
    assert captured["gate"] is policy
