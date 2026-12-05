import { test } from "node:test";
import assert from "node:assert/strict";

import {
  DEFAULT_UPSTREAM_TIMEOUT_MS,
  FAST_PROBE_TIMEOUT_MS,
  LOGIN_TIMEOUT_MS,
  OTP_TIMEOUT_MS,
  upstreamTimeoutMs,
  timeoutResponse,
} from "../src/lib/upstream-policy.ts";
import {
  SESSION_ATTEMPT_TIMEOUT_MS,
  SESSION_FINAL_ATTEMPT_TIMEOUT_MS,
} from "../src/lib/session-check.ts";

// The browser must never abort before the proxy answers, otherwise the proxy's
// structured 503/504 body is replaced by an opaque network failure.
test("the read-only session probe answers before the browser's attempt budget", () => {
  assert.equal(upstreamTimeoutMs(["auth", "session"], "GET"), FAST_PROBE_TIMEOUT_MS);
  assert.ok(FAST_PROBE_TIMEOUT_MS < SESSION_ATTEMPT_TIMEOUT_MS);
  assert.ok(FAST_PROBE_TIMEOUT_MS < SESSION_FINAL_ATTEMPT_TIMEOUT_MS);
});

test("mutating auth endpoints keep the long budget", () => {
  for (const segment of ["logout", "password", "account", "profile"]) {
    assert.equal(
      upstreamTimeoutMs(["auth", segment], "POST"),
      DEFAULT_UPSTREAM_TIMEOUT_MS,
      `${segment} must not be cut off after the short probe budget`,
    );
    assert.equal(
      upstreamTimeoutMs(["auth", segment], "DELETE"),
      DEFAULT_UPSTREAM_TIMEOUT_MS,
      `${segment} must not be cut off after the short probe budget`,
    );
  }
  // The short budget is tied to the read-only verb, not to the path alone.
  assert.equal(upstreamTimeoutMs(["auth", "session"], "POST"), DEFAULT_UPSTREAM_TIMEOUT_MS);
});

test("sign-in gets a budget that can absorb a cold start but still ends", () => {
  assert.equal(upstreamTimeoutMs(["auth", "login"], "POST"), LOGIN_TIMEOUT_MS);
  assert.ok(LOGIN_TIMEOUT_MS > FAST_PROBE_TIMEOUT_MS);
  assert.ok(LOGIN_TIMEOUT_MS < DEFAULT_UPSTREAM_TIMEOUT_MS);
  assert.ok(LOGIN_TIMEOUT_MS < 35_000, "must sit below the browser's sign-in budget");
});

test("registration code writes answer before the page's 45 s budget", () => {
  for (const path of [
    ["auth", "register"],
    ["auth", "register", "verify"],
    ["auth", "register", "resend"],
  ]) {
    assert.equal(upstreamTimeoutMs(path, "POST"), OTP_TIMEOUT_MS, path.join("/"));
  }
  assert.ok(OTP_TIMEOUT_MS > LOGIN_TIMEOUT_MS / 2);
  assert.ok(OTP_TIMEOUT_MS < 45_000, "must sit below the page's OTP budget");
  assert.ok(OTP_TIMEOUT_MS < DEFAULT_UPSTREAM_TIMEOUT_MS);
  // The short budget is tied to POST on those paths only.
  assert.equal(upstreamTimeoutMs(["auth", "register"], "GET"), DEFAULT_UPSTREAM_TIMEOUT_MS);
});

test("data requests are untouched by the auth policy", () => {
  for (const path of [["datasets"], ["analytics", "sales"], ["dashboard", "overview", "ds-1"]]) {
    assert.equal(upstreamTimeoutMs(path, "GET"), DEFAULT_UPSTREAM_TIMEOUT_MS);
  }
});

test("a timed-out read is retryable and says so", async () => {
  const response = timeoutResponse("GET");
  assert.equal(response.status, 504);
  assert.equal(response.headers.get("retry-after"), "3");
  const payload = await response.json();
  assert.equal(payload.code, "upstream_timeout");
  assert.match(payload.detail, /starting up/i);
});

test("a timed-out write does not claim nothing happened", async () => {
  for (const method of ["POST", "PUT", "DELETE", "PATCH"]) {
    const response = timeoutResponse(method);
    assert.equal(response.status, 504);
    const payload = await response.json();
    assert.equal(payload.code, "upstream_timeout_unconfirmed", method);
    assert.match(payload.detail, /may already have been saved/i);
    assert.doesNotMatch(payload.detail, /password|cookie|token/i);
  }
});
