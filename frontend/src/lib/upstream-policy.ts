// Timeout policy for the same-origin proxy in front of the Python API.
//
// The browser only ever talks to this proxy, so the proxy decides how long an
// upstream call may take. Two budgets are deliberately different:
//
//   - the read-only session probe is short (FAST_PROBE_TIMEOUT_MS), so the
//     browser receives structured JSON before the serverless platform kills the
//     invocation and replaces the body with a gateway error page;
//   - a mutation keeps the long budget, because aborting a write can report a
//     failure for a change the backend already committed.
//
// The browser's own attempt budgets live in `session-check.ts` and are kept
// strictly larger than these, so the proxy's answer always wins the race.
// Framework free on purpose: this is unit tested without Next.js.

export const DEFAULT_UPSTREAM_TIMEOUT_MS = 60_000;

/** Read-only probe budget. Must stay below SESSION_ATTEMPT_TIMEOUT_MS (9 s). */
export const FAST_PROBE_TIMEOUT_MS = 7_000;

/**
 * Sign-in is the one write that has to absorb a cold start, because the user is
 * waiting on it with no workspace yet. It sits above the proxy's fast probes
 * but below the browser's 35 s sign-in budget.
 */
export const LOGIN_TIMEOUT_MS = 30_000;

/**
 * Registration code endpoints (`register`, `register/verify`,
 * `register/resend`) are user-facing writes too, and the page now waits at most
 * 45 s for them. The proxy answers first with a structured 504, so the browser
 * is told "reload and check" instead of an opaque network failure.
 */
export const OTP_TIMEOUT_MS = 40_000;

export function upstreamTimeoutMs(path: string[], method: string): number {
  const verb = method.toUpperCase();
  if (path[0] !== "auth") return DEFAULT_UPSTREAM_TIMEOUT_MS;
  if (verb === "GET" && path[1] === "session") return FAST_PROBE_TIMEOUT_MS;
  if (verb === "POST" && path[1] === "login") return LOGIN_TIMEOUT_MS;
  // `register`, `register/verify` and `register/resend` all share the prefix.
  if (verb === "POST" && path[1] === "register") return OTP_TIMEOUT_MS;
  return DEFAULT_UPSTREAM_TIMEOUT_MS;
}

export function failure(status: number, detail: string, code: string): Response {
  return Response.json(
    { detail, code },
    { status, headers: { "cache-control": "no-store", "retry-after": "3" } },
  );
}

/**
 * The response for an upstream timeout. A read can always be retried safely; a
 * write may already have been applied, so its message says so instead of
 * implying nothing happened.
 */
export function timeoutResponse(method: string): Response {
  const verb = method.toUpperCase();
  return verb === "GET" || verb === "HEAD"
    ? failure(504, "The analytics service is still starting up. Retry in a moment.", "upstream_timeout")
    : failure(
        504,
        "The analytics service did not answer in time. This change may already have been saved — reload and check before trying again.",
        "upstream_timeout_unconfirmed",
      );
}
