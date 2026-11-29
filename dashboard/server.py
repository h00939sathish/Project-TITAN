"""TITAN Dashboard — Read-only FastAPI telemetry backend with delta SSE."""

from __future__ import annotations

import asyncio
import csv
import hmac
import ipaddress
import json
import logging
import os
import re
import sqlite3
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

logger = logging.getLogger("titan-dashboard")

BASE_DIR = Path(__file__).resolve().parent
FRONTEND_DIR = BASE_DIR / "dist"
PROJECT_ROOT = BASE_DIR.parent
QUAL_DB = PROJECT_ROOT / "research_data" / "titan_research.db"

if str(PROJECT_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "src"))

from titan.operations._metrics_integration import (  # noqa: E402
    dashboard_blocked_control_attempts,
    dashboard_requests_total,
    dashboard_telemetry_errors,
)

_SAFE_SYMBOL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,31}$")


def _is_loopback_host(host: str) -> bool:
    """Return True only for explicit loopback hostnames/IPs."""
    normalized = host.strip().lower().strip("[]")
    if normalized == "localhost":
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


def _validate_host_and_origin(request: Request) -> bool:
    """Validate Host syntax and strict Origin == Host match when Origin is sent."""
    host = (request.headers.get("host") or "").strip()
    if not host or any(c.isspace() for c in host) or "@" in host or "/" in host:
        return False
    origin = request.headers.get("origin")
    if origin is not None:
        parsed = urlsplit(origin.strip())
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return False
        if parsed.netloc.lower() != host.lower():
            return False
    return True


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        cleaned = ts.strip()
        if cleaned.endswith("Z"):
            cleaned = cleaned[:-1] + "+00:00"
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except (ValueError, TypeError):
        return None


def _open_state_store() -> Any | None:
    """Open EventStore ONLY if .titan_state.db already exists on disk."""
    db_path = PROJECT_ROOT / ".titan_state.db"
    if not db_path.exists():
        return None
    from titan._core import EventStore

    return EventStore(str(db_path))


def _latest_metrics() -> dict[str, Any]:
    files = sorted(
        PROJECT_ROOT.glob("metrics-*.json"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if not files:
        return {}
    try:
        data = json.loads(files[0].read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            dashboard_telemetry_errors.inc(tags={"source": "metrics"})
            return {}
        return data
    except (OSError, json.JSONDecodeError):
        dashboard_telemetry_errors.inc(tags={"source": "metrics"})
        return {}


def _state() -> dict[str, Any]:
    store = None
    try:
        store = _open_state_store()
        if store is None:
            return {}
        events = store.replay_by_type("PortfolioState")
        if events:
            payload = json.loads(events[-1].payload)
            return payload if isinstance(payload, dict) else {}
    except Exception as e:
        logger.warning("State DB portfolio read failed: %s", e)
        dashboard_telemetry_errors.inc(tags={"source": "state_db"})
    finally:
        if store is not None:
            try:
                store.close()
            except Exception:
                pass
    return {}


def _risk_kill_switch_state() -> tuple[str | None, bool]:
    """Read authoritative kill-switch state from .titan_state.db without creating it."""
    store = None
    try:
        store = _open_state_store()
        if store is None:
            return None, False
        snapshots = store.replay_by_type("RiskStateSnapshot")
        triggers = store.replay_by_type("KillSwitchTriggered")
        releases = store.replay_by_type("KillSwitchReleased")

        latest_snapshot = snapshots[-1] if snapshots else None
        latest_trigger = triggers[-1] if triggers else None
        latest_release = releases[-1] if releases else None

        snapshot_ts = _parse_iso(latest_snapshot.occurred_at) if latest_snapshot else None
        trigger_ts = _parse_iso(latest_trigger.occurred_at) if latest_trigger else None
        release_ts = _parse_iso(latest_release.occurred_at) if latest_release else None

        if latest_trigger is not None:
            after_release = release_ts is None or (
                trigger_ts is not None and trigger_ts > release_ts
            )
            after_snapshot = snapshot_ts is None or (
                trigger_ts is not None and trigger_ts > snapshot_ts
            )
            if after_release and after_snapshot:
                return "TRIGGERED", False

        if latest_snapshot is not None:
            payload = json.loads(latest_snapshot.payload)
            if isinstance(payload, dict):
                raw_ks = payload.get("kill_switch_state")
                if isinstance(raw_ks, str) and raw_ks.strip():
                    return raw_ks.strip().upper(), False

        if latest_release is not None:
            return "RELEASED", False

        return None, False
    except Exception as e:
        logger.warning("State DB risk read failed: %s", e)
        dashboard_telemetry_errors.inc(tags={"source": "state_db"})
        return None, True
    finally:
        if store is not None:
            try:
                store.close()
            except Exception:
                pass


def _recent_logs(n: int = 100) -> list[dict[str, Any]]:
    logs = sorted(
        PROJECT_ROOT.glob("titan-*.log"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if not logs:
        return []
    try:
        lines = logs[0].read_text(encoding="utf-8", errors="replace").splitlines()
        entries = []
        for line in lines[-n:]:
            try:
                parsed = json.loads(line.strip())
                if isinstance(parsed, dict):
                    entries.append(parsed)
            except json.JSONDecodeError:
                pass
        return entries
    except OSError:
        dashboard_telemetry_errors.inc(tags={"source": "logs"})
        return []


def _extract_manifests(log_entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    manifests = []
    for e in log_entries:
        p = e.get("payload")
        if isinstance(p, dict):
            if "trade_id" in p and "strategy_id" in p:
                manifests.append(p)
            if "manifest" in p and isinstance(p["manifest"], dict):
                manifests.append(p["manifest"])
    return manifests


def _alpaca_telemetry() -> dict[str, Any]:
    env_path = PROJECT_ROOT / ".env"
    if env_path.exists():
        from dotenv import load_dotenv

        load_dotenv(env_path)

    api_key = os.environ.get("APCA_API_KEY_ID")
    secret_key = os.environ.get("APCA_API_SECRET_KEY")
    if not (api_key and secret_key):
        return {}

    try:
        from alpaca.trading.client import TradingClient
        from alpaca.trading.requests import GetOrdersRequest

        client = TradingClient(api_key, secret_key, paper=True)
        acc = client.get_account()
        positions = client.get_all_positions()
        clock = client.get_clock()
        orders = client.get_orders(GetOrdersRequest(status="open"))
        orders_data = [
            {
                "id": str(o.id),
                "symbol": o.symbol,
                "qty": float(o.qty),
                "side": str(o.side).split(".")[-1].upper(),
                "type": str(o.order_type).split(".")[-1].upper(),
                "limit_price": float(o.limit_price) if o.limit_price else None,
                "status": str(o.status).split(".")[-1].upper(),
            }
            for o in orders
        ]
        positions_data = []
        for p in positions:
            qty = float(p.qty)
            market_value = float(p.market_value)
            unrealized_pl = float(p.unrealized_pl)
            raw_cost_basis = getattr(p, "cost_basis", None)
            cost_basis = (
                float(raw_cost_basis)
                if raw_cost_basis is not None
                else (market_value - unrealized_pl)
            )
            raw_avg_entry = getattr(p, "avg_entry_price", None)
            avg_entry_price = (
                float(raw_avg_entry)
                if raw_avg_entry is not None
                else (cost_basis / abs(qty) if qty else 0.0)
            )
            raw_current_price = getattr(p, "current_price", None)
            current_price = (
                float(raw_current_price)
                if raw_current_price is not None
                else (market_value / qty if qty else 0.0)
            )
            positions_data.append(
                {
                    "symbol": p.symbol,
                    "qty": qty,
                    "market_value": market_value,
                    "unrealized_pl": unrealized_pl,
                    "avg_entry_price": avg_entry_price,
                    "cost_basis": cost_basis,
                    "current_price": current_price,
                    "side": str(p.side).split(".")[-1].upper(),
                }
            )
        return {
            "account_number": acc.account_number,
            "status": str(acc.status),
            "equity": float(acc.equity),
            "cash": float(acc.cash),
            "buying_power": float(acc.buying_power),
            "market_open": clock.is_open,
            "timestamp": str(clock.timestamp),
            "positions_count": len(positions_data),
            "orders_count": len(orders_data),
            "orders": orders_data,
            "positions": positions_data,
        }
    except Exception as e:
        logger.warning("Alpaca telemetry read failed: %s", e)
        dashboard_telemetry_errors.inc(tags={"source": "alpaca"})
        return {}


def _build_portfolio() -> dict[str, Any]:
    alpaca = _alpaca_telemetry()
    if alpaca and alpaca.get("equity"):
        pos_dict = {}
        for p in alpaca.get("positions", []):
            qty = float(p["qty"])
            market_value = float(p["market_value"])
            unrealized_pl = float(p["unrealized_pl"])
            cost_basis = (
                float(p["cost_basis"])
                if p.get("cost_basis") is not None
                else (market_value - unrealized_pl)
            )
            avg_entry_price = (
                float(p["avg_entry_price"])
                if p.get("avg_entry_price") is not None
                else (cost_basis / abs(qty) if qty else 0.0)
            )
            current_price = (
                float(p["current_price"])
                if p.get("current_price") is not None
                else (round(market_value / qty, 2) if qty else 0.0)
            )
            pnl_pct = round((unrealized_pl / abs(cost_basis) * 100), 2) if cost_basis else 0.0
            pos_dict[p["symbol"]] = {
                "side": p["side"],
                "quantity": qty,
                "avg_entry_price": avg_entry_price,
                "cost_basis": cost_basis,
                "current_price": current_price,
                "market_value": market_value,
                "unrealized_pl": unrealized_pl,
                "pnl_pct": pnl_pct,
            }
        unrealized = sum(float(p["unrealized_pl"]) for p in alpaca.get("positions", []))
        pos_val = sum(float(p["market_value"]) for p in alpaca.get("positions", []))
        return {
            "value": round(alpaca["equity"], 2),
            "cash": round(alpaca["cash"], 2),
            "realized_pnl": alpaca.get("realized_pnl", None),
            "unrealized_pnl": round(unrealized, 2),
            "exposure_pct": round((pos_val / alpaca["equity"] * 100) if alpaca["equity"] else 0.0, 1),
            "positions_count": alpaca["positions_count"],
            "positions": pos_dict,
            "venue": f"Alpaca Paper ({alpaca.get('account_number')})",
            "market_open": alpaca.get("market_open", False),
        }

    s = _state()
    pf = s.get("portfolio", {})
    cash = pf.get("cash", {})
    cash_val = float(cash["amount"]) if isinstance(cash, dict) and "amount" in cash else 0.0
    realized = pf.get("realized_pnl", {})
    realized_val = float(realized["amount"]) if isinstance(realized, dict) and "amount" in realized else 0.0
    last_prices = s.get("last_prices", {})
    positions_out = {}
    pos_value = 0.0
    for inst, p in pf.get("positions", {}).items():
        qty = p.get("quantity", 0)
        cost = float(p.get("cost_basis", {}).get("amount", 0)) if isinstance(p.get("cost_basis"), dict) else 0.0
        price = float(last_prices.get(inst, 0))
        mv = abs(qty) * price if price else 0.0
        pos_value += mv
        avg_entry = round(cost / abs(qty), 4) if qty else 0.0
        unreal_pos = (mv - cost) if (price and qty) else 0.0
        pnl_pct = round((unreal_pos / abs(cost) * 100), 2) if cost else 0.0
        positions_out[inst] = {
            "side": p.get("side", "?"),
            "quantity": qty,
            "avg_entry_price": avg_entry,
            "cost_basis": cost,
            "current_price": price,
            "market_value": round(mv, 2),
            "unrealized_pl": round(unreal_pos, 2),
            "pnl_pct": pnl_pct,
        }
    portfolio_value = cash_val + pos_value
    exposure_pct = round((pos_value / portfolio_value * 100) if portfolio_value > 0 else 0, 1)
    return {
        "value": round(portfolio_value, 2),
        "cash": round(cash_val, 2),
        "realized_pnl": float(round(realized_val, 2)),
        "unrealized_pnl": round(
            pos_value
            - sum(
                float(p.get("cost_basis", {}).get("amount", 0))
                for p in pf.get("positions", {}).values()
            ),
            2,
        ),
        "exposure_pct": exposure_pct,
        "positions_count": len(pf.get("positions", {})),
        "positions": positions_out,
    }


def _build_engine() -> dict[str, Any]:
    m = _latest_metrics()
    uptime = m.get("uptime_seconds", 1) or 1
    intents = m.get("intents_evaluated", 0)
    fills = m.get("orders_filled", 0)
    rejected = m.get("intents_rejected", 0)
    signals = m.get("signals_generated", 0)

    ks_state, db_error = _risk_kill_switch_state()
    if ks_state is not None:
        kill_switch = ks_state
    elif db_error:
        kill_switch = "UNKNOWN"
    else:
        raw_ks = m.get("kill_switch")
        kill_switch = (
            str(raw_ks).strip().upper()
            if isinstance(raw_ks, str) and raw_ks.strip()
            else "UNKNOWN"
        )

    return {
        "intents": intents,
        "fills": fills,
        "rejected": rejected,
        "signal_rate": round(signals / uptime * 3600, 1) if signals else 0.0,
        "intent_rate": round(intents / uptime * 3600, 1) if intents else 0.0,
        "fill_rate": round(fills / uptime * 3600, 1) if fills else 0.0,
        "reject_rate": round(rejected / uptime * 3600, 1) if rejected else 0.0,
        "uptime_seconds": uptime,
        "kill_switch": kill_switch,
        "per_instrument": m.get("per_instrument", {}),
    }


def _build_strategies() -> list[dict[str, Any]]:
    m = _latest_metrics()
    out = []
    for sid, data in m.get("strategies", {}).items():
        contrib = data.get("contribution", {})
        out.append(
            {
                "id": sid,
                "status": data.get("status", "unknown"),
                "trades": data.get("trades", 0),
                "sharpe": data.get("sharpe"),
                "win_rate": data.get("win_rate"),
                "pnl": contrib.get("pnl") if isinstance(contrib, dict) and contrib.get("pnl") is not None else data.get("pnl"),
                "contribution_pct": contrib.get("pct") if isinstance(contrib, dict) else None,
            }
        )
    return out


def _build_manifests() -> dict[str, Any]:
    log_entries = _recent_logs(500)
    manifests = _extract_manifests(log_entries)
    strat_c = Counter(m.get("strategy_id", "?") for m in manifests)
    side_c = Counter(m.get("side", "?") for m in manifests)
    reg_c = Counter(
        m.get("regime", {}).get("regime", "?")
        if isinstance(m.get("regime"), dict)
        else "?"
        for m in manifests
    )
    return {
        "total": len(manifests),
        "recent": manifests[-20:],
        "by_strategy": dict(strat_c.most_common()),
        "by_side": dict(side_c.most_common()),
        "by_regime": dict(reg_c.most_common()),
    }


def _build_lifecycle() -> dict[str, Any]:
    m = _latest_metrics()
    return m.get("lifecycle", {})


def _build_research() -> dict[str, Any]:
    out = {
        "qualified": 0,
        "watchlist": 0,
        "failed": 0,
        "runs_count": 0,
        "top_sharpe": None,
        "top_sharpe_strategy": None,
        "last_qualification": None,
    }
    if not QUAL_DB.exists():
        return out
    c = None
    try:
        c = sqlite3.connect(f"file:{QUAL_DB}?mode=ro", uri=True)
        tables = [t[0] for t in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
        if "qualifications" in tables:
            cur = c.execute("SELECT status, COUNT(*) FROM qualifications GROUP BY status")
            for status, cnt in cur.fetchall():
                if status == "QUALIFIED":
                    out["qualified"] = cnt
                elif status == "WATCHLIST":
                    out["watchlist"] = cnt
                elif status == "FAILED":
                    out["failed"] = cnt
            cur = c.execute(
                "SELECT strategy_id, backtest_sharpe FROM qualifications "
                "WHERE backtest_sharpe IS NOT NULL ORDER BY backtest_sharpe DESC LIMIT 1"
            )
            row = cur.fetchone()
            if row:
                out["top_sharpe_strategy"], out["top_sharpe"] = row[0], round(row[1], 2)
        if "runs" in tables:
            out["runs_count"] = c.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
            row = c.execute("SELECT MAX(created_at) FROM runs").fetchone()
            if row and row[0]:
                out["last_qualification"] = row[0][:10]
    except Exception as e:
        logger.warning("research DB read failed: %s", e)
        dashboard_telemetry_errors.inc(tags={"source": "research_db"})
    finally:
        if c is not None:
            try:
                c.close()
            except Exception:
                pass
    return out


def _build_logs() -> list[dict[str, Any]]:
    entries = _recent_logs(50)
    return [
        {
            "timestamp": e.get("timestamp", ""),
            "severity": e.get("severity", "?"),
            "component": e.get("component", "?"),
            "message": e.get("message", ""),
        }
        for e in entries
    ]


def _build_bars(symbol: str = "SPY") -> list[dict[str, Any]]:
    if (
        not symbol
        or ".." in symbol
        or "/" in symbol
        or "\\" in symbol
        or not _SAFE_SYMBOL_RE.match(symbol)
    ):
        return []

    bars_dir = (PROJECT_ROOT / "research" / "intraday_backtests" / "2026-07-30").resolve()
    data_path = (bars_dir / f"{symbol.lower()}_15m.csv").resolve()
    if data_path.parent != bars_dir or not data_path.is_file():
        return []

    bars: list[dict[str, Any]] = []
    try:
        with open(data_path, "r", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            rows = list(reader)[-200:]
            last_time = 0
            for idx, row in enumerate(rows):
                ts = row.get("date") or row.get("timestamp") or ""
                try:
                    time_val: int | str | None = None
                    if "T" in ts or " " in ts:
                        clean_ts = ts.replace("Z", "").split(".")[0]
                        dt = datetime.fromisoformat(clean_ts)
                        time_val = int(dt.timestamp())
                    elif "-" in ts and len(ts) == 10:
                        time_val = ts

                    if time_val is None or (isinstance(time_val, int) and time_val <= last_time):
                        time_val = 1770000000 + idx * 900

                    if isinstance(time_val, int):
                        last_time = time_val

                    o = float(row.get("open", 0.0))
                    h = float(row.get("high", 0.0))
                    l = float(row.get("low", 0.0))
                    c = float(row.get("close", 0.0))
                    v = int(float(row.get("volume", 0)))
                    if c > 0:
                        bars.append(
                            {
                                "time": time_val,
                                "open": o,
                                "high": h,
                                "low": l,
                                "close": c,
                                "volume": v,
                            }
                        )
                except (ValueError, TypeError):
                    continue
    except Exception as e:
        logger.warning("Error reading bars for %s: %s", symbol, e)
        dashboard_telemetry_errors.inc(tags={"source": "bars"})
        return []

    return bars


def create_app(auth_token: Optional[str] = None) -> FastAPI:
    app = FastAPI(title="TITAN Dashboard")
    resolved_token = (
        auth_token
        if auth_token is not None
        else os.environ.get("TITAN_DASHBOARD_AUTH_TOKEN", "")
    ).strip()

    @app.middleware("http")
    async def _telemetry_and_auth_middleware(request: Request, call_next):
        if resolved_token:
            auth_header = request.headers.get("authorization", "")
            parts = auth_header.split(" ", 1)
            valid_bearer = (
                len(parts) == 2
                and parts[0].lower() == "bearer"
                and hmac.compare_digest(parts[1], resolved_token)
            )
            if not valid_bearer:
                resp = JSONResponse(
                    {"error": "Unauthorized"},
                    status_code=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
                if request.url.path.startswith("/api/"):
                    dashboard_requests_total.inc(
                        tags={"route": request.url.path, "status": "401"}
                    )
                return resp

        if not _validate_host_and_origin(request):
            resp = JSONResponse(
                {"error": "Forbidden: invalid Host or Origin"},
                status_code=403,
            )
            if request.url.path.startswith("/api/"):
                dashboard_requests_total.inc(
                    tags={"route": request.url.path, "status": "403"}
                )
            return resp

        response = await call_next(request)
        if request.url.path.startswith("/api/"):
            dashboard_requests_total.inc(
                tags={"route": request.url.path, "status": str(response.status_code)}
            )
        return response

    assets = FRONTEND_DIR / "assets"
    if assets.exists():
        app.mount("/assets", StaticFiles(directory=str(assets)), name="assets")

    @app.get("/")
    async def serve_spa():
        spa = FRONTEND_DIR / "index.html"
        if spa.exists():
            return FileResponse(str(spa), media_type="text/html")
        monitor_html = BASE_DIR / "TITAN-Monitor.html"
        if monitor_html.exists():
            return FileResponse(str(monitor_html), media_type="text/html")
        return JSONResponse({"status": "ok", "message": "TITAN Dashboard API"})

    @app.get("/titan-monitor.js")
    async def serve_monitor_js():
        js_file = BASE_DIR / "titan-monitor.js"
        if js_file.is_file():
            return FileResponse(str(js_file), media_type="application/javascript")
        return JSONResponse({"error": "Not found"}, status_code=404)

    @app.get("/titan-monitor.css")
    async def serve_monitor_css():
        css_file = BASE_DIR / "titan-monitor.css"
        if css_file.is_file():
            return FileResponse(str(css_file), media_type="text/css")
        return JSONResponse({"error": "Not found"}, status_code=404)

    @app.api_route(
        "/api/control/{path:path}",
        methods=["GET", "POST", "PUT", "DELETE", "PATCH"],
    )
    async def api_control_disabled(path: str):
        route = f"/api/control/{path}"
        dashboard_blocked_control_attempts.inc(tags={"route": route})
        return JSONResponse(
            {
                "status": "READ_ONLY_DISABLED",
                "route": route,
                "error": "Dashboard is strictly read-only; control routes are disabled.",
            },
            status_code=403,
        )

    @app.get("/api/bars/{symbol}")
    async def api_bars(symbol: str):
        return JSONResponse(_build_bars(symbol))

    @app.get("/api/alpaca")
    async def api_alpaca():
        return JSONResponse(_alpaca_telemetry())

    @app.get("/api/india")
    async def api_india():
        try:
            from titan.tournament.india_sleeve import IndiaSleeveEngine

            engine = IndiaSleeveEngine()
            telemetry = engine.evaluate_sleeve()
            return JSONResponse(telemetry.__dict__)
        except Exception as e:
            logger.warning("India telemetry read failed: %s", e)
            dashboard_telemetry_errors.inc(tags={"source": "india"})
            return JSONResponse({"error": str(e)}, status_code=500)

    @app.get("/api/snapshot")
    async def api_snapshot():
        return JSONResponse(
            {
                "portfolio": _build_portfolio(),
                "engine": _build_engine(),
                "strategies": _build_strategies(),
                "manifests": _build_manifests(),
                "lifecycle": _build_lifecycle(),
                "research": _build_research(),
                "recent_logs": _build_logs(),
                "bars": _build_bars("SPY"),
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        )

    @app.get("/api/events")
    async def api_events(request: Request):
        async def event_stream():
            while True:
                if await request.is_disconnected():
                    break
                yield f"event: portfolio\ndata: {json.dumps(_build_portfolio(), default=str)}\n\n"
                yield f"event: engine\ndata: {json.dumps(_build_engine(), default=str)}\n\n"
                yield f"event: strategies\ndata: {json.dumps(_build_strategies(), default=str)}\n\n"
                yield f"event: manifests\ndata: {json.dumps(_build_manifests(), default=str)}\n\n"
                yield f"event: lifecycle\ndata: {json.dumps(_build_lifecycle(), default=str)}\n\n"
                yield f"event: research\ndata: {json.dumps(_build_research(), default=str)}\n\n"
                yield f"event: logs\ndata: {json.dumps(_build_logs(), default=str)}\n\n"
                yield f"event: bars\ndata: {json.dumps(_build_bars('SPY'), default=str)}\n\n"
                await asyncio.sleep(5)

        return StreamingResponse(event_stream(), media_type="text/event-stream")

    return app


# Module-level ASGI app for `uvicorn server:app`
app = create_app()


def run(host: str = "127.0.0.1", port: int = 8000) -> None:
    token = os.environ.get("TITAN_DASHBOARD_AUTH_TOKEN", "").strip()
    if not _is_loopback_host(host) and not token:
        raise ValueError(
            f"Refusing non-loopback dashboard bind {host!r} without non-empty TITAN_DASHBOARD_AUTH_TOKEN"
        )
    logger.info("TITAN Dashboard starting on http://%s:%d", host, port)
    target_app = create_app(auth_token=token or None)
    config = uvicorn.Config(target_app, host=host, port=port, log_level="info")
    server = uvicorn.Server(config)
    server.run()


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    run(host=args.host, port=args.port)
