import React, {useCallback, useEffect, useMemo, useState} from "react";
import {TrendingUp, TrendingDown, RefreshCw, ShieldCheck, AlertCircle, ArrowUpRight, ArrowDownRight} from "lucide-react";
import {OwnerErrorNotice} from "./OwnerErrorNotice";
import {operatorRequestError} from "./http";

export interface ClosedTrade {
  ticket: number;
  position_id: number;
  symbol: string;
  side: "BUY" | "SELL" | string;
  volume: number;
  price_open: number;
  price_close: number;
  open_time_ms: number;
  close_time_ms: number;
  profit: number;
  net_profit: number | null;
  fee?: number;
  entry_cost_allocation?: number;
  commission?: number;
  swap?: number;
  comment?: string;
}

interface MinuteTradePoint {
  minute_epoch: number;
  minute_utc: string | null;
  trades_in_minute: number;
  cumulative_trades: number;
  minute_net_pnl: number;
  cumulative_pnl: number;
  balance: number;
  observed_balance: number | null;
  observed_equity: number | null;
}

interface EquityHistoryResponse {
  source: string;
  generated_at: string;
  trades: ClosedTrade[];
  trade_history?: {state: string; reason?: string|null};
  bind_baseline?: number | null;
  minute_trade_points?: MinuteTradePoint[];
  minute_history_state?: string;
  count_points: number;
  count_trades: number;
}

function fmtMoney(val: number | null | undefined, currency = "USC"): string {
  if (val === null || val === undefined || isNaN(val)) return "—";
  return `${val.toLocaleString("en-US", {minimumFractionDigits: 1, maximumFractionDigits: 2})} ${currency}`;
}

function fmtDate(isoOrMs: string | number): string {
  if (!isoOrMs) return "—";
  try {
    const d = typeof isoOrMs === "number" ? new Date(isoOrMs) : new Date(isoOrMs);
    if (isNaN(d.getTime())) return "—";
    return `${d.getDate().toString().padStart(2, "0")}/${(d.getMonth() + 1).toString().padStart(2, "0")} ${d.toLocaleTimeString("vi-VN", {hour: "2-digit", minute: "2-digit", hour12: false})}`;
  } catch {
    return "—";
  }
}

export function EquityCurveAndTrades({
  currency = "USC",
  baseV0,
  currentBalance,
  currentEquity,
  onRefreshParent,
}: {
  currency?: string;
  baseV0?: number | null;
  currentBalance?: number | null;
  currentEquity?: number | null;
  onRefreshParent?: () => void;
}) {
  const [data, setData] = useState<EquityHistoryResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<Error|string>("");
  const [hoverMinuteIdx, setHoverMinuteIdx] = useState<number | null>(null);

  const fetchData = useCallback(async () => {
    setLoading(true);
    setError("");
    try {
      const res = await fetch("/api/equity-history", {
        cache: "no-store",
        credentials: "same-origin",
        signal: AbortSignal.timeout(6000),
      });
      if (!res.ok) throw operatorRequestError(await res.json().catch(() => null), res.status);
      const json: EquityHistoryResponse = await res.json();
      setData(json);
    } catch (error) {
      setError(error instanceof Error ? error : "TRADE_HISTORY_UNAVAILABLE");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void fetchData();
    const timer = setInterval(() => void fetchData(), 12000);
    return () => clearInterval(timer);
  }, [fetchData]);

  // Trades
  const historyAvailable = !error && data?.trade_history?.state === "AVAILABLE";
  const historyPartial = !error && data?.trade_history?.state === "PARTIAL";
  const trades = useMemo(() => historyAvailable || historyPartial ? data?.trades || [] : [], [data?.trades, historyAvailable, historyPartial]);

  // Metrics summary
  const summary = useMemo(() => {
    const totalTrades = trades.length;
    const winTrades = trades.filter((t) => (t.net_profit ?? 0) > 0).length;
    const lossTrades = trades.filter((t) => (t.net_profit ?? 0) < 0).length;
    const winRate = totalTrades > 0 ? (winTrades / totalTrades) * 100 : 0;
    const netProfit = trades.reduce((acc, t) => acc + (t.net_profit || 0), 0);
    const liveBal = currentBalance ?? null;
    const liveEq = currentEquity ?? null;
    return {
      completeNet: historyAvailable && trades.every(t => typeof t.net_profit === "number" && Number.isFinite(t.net_profit)),
      totalTrades,
      winTrades,
      lossTrades,
      winRate,
      netProfit,
      liveBal,
      liveEq,
    };
  }, [trades, currentBalance, currentEquity, historyAvailable]);

  // Auto-scaling dimensions for SVG
  const svgWidth = 820;
  const svgHeight = 220;
  const padL = 68;
  const padR = 24;
  const padT = 18;
  const padB = 34;

  const minutePoints = useMemo(() => data?.minute_trade_points ?? [], [data?.minute_trade_points]);
  const minuteChart = useMemo(() => {
    if (minutePoints.length === 0) return null;
    const maxTrades = Math.max(1, ...minutePoints.map(p => p.cumulative_trades));
    const balances = minutePoints.map(p => p.balance);
    let minB = Math.min(...balances);
    let maxB = Math.max(...balances);
    if (minB === maxB) { minB -= 50; maxB += 50; }
    const padBal = (maxB - minB) * 0.1;
    minB -= padBal;
    maxB += padBal;

    const toX = (trades: number) => padL + (trades / maxTrades) * (svgWidth - padL - padR);
    const toY = (bal: number) => padT + (1 - (bal - minB) / (maxB - minB)) * (svgHeight - padT - padB);

    const coords = minutePoints.map(p => ({
      x: toX(p.cumulative_trades),
      y: toY(p.balance),
      p,
    }));

    const path = coords.map((c, i) => `${i === 0 ? "M" : "L"}${c.x.toFixed(1)} ${c.y.toFixed(1)}`).join(" ");
    const yTicks = [minB, minB + (maxB - minB) * 0.33, minB + (maxB - minB) * 0.66, maxB];

    return { coords, path, minB, maxB, maxTrades, yTicks };
  }, [minutePoints]);

  const activeMinuteHover = hoverMinuteIdx !== null && minuteChart?.coords[hoverMinuteIdx] ? minuteChart.coords[hoverMinuteIdx] : null;

  return (
    <div className="lc-equity-container">
      {error&&<OwnerErrorNotice error={error} fallback="Không tải được lịch sử giao dịch."/>}
      {!error&&data?.trade_history?.reason&&data.trade_history.state!=="AVAILABLE"&&
        <OwnerErrorNotice error={data.trade_history.reason} fallback="Lịch sử giao dịch chưa đủ dữ liệu đã xác minh."/>}
      {/* 1. Header Metrics Strip */}
      <div className="lc-equity-strip">
        <div className="lc-equity-stat-card">
          <small>CURRENT EQUITY</small>
          <strong>{fmtMoney(summary.liveEq, currency)}</strong>
          {baseV0 && summary.liveEq !== null ? (
            summary.liveEq >= baseV0 ? (
              <span className="text-emerald">
                +{(summary.liveEq - baseV0).toFixed(1)} {currency} (+{(((summary.liveEq - baseV0) / baseV0) * 100).toFixed(1)}%) TĂNG TRƯỞNG TỪ V0
              </span>
            ) : (
              <span className="text-rose">
                -{(baseV0 - summary.liveEq).toFixed(1)} {currency} (-{(((baseV0 - summary.liveEq) / baseV0) * 100).toFixed(1)}%) SO VỚI V0
              </span>
            )
          ) : (
            <span className="text-muted">{summary.liveEq === null ? "BROKER FEED UNAVAILABLE" : "LIVE BROKER FEED"}</span>
          )}
        </div>

        <div className="lc-equity-stat-card">
          <small>CURRENT BALANCE</small>
          <strong>{fmtMoney(summary.liveBal, currency)}</strong>
          <span className="text-muted">Realized margin ledger</span>
        </div>

        <div className="lc-equity-stat-card">
          <small>CLOSED NET PnL</small>
          <strong className={summary.netProfit >= 0 ? "text-emerald" : "text-rose"}>
            {!summary.completeNet ? "—" : summary.netProfit >= 0 ? `+${summary.netProfit.toFixed(1)}` : summary.netProfit.toFixed(1)} {currency}
          </strong>
          <span className={summary.netProfit >= 0 ? "text-emerald" : "text-rose"}>
            {summary.netProfit >= 0 ? <TrendingUp size={12} style={{display:"inline",marginRight:4}}/> : <TrendingDown size={12} style={{display:"inline",marginRight:4}}/>}
            {!historyAvailable ? "Chưa có lịch sử giao dịch đã xác minh" : !summary.completeNet ? "Lịch sử lãi lỗ ròng chưa đầy đủ" : `${summary.totalTrades} exit deals closed`}
          </span>
        </div>

        <div className="lc-equity-stat-card">
          <small>WIN RATE (EXIT DEALS)</small>
          <strong className={summary.winRate >= 50 ? "text-emerald" : "text-amber"}>
            {summary.completeNet && summary.totalTrades > 0 ? `${summary.winRate.toFixed(1)}%` : "N/A"}
          </strong>
          <span className="text-muted">
            {historyAvailable ? `${summary.winTrades} W / ${summary.lossTrades} L` : "—"}
          </span>
        </div>

        <div className="lc-equity-stat-card lc-refresh-card">
          <button
            type="button"
            className="lc-equity-refresh-btn"
            onClick={() => {
              void fetchData();
              if (onRefreshParent) onRefreshParent();
            }}
            disabled={loading}
            title="Refresh Equity Curve & Trades"
          >
            <RefreshCw size={14} className={loading ? "spin" : ""} />
            <span>{loading ? "FETCHING…" : "REFRESH"}</span>
          </button>
          <small style={{fontSize:"9px",color:"#728a9c",marginTop:"4px"}}>
            {minutePoints.length} mốc lệnh đóng · {historyAvailable ? `${trades.length} exit deals` : "Chưa có đủ lịch sử giao dịch"}
          </small>
        </div>
      </div>

      {/* 2. Interactive Equity SVG Curve */}
      <div className="lc-equity-chart-wrapper">
        <div className="lc-equity-chart-header">
          <strong>TĂNG TRƯỞNG LỆNH ĐÓNG (THEO PHÚT)</strong>
          <div className="lc-equity-legend">
            <span className="legend-equity"><i style={{background:"#00f2fe"}} /> Balance theo lệnh đóng</span>
            <span className="legend-v0"><i style={{background:"#fbbf24"}} /> Baseline lúc bind ({data?.bind_baseline ?? "—"})</span>
          </div>
        </div>
        {data?.minute_history_state === "PARTIAL" && <p role="status">Lịch sử lệnh đóng chưa đầy đủ.</p>}
        <div className="lc-equity-svg-box">
          {!minuteChart ? (
            <p role="status">{loading ? "Đang tải lịch sử lệnh đóng…" : data?.minute_history_state === "BASELINE_UNAVAILABLE" ? "Chưa có số dư xác thực lúc bind tài khoản." : "Lịch sử lệnh đóng chưa khả dụng."}</p>
          ) : (
            <svg
              viewBox={`0 0 ${svgWidth} ${svgHeight}`}
              preserveAspectRatio="none"
              className="lc-equity-svg"
              onMouseLeave={() => setHoverMinuteIdx(null)}
            >
              {/* Horizontal Grid Lines */}
              {minuteChart.yTicks.map((val, idx) => {
                const y = padT + (1 - (val - minuteChart.minB) / (minuteChart.maxB - minuteChart.minB)) * (svgHeight - padT - padB);
                return (
                  <g key={idx}>
                    <line x1={padL} y1={y} x2={svgWidth - padR} y2={y} stroke="rgba(255,255,255,0.06)" strokeDasharray="3 3"/>
                    <text x={padL - 8} y={y + 3} textAnchor="end" fill="#7d98a8" fontSize="9.5" fontFamily="monospace">
                      {Math.round(val).toLocaleString()}
                    </text>
                  </g>
                );
              })}
              {/* X-Axis bottom line */}
              <line x1={padL} y1={svgHeight - padB} x2={svgWidth - padR} y2={svgHeight - padB} stroke="rgba(206,122,255,0.4)" strokeWidth="1"/>
              {/* Growth Line */}
              {minuteChart.path && (
                <path d={minuteChart.path} fill="none" stroke="#00f2fe" strokeWidth="2.2" style={{filter:"drop-shadow(0 0 5px rgba(0,242,254,0.5))"}}/>
              )}
              {/* Markers */}
              {minuteChart.coords.map((c, i) => (
                <g key={i}>
                  <circle cx={c.x} cy={c.y} r={i === 0 ? "4" : "3"} fill={i === 0 ? "#fbbf24" : "#00f2fe"} stroke="#ffffff" strokeWidth="1"/>
                  <rect
                    x={c.x - 8}
                    y={padT}
                    width="16"
                    height={svgHeight - padT - padB}
                    fill="transparent"
                    style={{cursor:"crosshair"}}
                    onMouseEnter={() => setHoverMinuteIdx(i)}
                  />
                </g>
              ))}
              {/* Active Minute Hover Crosshair */}
              {activeMinuteHover && (
                <g>
                  <line x1={activeMinuteHover.x} y1={padT} x2={activeMinuteHover.x} y2={svgHeight - padB} stroke="rgba(206,122,255,0.6)" strokeWidth="1" strokeDasharray="2 2"/>
                  <circle cx={activeMinuteHover.x} cy={activeMinuteHover.y} r="5" fill="#eac6ff" stroke="#ffffff" strokeWidth="1.5"/>
                </g>
              )}
              {/* X Axis labels (Closed Trades Count) */}
              <text x={padL} y={svgHeight - 14} fill="#7d98a8" fontSize="9.5" textAnchor="start">X = 0 (Lúc bind)</text>
              <text x={svgWidth - padR} y={svgHeight - 14} fill="#7d98a8" fontSize="9.5" textAnchor="end">X = {minuteChart.maxTrades} lệnh</text>
            </svg>
          )}

          {activeMinuteHover && (
            <div
              className="lc-equity-tooltip"
              style={{
                left: Math.min(Math.max(activeMinuteHover.x - 70, 10), svgWidth - 180),
                top: Math.max(activeMinuteHover.y - 85, 10),
              }}
            >
              <div className="tooltip-time">
                {activeMinuteHover.p.minute_utc ? `UTC ${activeMinuteHover.p.minute_utc.replace("T"," ").slice(0,16)}` : "MỐC XUẤT PHÁT LÚC BIND"}
              </div>
              <div className="tooltip-row">
                Lệnh cộng dồn (X): <strong>{activeMinuteHover.p.cumulative_trades}</strong> {activeMinuteHover.p.trades_in_minute > 0 ? `(+${activeMinuteHover.p.trades_in_minute} lệnh trong phút)` : ""}
              </div>
              <div className="tooltip-row">
                PnL ròng phút: <strong>{activeMinuteHover.p.minute_net_pnl > 0 ? "+" : ""}{activeMinuteHover.p.minute_net_pnl}</strong> {currency}
              </div>
              <div className="tooltip-row">
                PnL cộng dồn: <strong>{activeMinuteHover.p.cumulative_pnl > 0 ? "+" : ""}{activeMinuteHover.p.cumulative_pnl}</strong> {currency}
              </div>
              <div className="tooltip-row">
                <span className="dot-equity" /> Balance (Y): <strong>{activeMinuteHover.p.balance.toFixed(1)}</strong> {currency}
              </div>
              <div className="tooltip-row" style={{fontSize:"8.5px",color:"#94a3b8"}}>
                Observed: Bal {activeMinuteHover.p.observed_balance?.toFixed(1) ?? "N/A"} / Eq {activeMinuteHover.p.observed_equity?.toFixed(1) ?? "N/A"}
              </div>
            </div>
          )}
        </div>
      </div>

      {/* 3. Closed Trades History Table */}
      <div className="lc-trades-panel">
        <div className="lc-trades-header">
          <div className="lc-trades-title">
            <ShieldCheck size={14} style={{display:"inline",marginRight:6,color:"#10e5b8"}} />
            <span>CLOSED ORDERS & DEALS HISTORY (LỊCH SỬ LỆNH ĐÃ ĐÓNG)</span>
          </div>
          <span className="lc-trades-badge">{historyPartial ? `${trades.length} VERIFIED DEALS · PARTIAL` : historyAvailable ? `${trades.length} DEALS` : "UNAVAILABLE"}</span>
        </div>

        <div className="lc-trades-table-wrapper">
          <table className="lc-trades-table">
            <thead>
              <tr>
                <th>CLOSE TIME</th>
                <th>TICKET</th>
                <th>SYMBOL</th>
                <th>SIDE</th>
                <th>LOT</th>
                <th>ENTRY</th>
                <th>EXIT</th>
                <th>NET PnL ({currency})</th>
                <th>REASON / COMMENT</th>
              </tr>
            </thead>
            <tbody>
              {trades.length === 0 ? (
                <tr>
                  <td colSpan={9} style={{textAlign:"center",padding:"24px",color:"#728a9c"}}>
                    <AlertCircle size={16} style={{display:"inline",marginRight:6,verticalAlign:"middle"}} />
                    {historyAvailable ? "Chưa có lệnh nào được đóng trong phiên quan sát hiện tại." : "Chưa có lịch sử giao dịch đã xác minh."}
                  </td>
                </tr>
              ) : (
                trades.map((t) => {
                  const isBuy = t.side.toUpperCase() === "BUY";
                  const isWin = (t.net_profit ?? 0) > 0;
                  const isLoss = (t.net_profit ?? 0) < 0;
                  return (
                    <tr key={t.ticket} className={isWin ? "row-win" : isLoss ? "row-loss" : ""}>
                      <td className="cell-time">{fmtDate(t.close_time_ms || t.open_time_ms)}</td>
                      <td className="cell-ticket">#{t.ticket}</td>
                      <td className="cell-symbol">
                        <strong>{t.symbol}</strong>
                      </td>
                      <td>
                        <span className={`badge-side ${isBuy ? "side-buy" : "side-sell"}`}>
                          {isBuy ? <ArrowUpRight size={11} style={{display:"inline",marginRight:2}} /> : <ArrowDownRight size={11} style={{display:"inline",marginRight:2}} />}
                          {t.side}
                        </span>
                      </td>
                      <td className="cell-num">{t.volume.toFixed(2)}</td>
                      <td className="cell-num">{t.price_open > 0 ? t.price_open.toFixed((t.symbol || "").includes("BTC") ? 2 : 3) : "—"}</td>
                      <td className="cell-num">{t.price_close > 0 ? t.price_close.toFixed((t.symbol || "").includes("BTC") ? 2 : 3) : "—"}</td>
                      <td className={`cell-profit ${isWin ? "text-emerald" : isLoss ? "text-rose" : ""}`}>
                        {t.net_profit == null ? "—" : isWin ? `+${t.net_profit.toFixed(1)}` : t.net_profit.toFixed(1)}
                      </td>
                      <td className="cell-comment" title={t.comment || ""}>
                        {t.comment || "MARKET_CLOSE"}
                      </td>
                    </tr>
                  );
                })
              )}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  );
}
