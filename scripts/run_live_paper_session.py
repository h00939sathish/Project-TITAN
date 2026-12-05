"""Project TITAN — Live Alpaca Paper Trading Session Driver.

Reads the Alpaca Paper account through the canonical broker adapter, evaluates
PEAD + Quality factor rankings, and submits rebalance proposals only through
PaperTradingEngine (ADR-028: certificate -> RiskGate -> adapter -> events ->
portfolio -> reconciliation).

Dry-run mode is strictly non-executable: it evaluates and prints planned
proposals only and constructs neither a broker adapter nor a PaperTradingEngine.
Paper mode (--live) requires a non-empty durable state_path, an explicitly
configured positive finite TITAN_BROKER_TRUTH_MAX_AGE_SECONDS, a verified
checked-in daily-rebalance package manifest, an already-initialized non-halted
risk state, and valid signed execution certificates.
"""

from __future__ import annotations

import json
import math
import os
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Optional

_REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO_ROOT / "src"))

from dotenv import load_dotenv
import pandas as pd

from titan._core import (
    ContractType,
    Instrument,
    InstrumentId,
    Money,
    ReconciliationConfig,
    ReconciliationDriftSeverity,
    RiskConfig,
)
from titan.backtest.alpaca_equity_costs import AlpacaEquityCostModel
from titan.data.alpaca_feed import AlpacaDataFeed
from titan.data.equities_universe import EquitiesUniverseManifest, build_equities_universe
from titan.execution import PaperConfig, PaperTradingEngine
from titan.execution.provider_factory import build_execution_providers
from titan.operations._metrics_integration import (
    broker_truth_freshness_rejections,
    paper_runner_preflight_rejections,
    pit_provenance_rejections,
)
from titan.operations.daily_rebalance import DailyRebalanceOrchestrator, RebalanceSummary
from titan.operations.observability import flush_runner_observability
from titan.research.equities_event_screen_009 import load_pit_earnings_events
from titan.research.pead_factor import (
    PitDataProvenanceError,
    verify_pit_earnings_provenance,
    verify_pit_file_digest,
)
from titan.research.promotion_certificate import (
    CertificateRevocationError,
    PromotionCertificateRegistry,
)
from titan.strategies.package_manifest import StrategyPackageManifest

MANIFEST_PATH = _REPO_ROOT / "research" / "equities" / "manifests" / "us_sp50_earnings_pit_v1.json"
EVENTS_PATH = _REPO_ROOT / "research" / "equities" / "data" / "us_sp50_earnings_events_v1.parquet"
CACHE_DIR = _REPO_ROOT / "research_data" / "intraday_5m"
DAILY_REBALANCE_PACKAGE_MANIFEST_PATH = (
    _REPO_ROOT / "research" / "strategies" / "manifests" / "daily-rebalance.v1.json"
)
LIVE_PRICE_MAX_STALENESS_SECONDS = 900.0
_REQUIRED_PACKAGE_PATHS = (
    "scripts/run_live_paper_session.py",
    "src/titan/data/equities_universe.py",
    "src/titan/operations/daily_rebalance.py",
    "src/titan/research/equities_event_screen_009.py",
    "src/titan/research/factors.py",
    "src/titan/research/pead_factor.py",
    "src/titan/risk/alpaca_compliance.py",
)


def resolve_daily_rebalance_package_digest() -> str:
    """Verify the checked-in daily-rebalance package manifest and return its digest."""
    try:
        manifest = StrategyPackageManifest.load_verified(
            DAILY_REBALANCE_PACKAGE_MANIFEST_PATH,
            repository_root=_REPO_ROOT,
            expected_strategy_id="daily-rebalance",
            required_paths=_REQUIRED_PACKAGE_PATHS,
        )
    except ValueError as exc:
        paper_runner_preflight_rejections.inc(tags={"reason_code": "PROVENANCE_BLOCKER"})
        raise RuntimeError(
            f"PROVENANCE_BLOCKER: invalid daily-rebalance package manifest: {exc}"
        ) from exc
    return manifest.package_digest


def _daily_rebalance_certificate_refs() -> Optional[dict[tuple[str, str], str]]:
    """Parse and normalize TITAN_EXEC_CERT_REFS keyed by SYMBOL|SIDE."""
    raw = os.environ.get("TITAN_EXEC_CERT_REFS")
    if raw is None or not raw.strip():
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        paper_runner_preflight_rejections.inc(tags={"reason_code": "INVALID_CERT_REFS"})
        raise ValueError(
            "TITAN_EXEC_CERT_REFS must be valid JSON mapping SYMBOL|SIDE to certificate objects"
        ) from exc
    if not isinstance(parsed, dict):
        paper_runner_preflight_rejections.inc(tags={"reason_code": "INVALID_CERT_REFS"})
        raise ValueError(
            "TITAN_EXEC_CERT_REFS must be a JSON object mapping SYMBOL|SIDE to certificate objects"
        )

    normalized: dict[tuple[str, str], str] = {}
    for raw_key, cert_obj in parsed.items():
        if not isinstance(raw_key, str) or "|" not in raw_key:
            paper_runner_preflight_rejections.inc(tags={"reason_code": "INVALID_CERT_REFS"})
            raise ValueError(
                f"TITAN_EXEC_CERT_REFS key {raw_key!r} must have format SYMBOL|SIDE"
            )
        sym, side = raw_key.split("|", 1)
        sym_norm = sym.strip().upper()
        side_norm = side.strip().upper()
        if not sym_norm or not side_norm or not isinstance(cert_obj, dict):
            paper_runner_preflight_rejections.inc(tags={"reason_code": "INVALID_CERT_REFS"})
            raise ValueError(
                f"TITAN_EXEC_CERT_REFS entry for {raw_key!r} must map to a certificate object"
            )
        normalized[(sym_norm, side_norm)] = json.dumps(
            cert_obj, sort_keys=True, separators=(",", ":")
        )
    return normalized


def _parse_required_positive_float_env(
    env_var: str, missing_code: str, invalid_code: str
) -> float:
    raw = os.environ.get(env_var)
    if raw is None or not raw.strip():
        paper_runner_preflight_rejections.inc(tags={"reason_code": missing_code})
        raise RuntimeError(
            f"{env_var} must be explicitly configured to a positive finite value"
        )
    try:
        value = float(raw)
    except ValueError as exc:
        paper_runner_preflight_rejections.inc(tags={"reason_code": invalid_code})
        raise RuntimeError(f"{env_var} must be a positive finite number") from exc
    if not math.isfinite(value) or value <= 0:
        paper_runner_preflight_rejections.inc(tags={"reason_code": invalid_code})
        raise RuntimeError(f"{env_var} must be a positive finite number")
    return value


def _parse_broker_truth_max_age() -> float:
    return _parse_required_positive_float_env(
        "TITAN_BROKER_TRUTH_MAX_AGE_SECONDS",
        "MISSING_BROKER_TRUTH_MAX_AGE",
        "INVALID_BROKER_TRUTH_MAX_AGE",
    )


def _parse_revocation_config() -> tuple[str, str, float]:
    revocation_list_path = os.environ.get("TITAN_EXEC_REVOCATION_PATH", "").strip()
    if not revocation_list_path:
        paper_runner_preflight_rejections.inc(
            tags={"reason_code": "MISSING_REVOCATION_SOURCE"}
        )
        raise RuntimeError(
            "MISSING_REVOCATION_SOURCE: TITAN_EXEC_REVOCATION_PATH must be configured"
        )
    revocation_pubkey_hex = os.environ.get("TITAN_EXEC_REVOCATION_PUBKEY", "").strip()
    if not revocation_pubkey_hex:
        paper_runner_preflight_rejections.inc(
            tags={"reason_code": "MISSING_REVOCATION_PUBKEY"}
        )
        raise RuntimeError(
            "MISSING_REVOCATION_PUBKEY: TITAN_EXEC_REVOCATION_PUBKEY must be configured"
        )
    if PromotionCertificateRegistry._parse_public_key(revocation_pubkey_hex) is None:
        paper_runner_preflight_rejections.inc(
            tags={"reason_code": "INVALID_REVOCATION_PUBKEY"}
        )
        raise RuntimeError(
            "INVALID_REVOCATION_PUBKEY: TITAN_EXEC_REVOCATION_PUBKEY must be a valid 32-byte Ed25519 hex key"
        )
    revocation_max_age_seconds = _parse_required_positive_float_env(
        "TITAN_EXEC_REVOCATION_MAX_AGE_SECONDS",
        "MISSING_REVOCATION_MAX_AGE",
        "INVALID_REVOCATION_MAX_AGE",
    )
    return revocation_list_path, revocation_pubkey_hex, revocation_max_age_seconds


def _parse_etb_symbols(raw: Optional[str]) -> tuple[str, ...]:
    if not raw or not raw.strip():
        return ()
    return tuple(sym.strip().upper() for sym in raw.split(",") if sym.strip())


def _parse_max_gross_exposure_override() -> Optional[Decimal]:
    raw = os.environ.get("TITAN_MAX_GROSS_EXPOSURE_USD")
    if raw is None or not raw.strip():
        return None
    try:
        val = Decimal(raw.strip())
    except InvalidOperation as exc:
        raise ValueError("TITAN_MAX_GROSS_EXPOSURE_USD must be a positive number") from exc
    if not val.is_finite() or val <= Decimal("0"):
        raise ValueError("TITAN_MAX_GROSS_EXPOSURE_USD must be a positive finite number")
    return val


def _parse_pit_max_stale_trading_days() -> Optional[int]:
    raw = os.environ.get("TITAN_PIT_MAX_STALE_TRADING_DAYS")
    if raw is None or not raw.strip():
        return None
    stripped = raw.strip()
    if stripped.lower() in ("true", "false") or not stripped.isdigit():
        paper_runner_preflight_rejections.inc(
            tags={"reason_code": "INVALID_PIT_MAX_STALE_DAYS"}
        )
        raise RuntimeError(
            "TITAN_PIT_MAX_STALE_TRADING_DAYS must be a positive integer"
        )
    value = int(stripped)
    if value <= 0:
        paper_runner_preflight_rejections.inc(
            tags={"reason_code": "INVALID_PIT_MAX_STALE_DAYS"}
        )
        raise RuntimeError(
            "TITAN_PIT_MAX_STALE_TRADING_DAYS must be a positive integer"
        )
    return value


def _load_verified_pit_events(
    manifest: EquitiesUniverseManifest,
    *,
    max_stale_trading_days: Optional[int],
    reference_date: Any,
) -> pd.DataFrame:
    verify_pit_file_digest(manifest, EVENTS_PATH)
    try:
        events_df = load_pit_earnings_events(EVENTS_PATH)
    except Exception as exc:
        raise PitDataProvenanceError(
            f"PIT_EVENTS_MALFORMED: failed to read PIT events file: {exc}",
            reason_code="PIT_EVENTS_MALFORMED",
        ) from exc
    return verify_pit_earnings_provenance(
        pd.DataFrame(),
        events_df,
        manifest=manifest,
        events_path=EVENTS_PATH,
        max_stale_trading_days=max_stale_trading_days,
        reference_date=reference_date,
    )


def _configured_account_id() -> str:
    return os.environ.get("TITAN_ACCOUNT_ID", "").strip() or "paper-1"


def _refresh_current_prices_from_iex(
    symbols: list[str],
    *,
    max_staleness_seconds: float = LIVE_PRICE_MAX_STALENESS_SECONDS,
) -> dict[str, float]:
    """Latest IEX close per symbol; fail closed on uncovered or stale bars (ADR-045)."""
    feed = AlpacaDataFeed(paper=True, data_feed="iex")
    now = datetime.now(timezone.utc)
    start = now - timedelta(days=1)
    refreshed: dict[str, float] = {}
    uncovered: list[str] = []
    stale: list[str] = []
    for sym in symbols:
        bars = feed.fetch_intraday_bars(
            sym, start=start, end=now, timeframe_minutes=5, limit=1000
        )
        if not bars:
            uncovered.append(sym)
            continue
        try:
            ts = datetime.fromisoformat(str(bars[-1].timestamp).replace("Z", "+00:00"))
        except ValueError:
            uncovered.append(sym)
            continue
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        if (now - ts.astimezone(timezone.utc)).total_seconds() > max_staleness_seconds:
            stale.append(sym)
            continue
        refreshed[sym] = round(float(bars[-1].close), 2)
    if uncovered:
        raise RuntimeError(
            f"live_prices_uncovered: no fresh IEX bar for {', '.join(uncovered)}"
        )
    if stale:
        raise RuntimeError(
            f"live_prices_stale: last IEX bar older than {max_staleness_seconds:.0f}s "
            f"for {', '.join(stale)}"
        )
    return refreshed


def _load_universe_prices(
    manifest: EquitiesUniverseManifest, *, live_prices: bool = False
) -> tuple[Any, pd.DataFrame, dict[str, float]]:
    events_df = load_pit_earnings_events(EVENTS_PATH)
    series_map = {}
    for sym in manifest.universe:
        p = CACHE_DIR / f"{sym}_5m.parquet"
        if not p.exists():
            continue
        df = pd.read_parquet(p)
        daily = df.groupby(df.index.tz_convert("America/New_York").date)["close"].last()
        daily.index = pd.to_datetime(daily.index)
        series_map[sym] = daily

    universe = build_equities_universe(series_map, manifest)
    prices_df = universe.prices
    current_prices = {
        sym: round(float(prices_df[sym].iloc[-1]), 2) for sym in prices_df.columns
    }
    if live_prices:
        current_prices = _refresh_current_prices_from_iex(list(current_prices))
    return events_df, prices_df, current_prices


def _print_summary(
    *,
    account_id: str,
    total_equity: float,
    dry_run: bool,
    summary: RebalanceSummary,
    etb_symbols: tuple[str, ...],
) -> None:
    print("=" * 78)
    print("PROJECT TITAN — LIVE ALPACA PAPER SESSION")
    print("=" * 78)
    print(f"Account:         {account_id}")
    print(f"Equity:          ${total_equity:,.2f}")
    print(f"Mode:            {'DRY-RUN (no admission)' if dry_run else 'LIVE PAPER SUBMISSION'}")
    print("-" * 78)
    print(f"Compliance Gate: {'APPROVED' if summary.compliance_approved else 'REJECTED'}")
    print(f"Operational Tier: Tier {summary.tier} (Equity: ${total_equity:,.2f})")
    print(
        f"Planned Orders:   {len(summary.planned_orders)}"
        f" | Authorized: {summary.orders_authorized}"
        f" | Dispatched: {summary.orders_dispatched}"
        f" | Rejected: {summary.orders_rejected}"
    )
    for reason in summary.rejection_reasons:
        print(f"  REJECTED {reason}")

    cost_model = AlpacaEquityCostModel.standard_retail()
    est_friction = Decimal("0.00")
    etb_set = {s.upper() for s in etb_symbols}

    print("\nPlanned Rebalance Orders:")
    for order in summary.planned_orders:
        cost = cost_model.calculate_cost(
            side=order["side"],
            shares=order["shares"],
            price=order["price"],
            is_etb=order["symbol"].upper() in etb_set,
        )
        est_friction += cost.total_friction_usd
        print(
            f"  {order['side'].upper():<5} {order['shares']:>4} shs {order['symbol']:<5} "
            f"@ ${order['price']:>7.2f} (Notional: ${order['notional']:>8.2f}) "
            f"| Friction: ${cost.total_friction_usd:.4f} (Comm: $0.00)"
        )

    print(f"\nTotal Estimated Batch Friction: ${est_friction:.2f} ($0 Commission)")
    print("=" * 78)


def run_live_paper_rebalance(
    dry_run: bool = True,
    *,
    adapter_factory: Optional[Callable[[str, str], Any]] = None,
    live_prices: bool = False,
) -> RebalanceSummary:
    """Run one rebalance cycle, then export the safety signals it produced.

    The flush is in a ``finally`` so a preflight rejection, a runtime failure, and a
    completed cycle each leave a durable snapshot and alert spool behind; this process
    often exits within seconds of the rejection that matters.
    """
    mode = "dry_run" if dry_run else "paper"
    correlation_id = (
        f"live-paper-{mode}-"
        f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
    )
    outcome = "failed"
    try:
        summary = _run_live_paper_rebalance_body(
            dry_run, adapter_factory=adapter_factory, live_prices=live_prices
        )
        outcome = "completed"
        return summary
    finally:
        flush_runner_observability(
            context=f"{mode}_{outcome}", correlation_id=correlation_id
        )


def _run_live_paper_rebalance_body(
    dry_run: bool = True,
    *,
    adapter_factory: Optional[Callable[[str, str], Any]] = None,
    live_prices: bool = False,
) -> RebalanceSummary:
    load_dotenv()

    account_id = _configured_account_id()
    etb_symbols = _parse_etb_symbols(os.environ.get("TITAN_ETB_SYMBOLS"))
    max_pit_stale = _parse_pit_max_stale_trading_days()
    reference_date = datetime.now(timezone.utc).date() if max_pit_stale is not None else None

    if dry_run:
        manifest = EquitiesUniverseManifest.load(MANIFEST_PATH)
        try:
            verified_events = _load_verified_pit_events(
                manifest,
                max_stale_trading_days=max_pit_stale,
                reference_date=reference_date,
            )
            events_df, prices_df, current_prices = _load_universe_prices(
                manifest, live_prices=live_prices
            )
            if events_df is None:
                events_df = verified_events
        except PitDataProvenanceError as exc:
            pit_provenance_rejections.inc(tags={"reason_code": exc.reason_code})
            total_equity = float(os.environ.get("TITAN_DRY_RUN_EQUITY", "100000"))
            summary = RebalanceSummary(
                timestamp_utc=datetime.now(timezone.utc).isoformat(),
                account_equity=total_equity,
                tier=2 if total_equity < 30000.0 else 1,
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
            _print_summary(
                account_id=account_id,
                total_equity=total_equity,
                dry_run=True,
                summary=summary,
                etb_symbols=etb_symbols,
            )
            return summary

        total_equity = float(os.environ.get("TITAN_DRY_RUN_EQUITY", "100000"))
        orchestrator = DailyRebalanceOrchestrator(
            engine=None,
            account_id=account_id,
        )
        summary = orchestrator.execute_daily_cycle(
            prices_df=prices_df,
            current_positions={},
            current_prices=current_prices,
            account_equity=total_equity,
            events_df=events_df,
            etb_symbols=etb_symbols,
            top_k=5,
            bottom_k=5,
            pit_manifest=manifest,
            pit_events_path=EVENTS_PATH,
            max_pit_stale_trading_days=max_pit_stale,
            reference_date=reference_date,
        )
        _print_summary(
            account_id=account_id,
            total_equity=total_equity,
            dry_run=True,
            summary=summary,
            etb_symbols=etb_symbols,
        )
        return summary

    # Paper mode preflights — all must pass BEFORE broker adapter construction.
    state_path = os.environ.get("TITAN_STATE_PATH", ".titan_state.json")
    if not state_path or not state_path.strip():
        paper_runner_preflight_rejections.inc(tags={"reason_code": "MISSING_STATE_PATH"})
        raise ValueError("Paper mode requires a non-empty durable state_path (TITAN_STATE_PATH)")

    max_age_seconds = _parse_broker_truth_max_age()
    (
        revocation_list_path,
        revocation_pubkey_hex,
        revocation_max_age_seconds,
    ) = _parse_revocation_config()
    try:
        PromotionCertificateRegistry(
            revocation_list_path=revocation_list_path,
            revocation_public_key_hex=revocation_pubkey_hex,
            revocation_max_age_seconds=revocation_max_age_seconds,
            require_revocation_source=True,
        ).verify_revocation_list()
    except CertificateRevocationError as exc:
        paper_runner_preflight_rejections.inc(tags={"reason_code": exc.reason_code})
        raise RuntimeError(f"{exc.reason_code}: {exc}") from exc
    gross_exposure_override = _parse_max_gross_exposure_override()
    package_digest = resolve_daily_rebalance_package_digest()
    certificate_refs = _daily_rebalance_certificate_refs()
    certificate_ref = os.environ.get("TITAN_EXEC_CERT_REF") or None

    manifest = EquitiesUniverseManifest.load(MANIFEST_PATH)
    try:
        _load_verified_pit_events(
            manifest,
            max_stale_trading_days=max_pit_stale,
            reference_date=reference_date,
        )
    except PitDataProvenanceError as exc:
        pit_provenance_rejections.inc(tags={"reason_code": exc.reason_code})
        paper_runner_preflight_rejections.inc(tags={"reason_code": exc.reason_code})
        raise RuntimeError(f"{exc.reason_code}: {exc}") from exc

    api_key = os.environ.get("APCA_API_KEY_ID", "")
    secret_key = os.environ.get("APCA_API_SECRET_KEY", "")
    # Provider construction is centralized in build_execution_providers, which also
    # resolves the Alpaca compliance policy. The 2-arg (api_key, secret_key) test
    # seam is preserved by wrapping it behind the factory's 1-arg adapter_factory.
    adapter, _, compliance_policy, _ = build_execution_providers(
        broker="alpaca",
        data_provider="replay",
        feed_factory=None,
        adapter_factory=(
            (lambda _b: adapter_factory(api_key, secret_key))
            if adapter_factory is not None
            else None
        ),
    )

    initial_gross = str(gross_exposure_override or Decimal("100000"))
    risk_config = RiskConfig(
        instrument_eligibility=list(manifest.universe),
        max_order_notional=Money("50000", "USD"),
        max_order_quantity=1000,
        max_position_size=5000,
        max_gross_exposure=Money(initial_gross, "USD"),
        max_drawdown_fraction=0.10,
        max_daily_loss=Money("5000", "USD"),
        data_freshness_threshold_ms=5000,
        clock_skew_tolerance_ms=100,
    )
    paper_config = PaperConfig(
        risk_config=risk_config,
        reconciliation_config=ReconciliationConfig(),
        currency="USD",
        starting_capital="100000",
        account_id=account_id,
        state_path=state_path,
        broker_truth_max_age_seconds=max_age_seconds,
        revocation_list_path=revocation_list_path,
        revocation_public_key_hex=revocation_pubkey_hex,
        revocation_max_age_seconds=revocation_max_age_seconds,
        require_revocation_source=True,
    )
    engine = PaperTradingEngine(paper_config, adapter)

    try:
        engine.start(sync_from_broker=True)
        recon_result = engine.reconcile()
        if getattr(recon_result, "severity", None) == ReconciliationDriftSeverity.Critical:
            paper_runner_preflight_rejections.inc(
                tags={"reason_code": "CRITICAL_RECONCILIATION_DRIFT"}
            )
            raise RuntimeError("Critical reconciliation drift detected; routing halted")

        freshness = engine.broker_truth_freshness()
        if not freshness.fresh:
            for code in freshness.reason_codes:
                broker_truth_freshness_rejections.inc(tags={"reason_code": code})
            raise RuntimeError(
                "Broker truth freshness check failed: " + ", ".join(freshness.reason_codes)
            )

        if engine.risk_gate.kill_switch.blocks_routing():
            paper_runner_preflight_rejections.inc(tags={"reason_code": "RISK_STATE_HALTED"})
            raise RuntimeError("Risk state is halted; automated paper routing blocked")
        trading_state = getattr(engine.risk_gate, "trading_state", None)
        if trading_state is not None and not trading_state.accepts_intents():
            paper_runner_preflight_rejections.inc(tags={"reason_code": "TRADING_STATE_HALTED"})
            raise RuntimeError("Risk state is halted; trading state is not active")

        events_df, prices_df, current_prices = _load_universe_prices(
            manifest, live_prices=live_prices
        )
        for symbol in prices_df.columns:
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

        if hasattr(engine, "update_price"):
            for sym, px in current_prices.items():
                engine.update_price(sym, px)

        status = engine.status()
        total_equity = float(status.portfolio_value.amount)
        if gross_exposure_override is None and hasattr(engine.risk_gate, "config"):
            cfg = engine.risk_gate.config
            sized_max = max(Decimal("100000"), Decimal(str(total_equity)))
            cfg.max_gross_exposure = Money(str(sized_max), "USD")
            engine.risk_gate.config = cfg

        current_positions: dict[str, int] = {}
        for sym, pos in engine.portfolio.positions.items():
            qty = int(pos.quantity)
            if qty <= 0:
                continue
            side_str = str(pos.side).upper()
            current_positions[sym] = -qty if "SHORT" in side_str else qty

        orchestrator = DailyRebalanceOrchestrator(
            engine=engine,
            certificate_ref=certificate_ref,
            account_id=account_id,
            strategy_package_digest=package_digest,
            certificate_refs=certificate_refs,
            compliance_gate=compliance_policy,
        )
        summary = orchestrator.execute_daily_cycle(
            prices_df=prices_df,
            current_positions=current_positions,
            current_prices=current_prices,
            account_equity=total_equity,
            events_df=events_df,
            etb_symbols=etb_symbols,
            top_k=5,
            bottom_k=5,
            pit_manifest=manifest,
            pit_events_path=EVENTS_PATH,
            max_pit_stale_trading_days=max_pit_stale,
            reference_date=reference_date,
        )
        _print_summary(
            account_id=account_id,
            total_equity=total_equity,
            dry_run=False,
            summary=summary,
            etb_symbols=etb_symbols,
        )
        return summary
    finally:
        engine.stop()


if __name__ == "__main__":
    dry_run = "--live" not in sys.argv
    # ADR-045: live prices are an opt-in data refresh, never an execution switch.
    live_prices = "--live-prices" in sys.argv
    run_live_paper_rebalance(dry_run=dry_run, live_prices=live_prices)
