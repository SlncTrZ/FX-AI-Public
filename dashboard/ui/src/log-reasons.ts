/**
 * Human-readable Vietnamese operator log summaries grounded strictly in event facts.
 * Never invents causes, never infers broker clock offset from STALE_TICK alone,
 * never leaks secrets or raw credentials.
 */

export type RawLogEvent = {
 time: string;
 level: string;
 component: string;
 event: string;
 symbol?: string | null;
 details?: unknown;
};

export type FormattedOperatorLog = {
 summary: string;
 rawReasons: string[];
 safeDetails: Record<string, unknown> | null;
};

const SECRET_KEY_RE = /(token|secret|password|passwd|api_hash|api_key|authorization|cookie|credential|private_key)/i;

export function sanitizeLogDetails(value: unknown): unknown {
 if (value == null || typeof value !== "object") return value;
 if (Array.isArray(value)) return value.map(sanitizeLogDetails);
 const out: Record<string, unknown> = {};
 for (const [k, v] of Object.entries(value as Record<string, unknown>)) {
  if (SECRET_KEY_RE.test(k)) continue;
  out[k] = sanitizeLogDetails(v);
 }
 return out;
}

function collectReasons(details: Record<string, unknown>): string[] {
 const out: string[] = [];
 const push = (v: unknown) => {
  if (typeof v === "string" && v.trim()) out.push(v.trim());
 };
 push(details.reason);
 push(details.reason_code);
 push(details.stage_reason);
 push(details.error);
 if (Array.isArray(details.reasons)) details.reasons.forEach(push);
 if (Array.isArray(details.blocking_reasons)) details.blocking_reasons.forEach(push);
 return Array.from(new Set(out));
}

function describeReason(code: string, details: Record<string, unknown>): string {
 if (code.startsWith("SYMBOL_MAPPING_UNRESOLVED:")) {
  const base = code.slice("SYMBOL_MAPPING_UNRESOLVED:".length) || "mã giao dịch";
  if (base.toUpperCase() === "XAUUSD") return "Chưa chọn được mã vàng của broker; bỏ qua lượt xử lý này.";
  return `Chưa chọn được mã broker cho ${base}; bỏ qua lượt xử lý này.`;
 }
 if (code.startsWith("STALE_TICK") || code.includes("STALE_TICK")) {
  const ageSec = typeof details.tick_age_seconds === "number"
   ? details.tick_age_seconds
   : typeof details.age_seconds === "number"
    ? details.age_seconds
    : null;
  const hasClockEvidence = Boolean(details.clock_offset_verified_diff_seconds != null || details.broker_utc_delta_seconds != null);
  const agePart = ageSec != null ? `Tick bị tính cũ ${Math.round(ageSec).toLocaleString("vi-VN")} giây` : "Tick bị tính cũ quá ngưỡng";
  const clockPart = hasClockEvidence ? " (có chênh lệch mốc giờ broker/UTC)" : "";
  return `${agePart}${clockPart}; lượt đánh giá/quét hiện tại chưa thực hiện.`;
 }
 if (code.includes("DAILY_LOSS_LIMIT")) {
  const hasPass1 = Boolean(details.pass1_passed === true || details.stage === "RISK_BLOCKED");
  return hasPass1
   ? "Đã qua Pass 1; bị chặn ở bước rủi ro: chạm giới hạn lỗ ngày."
   : "Bị chặn ở bước rủi ro: chạm giới hạn lỗ ngày.";
 }
 if (code === "PASS1_NO_DIRECTION") {
  return "Bị loại ở Pass 1: tin không cho hướng rõ ràng.";
 }
 if (code === "PROVIDER_UNAVAILABLE" || code === "D3_ENDPOINT_NOT_CONFIGURED") {
  return "Chưa có phản hồi từ provider AI; lượt đánh giá hiện tại ở trạng thái UNAVAILABLE.";
 }
 if (code === "RUNTIME_STATE_DISCONNECTED" || code === "MT5_CONNECT_FAILED" || code === "POSITION_TRACE_MT5_CONNECT_FAILED") {
  return "Mất kết nối tới MT5 terminal; tạm dừng bước đọc/quét hiện tại.";
 }
 if (code === "MT5_TRADING_PERMISSION_BLOCKED" || code === "TRADE_ALLOWED_NOT_ALLOWED") {
  return "MT5 đang tắt quyền Algo Trading; chặn bước gửi lệnh mới.";
 }
 return code;
}

export function formatOperatorLog(item: RawLogEvent): FormattedOperatorLog {
 let parsedDetails: unknown = item.details;
 if (typeof parsedDetails === "string" && parsedDetails.trim()) {
  try {
   parsedDetails = JSON.parse(parsedDetails);
  } catch {
   parsedDetails = { raw: parsedDetails };
  }
 }
 const rawObj = (parsedDetails != null && typeof parsedDetails === "object" && !Array.isArray(parsedDetails))
  ? (parsedDetails as Record<string, unknown>)
  : {};
 const safe = Object.keys(rawObj).length > 0 ? (sanitizeLogDetails(rawObj) as Record<string, unknown>) : null;
 const reasons = collectReasons(rawObj);

 if (item.event === "OPERATOR_TRADING_CONTROL") {
  const action = String(rawObj.action || "").toUpperCase();
  const after = (rawObj.after && typeof rawObj.after === "object") ? (rawObj.after as Record<string, unknown>) : {};
  if (action === "UNKILL") return { summary: "Owner gỡ KILL (KILL=0, giữ DISARM; không reset journal/baseline).", rawReasons: reasons, safeDetails: safe };
  if (action === "KILL") return { summary: "Owner bật KILL khẩn cấp và đưa về DISARM.", rawReasons: reasons, safeDetails: safe };
  if (action === "ARM") return { summary: `Owner bật ARM (${String(after.reason || "ARMED")}).`, rawReasons: reasons, safeDetails: safe };
  if (action === "DISARM") return { summary: "Owner tắt ARM về DISARM.", rawReasons: reasons, safeDetails: safe };
 }

 if (reasons.length > 0) {
  const primary = describeReason(reasons[0], rawObj);
  const extraCount = reasons.length > 1 ? ` (+${reasons.length - 1} lý do khác trong chi tiết)` : "";
  return { summary: primary + extraCount, rawReasons: reasons, safeDetails: safe };
 }

 if (item.event === "sync_not_ready" || item.event.includes("BLOCKED") || item.event.includes("REJECTED") || item.event.includes("FAILED")) {
  return { summary: "Chưa có lý do từ worker.", rawReasons: [], safeDetails: safe };
 }

 return { summary: item.event.replaceAll("_", " "), rawReasons: [], safeDetails: safe };
}
