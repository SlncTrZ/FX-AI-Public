import {useEffect, useState} from "react";

declare const __FOREX_AI_RELEASE_ID__: string;
const releaseId = typeof __FOREX_AI_RELEASE_ID__ === "string" ? __FOREX_AI_RELEASE_ID__ : "";
export const releaseHeaders: Record<string, string> = releaseId ? {"X-Forex-AI-Release": releaseId} : {};
export const reloadRequired = "RELEASE CHANGED · RELOAD THE PAGE";

export interface ReleaseProbePayload {
  release_id?: string | null;
}

export function isReleaseMismatched(
  clientReleaseId: string,
  payload: ReleaseProbePayload | null | undefined,
): boolean {
  if (!clientReleaseId) return false;
  const serverReleaseId = typeof payload?.release_id === "string" ? payload.release_id.trim() : "";
  if (!serverReleaseId) return false;
  return serverReleaseId !== clientReleaseId;
}

export async function verifyReleaseIdentity(
  clientReleaseId: string = releaseId,
  fetcher: typeof fetch = fetch,
): Promise<boolean> {
  if (!clientReleaseId) return true;
  const response = await fetcher("/api/release", {cache: "no-store", credentials: "same-origin"});
  if (!response.ok) {
    throw new Error(reloadRequired);
  }
  const payload = (await response.json()) as ReleaseProbePayload;
  if (isReleaseMismatched(clientReleaseId, payload)) {
    throw new Error(reloadRequired);
  }
  return true;
}

export async function assertCurrentRelease(): Promise<void> {
  await verifyReleaseIdentity(releaseId);
}

export function useReleaseCheck(): string {
  const [warning, setWarning] = useState("");
  useEffect(() => {
    if (!releaseId) return;
    let disposed = false;
    const probe = async () => {
      try {
        await verifyReleaseIdentity(releaseId);
        if (!disposed) setWarning("");
      } catch {
        if (!disposed) setWarning(reloadRequired);
      }
    };
    void probe();
    const timer = window.setInterval(() => {
      if (!document.hidden) void probe();
    }, 15_000);
    const onVisible = () => {
      if (!document.hidden) void probe();
    };
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      disposed = true;
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", onVisible);
    };
  }, []);
  return warning;
}
