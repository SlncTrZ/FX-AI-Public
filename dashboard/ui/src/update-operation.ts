/**
 * Owner manual-update receipt correlation — AI-UI-05.
 *
 * `UPDATE NOW` returns before the updater writes its receipt. A GET poll can therefore
 * still report idle or return the *previous* receipt. This helper keeps the operation in
 * a bounded "waiting" state, only promotes evidence ordered after the operation anchor,
 * and becomes explicitly unverified after the observation window instead of trusting a
 * stale receipt.
 */
export type UpdateReceipt = {
  status?: string;
  tag?: string;
  release_id?: string;
  reason?: string;
  recorded_at_utc?: string;
};

export type AutoUpdateSnapshot = {
  updating_now?: boolean;
  active_tag?: string | null;
  last_receipt?: UpdateReceipt | null;
};

export type UpdatePhase = "running" | "updated" | "up_to_date" | "failed" | "unverified";

export type UpdateAnchorSource = "started_after_utc" | "observed_at_fallback" | "missing";

export type UpdateOperation = {
  phase: UpdatePhase;
  /** Canonical lower bound for a receipt that may belong to this operation. */
  anchor: string;
  anchor_source: UpdateAnchorSource;
  /** Client-side watchdog; polling stops only after this instant. */
  deadline_after_utc: string;
  target_tag: string | null;
  from_tag: string | null;
  detail: string | null;
};

/** Long enough for download, verify, cutover and worker drain; short enough to end polling. */
export const UPDATE_OBSERVATION_WINDOW_MS = 15 * 60 * 1000;
/**
 * Only used by an older backend that omits started_after_utc. observed_at is taken after
 * systemctl start, so a very fast first receipt may predate it; this tolerance absorbs
 * that race while a genuinely old receipt remains outside the window.
 */
export const OBSERVED_AT_TOLERANCE_MS = 120 * 1000;

function parse(value: string | null | undefined): number {
  if (typeof value !== "string" || !value) return NaN;
  return Date.parse(value);
}

function receiptMatchesTarget(receipt: UpdateReceipt, target: string | null): boolean {
  if (!target) return false;
  if (typeof receipt.release_id === "string" && receipt.release_id.startsWith(target + ":")) return true;
  return receipt.tag === target;
}

export function startUpdateOperation(
  result: {
    status?: string;
    latest_tag?: string;
    target_tag?: string;
    active_tag?: string | null;
    started_after_utc?: string;
    observed_at?: string;
  },
  nowMs: number = Date.now(),
): UpdateOperation {
  const target = result.target_tag || result.latest_tag || null;
  const from = typeof result.active_tag === "string" ? result.active_tag : null;
  const startedAfter = parse(result.started_after_utc);
  const observed = parse(result.observed_at);

  let anchor = "";
  let source: UpdateAnchorSource = "missing";
  let anchorMs = nowMs;
  if (Number.isFinite(startedAfter)) {
    anchor = result.started_after_utc as string;
    source = "started_after_utc";
    anchorMs = startedAfter;
  } else if (Number.isFinite(observed)) {
    // The lowered anchor matches the deadline math: a receipt written immediately before
    // observed_at is inside the tolerated race window, an older one stays outside it.
    anchorMs = observed - OBSERVED_AT_TOLERANCE_MS;
    anchor = new Date(anchorMs).toISOString();
    source = "observed_at_fallback";
  }
  const deadline = new Date(anchorMs + UPDATE_OBSERVATION_WINDOW_MS).toISOString();

  if (result.status === "UP_TO_DATE") {
    return {phase: "up_to_date", anchor, anchor_source: source, deadline_after_utc: deadline,
      target_tag: target, from_tag: from, detail: "UP_TO_DATE"};
  }
  if (result.status === "UPDATE_STARTED") {
    return {phase: "running", anchor, anchor_source: source, deadline_after_utc: deadline,
      target_tag: target, from_tag: from, detail: source === "observed_at_fallback" ? "ANCHOR_OBSERVED_AT_FALLBACK" : null};
  }
  return {phase: "unverified", anchor, anchor_source: source, deadline_after_utc: deadline,
    target_tag: target, from_tag: from, detail: "UNKNOWN_START_STATUS"};
}

export function expireUpdateOperation(op: UpdateOperation, nowMs: number = Date.now()): UpdateOperation {
  if (op.phase !== "running") return op;
  const deadline = parse(op.deadline_after_utc);
  if (Number.isFinite(deadline) && nowMs > deadline) {
    return {...op, phase: "unverified", detail: "OBSERVATION_WINDOW_EXPIRED"};
  }
  return op;
}

export function resolveUpdateOperation(
  op: UpdateOperation,
  status: AutoUpdateSnapshot,
  nowMs: number = Date.now(),
): UpdateOperation {
  if (op.phase !== "running") return op;

  // No evidence yet: bound this request's observation window even if the server keeps
  // reporting an active update or every poll fails.
  if (status.updating_now === true) return expireUpdateOperation(op, nowMs);

  const target = op.target_tag;
  // Direct evidence: the intended tag is now the active bundle.
  if (target && status.active_tag === target) {
    return {...op, phase: "updated", detail: "ACTIVE_TAG"};
  }

  const receipt = status.last_receipt ?? null;
  const recorded = parse(receipt?.recorded_at_utc);
  const anchor = parse(op.anchor);
  const orderedAfter = Number.isFinite(recorded) && Number.isFinite(anchor) && recorded >= anchor;
  const matches = Boolean(receipt && receiptMatchesTarget(receipt, target));
  const deadline = parse(op.deadline_after_utc);
  const withinWindow = !Number.isFinite(deadline) || nowMs <= deadline;

  if (receipt && orderedAfter) {
    if (matches && receipt.status === "UPDATED") {
      return {...op, phase: "updated", detail: "RECEIPT"};
    }
    if (matches && receipt.status === "NO_NEW_RELEASE") {
      return {...op, phase: "up_to_date", detail: "RECEIPT"};
    }
    if (receipt.status === "FAILED" || receipt.status === "BLOCKED") {
      return {...op, phase: "failed", detail: receipt.reason || receipt.status};
    }
    if (!withinWindow) {
      return {...op, phase: "unverified", detail: matches ? "RECEIPT_UNEXPECTED_STATUS" : "RECEIPT_TAG_MISMATCH"};
    }
    return {...op, phase: "running", detail: matches ? "RECEIPT_UNEXPECTED_STATUS" : "RECEIPT_TAG_MISMATCH"};
  }

  if (!withinWindow) {
    return {...op, phase: "unverified", detail: receipt ? "STALE_RECEIPT_IGNORED" : "OUTCOME_NOT_OBSERVED"};
  }
  // Initial idle/stale polls are expected while the updater starts and writes its receipt.
  return {...op, phase: "running", detail: receipt ? "STALE_RECEIPT_IGNORED" : "WAITING_FOR_UPDATER"};
}

export function describeUpdateOperation(op: UpdateOperation): string {
  const target = op.target_tag ? ` ${op.target_tag}` : "";
  switch (op.phase) {
    case "running":
      if (op.detail === "WAITING_FOR_UPDATER" || op.detail === "STALE_RECEIPT_IGNORED" || op.detail === "RECEIPT_UNEXPECTED_STATUS" || op.detail === "RECEIPT_TAG_MISMATCH") {
        return "Đã gửi yêu cầu cập nhật; đang chờ updater xác nhận (không dùng receipt cũ).";
      }
      return `Đang cập nhật lên${target || " bản mới"}…`;
    case "updated":
      return `Đã xác minh bản đang chạy${target} sau yêu cầu này.`;
    case "up_to_date":
      return `Không có bản mới hơn${target ? ` (${op.target_tag})` : ""}.`;
    case "failed":
      return `Cập nhật thất bại: ${op.detail || "SCHEDULED_UPDATE_FAILED"}.`;
    default:
      return "Chưa xác minh được kết quả cập nhật trong thời hạn theo dõi; không dùng receipt cũ.";
  }
}

/** Scheduled/historical receipt is shown as history, never as the result of a new click. */
export function describeLastReceipt(receipt: UpdateReceipt | null | undefined): string | null {
  if (!receipt || !receipt.status) return null;
  const tag = receipt.release_id || receipt.tag || "—";
  const when = receipt.recorded_at_utc ? ` · ${receipt.recorded_at_utc}` : "";
  const reason = receipt.reason ? ` · ${receipt.reason}` : "";
  return `Lần chạy gần nhất: ${receipt.status} · ${tag}${reason}${when}.`;
}
