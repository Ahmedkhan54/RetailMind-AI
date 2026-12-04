// Policy for the first session check after the app loads.
//
// The browser talks to the Python analytics service through the same-origin
// Next.js proxy. On a free hosting instance that service can be asleep, and the
// first request has to wait for it to boot. The previous behaviour used a 20 s
// abort with a single 1.5 s SWR retry, so a cold start showed the same
// full-screen message for ~40 s and then a generic "unexpected response"
// error — with no way to tell a waking server from a broken one.
//
// Everything here is deliberate and bounded:
//   - each attempt aborts at SESSION_ATTEMPT_TIMEOUT_MS;
//   - at most SESSION_MAX_ATTEMPTS attempts, with a growing pause between them;
//   - authentication answers (401) are never retried;
//   - a malformed 2xx body is not retried either (it is not a cold start);
//   - the whole check can never exceed SESSION_TOTAL_BUDGET_MS.
// This module is framework free so the retry policy can be unit tested without
// a browser or a Next.js runtime.

/**
 * Per-attempt abort budget for the first attempts. A warm session response
 * takes well under a second, so this only ever elapses during a cold start.
 *
 * It is deliberately *larger* than SESSION_PROXY_TIMEOUT_MS: otherwise the
 * browser aborts a fraction before the proxy gives up, and the structured
 * 503/504 JSON the proxy builds never reaches the page (the browser sees an
 * opaque network failure instead).
 */
export const SESSION_ATTEMPT_TIMEOUT_MS = 9_000;

/** Upstream budget the Next.js proxy uses for the read-only session probe. */
export const SESSION_PROXY_TIMEOUT_MS = 7_000;

/**
 * The last attempt is allowed to run longer. A Render free instance that is
 * still booting can answer somewhere between 30 s and 60 s, and cutting that
 * attempt off at 9 s would fail the check seconds before it would have
 * succeeded.
 */
export const SESSION_FINAL_ATTEMPT_TIMEOUT_MS = 20_000;

/** Pause before attempt 2, 3 and 4. Nothing waits longer than 8 s. */
export const SESSION_RETRY_DELAYS_MS = [1_500, 4_000, 8_000] as const;

export const SESSION_MAX_ATTEMPTS = SESSION_RETRY_DELAYS_MS.length + 1;

/** A server-supplied Retry-After is honoured, but only inside these bounds. */
export const SESSION_MIN_RETRY_DELAY_MS = 1_000;
export const SESSION_MAX_RETRY_DELAY_MS = 8_000;

/** After this long, a check that is still running is reported as a cold start. */
export const SESSION_WAKING_AFTER_MS = 2_500;

/** Abort budget for one attempt. The final attempt gets the long budget. */
export function sessionAttemptTimeoutMs(attempt: number): number {
  return attempt >= SESSION_MAX_ATTEMPTS ? SESSION_FINAL_ATTEMPT_TIMEOUT_MS : SESSION_ATTEMPT_TIMEOUT_MS;
}

/**
 * Hard ceiling for the whole check: 9 s + 1.5 + 9 + 4 + 9 + 8 + 20 = 60.5 s.
 *
 * Sized for a Render free cold start (up to roughly a minute) while still
 * ending in a visible, retryable error — never a loop.
 */
export const SESSION_TOTAL_BUDGET_MS =
  SESSION_ATTEMPT_TIMEOUT_MS * (SESSION_MAX_ATTEMPTS - 1) +
  SESSION_FINAL_ATTEMPT_TIMEOUT_MS +
  SESSION_RETRY_DELAYS_MS.reduce((total, delay) => total + delay, 0);

export type SessionFailureKind =
  /** The server answered and says there is no valid session. */
  | "unauthenticated"
  /** No answer, timed out, or the gateway reported the backend is unavailable. */
  | "waking"
  /** The server answered with something that retrying cannot fix. */
  | "invalid";

const WAKING_MESSAGE =
  "The analytics server is waking up. A free instance can take up to a minute to start.";

export class SessionCheckError extends Error {
  readonly status?: number;
  readonly kind: SessionFailureKind;
  readonly retryable: boolean;
  /** The server's Retry-After, in milliseconds, when it sent one. */
  readonly retryAfterMs?: number;

  constructor(
    message: string,
    status: number | undefined,
    kind: SessionFailureKind,
    retryable: boolean,
    retryAfterMs?: number,
  ) {
    super(message);
    this.name = "SessionCheckError";
    this.status = status;
    this.kind = kind;
    this.retryable = retryable;
    this.retryAfterMs = retryAfterMs;
  }
}

export function isSessionCheckError(value: unknown): value is SessionCheckError {
  return value instanceof SessionCheckError;
}

/**
 * True only for an authentication decision. An ordinary API failure (500, 422,
 * a network drop) must never be mistaken for an expired session.
 */
export function isUnauthorizedError(value: unknown): boolean {
  return (value as { status?: unknown } | null)?.status === 401;
}

/**
 * Map an HTTP status to a user-facing failure.
 *
 * Only "the gateway/service is not ready yet" statuses are retried. A 401 is an
 * authentication decision and must be acted on immediately; any other 4xx is a
 * configuration or payload problem that a retry would only repeat.
 */
export function classifySessionStatus(status: number | undefined): {
  kind: SessionFailureKind;
  retryable: boolean;
  message: string;
} {
  if (status === 401) {
    return {
      kind: "unauthenticated",
      retryable: false,
      message: "Your session has ended. Sign in to continue.",
    };
  }
  if (status === undefined || status === 0) {
    return { kind: "waking", retryable: true, message: WAKING_MESSAGE };
  }
  if (status === 408 || status === 425 || status === 429 || status >= 500) {
    return { kind: "waking", retryable: true, message: WAKING_MESSAGE };
  }
  return {
    kind: "invalid",
    retryable: false,
    message: "The analytics service could not verify this session. Retry the check.",
  };
}

/** Delay before the attempt that follows `completedAttempts`, or null to stop. */
export function retryDelayAfter(completedAttempts: number): number | null {
  if (!Number.isFinite(completedAttempts) || completedAttempts < 1) return SESSION_RETRY_DELAYS_MS[0];
  return SESSION_RETRY_DELAYS_MS[completedAttempts - 1] ?? null;
}

/**
 * Read a Retry-After header (delay-seconds or an HTTP date) as milliseconds.
 * Returns undefined for anything unparseable, so the local schedule applies.
 */
export function parseRetryAfterMs(header: string | null | undefined): number | undefined {
  if (!header) return undefined;
  const trimmed = header.trim();
  if (!trimmed) return undefined;
  const seconds = Number(trimmed);
  if (Number.isFinite(seconds) && seconds >= 0) return Math.round(seconds * 1000);
  const date = Date.parse(trimmed);
  if (Number.isFinite(date)) return Math.max(0, date - Date.now());
  return undefined;
}

/**
 * Delay before the next attempt. The server's Retry-After wins over the local
 * schedule so the proxy and the client cannot contradict each other, clamped
 * so a hostile or broken header can never stall the check.
 */
export function retryDelayFor(failure: SessionCheckError, completedAttempts: number): number | null {
  const scheduled = retryDelayAfter(completedAttempts);
  if (scheduled === null) return null;
  const requested = failure.retryAfterMs;
  if (typeof requested === "number" && Number.isFinite(requested)) {
    return Math.min(Math.max(requested, SESSION_MIN_RETRY_DELAY_MS), SESSION_MAX_RETRY_DELAY_MS);
  }
  return scheduled;
}

export function toSessionCheckError(reason: unknown): SessionCheckError {
  if (isSessionCheckError(reason)) return reason;
  const status = (reason as { status?: unknown } | null)?.status;
  const resolved = typeof status === "number" ? status : undefined;
  const { kind, retryable, message } = classifySessionStatus(resolved);
  return new SessionCheckError(message, resolved, kind, retryable);
}

export type SessionCheckOptions<T> = {
  /** `attempt` is the 1-based index, so the caller can size its own abort budget. */
  attempt: (attempt: number) => Promise<T>;
  wait?: (delayMs: number) => Promise<void>;
  onRetry?: (info: { nextAttempt: number; delayMs: number }) => void;
  now?: () => number;
};

export type SessionCheckResult<T> =
  | { ok: true; data: T; attempts: number }
  | { ok: false; failure: SessionCheckError; attempts: number };

const defaultWait = (delayMs: number) => new Promise<void>((resolve) => setTimeout(resolve, delayMs));

/**
 * Run the session request under the bounded policy above.
 *
 * Returns the session on success, or the classified failure once retrying is
 * pointless or the budget is spent. It never loops indefinitely and never
 * retries an authentication answer.
 */
export async function runSessionCheck<T>(options: SessionCheckOptions<T>): Promise<SessionCheckResult<T>> {
  const clock = options.now ?? Date.now;
  const wait = options.wait ?? defaultWait;
  const startedAt = clock();
  let completed = 0;

  for (;;) {
    completed += 1;
    try {
      const data = await options.attempt(completed);
      return { ok: true, data, attempts: completed };
    } catch (reason) {
      const failure = toSessionCheckError(reason);
      const delay = retryDelayFor(failure, completed);
      const elapsed = clock() - startedAt;
      if (!failure.retryable || delay === null || elapsed + delay >= SESSION_TOTAL_BUDGET_MS) {
        return { ok: false, failure, attempts: completed };
      }
      options.onRetry?.({ nextAttempt: completed + 1, delayMs: delay });
      await wait(delay);
    }
  }
}

/**
 * Only same-origin absolute paths are accepted as a post-sign-in destination.
 * Anything else (a full URL, a protocol-relative path, an empty value) falls
 * back to the caller's default, so `?next=` can never redirect off-site.
 *
 * The sign-in page itself is rejected too: an authenticated user sent to
 * `/login?next=/login` would otherwise be redirected onto the same form forever.
 */
export function safeNextPath(raw: string | null | undefined): string | null {
  if (!raw) return null;
  const value = raw.trim();
  if (!value.startsWith("/") || value.startsWith("//") || value.startsWith("/\\")) return null;
  if (value.includes("://") || value.includes("\\")) return null;
  if (value === "/login" || /^\/login[/?#]/.test(value)) return null;
  return value;
}
