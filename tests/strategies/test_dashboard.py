"""Tests for the TITAN read-only operator dashboard server and packaging (ADR-041)."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

import dashboard.server as server
from titan.operations._metrics_integration import (
    dashboard_blocked_control_attempts,
    dashboard_requests_total,
    dashboard_telemetry_errors,
)


@pytest.fixture(autouse=True)
def _isolated_dashboard_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Isolate filesystem state and broker credentials per test."""
    monkeypatch.setattr(server, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(server, "QUAL_DB", tmp_path / "research_data" / "titan_research.db")
    monkeypatch.delenv("APCA_API_KEY_ID", raising=False)
    monkeypatch.delenv("APCA_API_SECRET_KEY", raising=False)
    monkeypatch.delenv("TITAN_DASHBOARD_AUTH_TOKEN", raising=False)
    return tmp_path


@pytest.fixture()
def client() -> TestClient:
    return TestClient(server.create_app())


# ── Existing snapshot contract tests ─────────────────────────────────────────


def test_snapshot_endpoint(client: TestClient):
    r = client.get("/api/snapshot")
    assert r.status_code == 200
    data = r.json()
    assert "portfolio" in data
    assert "engine" in data
    assert "strategies" in data
    assert "manifests" in data
    assert "lifecycle" in data
    assert "research" in data
    assert "recent_logs" in data


def test_portfolio_fields(client: TestClient):
    r = client.get("/api/snapshot")
    p = r.json()["portfolio"]
    assert "cash" in p
    assert "positions_count" in p
    assert "positions" in p


def test_engine_fields(client: TestClient):
    r = client.get("/api/snapshot")
    e = r.json()["engine"]
    assert "intents" in e
    assert "fills" in e
    assert "rejected" in e
    assert "uptime_seconds" in e
    assert "kill_switch" in e


def test_strategies_is_list(client: TestClient):
    r = client.get("/api/snapshot")
    assert isinstance(r.json()["strategies"], list)


def test_strategy_has_pnl(client: TestClient):
    r = client.get("/api/snapshot")
    for s in r.json()["strategies"]:
        assert "pnl" in s


def test_manifests_fields(client: TestClient):
    r = client.get("/api/snapshot")
    m = r.json()["manifests"]
    assert "total" in m
    assert "recent" in m
    assert "by_strategy" in m
    assert "by_side" in m
    assert "by_regime" in m


def test_lifecycle_is_dict(client: TestClient):
    r = client.get("/api/snapshot")
    assert isinstance(r.json()["lifecycle"], dict)


def test_research_fields(client: TestClient):
    r = client.get("/api/snapshot")
    rs = r.json()["research"]
    assert "qualified" in rs
    assert "watchlist" in rs
    assert "failed" in rs
    assert "top_sharpe" in rs
    assert "top_sharpe_strategy" in rs
    assert "last_qualification" in rs


def test_logs_is_list(client: TestClient):
    r = client.get("/api/snapshot")
    assert isinstance(r.json()["recent_logs"], list)


# ── Packaging & clean-import tests ───────────────────────────────────────────


def test_clean_imports_without_side_effects(monkeypatch: pytest.MonkeyPatch):
    import importlib
    import sys

    called = False

    def _fail_run(*args, **kwargs):
        nonlocal called
        called = True
        raise AssertionError("scripts.start_dashboard must not start server on import")

    monkeypatch.setattr(server, "run", _fail_run)
    sys.modules.pop("scripts.start_dashboard", None)
    mod = importlib.import_module("scripts.start_dashboard")
    assert hasattr(mod, "run")
    assert not called


def test_gitignore_packaging_rules():
    repo_root = Path(__file__).resolve().parents[2]
    tracked_expected = [
        "dashboard/server.py",
        "dashboard/TITAN-Monitor.html",
        "dashboard/titan-monitor.js",
        "dashboard/src/App.tsx",
        "dashboard/package.json",
        "dashboard/package-lock.json",
    ]
    for rel in tracked_expected:
        res = subprocess.run(
            ["git", "check-ignore", rel],
            cwd=repo_root,
            capture_output=True,
            text=True,
        )
        assert res.returncode == 1, f"{rel} should NOT be gitignored, got: {res.stdout}"

    ignored_expected = [
        "dashboard/dist/index.html",
        "dashboard/stitch_output/titan_desktop_screen.html",
    ]
    for rel in ignored_expected:
        res = subprocess.run(
            ["git", "check-ignore", rel],
            cwd=repo_root,
            capture_output=True,
            text=True,
        )
        assert res.returncode == 0, f"{rel} MUST remain gitignored"


# ── Broker isolation & DB existence safety ───────────────────────────────────


def test_alpaca_unconfigured_no_trading_client_and_no_db_created(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, client: TestClient
):
    import alpaca.trading.client as alpaca_client

    def _boom(*args, **kwargs):
        raise AssertionError("TradingClient must not be called without credentials")

    monkeypatch.setattr(alpaca_client, "TradingClient", _boom)

    r_alp = client.get("/api/alpaca")
    assert r_alp.status_code == 200
    assert r_alp.json() == {}

    r_snap = client.get("/api/snapshot")
    assert r_snap.status_code == 200
    assert not (tmp_path / ".titan_state.db").exists()


# ── Read-only control authority ──────────────────────────────────────────────


def test_control_routes_rejected_read_only(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
):
    import alpaca.trading.client as alpaca_client

    def _boom(*args, **kwargs):
        raise AssertionError("TradingClient must never be invoked by control routes")

    monkeypatch.setattr(alpaca_client, "TradingClient", _boom)

    before = dashboard_blocked_control_attempts.value
    r = client.post("/api/control/kill")
    assert r.status_code in (403, 405)
    body = r.json()
    assert body.get("status") == "READ_ONLY_DISABLED"
    assert dashboard_blocked_control_attempts.value == before + 1

    r2 = client.post("/api/control/anything")
    assert r2.status_code in (403, 405)
    assert dashboard_blocked_control_attempts.value == before + 2


# ── Fail-closed kill switch & telemetry errors ───────────────────────────────


def test_kill_switch_fail_closed_unknown_when_missing(client: TestClient):
    r = client.get("/api/snapshot")
    assert r.status_code == 200
    assert r.json()["engine"]["kill_switch"] == "UNKNOWN"


def test_kill_switch_reads_authoritative_risk_snapshot(
    tmp_path: Path, client: TestClient
):
    from titan._core import EventEnvelope, EventStore

    store = EventStore(str(tmp_path / ".titan_state.db"))
    store.append(
        EventEnvelope(
            "RiskStateSnapshot",
            "RiskGate",
            "system",
            "titan_rust",
            json.dumps({
                "message_id": "00000000-0000-0000-0000-000000000001",
                "kill_switch_state": "Triggered",
                "trading_state": "Halted",
                "occurred_at": "2026-11-29T00:00:00Z",
            }),
        )
    )
    store.close()

    r = client.get("/api/snapshot")
    assert r.status_code == 200
    assert r.json()["engine"]["kill_switch"] == "TRIGGERED"


def test_kill_switch_reads_durable_trigger_event(
    tmp_path: Path, client: TestClient
):
    from titan._core import EventEnvelope, EventStore

    store = EventStore(str(tmp_path / ".titan_state.db"))
    store.append(
        EventEnvelope(
            "KillSwitchTriggered",
            "RiskControl",
            "ks-test-1",
            "titan_python",
            json.dumps({"reason": "drawdown_breach"}),
        )
    )
    store.close()

    r = client.get("/api/snapshot")
    assert r.status_code == 200
    assert r.json()["engine"]["kill_switch"] == "TRIGGERED"


def test_corrupt_metrics_increments_telemetry_errors(
    tmp_path: Path, client: TestClient
):
    (tmp_path / "metrics-bad.json").write_text("{not-valid-json", encoding="utf-8")
    before = dashboard_telemetry_errors.value
    r = client.get("/api/snapshot")
    assert r.status_code == 200
    assert r.json()["engine"]["kill_switch"] == "UNKNOWN"
    assert dashboard_telemetry_errors.value > before


# ── Truthful bars & path traversal guard ─────────────────────────────────────


def test_bars_missing_csv_returns_empty_no_spy_fallback(
    tmp_path: Path, client: TestClient
):
    bars_dir = tmp_path / "research" / "intraday_backtests" / "2026-07-30"
    bars_dir.mkdir(parents=True)
    # Even when spy_15m.csv exists, EURUSD must NOT fall back to SPY or synthetic bars.
    (bars_dir / "spy_15m.csv").write_text(
        "date,open,high,low,close,volume\n2026-07-30T10:00:00Z,500,501,499,500.5,1000\n",
        encoding="utf-8",
    )

    r_eur = client.get("/api/bars/EURUSD")
    assert r_eur.status_code == 200
    assert r_eur.json() == []

    r_spy = client.get("/api/bars/SPY")
    assert r_spy.status_code == 200
    assert len(r_spy.json()) == 1
    assert r_spy.json()[0]["close"] == 500.5


def test_bars_path_traversal_blocked(client: TestClient):
    assert server._build_bars("../etc/passwd") == []
    assert server._build_bars("..%2fspy") == []
    assert server._build_bars("foo/bar") == []
    r = client.get("/api/bars/..%5csecret")
    assert r.status_code == 200
    assert r.json() == []


# ── Truthful portfolio & Alpaca snapshot accounting ──────────────────────────


def test_alpaca_portfolio_cost_basis_pnl_pct_and_null_realized(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
):
    import alpaca.trading.client as alpaca_client

    monkeypatch.setenv("APCA_API_KEY_ID", "test-key")
    monkeypatch.setenv("APCA_API_SECRET_KEY", "test-secret")

    fake_acc = SimpleNamespace(
        account_number="PA123456",
        status="ACTIVE",
        equity="10500.0",
        cash="5500.0",
        buying_power="11000.0",
    )
    fake_pos = SimpleNamespace(
        symbol="SPY",
        qty="10",
        avg_entry_price="400.0",
        cost_basis="4000.0",
        current_price="500.0",
        market_value="5000.0",
        unrealized_pl="1000.0",
        side="PositionSide.LONG",
    )
    fake_clock = SimpleNamespace(is_open=True, timestamp="2026-11-29T10:00:00Z")

    fake_client = MagicMock()
    fake_client.get_account.return_value = fake_acc
    fake_client.get_all_positions.return_value = [fake_pos]
    fake_client.get_clock.return_value = fake_clock
    fake_client.get_orders.return_value = []
    monkeypatch.setattr(alpaca_client, "TradingClient", lambda *a, **kw: fake_client)

    r = client.get("/api/snapshot")
    assert r.status_code == 200
    pf = r.json()["portfolio"]
    assert pf["realized_pnl"] is None
    spy = pf["positions"]["SPY"]
    assert spy["avg_entry_price"] == 400.0
    assert spy["cost_basis"] == 4000.0
    assert spy["current_price"] == 500.0
    # 1000 / 4000 * 100 = 25.0% (NOT 1000 / 5000 * 100 = 20.0%)
    assert spy["pnl_pct"] == pytest.approx(25.0)


def test_local_state_portfolio_preserves_float_realized_pnl(
    tmp_path: Path, client: TestClient
):
    from titan._core import EventEnvelope, EventStore

    store = EventStore(str(tmp_path / ".titan_state.db"))
    store.append(
        EventEnvelope(
            "PortfolioState",
            "Portfolio",
            "default",
            "titan_python",
            json.dumps({
                "portfolio": {
                    "cash": {"amount": "10000.0", "currency": "USD"},
                    "realized_pnl": {"amount": "125.5", "currency": "USD"},
                    "positions": {},
                },
                "last_prices": {},
            }),
        )
    )
    store.close()

    r = client.get("/api/snapshot")
    assert r.status_code == 200
    pf = r.json()["portfolio"]
    assert isinstance(pf["realized_pnl"], float)
    assert pf["realized_pnl"] == pytest.approx(125.5)


# ── Clean-clone UI serving & stitch removal ──────────────────────────────────


def test_clean_clone_ui_serves_monitor_not_stitch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # Simulate clean checkout where dashboard/dist is absent, even if stitch_output exists
    monkeypatch.setattr(server, "FRONTEND_DIR", tmp_path / "missing_dist")
    c = TestClient(server.create_app())

    r_root = c.get("/")
    assert r_root.status_code == 200
    assert "TITAN" in r_root.text
    assert "titan-monitor.js" in r_root.text
    assert "stitch_output" not in r_root.text

    r_js = c.get("/titan-monitor.js")
    assert r_js.status_code == 200

    r_css = c.get("/titan-monitor.css")
    assert r_css.status_code == 200

    assert c.get("/stitch").status_code == 404
    assert c.get("/stitch/screenshot").status_code == 404


# ── Loopback default & non-loopback auth ─────────────────────────────────────


def test_non_loopback_host_rejected_without_token():
    with pytest.raises(ValueError):
        server.run(host="0.0.0.0", port=8000)


def test_loopback_and_authenticated_remote_host_allowed(monkeypatch: pytest.MonkeyPatch):
    calls: list[str] = []

    class FakeServer:
        def __init__(self, config):
            calls.append(config.host)

        def run(self):
            return None

    monkeypatch.setattr(server.uvicorn, "Server", FakeServer)
    server.run(host="127.0.0.1", port=8000)
    server.run(host="localhost", port=8000)
    server.run(host="::1", port=8000)

    monkeypatch.setenv("TITAN_DASHBOARD_AUTH_TOKEN", "super-secret-token")
    server.run(host="0.0.0.0", port=8000)
    assert calls == ["127.0.0.1", "localhost", "::1", "0.0.0.0"]


def test_bearer_auth_and_origin_validation():
    app = server.create_app(auth_token="my-secret-token")
    c = TestClient(app)

    before_req = dashboard_requests_total.value
    # Missing Bearer token -> 401
    assert c.get("/api/snapshot").status_code == 401
    # Wrong Bearer token -> 401
    assert (
        c.get("/api/snapshot", headers={"Authorization": "Bearer wrong"}).status_code
        == 401
    )
    # Mismatched Origin -> 403
    assert (
        c.get(
            "/api/snapshot",
            headers={
                "Authorization": "Bearer my-secret-token",
                "Origin": "https://evil.example",
            },
        ).status_code
        == 403
    )
    # Valid Bearer + matching Origin -> 200
    r_ok = c.get(
        "/api/snapshot",
        headers={
            "Authorization": "Bearer my-secret-token",
            "Origin": "http://testserver",
        },
    )
    assert r_ok.status_code == 200
    assert dashboard_requests_total.value > before_req


def test_loopback_rejects_mismatched_origin(client: TestClient):
    assert (
        client.get("/api/snapshot", headers={"Origin": "https://evil.example"}).status_code
        == 403
    )
    assert (
        client.get("/api/snapshot", headers={"Origin": "http://testserver"}).status_code
        == 200
    )
    assert client.get("/api/snapshot").status_code == 200


# ── Frontend XSS & static safety contract tests ──────────────────────────────


def test_frontend_static_security_and_truthfulness_contract():
    repo_root = Path(__file__).resolve().parents[2]
    files = [
        repo_root / "dashboard" / "titan-monitor.js",
        repo_root / "dashboard" / "TITAN-Monitor.html",
        repo_root / "dashboard" / "src" / "App.tsx",
        repo_root / "dashboard" / "src" / "components" / "CandlestickChart.tsx",
        repo_root / "scripts" / "inject_live_bindings.py",
    ]
    forbidden = (
        "innerHTML",
        "dangerouslySetInnerHTML",
        "synthBars",
        "Math.random",
        "const DEMO",
        "/api/control/kill",
    )
    for path in files:
        content = path.read_text(encoding="utf-8")
        for token in forbidden:
            assert token not in content, f"Forbidden token {token!r} found in {path}"


def test_monitor_js_renders_hostile_xss_payload_via_textcontent_only(
    tmp_path: Path, client: TestClient
):
    node_bin = shutil.which("node")
    if node_bin is None:
        pytest.skip("node executable not available")

    xss_payload = "<img src=x onerror=alert(1)>"

    # Feed hostile telemetry through /api/snapshot via real log + metrics files
    (tmp_path / "titan-20261129.log").write_text(
        json.dumps({
            "timestamp": "2026-11-29T12:00:00Z",
            "severity": "WARNING",
            "component": xss_payload,
            "message": f"feed alert {xss_payload}",
            "payload": {
                "trade_id": "t-1",
                "strategy_id": xss_payload,
                "side": "BUY",
                "regime": {"regime": xss_payload},
            },
        })
        + "\n",
        encoding="utf-8",
    )
    (tmp_path / "metrics-1.json").write_text(
        json.dumps({
            "uptime_seconds": 120,
            "kill_switch": "ARMED",
            "strategies": {
                xss_payload: {"status": "ACTIVE", "trades": 1, "pnl": 10.0}
            },
            "lifecycle": {xss_payload: "ACTIVE"},
        }),
        encoding="utf-8",
    )

    snap_resp = client.get("/api/snapshot")
    assert snap_resp.status_code == 200
    snap = snap_resp.json()
    snap["portfolio"]["positions"][xss_payload] = {
        "side": "BUY",
        "quantity": 1,
        "avg_entry_price": 100.0,
        "cost_basis": 100.0,
        "current_price": 101.0,
        "unrealized_pl": 1.0,
    }

    js_path = Path(__file__).resolve().parents[2] / "dashboard" / "titan-monitor.js"
    harness = r"""
const fs = require("fs");
const vm = require("vm");

const [jsPath, snapJson, xssPayload] = process.argv.slice(1);
const snap = JSON.parse(snapJson);

class FakeNode {
  constructor(tag) {
    this.tagName = String(tag || "div").toUpperCase();
    this.children = [];
    this.style = {};
    this.dataset = {};
    this.attributes = {};
    this.className = "";
    this.title = "";
    this.hidden = false;
    this.value = "";
    this.width = 1200;
    this.height = 300;
    this._textContent = "";
    this.classList = { toggle: () => {}, add: () => {}, remove: () => {} };
  }
  get textContent() { return this._textContent; }
  set textContent(v) { this._textContent = String(v ?? ""); }
  set innerHTML(_v) { throw new Error("innerHTML forbidden"); }
  get innerHTML() { return ""; }
  setAttribute(k, v) { this.attributes[k] = String(v); }
  appendChild(c) { this.children.push(c); return c; }
  replaceChildren(...cs) { this.children = cs; }
  addEventListener() {}
  closest() { return null; }
  getContext() {
    return {
      clearRect() {}, beginPath() {}, moveTo() {}, lineTo() {},
      stroke() {}, fillRect() {}, fillText() {}, setLineDash() {},
    };
  }
}

const byId = new Map();
function getById(id) {
  if (!byId.has(id)) byId.set(id, new FakeNode("div"));
  return byId.get(id);
}

const docEl = new FakeNode("html");
const bodyEl = new FakeNode("body");
const document = {
  documentElement: docEl,
  body: bodyEl,
  getElementById: getById,
  createElement: (tag) => new FakeNode(tag),
  createElementNS: (_ns, tag) => new FakeNode(tag),
  querySelectorAll: () => [],
};

const context = {
  document,
  getComputedStyle: () => ({ getPropertyValue: () => "", fontFamily: "monospace" }),
  localStorage: { getItem: () => null, setItem: () => {} },
  setInterval: () => 0,
  clearInterval: () => {},
  fetch: async (url) => ({
    ok: true,
    status: 200,
    json: async () => (String(url).startsWith("/api/bars/") ? [] : snap),
  }),
  Number, String, Object, Array, Math, JSON, Error, Date, RegExp, encodeURIComponent,
};

vm.runInNewContext(fs.readFileSync(jsPath, "utf8"), context, { filename: jsPath });

function collectText(node, out = []) {
  if (node._textContent) out.push(node._textContent);
  for (const ch of node.children) collectText(ch, out);
  return out;
}

setTimeout(() => {
  const logTexts = collectText(getById("logBody"));
  const posTexts = collectText(getById("positionsBody"));
  const stratTexts = collectText(getById("strategiesBody"));
  const all = [...logTexts, ...posTexts, ...stratTexts];
  if (!all.some((t) => t.includes(xssPayload))) {
    console.error("Expected hostile payload rendered via textContent; got:", all);
    process.exit(2);
  }
  console.log("XSS_TEXTCONTENT_VERIFIED");
}, 50);
"""

    res = subprocess.run(
        [node_bin, "-e", harness, str(js_path), json.dumps(snap), xss_payload],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert res.returncode == 0, f"Node harness failed: stdout={res.stdout!r} stderr={res.stderr!r}"
    assert "XSS_TEXTCONTENT_VERIFIED" in res.stdout
