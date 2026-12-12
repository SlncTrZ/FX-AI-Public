/**
 * Durable Owner MT5 switch request identity — AI-UI-02.
 *
 * The browser persists one request id per destination account (fingerprint + normalized
 * symbol mapping) before any network call. A lost response, dialog close or full remount
 * therefore replays the same id instead of appending a second journal reset. Nothing here
 * performs a request: the caller must still ask the Owner to confirm with a button.
 */
type Store = Pick<Storage, "getItem" | "setItem" | "removeItem">;

export type SwitchDestination = {
  fingerprint: string;
  symbol_mapping?: Record<string, string>;
};

export type PendingSwitch = {
  request_id: string;
  fingerprint: string;
  symbol_mapping: Record<string, string>;
};

export type SwitchAcknowledgment = {
  fingerprint: string;
  status: string;
};

const KEY_PREFIX = "forex-ai-switch-pending:";
const FINGERPRINT = /^[a-f0-9]{64}$/;
const REQUEST_ID = /^[A-Za-z0-9][A-Za-z0-9_-]{7,95}$/;

export function isSwitchSuccessStatus(status: string): boolean {
  return status === "ACCOUNT_SWITCHED" || status === "ACCOUNT_SWITCHED_PARTIAL_RESTORE";
}

/** Mapping identity is order-insensitive; server and browser normalize the same way. */
export function normalizeSwitchMapping(mapping: Record<string, string> | undefined): Record<string, string> {
  const entries: Array<[string, string]> = [];
  for (const [key, value] of Object.entries(mapping ?? {})) {
    const symbol = String(key).trim();
    const broker = String(value).trim();
    if (!symbol || !broker || /[\r\n\0]/.test(symbol + broker)) {
      throw Error("SWITCH_SYMBOL_MAPPING_INVALID");
    }
    entries.push([symbol, broker]);
  }
  entries.sort(([left], [right]) => (left < right ? -1 : left > right ? 1 : 0));
  return Object.fromEntries(entries);
}

function destinationFor(destination: SwitchDestination): PendingSwitch {
  if (!destination || typeof destination.fingerprint !== "string" || !FINGERPRINT.test(destination.fingerprint)) {
    throw Error("SWITCH_DESTINATION_FINGERPRINT_INVALID");
  }
  return {
    request_id: "",
    fingerprint: destination.fingerprint,
    symbol_mapping: normalizeSwitchMapping(destination.symbol_mapping),
  };
}

function signature(record: Pick<PendingSwitch, "fingerprint" | "symbol_mapping">): string {
  return JSON.stringify([record.fingerprint, Object.entries(record.symbol_mapping)]);
}

function keyFor(fingerprint: string): string {
  return KEY_PREFIX + fingerprint;
}

function parseStored(raw: string, fingerprint: string): PendingSwitch {
  let saved: unknown;
  try {
    saved = JSON.parse(raw);
  } catch {
    throw Error("SWITCH_OPERATION_STORAGE_INVALID");
  }
  const record = saved as Partial<PendingSwitch> | null;
  if (
    !record ||
    typeof record.request_id !== "string" ||
    !REQUEST_ID.test(record.request_id) ||
    record.fingerprint !== fingerprint ||
    !record.symbol_mapping ||
    typeof record.symbol_mapping !== "object" ||
    Array.isArray(record.symbol_mapping)
  ) {
    throw Error("SWITCH_OPERATION_STORAGE_INVALID");
  }
  return {
    request_id: record.request_id,
    fingerprint,
    symbol_mapping: normalizeSwitchMapping(record.symbol_mapping as Record<string, string>),
  };
}

/** Read the unresolved request for one destination without creating anything. */
export function readPendingSwitch(store: Store, fingerprint: string): PendingSwitch | null {
  if (!FINGERPRINT.test(fingerprint)) throw Error("SWITCH_DESTINATION_FINGERPRINT_INVALID");
  const raw = store.getItem(keyFor(fingerprint));
  return raw === null ? null : parseStored(raw, fingerprint);
}

/**
 * Return the durable request id for this exact destination (account + symbol mapping).
 * A different mapping for the same account is blocked: the unresolved request may already
 * have committed a journal reset, so the UI must replay it instead of sending a new intent.
 */
export function beginSwitchOperation(
  store: Store,
  destination: SwitchDestination,
  uuid: () => string,
): PendingSwitch {
  const next = destinationFor(destination);
  const key = keyFor(next.fingerprint);
  const raw = store.getItem(key);
  if (raw !== null) {
    const saved = parseStored(raw, next.fingerprint);
    if (signature(saved) !== signature(next)) throw Error("SWITCH_OPERATION_DESTINATION_CHANGED");
    return saved;
  }
  const requestId = uuid();
  if (typeof requestId !== "string" || !REQUEST_ID.test(requestId)) {
    throw Error("SWITCH_OPERATION_REQUEST_ID_INVALID");
  }
  const record: PendingSwitch = {...next, request_id: requestId};
  store.setItem(key, JSON.stringify(record));
  return record;
}

/**
 * Clear the durable request only for its own acknowledgment. A mismatched or missing
 * fingerprint/status keeps the pending record so the next attempt replays the original id
 * instead of risking a second journal reset.
 */
export function completeSwitchOperation(
  store: Store,
  destination: SwitchDestination,
  requestId: string,
  acknowledgment: SwitchAcknowledgment,
): void {
  const expected = destinationFor(destination);
  const key = keyFor(expected.fingerprint);
  const raw = store.getItem(key);
  if (raw === null) return;
  const saved = parseStored(raw, expected.fingerprint);
  if (saved.request_id !== requestId) return;
  if (acknowledgment.fingerprint !== expected.fingerprint) {
    throw Error("SWITCH_ACK_FINGERPRINT_MISMATCH");
  }
  if (!isSwitchSuccessStatus(acknowledgment.status)) {
    throw Error("SWITCH_ACK_STATUS_UNVERIFIED");
  }
  store.removeItem(key);
}
