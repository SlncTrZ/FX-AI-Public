/**
 * Entry-control presentation truth — AI-UI-01.
 *
 * Persisted ARM (database control) and actual ability to open a new order are different
 * facts. The backend remains the only authority; this helper only prevents the UI from
 * collapsing "ARM saved + Execution switch off / gates blocked / unverified" into
 * "DISARMED" or "ARMED".
 */
export type EntryControlInput = {
  connected: boolean;
  control?: {
    armed?: boolean;
    kill_switch?: boolean;
    /** Explicit boolean from /api/status; reason text is not the source of truth. */
    maintenance?: boolean;
    execution_enabled?: boolean;
    entries_allowed_by_control?: boolean;
    reason?: string;
    expiry?: string | null;
  } | null;
  readiness?: {
    permission_ready?: boolean;
    reasons?: string[];
    state?: string;
  } | null;
};

export type EntryControlState =
  | "UNKNOWN"
  | "KILL"
  | "MAINTENANCE"
  | "DISARMED"
  | "ARMED_UNVERIFIED"
  | "ARMED_BLOCKED"
  | "ARMED";

export type EntryControlTruth = {
  state: EntryControlState;
  armed: boolean;
  canOpenOrders: boolean;
  label: string;
  detail: string;
  blockCode: string | null;
  tone: "ok" | "warn" | "bad" | "muted";
};

export function resolveEntryControlState(input: EntryControlInput): EntryControlTruth {
  const control = input.control ?? null;
  const armed = control?.armed === true;
  const base = {armed};
  // A missing `armed` boolean is not the same fact as "armed=false": report unknown
  // instead of inventing a DISARMED state the server never asserted.
  if (!input.connected || !control || typeof control.armed !== "boolean") {
    return {...base, state: "UNKNOWN", canOpenOrders: false, label: "STATUS UNKNOWN",
      detail: "Chưa xác minh được kết nối trạng thái điều khiển.", blockCode: "STATUS_UNAVAILABLE", tone: "muted"};
  }
  if (control.kill_switch === true) {
    return {...base, state: "KILL", canOpenOrders: false, label: "KILL ACTIVE",
      detail: "KILL đang chặn mọi lệnh mở mới; bảo vệ vị thế vẫn hoạt động.", blockCode: "KILL_SWITCH_ACTIVE", tone: "bad"};
  }
  // /api/status exposes an explicit `maintenance` boolean; `reason` alone is not enough
  // (maintenance can be active with an operator reason such as OPERATOR_EMERGENCY_STOP).
  if (control.maintenance === true || control.reason === "MAINTENANCE_MODE") {
    return {...base, state: "MAINTENANCE", canOpenOrders: false, label: "MAINTENANCE",
      detail: "Hệ thống đang ở chế độ bảo trì; không mở lệnh mới.", blockCode: "MAINTENANCE_MODE", tone: "warn"};
  }
  if (!armed) {
    return {...base, state: "DISARMED", canOpenOrders: false, label: "DISARMED",
      detail: "ARM chưa được lưu; mọi lệnh mở mới bị chặn.", blockCode: null, tone: "warn"};
  }
  if (control.entries_allowed_by_control !== true) {
    return {...base, state: "ARMED_BLOCKED", canOpenOrders: false, label: "ARMED · ENTRY BLOCKED",
      detail: control.reason || "ARM đã lưu nhưng điều khiển hiện tại chặn entry.", blockCode: control.reason || null, tone: "bad"};
  }
  // The server computes entries_allowed_by_control from arm/kill/maintenance/expiry only.
  // The Entry Execution switch is a separate fact reported as `execution_enabled`.
  if (control.execution_enabled !== true) {
    if (control.execution_enabled === false) {
      return {...base, state: "ARMED_BLOCKED", canOpenOrders: false, label: "ARMED · EXECUTION OFF",
        detail: "ARM đã lưu nhưng công tắc Entry Execution đang tắt.", blockCode: "EXECUTION_DISABLED", tone: "warn"};
    }
    return {...base, state: "ARMED_UNVERIFIED", canOpenOrders: false, label: "ARMED · EXECUTION UNVERIFIED",
      detail: "ARM đã lưu; chưa đọc được trạng thái công tắc Entry Execution.", blockCode: "EXECUTION_ENABLED_UNKNOWN", tone: "warn"};
  }
  if (!input.readiness) {
    return {...base, state: "ARMED_UNVERIFIED", canOpenOrders: false, label: "ARMED · GATES UNVERIFIED",
      detail: "ARM đã lưu; chưa đọc được execution readiness nên chưa xác minh quyền mở lệnh.", blockCode: "READINESS_UNAVAILABLE", tone: "warn"};
  }
  if (input.readiness.permission_ready !== true) {
    const code = input.readiness.reasons?.[0] || input.readiness.state || null;
    return {...base, state: "ARMED_BLOCKED", canOpenOrders: false, label: "ARMED · GATES BLOCKED",
      detail: code || "ARM đã lưu nhưng execution readiness đang chặn gửi lệnh.", blockCode: code, tone: "bad"};
  }
  return {...base, state: "ARMED", canOpenOrders: true, label: "ARMED",
    detail: "ARM đã lưu và các điều kiện gửi lệnh hiện tại đã đạt.", blockCode: null, tone: "ok"};
}
