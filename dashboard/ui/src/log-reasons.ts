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
const SENSITIVE_VALUE_RE = /(?:bearer\s+\S|\b(?:authorization|cookie|passw(?:or)?d|api[_-]?key|api[_-]?hash|token|secret|credential)\b\s*[:=]|\b(?:https?|wss?):\/\/|\b(?:github_pat_|gh[pousr]_|sk-|AIza)[A-Za-z0-9_-]{8,}|\b\d{6,}:[A-Za-z0-9_-]{20,}|-----BEGIN\b)/i;
const REASON_KEY_RE = /^(?:error(?:_code)?|reason(?:_code|s)?|stage_reason|blocking_reasons)$/i;
const MACHINE_REASON_RE = /^(?:[A-Z][A-Z0-9_]{1,95}|[A-Za-z]{1,50}(?:Error|Exception))$/;
const SYMBOL_REASON_RE = /^(?:SYMBOL_MAPPING_UNRESOLVED|SYMBOL_INFO_UNAVAILABLE|TICK_UNAVAILABLE|CLOCK_DRIFT_FUTURE_TICK|STALE_TICK|SYMBOL_NOT_TRADEABLE|MARKET_ORDERS_NOT_ALLOWED):[A-Za-z0-9_.-]{1,32}$/;
const BAR_REASON_RE = /^(?:CONTEXT_INSUFFICIENT_BARS|INSUFFICIENT_BARS):[A-Za-z0-9_.-]{1,32}:(?:MN|M|H|D|W)\d{1,6}$/;
const GAPPED_BARS_RE = /^GAPPED_BARS:[A-Za-z0-9_.-]{1,32}:(?:MN|M|H|D|W)\d{1,6}:\d{4}-\d{2}-\d{2}T[\d:.+-]{8,21}Z?->\d{4}-\d{2}-\d{2}T[\d:.+-]{8,21}Z?$/;

function safeReason(value:unknown):string|null {
 if (typeof value !== "string" || value.length > 220 || SENSITIVE_VALUE_RE.test(value)) return null;
 const text = value.trim();
 if (MACHINE_REASON_RE.test(text) || SYMBOL_REASON_RE.test(text) || BAR_REASON_RE.test(text) || GAPPED_BARS_RE.test(text)) return text;
 const code = /^([A-Z][A-Z0-9_]{1,95}):/.exec(text)?.[1];
 return code ?? null;
}

export function sanitizeLogDetails(value: unknown): unknown {
 if (typeof value === "string") return SENSITIVE_VALUE_RE.test(value) ? "[Đã ẩn nội dung nhạy cảm]" : value;
 if (value == null || typeof value !== "object") return value;
 if (Array.isArray(value)) return value.map(sanitizeLogDetails);
 const out: Record<string, unknown> = Object.create(null);
 for (const [k, v] of Object.entries(value as Record<string, unknown>)) {
  if (SECRET_KEY_RE.test(k)) continue;
  if (REASON_KEY_RE.test(k)) {
   if (Array.isArray(v)) {
    out[k] = v.map(safeReason).filter(Boolean);
    continue;
   }
   if (typeof v === "string") {
    const code = safeReason(v);
    if (code) out[k] = code;
    continue;
   }
  }
  out[k] = sanitizeLogDetails(v);
 }
 return out;
}

function collectReasons(details: Record<string, unknown>): string[] {
 const out: string[] = [];
 const push = (v: unknown) => {
  if (typeof v === "string") out.push(v);
 };
 push(details.reason);
 push(details.reason_code);
 push(details.stage_reason);
 push(details.error);
 push(details.error_code);
 if (Array.isArray(details.reasons)) details.reasons.forEach(push);
 if (Array.isArray(details.blocking_reasons)) details.blocking_reasons.forEach(push);
 return Array.from(new Set(out));
}

function describeReason(code: string, details: Record<string, unknown>): string | null {
 if (code === "INCONSISTENT_OFFSET_SAMPLES") {
  return "Chưa xác minh được đồng hồ broker: các mẫu tick lệch giờ không nhất quán.";
 }
 if (code === "MARKET_CLOSED_OR_STATIC_TICKS" || code === "INSUFFICIENT_UPDATING_TICKS") {
  return "Chưa đủ tick đang cập nhật để xác minh đồng hồ broker.";
 }
 if (code.startsWith("SYMBOL_MAPPING_UNRESOLVED:")) {
  const base = code.slice("SYMBOL_MAPPING_UNRESOLVED:".length) || "mã giao dịch";
  if (base.toUpperCase() === "XAUUSD") return "Chưa chọn được mã vàng của broker; bỏ qua lượt xử lý này.";
  return `Chưa chọn được mã broker cho ${base}; bỏ qua lượt xử lý này.`;
 }
 if (code === "STALE_TICK" || code.startsWith("STALE_TICK:")) {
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
 if (code === "GAPPED_BARS" || code.startsWith("GAPPED_BARS:")) {
  return "Dữ liệu nến bị gián đoạn; chưa đủ dữ liệu cho lượt đánh giá hiện tại.";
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
  return "Chưa xác nhận MT5 cho phép giao dịch tự động; chặn bước gửi lệnh mới.";
 }
 if (code === "SERVICE_CONTROL_TIMEOUT") return "Quá thời gian chờ xác nhận kết quả thao tác dịch vụ.";
 if (code === "STATE_MISMATCH_AFTER_ACTION") return "Trạng thái dịch vụ sau thao tác chưa khớp với yêu cầu.";
 if (code.startsWith("SYSTEMCTL_EXIT_")) return "Hệ thống báo thao tác dịch vụ không thành công.";
 return null;
}

const EVENT_SUMMARIES = new Map([
 ["OPERATOR_SERVICE_CONTROL", "Chủ hệ thống đã yêu cầu thao tác với một dịch vụ."],
 ["OPERATOR_SERVICE_ACTIVE_ALL", "Chủ hệ thống đã yêu cầu kích hoạt các dịch vụ và lịch chạy."],
 ["OPERATOR_STRATEGY_MODE", "Chủ hệ thống đã yêu cầu đổi chế độ chiến lược."],
 ["OPERATOR_STRATEGY_MODE_ROLLBACK", "Hệ thống ghi nhận hoàn tác yêu cầu đổi chế độ chiến lược."],
 ["OPERATOR_MT5_LOGIN", "Hệ thống ghi nhận thao tác đăng nhập MT5."],
 ["OPERATOR_SWITCH_ACCOUNT", "Hệ thống ghi nhận thao tác đổi tài khoản MT5."],
 ["OPERATOR_TELEGRAM_BOT_SAVED", "Đã lưu cấu hình bot Telegram."],
 ["OPERATOR_PROVIDER_SETTINGS_SAVED", "Đã lưu cấu hình dịch vụ AI."],
 ["OPERATOR_INSTANCE_CONFIG", "Hệ thống ghi nhận thay đổi cấu hình chiến lược."],
 ["OPERATOR_INSTANCE_CONFIG_ROLLBACK", "Hệ thống ghi nhận hoàn tác thay đổi cấu hình chiến lược."],
]);

export function formatOperatorLog(item: RawLogEvent): FormattedOperatorLog {
 let parsedDetails: unknown = item.details;
 if (typeof parsedDetails === "string" && parsedDetails.trim()) {
  try {
   parsedDetails = JSON.parse(parsedDetails);
  } catch {
   parsedDetails = null;
  }
 }
 const rawObj = (parsedDetails != null && typeof parsedDetails === "object" && !Array.isArray(parsedDetails))
  ? (parsedDetails as Record<string, unknown>)
  : {};
 const safe = Object.keys(rawObj).length > 0 ? (sanitizeLogDetails(rawObj) as Record<string, unknown>) : null;
 const reasons = collectReasons(safe ?? {});

 if (item.event === "OPERATOR_TRADING_CONTROL") {
  const action = String(rawObj.action || "").toUpperCase();
  if (action === "UNKILL") return { summary: "Owner gỡ KILL, giữ DISARM và không đặt lại nhật ký hoặc mốc vốn.", rawReasons: reasons, safeDetails: safe };
  if (action === "KILL") return { summary: "Owner bật KILL khẩn cấp và đưa về DISARM.", rawReasons: reasons, safeDetails: safe };
  if (action === "ARM") return { summary: "Owner bật ARM.", rawReasons: reasons, safeDetails: safe };
  if (action === "DISARM") return { summary: "Owner tắt ARM về DISARM.", rawReasons: reasons, safeDetails: safe };
 }

 if (reasons.length > 0) {
  const primary = reasons.map(reason => describeReason(reason, rawObj)).find(Boolean);
  if (primary) {
   const extraCount = reasons.length > 1 ? ` (+${reasons.length - 1} lý do khác trong chi tiết)` : "";
   return { summary: primary + extraCount, rawReasons: reasons, safeDetails: safe };
  }
 }

 const description = EVENT_SUMMARIES.get(item.event);
 if (description) return { summary: description, rawReasons: reasons, safeDetails: safe };
 if (item.event === "sync_not_ready" || /BLOCKED|REJECTED|FAILED/i.test(item.event)) {
  return { summary: reasons.length ? "Thao tác chưa hoàn tất; xem lý do trong chi tiết." : "Chưa có lý do từ worker.", rawReasons: reasons, safeDetails: safe };
 }

 const summary = /^(?:ERROR|CRITICAL|FATAL)$/i.test(item.level) ? "Hệ thống ghi nhận lỗi."
  : /^(?:WARN|WARNING)$/i.test(item.level) ? "Hệ thống ghi nhận cảnh báo." : "Hệ thống ghi nhận sự kiện.";
 return { summary, rawReasons: reasons, safeDetails: safe };
}
