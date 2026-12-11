type OperatorErrorResponse = {error?: unknown; message?: unknown};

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

export async function fetchData<T>(path: string): Promise<T> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 6500);
  try {
    const response = await fetch(path, {cache: "no-store", signal: controller.signal});
    if (!response.ok) {
      throw operatorRequestError(await response.json().catch(() => null), response.status);
    }
    return await response.json() as T;
  } finally {
    clearTimeout(timer);
  }
}
