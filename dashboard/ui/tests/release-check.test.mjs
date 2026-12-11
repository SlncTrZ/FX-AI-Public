import assert from "node:assert/strict";
import { test } from "node:test";
import { isReleaseMismatched, reloadRequired, verifyReleaseIdentity } from "../src/release.ts";

test("isReleaseMismatched enforces exact immutable release_id match including SHA suffix", () => {
  assert.equal(isReleaseMismatched("", { release_id: "v0.0.3:abc123" }), false);
  assert.equal(isReleaseMismatched("v0.0.3:abc123", { release_id: "v0.0.3:abc123" }), false);
  // Same tag prefix with different SHA MUST be flagged as mismatched
  assert.equal(isReleaseMismatched("v0.0.3:abc123", { release_id: "v0.0.3:def456" }), true);
  assert.equal(isReleaseMismatched("v0.0.3:abc123", { release_id: "v0.0.4:abc123" }), true);
  assert.equal(isReleaseMismatched("v0.0.3:abc123", {}), false);
});

test("verifyReleaseIdentity rejects stale tab release against /api/release", async () => {
  await assert.doesNotReject(async () => {
    const ok = await verifyReleaseIdentity("v0.0.3:abc123", async () => ({
      ok: true,
      json: async () => ({ release_id: "v0.0.3:abc123" }),
    }));
    assert.equal(ok, true);
  });

  await assert.rejects(
    verifyReleaseIdentity("v0.0.3:abc123", async () => ({
      ok: true,
      json: async () => ({ release_id: "v0.0.3:different" }),
    })),
    (err) => err instanceof Error && err.message === reloadRequired,
  );
});
