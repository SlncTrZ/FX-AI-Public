type OperatorErrorResponse = {error?: unknown; message?: unknown};

/** One in-flight snapshot per dashboard. A control change requests one fresh follow-up. */
export function refreshQueue(load: (current: () => boolean, signal: AbortSignal) => Promise<void>) {
  let batch: AbortController | undefined;
  let running = false, pending = false, disposed = false;
  function request(manual = false) {
    if (disposed) return;
    if (running) {
      if (manual) {pending = true; batch?.abort();}
      return;
    }
    running = true;
    batch = new AbortController();
    void load(() => !disposed && !pending, batch.signal).finally(() => {
      batch = undefined;
      running = false;
      if (pending && !disposed) {
        pending = false;
        request();
      }
    });
  }
  return {request, dispose: () => {disposed = true; batch?.abort();}};
}

export function operatorRequestError(payload: unknown, status: number, fallbackCode?: string): Error {
  const data = payload !== null && typeof payload === "object" ? payload as OperatorErrorResponse : {};
  const code = typeof data.error === "string" ? data.error : fallbackCode;
  return Object.assign(new Error(code || `HTTP ${status}`), {
    code,
    status,
    humanMessage: typeof data.message === "string" ? data.message : undefined,
  });
}

export function isHttpError(error: unknown, status: number): boolean {
  return error instanceof Error && "status" in error && error.status === status;
}

export async function fetchData<T>(path: string, batch?: AbortSignal): Promise<T> {
  const controller = new AbortController();
  const cancel = () => controller.abort();
  if (batch?.aborted) cancel();
  else batch?.addEventListener('abort', cancel, {once:true});
  const timer = setTimeout(() => controller.abort(), 6500);
  try {
    const response = await fetch(path, {cache: "no-store", signal: controller.signal});
    if (!response.ok) {
      throw operatorRequestError(await response.json().catch(() => null), response.status);
    }
    return await response.json() as T;
  } finally {
    clearTimeout(timer);
    batch?.removeEventListener('abort', cancel);
  }
}
