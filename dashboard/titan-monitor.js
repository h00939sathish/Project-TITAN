/* TITAN Monitor — data + render (strictly read-only, DOM-safe) */
(() => {
"use strict";

/* ── small helpers ── */
const $ = (id) => document.getElementById(id);
const el = (tag, cls, text) => {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text != null) node.textContent = String(text);
  return node;
};
const safeToken = (val) => (/^[A-Za-z0-9_-]+$/.test(String(val || "")) ? String(val) : "UNKNOWN");

const fmt = {
  money: (n) => { n = Number(n) || 0; return (n < 0 ? "-" : "") + "$" + Math.abs(n).toLocaleString("en-US"); },
  short: (n) => { n = Number(n) || 0; const a = Math.abs(n); if (a >= 1e6) return (n / 1e6).toFixed(1) + "M"; if (a >= 1e3) return (n / 1e3).toFixed(1) + "K"; return Math.round(n).toString(); },
  pnl: (n, withSign = true) => { n = Number(n) || 0; const s = withSign && n >= 0 ? "+" : ""; return s + fmt.money(n); },
  pct: (n) => { n = Number(n) || 0; return (n >= 0 ? "+" : "") + n.toFixed(1) + "%"; },
  price: (n) => { const v = Number(n); return v.toFixed(Math.abs(v) < 5 ? 4 : 2); },
  uptime: (s) => { s = Number(s) || 0; return Math.floor(s / 3600) + "h " + Math.floor((s % 3600) / 60) + "m"; },
  t: (ts) => { if (!ts) return ""; const s = String(ts); return s.length > 19 ? s.slice(11, 19) : s; },
  num: (n) => (Number(n) || 0).toLocaleString("en-US"),
};

/* ── state ── */
let state = { source: null, snapshot: null, bars: [] };
let activeSymbol = "SPY";
let history = []; // observed equity history for the sparkline

/* ── fetch snapshot (fail-closed, never substitutes demo data) ── */
async function loadSnapshot() {
  try {
    const res = await fetch("/api/snapshot", { headers: { Accept: "application/json" } });
    if (!res.ok) throw new Error("HTTP " + res.status);
    const snap = await res.json();
    if (!snap || typeof snap !== "object") throw new Error("Invalid snapshot");
    state.source = "live";
    state.snapshot = snap;
    $("sourceBadge").textContent = "LIVE — engine API";
    $("sourceBadge").className = "chip chip-data";
  } catch (e) {
    state.source = "error";
    state.snapshot = null;
    state.bars = [];
    $("sourceBadge").textContent = "OFFLINE / ERROR";
    $("sourceBadge").className = "chip chip-data";
  }
  renderAll();
}

async function loadBars(sym) {
  try {
    const res = await fetch(`/api/bars/${encodeURIComponent(sym)}`, { headers: { Accept: "application/json" } });
    if (!res.ok) throw new Error("HTTP " + res.status);
    const data = await res.json();
    if (!Array.isArray(data)) throw new Error("Invalid bars");
    state.bars = data;
  } catch (e) {
    state.bars = [];
    $("sourceBadge").textContent = "OFFLINE / ERROR";
    $("sourceBadge").className = "chip chip-data";
  }
  renderChart();
}

/* ── render everything ── */
function renderAll() {
  const s = state.snapshot;
  if (!s) {
    renderHeader(null);
    renderRisk(null);
    renderEquity(null);
    renderEngine(null);
    renderPositions(null);
    renderStrategies([]);
    renderResearch(null);
    renderDist(null);
    renderLifecycle(null);
    renderActivity(null);
    renderLogs(null);
    renderChart();
    return;
  }
  renderHeader(s.engine);
  renderRisk(s);
  renderEquity(s);
  renderEngine(s.engine);
  renderPositions(s);
  renderStrategies(s.strategies);
  renderResearch(s.research);
  renderDist(s);
  renderLifecycle(s.lifecycle);
  renderActivity(s);
  renderLogs(s);
  renderChart();
}

/* ── header / session ── */
function renderHeader(e) {
  if (!e) {
    $("sessionDot").className = "dot";
    $("sessionLabel").textContent = "Offline";
    $("uptime").textContent = "—";
    return;
  }
  const ks = e.kill_switch != null ? String(e.kill_switch).toUpperCase() : "UNKNOWN";
  const halted = ks === "TRIGGERED" || ks === "HALTED";
  const released = ks === "RELEASED";
  const armed = ks === "ARMED";
  $("sessionDot").className = "dot" + (halted ? " halted" : released ? " live" : "");
  $("sessionLabel").textContent = halted ? "Halted" : released ? "Live" : armed ? "Armed" : "UNKNOWN";
  $("uptime").textContent = e.uptime_seconds != null ? "up " + fmt.uptime(e.uptime_seconds) : "—";
}

/* ── risk strip (primary signal, fail-closed) ── */
function renderRisk(s) {
  const e = (s && s.engine) || {};
  const ks = e.kill_switch != null ? String(e.kill_switch).toUpperCase() : "UNKNOWN";
  const halted = ks === "TRIGGERED" || ks === "HALTED";
  const armed = ks === "ARMED";
  const released = ks === "RELEASED";
  const strip = $("riskStrip");
  strip.classList.toggle("halt", halted);

  const ksEl = $("killSwitch");
  ksEl.textContent = halted ? "HALTED" : armed ? "ARMED" : released ? "RELEASED" : "UNKNOWN";
  ksEl.style.color = halted ? "var(--red)" : armed ? "var(--amber)" : released ? "var(--green)" : "var(--amber)";

  const hasEngine = !!(s && s.engine && Object.keys(s.engine).length > 1);
  const sess = $("riskSession");
  sess.textContent = halted ? "HALTED" : (hasEngine && released) ? "RTH GATED" : hasEngine ? "UNKNOWN" : "OFFLINE";
  sess.style.color = halted ? "var(--red)" : (hasEngine && released) ? "var(--green)" : "var(--muted)";

  const logs = (s && (s.logs || s.recent_logs)) || [];
  const feedWarn = logs.some((l) => String(l.severity).toUpperCase() === "WARNING" && /feed|quote|disconnect/i.test(l.message || ""));
  const feedEl = $("feedHealth");
  feedEl.textContent = !hasEngine ? "UNKNOWN" : feedWarn ? "DEGRADED" : "NOMINAL";
  feedEl.style.color = !hasEngine ? "var(--muted)" : feedWarn ? "var(--amber)" : "var(--green)";

  const gate = $("approvalGate");
  gate.textContent = halted ? "LOCKED" : armed ? "ARMED" : (hasEngine && released) ? "READY" : "UNKNOWN";
  gate.style.color = halted ? "var(--red)" : armed ? "var(--amber)" : (hasEngine && released) ? "var(--green)" : "var(--amber)";

  const acts = (s && (s.recent_activity || (s.manifests && s.manifests.recent))) || [];
  $("lastEvent").textContent = acts.length ? String(acts[acts.length - 1].action || "").slice(0, 42) : "—";
  $("lastEvent").style.color = "var(--muted)";
}

/* ── equity strip ── */
function renderEquity(s) {
  const p = s && (s.portfolio || s.portfolios);
  if (!p) {
    $("eqValue").textContent = "—";
    $("eqPnl").textContent = "—";
    $("eqPnl").style.color = "var(--muted)";
    $("eqOpen").textContent = "—";
    $("eqOpen").style.color = "var(--muted)";
    $("eqCash").textContent = "—";
    $("eqExposure").textContent = "—";
    $("eqPos").textContent = "—";
    drawSpark($("eqSpark"), [], "var(--muted)");
    return;
  }

  const value = p.value != null && Number.isFinite(Number(p.value)) ? Number(p.value) : null;
  const realized = p.realized_pnl != null && Number.isFinite(Number(p.realized_pnl)) ? Number(p.realized_pnl) : null;
  const unreal = p.unrealized_pnl != null && Number.isFinite(Number(p.unrealized_pnl)) ? Number(p.unrealized_pnl) : null;
  const total = realized != null && unreal != null ? realized + unreal : null;

  $("eqValue").textContent = value != null ? fmt.money(value) : "—";

  if (total != null) {
    $("eqPnl").textContent = fmt.pnl(total);
    $("eqPnl").title = "";
    $("eqPnl").style.color = total >= 0 ? "var(--green)" : "var(--red)";
  } else {
    $("eqPnl").textContent = "—";
    $("eqPnl").title = "Realized PnL unavailable";
    $("eqPnl").style.color = "var(--muted)";
  }

  if (unreal != null) {
    $("eqOpen").textContent = fmt.pnl(unreal);
    $("eqOpen").style.color = unreal >= 0 ? "var(--green)" : "var(--red)";
  } else {
    $("eqOpen").textContent = "—";
    $("eqOpen").style.color = "var(--muted)";
  }

  $("eqCash").textContent = p.cash != null && Number.isFinite(Number(p.cash)) ? fmt.money(Number(p.cash)) : "—";
  $("eqExposure").textContent = p.exposure_pct != null && Number.isFinite(Number(p.exposure_pct)) ? Number(p.exposure_pct).toFixed(1) + "%" : "—";
  $("eqPos").textContent = p.positions_count != null && Number.isFinite(Number(p.positions_count)) ? String(Number(p.positions_count)) : "—";

  if (value != null) {
    history.push(value);
    if (history.length > 60) history.shift();
  }
  const sparkRef = total != null ? total : (unreal ?? 0);
  drawSpark($("eqSpark"), history, sparkRef >= 0 ? "var(--green)" : "var(--red)");
}

function drawSpark(container, data, color) {
  if (!data || data.length < 2) {
    container.replaceChildren();
    return;
  }
  const min = Math.min(...data), max = Math.max(...data), range = max - min || 1;
  const w = 180, h = 40;
  const step = w / (data.length - 1);
  const pts = data.map((v, i) => `${(i * step).toFixed(1)},${(h - 3 - ((v - min) / range) * (h - 6)).toFixed(1)}`).join(" ");

  const svgNS = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(svgNS, "svg");
  svg.setAttribute("width", String(w));
  svg.setAttribute("height", String(h));
  svg.setAttribute("viewBox", `0 0 ${w} ${h}`);
  svg.setAttribute("preserveAspectRatio", "none");
  svg.style.display = "block";
  svg.style.width = "100%";
  svg.style.height = "100%";

  const poly = document.createElementNS(svgNS, "polyline");
  poly.setAttribute("points", pts);
  poly.setAttribute("fill", "none");
  poly.setAttribute("stroke", color);
  poly.setAttribute("stroke-width", "1.5");
  poly.setAttribute("stroke-linejoin", "round");
  poly.setAttribute("stroke-linecap", "round");

  svg.appendChild(poly);
  container.replaceChildren(svg);
}

/* ── engine panel ── */
function renderEngine(e) {
  if (!e) {
    $("egSignals").textContent = "—";
    $("egIntents").textContent = "—";
    $("egFills").textContent = "—";
    $("egRejects").textContent = "—";
    setFlow("flowSignals", 0, 0);
    setFlow("flowApproved", 0, 0);
    setFlow("flowFilled", 0, 0);
    return;
  }
  $("egSignals").textContent = (Number(e.signal_rate) || 0).toFixed(1);
  $("egIntents").textContent = (Number(e.intent_rate) || 0).toFixed(1);
  $("egFills").textContent = (Number(e.fill_rate) || 0).toFixed(1);
  $("egRejects").textContent = (Number(e.reject_rate) || 0).toFixed(1);

  const signals = Number(e.signals_generated) || Number(e.intents) || 0;
  const intents = Number(e.intents) || 0;
  const fills = Number(e.fills) || 0;
  const rejected = Number(e.rejected) || 0;
  const approved = Math.max(0, intents - rejected);
  const maxV = Math.max(signals, intents, fills, 1);
  setFlow("flowSignals", signals, (signals / maxV) * 100);
  setFlow("flowApproved", approved, (approved / maxV) * 100);
  setFlow("flowFilled", fills, (fills / maxV) * 100);
}

function setFlow(id, val, pct) {
  $(id).textContent = fmt.num(val);
  $(id + "Bar").style.width = Math.max(2, Math.min(100, pct)) + "%";
}

/* ── positions table ── */
function renderPositions(s) {
  const p = (s && (s.portfolio || s.portfolios)) || {};
  const pos = p.positions || {};
  const entries = Object.entries(pos);
  const body = $("positionsBody");
  $("posCount").textContent = entries.length ? entries.length + " open" : "";
  body.replaceChildren();
  $("positionsEmpty").style.display = entries.length ? "none" : "block";

  entries.forEach(([inst, pp]) => {
    const qty = pp.quantity != null && Number.isFinite(Number(pp.quantity)) ? Number(pp.quantity) : null;
    const price = pp.current_price != null && Number.isFinite(Number(pp.current_price)) ? Number(pp.current_price) : null;
    const avgEntry = pp.avg_entry_price != null && Number.isFinite(Number(pp.avg_entry_price)) ? Number(pp.avg_entry_price) : null;
    const costBasis = pp.cost_basis != null && Number.isFinite(Number(pp.cost_basis)) ? Number(pp.cost_basis) : null;
    const side = String(pp.side || "?").toUpperCase();
    const isBuy = side === "BUY" || side === "LONG";

    let pnl = null;
    if (pp.unrealized_pl != null && Number.isFinite(Number(pp.unrealized_pl))) {
      pnl = Number(pp.unrealized_pl);
    } else if (avgEntry != null && price != null && qty != null) {
      pnl = (price - avgEntry) * Math.abs(qty) * (isBuy ? 1 : -1);
    } else if (costBasis != null && price != null && qty != null) {
      const marketVal = Math.abs(qty) * price;
      pnl = isBuy ? marketVal - Math.abs(costBasis) : Math.abs(costBasis) - marketVal;
    }

    const pnlPct = pnl != null && costBasis != null && costBasis !== 0 ? (pnl / Math.abs(costBasis)) * 100 : null;

    const tr = document.createElement("tr");
    tr.appendChild(el("td", null, inst));

    const tdSide = el("td", null, side);
    tdSide.style.color = isBuy ? "var(--green)" : "var(--red)";
    tr.appendChild(tdSide);

    tr.appendChild(el("td", null, qty != null ? fmt.num(qty) : "—"));
    tr.appendChild(el("td", null, avgEntry != null ? fmt.price(avgEntry) : "—"));
    tr.appendChild(el("td", null, price != null ? fmt.price(price) : "—"));
    tr.appendChild(el("td", null, costBasis != null ? fmt.money(costBasis) : "—"));

    let pnlText = "—";
    if (pnl != null) {
      pnlText = fmt.pnl(pnl) + (pnlPct != null ? ` (${fmt.pct(pnlPct)})` : "");
    }
    const tdPnl = el("td", null, pnlText);
    tdPnl.style.color = pnl == null ? "var(--muted)" : pnl >= 0 ? "var(--green)" : "var(--red)";
    tr.appendChild(tdPnl);

    body.appendChild(tr);
  });
}

/* ── strategies ── */
function renderStrategies(list) {
  const body = $("strategiesBody");
  const empty = $("strategiesEmpty");
  body.replaceChildren();
  const arr = Array.isArray(list) ? list : [];
  empty.style.display = arr.length ? "none" : "block";

  arr.forEach((st) => {
    const hasPnl = st.pnl != null && Number.isFinite(Number(st.pnl));
    const pnl = hasPnl ? Number(st.pnl) : null;
    const statusText = String(st.status || "UNKNOWN");

    const row = el("div", "strat-row");
    row.appendChild(el("span", "strat-name", st.id || st.strategy_id || "?"));
    row.appendChild(el("span", `badge ${safeToken(statusText)}`, statusText));

    const meta = el("span", "strat-meta");
    meta.appendChild(el("span", null, `${fmt.num(st.trades || 0)} trades`));
    if (st.sharpe != null && Number.isFinite(Number(st.sharpe))) {
      meta.appendChild(el("span", null, `Sharpe ${Number(st.sharpe).toFixed(2)}`));
    }
    if (st.win_rate != null && Number.isFinite(Number(st.win_rate))) {
      meta.appendChild(el("span", null, `Win ${Number(st.win_rate).toFixed(1)}%`));
    }
    row.appendChild(meta);

    const pnlEl = el("span", "strat-pnl", pnl != null ? fmt.pnl(pnl) : "—");
    pnlEl.style.color = pnl == null ? "var(--muted)" : pnl >= 0 ? "var(--green)" : "var(--red)";
    row.appendChild(pnlEl);

    body.appendChild(row);
  });
}

/* ── research ── */
function renderResearch(r) {
  if (!r) {
    $("resQ").textContent = "0";
    $("resW").textContent = "0";
    $("resF").textContent = "0";
    $("resRuns").textContent = "0";
    const best = $("resBest");
    best.textContent = "No qualified candidates yet.";
    best.className = "res-best muted";
    return;
  }
  $("resQ").textContent = fmt.num(r.qualified || 0);
  $("resW").textContent = fmt.num(r.watchlist || 0);
  $("resF").textContent = fmt.num(r.failed || 0);
  $("resRuns").textContent = fmt.num(r.runs_count || 0);
  const best = $("resBest");
  if (r.top_sharpe != null) {
    best.textContent = `Best: Sharpe ${Number(r.top_sharpe).toFixed(2)} — ${r.top_sharpe_strategy || "?"}`;
    best.className = "res-best";
  } else {
    best.textContent = "No qualified candidates yet.";
    best.className = "res-best muted";
  }
}

/* ── distribution (manifests by strategy) ── */
function renderDist(s) {
  const body = $("distBody");
  body.replaceChildren();
  const m = (s && s.manifests) || {};
  const byStrat = m.by_strategy || {};
  const entries = Object.entries(byStrat);
  if (!entries.length) {
    body.appendChild(el("div", "empty", "No activity distribution yet."));
    return;
  }
  const max = Math.max(...entries.map(([, v]) => Number(v) || 0), 1);
  entries.slice(0, 6).forEach(([k, v]) => {
    const numV = Number(v) || 0;
    const item = el("div", "dist-item");
    item.appendChild(el("span", "dist-key", k));
    const track = el("div", "dist-track");
    const fill = el("div", "dist-fill");
    fill.style.width = `${(numV / max) * 100}%`;
    track.appendChild(fill);
    item.appendChild(track);
    item.appendChild(el("span", "dist-val", fmt.num(numV)));
    body.appendChild(item);
  });
}

/* ── lifecycle ── */
function renderLifecycle(lc) {
  const body = $("lifecycleBody");
  body.replaceChildren();
  const entries = Object.entries(lc || {});
  if (!entries.length) {
    body.appendChild(el("div", "empty", "No lifecycle state."));
    return;
  }
  entries.forEach(([k, v]) => {
    const statusText = String(v || "UNKNOWN");
    const item = el("div", "lc-item");
    item.appendChild(el("span", "lc-key", k));
    item.appendChild(el("span", `badge ${safeToken(statusText)}`, statusText));
    body.appendChild(item);
  });
}

/* ── activity ── */
function renderActivity(s) {
  const body = $("activityBody");
  body.replaceChildren();
  const acts = (s && (s.recent_activity || (s.manifests && s.manifests.recent))) || [];
  if (!acts.length) {
    body.appendChild(el("div", "empty", "No recent activity."));
    return;
  }
  acts.slice(-12).reverse().forEach((a) => {
    const item = el("div", "act-item");
    item.appendChild(el("span", "act-dot"));
    item.appendChild(el("span", "act-action", a.action || ""));
    item.appendChild(el("span", "act-time", a.time || fmt.t(a.timestamp) || ""));
    body.appendChild(item);
  });
}

/* ── logs ── */
function renderLogs(s) {
  const body = $("logBody");
  body.replaceChildren();
  const logs = (s && (s.logs || s.recent_logs)) || [];
  if (!logs.length) {
    body.appendChild(el("div", "empty", "No log entries."));
    return;
  }
  logs.slice(-40).reverse().forEach((l) => {
    const sev = String(l.severity || "INFO").toUpperCase();
    const line = el("div", "log-line");
    line.appendChild(el("span", `log-sev ${safeToken(sev)}`, sev.slice(0, 4)));
    line.appendChild(el("span", "log-comp", l.component || ""));
    line.appendChild(el("span", "log-msg", l.message || ""));
    line.appendChild(el("span", "log-time", fmt.t(l.timestamp) || ""));
    body.appendChild(line);
  });
}

/* ── candlestick chart (canvas) ── */
function renderChart() {
  const canvas = $("chart");
  const ctx = canvas.getContext("2d");
  const bars = state.bars;
  const W = canvas.width, H = canvas.height;
  ctx.clearRect(0, 0, W, H);

  const css = getComputedStyle(document.documentElement);
  const upC = css.getPropertyValue("--green").trim() || "#22c55e";
  const dnC = css.getPropertyValue("--red").trim() || "#ef4444";
  const gridC = "rgba(255,255,255,0.05)";
  const txtC = css.getPropertyValue("--faint").trim() || "#4b5563";

  if (!bars || !bars.length) {
    ctx.fillStyle = txtC; ctx.font = "12px " + getComputedStyle(document.body).fontFamily;
    ctx.fillText("No bars — engine offline or symbol missing.", 14, 24);
    return;
  }
  const n = Math.min(bars.length, 120);
  const data = bars.slice(-n);
  const padL = 10, padR = 58, padT = 12, padB = 18;
  const cw = W - padL - padR, ch = H - padT - padB;
  let min = Infinity, max = -Infinity, maxVol = 0;
  data.forEach((b) => { min = Math.min(min, b.low, b.close); max = Math.max(max, b.high, b.close); maxVol = Math.max(maxVol, b.volume || 0); });
  const span = max - min || 1;
  const volH = 34;
  const X = (i) => padL + (n > 1 ? (i / (n - 1)) * cw : cw / 2);
  const Y = (v) => padT + (1 - (v - min) / span) * (ch - volH - 8);

  // grid + price axis
  ctx.strokeStyle = gridC; ctx.fillStyle = txtC; ctx.font = "9px monospace"; ctx.textAlign = "left";
  for (let g = 0; g <= 4; g++) {
    const y = padT + (g / 4) * (ch - volH - 8);
    ctx.beginPath(); ctx.moveTo(padL, y); ctx.lineTo(padL + cw, y); ctx.stroke();
    const price = max - (g / 4) * span;
    ctx.fillText(price.toFixed(price < 5 ? 4 : 2), padL + cw + 6, y + 3);
  }

  const bw = Math.max(2, (cw / n) * 0.6);
  data.forEach((b, i) => {
    const x = X(i);
    const up = b.close >= b.open;
    const col = up ? upC : dnC;
    ctx.strokeStyle = col; ctx.fillStyle = col;
    ctx.lineWidth = 1;
    // wick
    ctx.beginPath(); ctx.moveTo(x, Y(b.high)); ctx.lineTo(x, Y(b.low)); ctx.stroke();
    // body
    const yo = Y(b.open), yc = Y(b.close);
    ctx.fillRect(x - bw / 2, Math.min(yo, yc), bw, Math.max(1, Math.abs(yc - yo)));
    // volume
    const vh = (b.volume / (maxVol || 1)) * volH;
    ctx.globalAlpha = 0.35;
    ctx.fillRect(x - bw / 2, H - padB - vh, bw, vh);
    ctx.globalAlpha = 1;
  });
  // last price
  const last = data[data.length - 1].close;
  const yLast = Y(last);
  ctx.setLineDash([3, 3]); ctx.strokeStyle = "rgba(255,255,255,0.15)";
  ctx.beginPath(); ctx.moveTo(padL, yLast); ctx.lineTo(padL + cw, yLast); ctx.stroke();
  ctx.setLineDash([]);
  ctx.fillStyle = upC;
  ctx.fillText(last.toFixed(last < 5 ? 4 : 2) + "  " + activeSymbol, padL + cw - 150, yLast - 4);
}

/* ── symbol tabs ── */
function bindTabs() {
  $("symbolTabs").addEventListener("click", async (ev) => {
    const btn = ev.target.closest(".sym");
    if (!btn) return;
    activeSymbol = btn.dataset.sym;
    document.querySelectorAll(".sym").forEach((b) => b.classList.toggle("active", b === btn));
    await loadBars(activeSymbol);
  });
}

/* ── tweaks drawer ── */
function bindTweaks() {
  const panel = $("tweaksPanel");
  $("tweaksBtn").addEventListener("click", () => { panel.hidden = !panel.hidden; });
  $("tweaksClose").addEventListener("click", () => { panel.hidden = true; });

  const apply = () => {
    document.documentElement.dataset.density = $("density").value;
    document.documentElement.dataset.theme = $("themeSel").value;
    document.documentElement.dataset.motion = $("motionSel").value;
    try {
      localStorage.setItem("titan-tweaks", JSON.stringify({ density: $("density").value, theme: $("themeSel").value, motion: $("motionSel").value }));
    } catch (e) {}
    renderChart();
  };
  ["density", "themeSel", "motionSel"].forEach((id) => $(id).addEventListener("change", apply));

  try {
    const saved = JSON.parse(localStorage.getItem("titan-tweaks") || "{}");
    if (saved.density) $("density").value = saved.density;
    if (saved.theme) $("themeSel").value = saved.theme;
    if (saved.motion) $("motionSel").value = saved.motion;
  } catch (e) {}
  apply();
}

/* ── boot ── */
async function boot() {
  bindTabs();
  bindTweaks();
  document.querySelectorAll(".sym").forEach((b) => b.classList.toggle("active", b.dataset.sym === activeSymbol));
  await loadSnapshot();
  if (state.source === "live") {
    await loadBars(activeSymbol);
  }
  renderChart();
  setInterval(async () => {
    await loadSnapshot();
  }, 8000);
}

boot();
})();
