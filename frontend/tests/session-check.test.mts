import { test } from "node:test";
import assert from "node:assert/strict";

import {
  SESSION_ATTEMPT_TIMEOUT_MS,
  SESSION_FINAL_ATTEMPT_TIMEOUT_MS,
  SESSION_MAX_ATTEMPTS,
  SESSION_MAX_RETRY_DELAY_MS,
  SESSION_MIN_RETRY_DELAY_MS,
  SESSION_PROXY_TIMEOUT_MS,
  SESSION_RETRY_DELAYS_MS,
  SESSION_TOTAL_BUDGET_MS,
  SessionCheckError,
  classifySessionStatus,
  isUnauthorizedError,
  parseRetryAfterMs,
  retryDelayAfter,
  retryDelayFor,
  runSessionCheck,
  safeNextPath,
  sessionAttemptTimeoutMs,
  toSessionCheckError,
} from "../src/lib/session-check.ts";

const waking = () => new SessionCheckError("waking", 0, "waking", true);

test("an expired session is never retried", async () => {
  let attempts = 0;
  const result = await runSessionCheck({
    attempt: async () => {
      attempts += 1;
      throw new SessionCheckError("signed out", 401, "unauthenticated", false);
    },
    wait: async () => assert.fail("a 401 must not wait for a retry"),
  });

  assert.equal(attempts, 1);
  assert.equal(result.ok, false);
  if (result.ok) return;
  assert.equal(result.failure.kind, "unauthenticated");
  assert.equal(result.attempts, 1);
});

test("a malformed 2xx session payload is not retried", () => {
  const error = toSessionCheckError(new SessionCheckError("unexpected", 502, "invalid", false));
  assert.equal(error.retryable, false);
  assert.equal(error.kind, "invalid");
});

test("gateway and transport failures are classified as a waking backend", () => {
  for (const status of [0, undefined, 408, 429, 500, 502, 503, 504]) {
    const classified = classifySessionStatus(status);
    assert.equal(classified.kind, "waking", `status ${String(status)}`);
    assert.equal(classified.retryable, true, `status ${String(status)}`);
    assert.ok(!classified.message.includes("cookie"), "message must not mention cookies");
  }
});

test("client and configuration errors are not retried", () => {
  for (const status of [400, 403, 404, 405, 409, 422]) {
    const classified = classifySessionStatus(status);
    assert.equal(classified.kind, "invalid", `status ${status}`);
    assert.equal(classified.retryable, false, `status ${status}`);
  }
});

test("the retry schedule grows and then stops", () => {
  assert.deepEqual(
    Array.from({ length: SESSION_MAX_ATTEMPTS }, (_, index) => retryDelayAfter(index + 1)),
    [...SESSION_RETRY_DELAYS_MS, null],
  );
  assert.equal(retryDelayAfter(SESSION_MAX_ATTEMPTS + 3), null);
});

test("a backend that never answers stops after a bounded number of attempts", async () => {
  let attempts = 0;
  const waits: number[] = [];
  const result = await runSessionCheck({
    attempt: async () => {
      attempts += 1;
      throw waking();
    },
    wait: async (delayMs) => {
      waits.push(delayMs);
    },
  });

  assert.equal(attempts, SESSION_MAX_ATTEMPTS);
  assert.equal(result.ok, false);
  assert.deepEqual(waits, [...SESSION_RETRY_DELAYS_MS]);
  assert.ok(SESSION_TOTAL_BUDGET_MS <= 65_000, "the whole check must finish inside ~a minute");
});

test("the total budget ends the check even when attempts remain", async () => {
  let clock = 0;
  let attempts = 0;
  const result = await runSessionCheck({
    attempt: async () => {
      attempts += 1;
      clock += 40_000;
      throw waking();
    },
    wait: async () => {},
    now: () => clock,
  });

  assert.equal(attempts, 2);
  assert.equal(result.ok, false);
});

test("a cold start that recovers on the second attempt succeeds", async () => {
  let attempts = 0;
  const waits: number[] = [];
  const result = await runSessionCheck({
    attempt: async () => {
      attempts += 1;
      if (attempts === 1) throw waking();
      return { ok: true };
    },
    wait: async (delayMs) => {
      waits.push(delayMs);
    },
  });

  assert.deepEqual(result, { ok: true, data: { ok: true }, attempts: 2 });
  assert.deepEqual(waits, [SESSION_RETRY_DELAYS_MS[0]]);
});

test("retry transitions are reported so the UI can show a waking state", async () => {
  const transitions: number[] = [];
  let attempts = 0;
  await runSessionCheck({
    attempt: async () => {
      attempts += 1;
      if (attempts < 2) throw waking();
      return "session";
    },
    wait: async () => {},
    onRetry: ({ nextAttempt }) => transitions.push(nextAttempt),
  });

  assert.deepEqual(transitions, [2]);
});

test("the browser waits longer than the proxy and the last attempt waits longest", () => {
  assert.ok(SESSION_ATTEMPT_TIMEOUT_MS > SESSION_PROXY_TIMEOUT_MS, "the proxy must answer first");
  assert.equal(sessionAttemptTimeoutMs(1), SESSION_ATTEMPT_TIMEOUT_MS);
  assert.equal(sessionAttemptTimeoutMs(SESSION_MAX_ATTEMPTS - 1), SESSION_ATTEMPT_TIMEOUT_MS);
  assert.equal(sessionAttemptTimeoutMs(SESSION_MAX_ATTEMPTS), SESSION_FINAL_ATTEMPT_TIMEOUT_MS);
  assert.ok(SESSION_FINAL_ATTEMPT_TIMEOUT_MS > SESSION_ATTEMPT_TIMEOUT_MS);
});

test("the whole check is bounded by a ceiling sized for a free cold start", () => {
  // 9 + 1.5 + 9 + 4 + 9 + 8 + 20 = 60.5 s
  assert.equal(SESSION_TOTAL_BUDGET_MS, 60_500);
  assert.ok(SESSION_TOTAL_BUDGET_MS > 45_000, "a 45 s ceiling can cut a cold start short");
  assert.ok(SESSION_TOTAL_BUDGET_MS <= 65_000, "but it must still end within about a minute");
});

test("a Retry-After from the proxy sets the next pause, inside safe bounds", () => {
  const withHeader = (ms?: number) => new SessionCheckError("waking", 503, "waking", true, ms);
  assert.equal(retryDelayFor(withHeader(3_000), 1), 3_000);
  assert.equal(retryDelayFor(withHeader(0), 1), SESSION_MIN_RETRY_DELAY_MS);
  assert.equal(retryDelayFor(withHeader(600_000), 1), SESSION_MAX_RETRY_DELAY_MS);
  // No header (or no more attempts) falls back to the local schedule.
  assert.equal(retryDelayFor(withHeader(undefined), 1), SESSION_RETRY_DELAYS_MS[0]);
  assert.equal(retryDelayFor(withHeader(3_000), SESSION_MAX_ATTEMPTS), null);
});

test("a Retry-After header is parsed as seconds or as an HTTP date", () => {
  assert.equal(parseRetryAfterMs("3"), 3_000);
  assert.equal(parseRetryAfterMs(" 2 "), 2_000);
  assert.equal(parseRetryAfterMs(null), undefined);
  assert.equal(parseRetryAfterMs(""), undefined);
  assert.equal(parseRetryAfterMs("soon"), undefined);
  assert.equal(parseRetryAfterMs(new Date(Date.now() - 5_000).toUTCString()), 0);
  assert.ok((parseRetryAfterMs(new Date(Date.now() + 5_000).toUTCString()) ?? 0) > 0);
});

test("the retry loop honours a Retry-After instead of its own schedule", async () => {
  const waits: number[] = [];
  const result = await runSessionCheck({
    attempt: async () => {
      throw new SessionCheckError("gateway", 503, "waking", true, 5_000);
    },
    wait: async (delayMs) => {
      waits.push(delayMs);
    },
  });

  assert.equal(result.ok, false);
  assert.deepEqual(waits, [5_000, 5_000, 5_000]);
});

test("only a 401 counts as an expired session", () => {
  assert.equal(isUnauthorizedError({ status: 401 }), true);
  assert.equal(isUnauthorizedError({ status: 500 }), false);
  assert.equal(isUnauthorizedError({ status: 403 }), false);
  assert.equal(isUnauthorizedError(new Error("Could not load this analysis.")), false);
  assert.equal(isUnauthorizedError(null), false);
  assert.equal(isUnauthorizedError(undefined), false);
});

test("the sign-in page is never used as its own return destination", () => {
  assert.equal(safeNextPath("/login"), null);
  assert.equal(safeNextPath("/login?next=%2Foverview"), null);
  assert.equal(safeNextPath("/login/"), null);
  assert.equal(safeNextPath("/login#form"), null);
  // A route that merely starts with the word must still be allowed.
  assert.equal(safeNextPath("/loginfo"), "/loginfo");
});

test("only same-origin absolute paths are accepted as a next destination", () => {
  assert.equal(safeNextPath("/overview"), "/overview");
  assert.equal(safeNextPath("/sales-analytics?tab=1"), "/sales-analytics?tab=1");
  assert.equal(safeNextPath(null), null);
  assert.equal(safeNextPath(""), null);
  assert.equal(safeNextPath("//evil.example"), null);
  assert.equal(safeNextPath("https://evil.example"), null);
  assert.equal(safeNextPath("/\\evil.example"), null);
  assert.equal(safeNextPath("javascript:alert(1)"), null);
  assert.equal(safeNextPath("/ok\\..\\x"), null);
});
