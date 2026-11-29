import { useEffect, useState, useMemo } from "react";
import "./index.css";
import { CandlestickChart, BarData } from "./components/CandlestickChart";


/* ═══════════════════════════════════════════════
   TITAN — Paper Trading Dashboard
   ═══════════════════════════════════════════════ */


/* ── Types ── */
type PositionDetail = {
  side: string;
  quantity: number;
  avg_entry_price?: number | null;
  cost_basis: number;
  current_price: number;
  unrealized_pl?: number | null;
};
type Portfolio = { value: number; cash: number; realized_pnl: number | null; unrealized_pnl: number; exposure_pct: number; positions_count: number; positions: Record<string, PositionDetail> };
type Engine = { intents: number; fills: number; rejected: number; signal_rate: number; intent_rate: number; fill_rate: number; reject_rate: number; uptime_seconds: number; kill_switch: string };
type Strategy = { id: string; status: string; trades: number; sharpe: number | null; win_rate: number | null; pnl: number | null; contribution_pct: number | null };
type ManifestSummary = { total: number; recent: any[]; by_strategy: Record<string, number>; by_side: Record<string, number>; by_regime: Record<string, number> };
type Lifecycle = Record<string, string>;
type Research = { qualified: number; watchlist: number; failed: number; runs_count: number; top_sharpe: number | null; top_sharpe_strategy: string | null; last_qualification: string | null };
type LogEntry = { timestamp: string; severity: string; component: string; message: string };

/* ── Utils ── */
const fmt = {
  time: (ts: string) => ts.length > 19 ? ts.slice(11, 19) : ts,
  uptime: (s: number) => `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`,
  money: (n: number) => `${n >= 0 ? "" : "-"}` + Math.abs(n).toLocaleString("en-US"),
  pct: (n: number) => `${n >= 0 ? "+" : ""}${n.toFixed(1)}%`,
  rate: (n: number) => n > 0 ? `${n}/h` : "—",
  short: (n: number) => {
    const a = Math.abs(n);
    const sign = n < 0 ? "-" : "";
    if (a >= 1e6) return `${sign}${(a / 1e6).toFixed(1)}M`;
    if (a >= 1e3) return `${sign}${(a / 1e3).toFixed(1)}K`;
    return `${sign}${Number.isInteger(a) ? a : a.toFixed(2)}`;
  },
};

const STATUS_CLS: Record<string, string> = {
  ACTIVE: "text-[#4f8cff]", SUSPENDED: "text-[#ef4444]", DEGRADED: "text-[#f59e0b]",
  RETIRED: "text-[#6b7280]", SHADOW: "text-[#4f8cff]", CANDIDATE: "text-[#a855f7]",
  WATCH: "text-[#f97316]", QUALIFIED: "text-[#22c55e]", WATCHLIST: "text-[#f59e0b]", FAILED: "text-[#ef4444]",
};

function Badge({ s }: { s: string }) {
  return <span className={`inline-flex items-center px-1.5 py-[3px] rounded text-[10px] font-medium leading-none border ${STATUS_CLS[s] || "text-[#9ca3af]"} border-[rgba(255,255,255,0.1)]`}>{s}</span>;
}

function KillSwitchBadge({ state }: { state?: string | null }) {
  const norm = state ? String(state).toUpperCase() : "UNKNOWN";
  if (norm === "TRIGGERED" || norm === "HALTED") return <span className="inline-flex items-center gap-1.5 px-2 py-1 rounded text-xs font-semibold bg-[rgba(239,68,68,0.12)] text-[#ef4444] border border-red-500/20">⚠ HALTED</span>;
  if (norm === "ARMED") return <span className="inline-flex items-center gap-1.5 px-2 py-1 rounded text-xs font-semibold bg-[rgba(245,158,11,0.12)] text-[#f59e0b] border border-amber-500/20">⚠ ARMED</span>;
  if (norm === "RELEASED") return <span className="inline-flex items-center gap-1.5 px-2 py-1 rounded text-xs font-semibold bg-[rgba(34,197,94,0.12)] text-[#22c55e] border border-green-500/20">✓ SAFE</span>;
  return <span className="inline-flex items-center gap-1.5 px-2 py-1 rounded text-xs font-semibold bg-[rgba(245,158,11,0.12)] text-[#f59e0b] border border-amber-500/20">? UNKNOWN</span>;
}

/* ── Inline sparkline ── */
function MiniChart({ data, color, height = 40 }: { data: number[]; color: string; height?: number }) {
  if (data.length < 2) return null;
  const min = Math.min(...data); const max = Math.max(...data); const range = max - min || 1;
  const w = data.length * 6;
  const pts = data.map((v, i) => `${i * 6},${height - ((v - min) / range) * (height - 4) - 2}`).join(" ");
  const fill = data.map((v, i) => `${i * 6},${height - ((v - min) / range) * (height - 4) - 2}`).join(" ");
  return (
    <svg width={w} height={height} className="w-full" preserveAspectRatio="none" viewBox={`0 0 ${w} ${height}`}>
      <defs><linearGradient id="chartFill" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stopColor={color} stopOpacity={0.2} /><stop offset="100%" stopColor={color} stopOpacity={0} /></linearGradient></defs>
      <polygon points={`0,${height} ${fill} ${w},${height}`} fill="url(#chartFill)" />
      <polyline points={pts} fill="none" stroke={color} strokeWidth={1.5} strokeLinejoin="round" strokeLinecap="round" />
    </svg>
  );
}

/* ── SSE ── */
function useSSE(url: string) {
  const [d, setD] = useState<any>({});
  useEffect(() => {
    const es = new EventSource(url);
    const on = (k: string) => (e: MessageEvent) => { try { setD((p: any) => ({ ...p, [k]: JSON.parse(e.data) })); } catch {} };
    ["portfolio", "engine", "strategies", "manifests", "lifecycle", "research", "logs", "bars"].forEach(k => es.addEventListener(k, on(k)));
    es.onerror = () => { es.close(); };
    return () => es.close();
  }, [url]);
  return d as { portfolio: Portfolio | null; engine: Engine | null; strategies: Strategy[] | null; manifests: ManifestSummary | null; lifecycle: Lifecycle | null; research: Research | null; logs: LogEntry[] | null; bars: BarData[] | null };

}

/* ═══════════════════════════════════════════════
   Reusable
   ═══════════════════════════════════════════════ */

function Box({ title, children, className = "", action }: { title?: string; children: React.ReactNode; className?: string; action?: React.ReactNode }) {
  return (
    <div className={`card-bg border border-[var(--border-subtle)] rounded-lg ${className}`}>
      {title && (
        <div className="flex items-center justify-between px-3 py-2 border-b border-[var(--border-subtle)]">
          <span className="text-[11px] font-semibold uppercase tracking-wider text-[#9ca3af]">{title}</span>
          {action && <div className="text-[10px]">{action}</div>}
        </div>
      )}
      <div className="p-3">{children}</div>
    </div>
  );
}

function Stat({ label, value, cls = "" }: { label: string; value: string; cls?: string }) {
  return (
    <div>
      <div className={`text-lg font-semibold tabular leading-tight ${cls}`}>{value}</div>
      <div className="text-[10px] uppercase tracking-wider text-[#6b7280] mt-px">{label}</div>
    </div>
  );
}

function EmptyState({ icon, text }: { icon: string; text: string }) {
  return (
    <div className="flex flex-col items-center justify-center py-6 text-center">
      <span className="text-lg mb-2 opacity-40">{icon}</span>
      <div className="text-xs text-[#6b7280] max-w-[220px] leading-relaxed">{text}</div>
    </div>
  );
}

/* ═══════════════════════════════════════════════
   Header + PnL
   ═══════════════════════════════════════════════ */

function Header({ engine }: { engine: Engine | null }) {
  const ks = engine?.kill_switch ? String(engine.kill_switch).toUpperCase() : "UNKNOWN";
  const halted = ks === "TRIGGERED" || ks === "HALTED";
  const armed = ks === "ARMED";
  const live = Boolean(engine && ks === "RELEASED");
  return (
    <header className="surface border-b border-[var(--border-subtle)] px-4 py-2.5 flex items-center justify-between shrink-0">
      <div className="flex items-center gap-3">
        <div className="w-7 h-7 rounded bg-[rgba(79,140,255,0.12)] border border-[rgba(79,140,255,0.2)] flex items-center justify-center text-[#4f8cff] font-bold text-xs">T</div>
        <span className="text-sm font-semibold text-[#e8e8ee]">TITAN</span>
        <span className="chip text-[10px] font-medium uppercase tracking-wider text-[#4f8cff] bg-[rgba(79,140,255,0.12)] border border-[rgba(79,140,255,0.2)] rounded px-1.5 py-0.5">Paper Trading</span>
        <nav className="hidden md:flex items-center gap-1 ml-4">
          <button className="px-2 py-1 rounded text-[11px] text-[#6b7280] hover:text-[#9ca3af] hover:bg-[var(--bg-hover)] transition-colors">Settings</button>
          <button className="px-2 py-1 rounded text-[11px] text-[#6b7280] hover:text-[#9ca3af] hover:bg-[var(--bg-hover)] transition-colors">History</button>
        </nav>
      </div>
      <div className="flex items-center gap-3 text-xs">
        <span className={`inline-block w-2 h-2 rounded-full ${live ? "bg-[#22c55e] shadow-[0_0_6px_rgba(34,197,94,0.5)]" : halted ? "bg-[#ef4444]" : engine ? "bg-[#f59e0b]" : "bg-[#4b5563]"}`} />
        <span className="font-medium text-[#e8e8ee]">{live ? "Live" : halted ? "Halted" : armed ? "Armed" : engine ? "UNKNOWN" : "Offline"}</span>
        {engine && <span className="text-[#6b7280] font-mono">{fmt.uptime(engine.uptime_seconds)}</span>}
      </div>
    </header>
  );
}

function PnLStrip({ p, equityHistory }: { p: Portfolio | null; equityHistory: number[] }) {
  if (!p) return null;
  const total = p.realized_pnl != null ? p.realized_pnl + p.unrealized_pnl : null;

  return (
    <div className="elevated border-b border-[var(--border-subtle)]">
      <div className="flex items-stretch">
        <div className="flex-1 grid grid-cols-5 gap-0 divide-x divide-[var(--border-subtle)]">
          <div className="px-4 py-2.5 flex flex-col justify-center">
            <div className="text-[10px] uppercase tracking-wider text-[#6b7280]">Today's Value</div>
            <div className="text-xl font-bold tabular tracking-tight mt-0.5 text-[#e8e8ee]">${fmt.short(p.value)}</div>
          </div>
          <div className="px-4 py-2.5 flex flex-col justify-center">
            <div className="text-[10px] uppercase tracking-wider text-[#6b7280]">Today's PnL</div>
            {total != null ? (
              <div className={`text-lg font-semibold tabular mt-0.5 ${total >= 0 ? "text-[#22c55e]" : "text-[#ef4444]"}`}>
                {total >= 0 ? "+" : "-"}${fmt.short(Math.abs(total))}
              </div>
            ) : (
              <div className="text-lg font-semibold tabular mt-0.5 text-[#9ca3af]" title="Realized PnL unavailable">—</div>
            )}
          </div>
          <div className="px-4 py-2.5 flex flex-col justify-center">
            <div className="text-[10px] uppercase tracking-wider text-[#6b7280]">Open PnL</div>
            <div className={`text-lg font-semibold tabular mt-0.5 ${p.unrealized_pnl >= 0 ? "text-[#22c55e]" : "text-[#ef4444]"}`}>
              {p.unrealized_pnl >= 0 ? "+" : "-"}${fmt.short(Math.abs(p.unrealized_pnl))}
            </div>
          </div>
          <div className="px-4 py-2.5 flex flex-col justify-center">
            <div className="text-[10px] uppercase tracking-wider text-[#6b7280]">Exposure</div>
            <div className="text-lg font-semibold tabular mt-0.5 text-[#4f8cff]">{p.exposure_pct}%</div>
          </div>
          <div className="px-4 py-2.5 flex flex-col justify-center">
            <div className="text-[10px] uppercase tracking-wider text-[#6b7280]">Positions</div>
            <div className="text-lg font-semibold tabular mt-0.5 text-[#e8e8ee]">{p.positions_count}</div>
          </div>
        </div>
        <div className="w-36 shrink-0 border-l border-[var(--border-subtle)] p-2 flex items-center">
          <MiniChart data={equityHistory} color="#4f8cff" height={36} />
        </div>
      </div>
    </div>
  );
}

/* ═══════════════════════════════════════════════
   Portfolio
   ═══════════════════════════════════════════════ */

const POSITION_PALETTE = ["#4f8cff", "#22c55e", "#f59e0b", "#ef4444", "#a855f7"];

function PortfolioCard({ d }: { d: Portfolio }) {
  const entries = Object.entries(d.positions);
  const pieData = useMemo(() => {
    const total = entries.reduce((s, [, p]) => s + Math.abs(p.quantity * p.current_price), 0) || 1;
    return entries.map(([k, p], idx) => ({
      name: k,
      pct: (Math.abs(p.quantity * p.current_price) / total) * 100,
      color: POSITION_PALETTE[idx % POSITION_PALETTE.length],
    }));
  }, [d.positions]);

  return (
    <Box title="Portfolio — Details">
      <div className="grid grid-cols-2 gap-2 mb-3">
        <Stat label="Available Cash" value={`$${fmt.short(d.cash)}`} />
        <Stat label="Exposure" value={`${d.exposure_pct}%`} cls="text-[#4f8cff]" />
      </div>
      {entries.length > 0 ? (
        <>
          {/* Inline donut */}
          {entries.length > 0 && (
            <div className="flex items-center gap-3 border-t border-[var(--border-subtle)] pt-3 mb-1">
              <svg width={56} height={56} viewBox="0 0 56 56" className="shrink-0">
                {pieData.reduce((acc: any[], item, i) => {
                  const totalPct = pieData.slice(0, i).reduce((s, x) => s + x.pct, 0);
                  const r = 22; const cx = 28; const cy = 28;
                  const a1 = (totalPct / 100) * 360; const a2 = ((totalPct + item.pct) / 100) * 360;
                  const x1 = cx + r * Math.cos((a1 - 90) * Math.PI / 180);
                  const y1 = cy + r * Math.sin((a1 - 90) * Math.PI / 180);
                  const x2 = cx + r * Math.cos((a2 - 90) * Math.PI / 180);
                  const y2 = cy + r * Math.sin((a2 - 90) * Math.PI / 180);
                  const large = item.pct > 50 ? 1 : 0;
                  acc.push(<path key={i} d={`M${cx},${cy} L${x1},${y1} A${r},${r} 0 ${large},1 ${x2},${y2} Z`} fill={item.color} opacity={0.8} />);
                  return acc;
                }, [])}
                <circle cx={28} cy={28} r={14} fill="#0d0d14" />
              </svg>
              <div className="space-y-0.5 text-[11px] flex-1 min-w-0">
                {pieData.slice(0, 4).map((item, i) => (
                  <div key={i} className="flex items-center gap-2">
                    <span className="w-2 h-2 rounded-full shrink-0" style={{ background: item.color }} />
                    <span className="font-mono truncate text-[#9ca3af]">{item.name}</span>
                    <span className="font-mono ml-auto text-[#e8e8ee]/80">{item.pct.toFixed(1)}%</span>
                  </div>
                ))}
              </div>
            </div>
          )}
          <div className="border-t border-[var(--border-subtle)] pt-2">
            <div className="text-[10px] uppercase tracking-wider text-[#6b7280] mb-1.5">Open Positions</div>
            <div className="space-y-1 max-h-28 overflow-y-auto">
              {entries.map(([inst, pos]) => {
                const entryStr = pos.avg_entry_price != null ? `$${pos.avg_entry_price.toFixed(Math.abs(pos.avg_entry_price) < 5 ? 4 : 2)}` : "—";
                const markStr = pos.current_price != null ? `$${pos.current_price.toFixed(Math.abs(pos.current_price) < 5 ? 4 : 2)}` : "—";
                const basisStr = pos.cost_basis != null ? `$${fmt.money(pos.cost_basis)}` : "—";
                const isBuy = pos.side === "BUY" || pos.side === "LONG";
                return (
                  <div key={inst} className="flex items-center justify-between gap-2 py-1 text-xs border-b border-[var(--border-subtle)] last:border-0">
                    <div className="flex items-center gap-2 min-w-0">
                      <span className={`w-1.5 h-1.5 rounded-full shrink-0 ${isBuy ? "bg-[#22c55e]" : "bg-[#ef4444]"}`} />
                      <span className="font-mono truncate text-[#e8e8ee]/80">{inst}</span>
                    </div>
                    <span className="font-mono text-[11px] text-[#9ca3af] text-right shrink-0">
                      {pos.quantity} · Entry {entryStr} · Mark {markStr} · Basis {basisStr}
                    </span>
                  </div>
                );
              })}
            </div>
          </div>
        </>
      ) : (
        <EmptyState icon="💼" text="No open positions — fund the account to begin paper trading." />
      )}
    </Box>
  );
}

/* ═══════════════════════════════════════════════
   Engine
   ═══════════════════════════════════════════════ */

function EngineCard({ d }: { d: Engine }) {
  return (
    <Box title="Engine Status">
      <div className="grid grid-cols-2 gap-2 mb-3">
        <Stat label="Signal Rate" value={fmt.rate(d.signal_rate)} cls="text-[#4f8cff]" />
        <Stat label="Intent Rate" value={fmt.rate(d.intent_rate)} cls="text-[#4f8cff]" />
        <Stat label="Fill Rate" value={fmt.rate(d.fill_rate)} cls="text-[#22c55e]" />
        <Stat label="Reject Rate" value={fmt.rate(d.reject_rate)} cls="text-[#ef4444]" />
      </div>
      <div className="flex items-center justify-between pt-2 border-t border-[var(--border-subtle)]">
        <span className="text-xs text-[#6b7280]">Kill Switch</span>
        <KillSwitchBadge state={d.kill_switch} />
      </div>
    </Box>
  );
}

/* ═══════════════════════════════════════════════
   Flow
   ═══════════════════════════════════════════════ */

function FlowCard({ e }: { e: Engine }) {
  const items = [
    { label: "Signals", v: e.intents + e.rejected, c: "bg-[#4f8cff]" },
    { label: "Intents", v: e.intents, c: "bg-[#60a5fa]" },
    { label: "Risk Approved", v: Math.max(0, e.intents - e.rejected), c: "bg-[#22c55e]" },
    { label: "Orders Filled", v: e.fills, c: "bg-[#4ade80]" },
  ];
  const maxV = Math.max(...items.map(x => x.v), 1);
  const hasData = items.some(x => x.v > 0);

  if (!hasData) {
    return <Box title="Order Flow"><EmptyState icon="📊" text="No activity yet — flow bars populate once the engine processes signals." /></Box>;
  }

  return (
    <Box title="Order Flow">
      <div className="space-y-3">
        {items.map((x, i) => {
          const pct = (x.v / maxV) * 100;
          return (
            <div key={i}>
              <div className="flex justify-between text-xs mb-1">
                <span className="text-[#9ca3af]">{x.label}</span>
                <span className="font-mono text-[#e8e8ee]/80">{x.v}</span>
              </div>
              <div className="h-2 bg-[rgba(255,255,255,0.04)] rounded-sm overflow-hidden">
                <div className={`h-full rounded-sm ${x.c}/60`} style={{ width: `${pct}%` }} />
              </div>
            </div>
          );
        })}
      </div>
    </Box>
  );
}

/* ═══════════════════════════════════════════════
   Strategies
   ═══════════════════════════════════════════════ */

function StrategiesCard({ d, qualifiedCount }: { d: Strategy[] | null; qualifiedCount: number }) {
  const maxPnL = useMemo(() => d ? Math.max(...d.filter(s => s.pnl != null).map(s => Math.abs(s.pnl!)), 1) : 1, [d]);

  return (
    <Box title={d ? `Strategies — ${d.length} deployed` : "Strategies"} action={d && d.length > 0 ? <button className="text-[#4f8cff] hover:underline font-medium cursor-pointer">Manage →</button> : undefined}>
      {!d ? (
        <EmptyState icon="⏳" text="Waiting for strategy data from the engine…" />
      ) : d.length === 0 ? (
        <div className="py-2">
          <EmptyState icon="🧩" text="No strategies deployed. Connect a strategy in Settings to begin." />
          {qualifiedCount > 0 && (
            <div className="mt-2 text-center text-xs text-[#9ca3af] bg-[rgba(79,140,255,0.08)] rounded-lg px-3 py-2 border border-[rgba(79,140,255,0.2)]">
              ↑ {qualifiedCount} qualified strateg{qualifiedCount === 1 ? "y" : "ies"} from Research awaiting deployment
            </div>
          )}
        </div>
      ) : (
        <div>
          {d.map((s, i) => {
            const barPct = s.pnl != null ? Math.abs(s.pnl) / maxPnL * 100 : 0;
            return (
              <div key={s.id} className={`py-2.5 ${i < d.length - 1 ? "border-b border-[var(--border-subtle)]" : ""} hover:bg-[var(--bg-hover)] -mx-3 px-3 transition-colors`}>
                <div className="flex items-center justify-between mb-1.5">
                  <div className="flex items-center gap-2.5 min-w-0 flex-1">
                    <span className="font-mono text-sm font-medium text-[#e8e8ee]/90">{s.id}</span>
                    <Badge s={s.status} />
                  </div>
                  {s.pnl != null && (
                    <span className={`font-mono tabular text-sm font-semibold ${s.pnl >= 0 ? "text-[#22c55e]" : "text-[#ef4444]"}`}>
                      {s.pnl >= 0 ? "+" : ""}${fmt.money(s.pnl)}
                    </span>
                  )}
                </div>
                <div className="flex items-center gap-4 text-[11px]">
                  <span className="text-[#6b7280]">{s.trades} trades</span>
                  {s.sharpe != null && <span className="text-[#6b7280]">Sharpe <span className="text-[#9ca3af]">{s.sharpe.toFixed(2)}</span></span>}
                  {s.win_rate != null && <span className="text-[#6b7280]">Win <span className="text-[#9ca3af]">{s.win_rate.toFixed(1)}%</span></span>}
                  {s.contribution_pct != null && <span className="text-[#6b7280]">Contrib <span className="text-[#9ca3af]">{fmt.pct(s.contribution_pct)}</span></span>}
                  <div className="flex-1 max-w-[120px] ml-auto">
                    <div className="h-1.5 bg-[rgba(255,255,255,0.04)] rounded-full overflow-hidden">
                      <div className={`h-full rounded-full ${s.pnl != null && s.pnl >= 0 ? "bg-[#22c55e]/50" : "bg-[#ef4444]/50"}`} style={{ width: `${barPct}%` }} />
                    </div>
                  </div>
                </div>
              </div>
            );
          })}
        </div>
      )}
    </Box>
  );
}

/* ═══════════════════════════════════════════════
   Lifecycle
   ═══════════════════════════════════════════════ */

function LifecycleCard({ d }: { d: Lifecycle | null }) {
  if (!d) return null;
  const entries = Object.entries(d);
  if (!entries.length) return null;
  return (
    <Box title="Lifecycle">
      <div className="space-y-1">
        {entries.map(([sid, st]) => (
          <div key={sid} className="flex items-center justify-between py-1.5 text-xs border-b border-[var(--border-subtle)] last:border-0">
            <span className="font-mono truncate mr-2 text-[#9ca3af]">{sid}</span>
            <Badge s={st} />
          </div>
        ))}
      </div>
    </Box>
  );
}

/* ═══════════════════════════════════════════════
   Research
   ═══════════════════════════════════════════════ */

function ResearchCard({ d }: { d: Research | null }) {
  return (
    <Box title="Research">
      {!d ? (
        <EmptyState icon="🔬" text="No research data yet — run backtests to populate." />
      ) : (
        <>
          <div className="grid grid-cols-3 gap-2 text-center mb-3">
            <div className="bg-[rgba(34,197,94,0.08)] border border-green-500/10 rounded-lg p-2.5">
              <div className="text-xl font-bold tabular text-[#22c55e]">{d.qualified}</div>
              <div className="text-[10px] uppercase tracking-wider text-[#6b7280] mt-0.5">Qualified</div>
            </div>
            <div className="bg-[rgba(245,158,11,0.08)] border border-amber-500/10 rounded-lg p-2.5">
              <div className="text-xl font-bold tabular text-[#f59e0b]">{d.watchlist}</div>
              <div className="text-[10px] uppercase tracking-wider text-[#6b7280] mt-0.5">Watchlist</div>
            </div>
            <div className="bg-[rgba(239,68,68,0.08)] border border-red-500/10 rounded-lg p-2.5">
              <div className="text-xl font-bold tabular text-[#ef4444]">{d.failed}</div>
              <div className="text-[10px] uppercase tracking-wider text-[#6b7280] mt-0.5">Failed</div>
            </div>
          </div>
          {d.top_sharpe != null && (
            <div className="text-[11px] text-[#9ca3af] text-center border-t border-[var(--border-subtle)] pt-2">
              Best: Sharpe {d.top_sharpe.toFixed(2)}{d.top_sharpe_strategy ? ` — ${d.top_sharpe_strategy}` : ""}
            </div>
          )}
          {d.top_sharpe == null && d.runs_count > 0 && (
            <div className="text-[11px] text-[#6b7280] text-center border-t border-[var(--border-subtle)] pt-2">
              {d.runs_count} run{d.runs_count === 1 ? "" : "s"} — no qualified candidates yet
            </div>
          )}
        </>
      )}
    </Box>
  );
}

/* ═══════════════════════════════════════════════
   Manifests
   ═══════════════════════════════════════════════ */

function ManifestsCard({ d }: { d: ManifestSummary }) {
  return (
    <Box title="Manifests">
      <div className="flex items-baseline gap-2 mb-3">
        <span className="text-xl font-bold tabular text-[#e8e8ee]/90">{d.total}</span>
        <span className="text-[10px] uppercase tracking-wider text-[#6b7280]">total activities</span>
      </div>
      <div className="space-y-1.5 text-xs">
        {[
          { label: "By Strategy", v: Object.keys(d.by_strategy).length },
          { label: "By Side", v: Object.keys(d.by_side).length },
          { label: "By Regime", v: Object.keys(d.by_regime).length },
        ].map((item) => (
          <div key={item.label} className="flex items-center gap-2">
            <div className="w-1.5 h-1.5 rounded-full bg-[#4f8cff]/40" />
            <span className="text-[#9ca3af]">{item.label}</span>
            <span className="font-mono text-[#e8e8ee]/70 ml-auto">{item.v}</span>
          </div>
        ))}
      </div>
      {d.recent.length > 0 ? (
        <div className="border-t border-[var(--border-subtle)] mt-3 pt-2.5">
          <div className="text-[10px] uppercase tracking-wider text-[#6b7280] mb-1.5">Recent Activity</div>
          <div className="space-y-1 max-h-24 overflow-y-auto">
            {d.recent.slice(0, 5).map((item: any, idx: number) => (
              <div key={idx} className="flex items-center gap-2 text-[11px]">
                <div className="w-1 h-1 rounded-full bg-[#22c55e]/40 shrink-0" />
                <span className="font-mono text-[#9ca3af] truncate">{item.action}</span>
                <span className="text-[#4b5563] ml-auto shrink-0">{item.timestamp}</span>
              </div>
            ))}
          </div>
        </div>
      ) : (
        <div className="border-t border-[var(--border-subtle)] mt-3 pt-2.5">
          <div className="text-xs text-[#6b7280] italic text-center py-2">No recent activity</div>
        </div>
      )}
    </Box>
  );
}

/* ═══════════════════════════════════════════════
   Timeline
   ═══════════════════════════════════════════════ */

function TimelineCard({ m }: { m: ManifestSummary }) {
  if (!m.recent.length) return null;
  return (
    <Box title="Timeline">
      <div className="space-y-0.5 max-h-64 overflow-y-auto">
        {m.recent.slice(0, 15).map((item: any, idx: number) => (
          <div key={idx} className="flex items-center gap-2.5 py-1.5 text-xs border-l-2 border-[var(--border-subtle)] pl-3 hover:border-[#4f8cff]/50 transition-colors">
            <div className="w-1.5 h-1.5 rounded-full bg-[#4f8cff]/30 shrink-0" />
            <span className="font-mono text-[#9ca3af] truncate">{item.action}</span>
            <span className="text-[#4b5563] ml-auto shrink-0">{item.timestamp}</span>
          </div>
        ))}
      </div>
    </Box>
  );
}

/* ═══════════════════════════════════════════════
   Logs
   ═══════════════════════════════════════════════ */

function LogsCard({ logs }: { logs: LogEntry[] | null }) {
  const sev: Record<string, string> = { ERROR: "bg-[#ef4444]", WARNING: "bg-[#f59e0b]", INFO: "bg-[#22c55e]" };
  return (
    <Box title="Logs" action={logs && logs.length > 0 ? <button className="text-[#4f8cff] hover:underline font-medium cursor-pointer">View all →</button> : undefined}>
      {!logs ? (
        <EmptyState icon="📝" text="No log entries yet — logs appear once the engine starts processing." />
      ) : logs.length === 0 ? (
        <div className="text-xs text-[#6b7280] italic text-center py-4">No recent log entries</div>
      ) : (
        <div className="max-h-48 overflow-y-auto space-y-0.5">
          {logs.slice(0, 25).map((log, idx) => (
            <div key={idx} className="flex items-center gap-2 px-2 py-1 text-[11px] hover:bg-[var(--bg-hover)] rounded transition-colors">
              <span className={`w-1.5 h-1.5 rounded-full shrink-0 ${sev[log.severity] || "bg-[#6b7280]"}`} />
              <span className="font-mono text-[10px] text-[#6b7280] w-9 shrink-0">{log.severity.slice(0, 4)}</span>
              <span className="font-mono text-[#4b5563] shrink-0">{log.component}</span>
              <span className="text-[#9ca3af] truncate">{log.message}</span>
              <span className="text-[#4b5563] ml-auto shrink-0">{fmt.time(log.timestamp)}</span>
            </div>
          ))}
        </div>
      )}
    </Box>
  );
}

/* ═══════════════════════════════════════════════
   App
   ═══════════════════════════════════════════════ */

function Loading() {
  return (
    <div className="flex-1 flex items-center justify-center">
      <div className="text-center">
        <div className="w-10 h-10 mx-auto mb-4 rounded-xl bg-[rgba(79,140,255,0.1)] border border-[rgba(79,140,255,0.2)] flex items-center justify-center text-[#4f8cff] font-bold">T</div>
        <div className="text-sm text-[#9ca3af]">Connecting to engine…</div>
        <div className="text-xs text-[#6b7280] mt-1.5">Ensure paper_session.py is running</div>
      </div>
    </div>
  );
}

export default function App() {
  const d = useSSE("/api/events");
  const hasData = d.portfolio || d.engine || d.strategies || d.manifests;
  const qualifiedCount = d.research?.qualified ?? 0;

  const [selectedSymbol, setSelectedSymbol] = useState("SPY");
  const [bars, setBars] = useState<BarData[]>([]);
  const [equityHistory, setEquityHistory] = useState<number[]>([]);

  useEffect(() => {
    if (d.portfolio?.value != null && Number.isFinite(d.portfolio.value)) {
      const val = d.portfolio.value;
      setEquityHistory((prev) => [...prev.slice(-59), val]);
    }
  }, [d.portfolio?.value]);

  useEffect(() => {
    fetch(`/api/bars/${encodeURIComponent(selectedSymbol)}`)
      .then((res) => (res.ok ? res.json() : []))
      .then((data) => {
        setBars(Array.isArray(data) ? data : []);
      })
      .catch(() => {
        setBars([]);
      });
  }, [selectedSymbol]);

  useEffect(() => {
    if (d.bars && Array.isArray(d.bars) && selectedSymbol === "SPY") {
      setBars(d.bars);
    }
  }, [d.bars, selectedSymbol]);

  return (
    <div className="min-h-screen bg-[var(--bg-deep)] flex flex-col">
      <Header engine={d.engine} />
      <PnLStrip p={d.portfolio} equityHistory={equityHistory} />

      {!hasData ? <Loading /> : (
        <main className="flex-1 p-4 grid grid-cols-1 md:grid-cols-2 lg:grid-cols-4 gap-3 auto-rows-min max-w-screen-2xl mx-auto w-full">
          <div className="col-span-1 md:col-span-2 lg:col-span-4 card-bg border border-[var(--border-subtle)] rounded-lg overflow-hidden">
            <CandlestickChart
              bars={bars}
              symbol={selectedSymbol}
              onSymbolChange={setSelectedSymbol}
            />
          </div>

          {d.portfolio && <PortfolioCard d={d.portfolio} />}
          {d.engine && <EngineCard d={d.engine} />}
          {d.engine && <FlowCard e={d.engine} />}
          {d.lifecycle && <LifecycleCard d={d.lifecycle} />}

          {d.research && <ResearchCard d={d.research} />}
          {d.manifests && <ManifestsCard d={d.manifests} />}

          <div className="col-span-1 md:col-span-2 lg:col-span-4">
            <StrategiesCard d={d.strategies} qualifiedCount={qualifiedCount} />
          </div>

          <div className="col-span-1 md:col-span-2">{d.manifests && <TimelineCard m={d.manifests} />}</div>
          <div className="col-span-1 md:col-span-2"><LogsCard logs={d.logs} /></div>
        </main>
      )}
    </div>
  );
}
