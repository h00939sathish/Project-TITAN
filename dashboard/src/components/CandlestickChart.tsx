import { useEffect, useRef, useState } from "react";
import { createChart, ColorType, CandlestickSeries, HistogramSeries } from "lightweight-charts";

export type BarData = {
  time: string;
  open: number;
  high: number;
  low: number;
  close: number;
  volume?: number;
};

type CandlestickChartProps = {
  bars: BarData[];
  symbol: string;
  onSymbolChange?: (sym: string) => void;
  symbols?: string[];
};

export function CandlestickChart({
  bars,
  symbol,
  onSymbolChange,
  symbols = ["SPY", "QQQ", "IWM", "EURUSD", "GBPUSD", "XAUUSD", "AAPL", "MSFT", "XLF", "XLK"],
}: CandlestickChartProps) {
  const chartContainerRef = useRef<HTMLDivElement>(null);
  const chartRef = useRef<any>(null);
  const candlestickSeriesRef = useRef<any>(null);
  const volumeSeriesRef = useRef<any>(null);

  const [hoverData, setHoverData] = useState<BarData | null>(null);

  useEffect(() => {
    if (!chartContainerRef.current) return;

    const chart = createChart(chartContainerRef.current, {
      layout: {
        background: { type: ColorType.Solid, color: "transparent" },
        textColor: "#9ca3af",
        fontSize: 11,
      },
      grid: {
        vertLines: { color: "rgba(255, 255, 255, 0.05)" },
        horzLines: { color: "rgba(255, 255, 255, 0.05)" },
      },
      width: chartContainerRef.current.clientWidth,
      height: 340,
      timeScale: {
        borderColor: "rgba(255, 255, 255, 0.1)",
        timeVisible: true,
        secondsVisible: false,
      },
      rightPriceScale: {
        borderColor: "rgba(255, 255, 255, 0.1)",
      },
      crosshair: {
        vertLine: { color: "#4f8cff", width: 1, style: 2 },
        horzLine: { color: "#4f8cff", width: 1, style: 2 },
      },
    });

    chartRef.current = chart;

    const candlestickSeries = chart.addSeries(CandlestickSeries, {
      upColor: "#22c55e",
      downColor: "#ef4444",
      borderVisible: false,
      wickUpColor: "#22c55e",
      wickDownColor: "#ef4444",
    });
    candlestickSeriesRef.current = candlestickSeries;

    const volumeSeries = chart.addSeries(HistogramSeries, {
      color: "rgba(79, 140, 255, 0.3)",
      priceFormat: { type: "volume" },
      priceScaleId: "",
    });
    volumeSeries.priceScale().applyOptions({
      scaleMargins: {
        top: 0.8,
        bottom: 0,
      },
    });
    volumeSeriesRef.current = volumeSeries;

    const handleResize = () => {
      if (chartContainerRef.current) {
        chart.applyOptions({ width: chartContainerRef.current.clientWidth });
      }
    };
    window.addEventListener("resize", handleResize);

    chart.subscribeCrosshairMove((param) => {
      if (param.time && param.seriesData.get(candlestickSeries)) {
        const data = param.seriesData.get(candlestickSeries) as any;
        setHoverData({
          time: String(param.time),
          open: data.open,
          high: data.high,
          low: data.low,
          close: data.close,
        });
      } else {
        setHoverData(null);
      }
    });

    return () => {
      window.removeEventListener("resize", handleResize);
      chart.remove();
    };
  }, []);

  useEffect(() => {
    if (!candlestickSeriesRef.current) return;
    if (!bars || !bars.length) {
      candlestickSeriesRef.current.setData([]);
      if (volumeSeriesRef.current) {
        volumeSeriesRef.current.setData([]);
      }
      return;
    }

    const timeMap = new Map<any, BarData>();
    bars.forEach((b) => {
      if (b.time !== undefined && b.time !== null && b.close) {
        timeMap.set(b.time, b);
      }
    });

    const sortedBars = Array.from(timeMap.values()).sort((a, b) => {
      const ta = typeof a.time === "number" ? a.time : Number(a.time) || a.time;
      const tb = typeof b.time === "number" ? b.time : Number(b.time) || b.time;
      if (typeof ta === "number" && typeof tb === "number") {
        return ta - tb;
      }
      return String(a.time).localeCompare(String(b.time));
    });

    const candleData = sortedBars.map((b) => ({
      time: typeof b.time === "string" && !isNaN(Number(b.time)) ? Number(b.time) : (b.time as any),
      open: b.open,
      high: b.high,
      low: b.low,
      close: b.close,
    }));

    const volumeData = sortedBars.map((b) => ({
      time: typeof b.time === "string" && !isNaN(Number(b.time)) ? Number(b.time) : (b.time as any),
      value: b.volume || 0,
      color: b.close >= b.open ? "rgba(34, 197, 94, 0.4)" : "rgba(239, 68, 68, 0.4)",
    }));

    try {
      candlestickSeriesRef.current.setData(candleData);
      if (volumeSeriesRef.current) {
        volumeSeriesRef.current.setData(volumeData);
      }
      chartRef.current?.timeScale().fitContent();
    } catch (err) {
      console.warn("Chart setData warning:", err);
    }
  }, [bars]);


  const latest = hoverData || (bars.length ? bars[bars.length - 1] : null);

  return (
    <div className="flex flex-col h-full">
      {/* Top Controls Header */}
      <div className="flex items-center justify-between px-3 py-2 border-b border-[var(--border-subtle)] bg-[rgba(255,255,255,0.02)]">
        <div className="flex items-center gap-3">
          <div className="flex items-center gap-2">
            <span className="text-xs font-semibold tracking-wide text-gray-300">
              TRADINGVIEW CHART
            </span>
            <select
              value={symbol}
              onChange={(e) => onSymbolChange?.(e.target.value)}
              className="bg-[rgba(255,255,255,0.06)] text-xs text-white px-2 py-1 rounded border border-[var(--border-subtle)] focus:outline-none font-semibold cursor-pointer"
            >
              {symbols.map((sym) => (
                <option key={sym} value={sym} className="bg-[#0f172a] text-white">
                  {sym}
                </option>
              ))}
            </select>
          </div>

          {latest && (
            <div className="hidden sm:flex items-center gap-3 text-[11px] font-mono">
              <span className="text-gray-400">
                O <span className="text-white">{latest.open?.toFixed(2)}</span>
              </span>
              <span className="text-gray-400">
                H <span className="text-emerald-400">{latest.high?.toFixed(2)}</span>
              </span>
              <span className="text-gray-400">
                L <span className="text-rose-400">{latest.low?.toFixed(2)}</span>
              </span>
              <span className="text-gray-400">
                C{" "}
                <span
                  className={
                    latest.close >= latest.open ? "text-emerald-400" : "text-rose-400"
                  }
                >
                  {latest.close?.toFixed(2)}
                </span>
              </span>
            </div>
          )}
        </div>

        <div className="flex items-center gap-2 text-[10px] text-gray-400">
          <span className="inline-block w-2 h-2 rounded-full bg-emerald-500 animate-pulse"></span>
          REALTIME SSE
        </div>
      </div>

      {/* Chart Canvas Container */}
      <div ref={chartContainerRef} className="w-full flex-1 min-h-[300px] relative" />
    </div>
  );
}
