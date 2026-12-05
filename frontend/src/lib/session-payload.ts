export type SessionData = {
  user: {
    id: number;
    email: string;
    full_name: string;
    phone: string | null;
    account_status: string;
  };
  role: "owner_admin" | "user";
};

export class SessionPayloadError extends Error {
  readonly status = 502;

  constructor() {
    super("The analytics service returned an unexpected response. Check that the Python API is running, then retry.");
    this.name = "SessionPayloadError";
  }
}

// A 2xx response is not proof of a valid session: a proxy, CDN or captive portal
// can return an HTML page with a 200 status. Without this guard a malformed body
// would reach the renderer and crash into Next's error boundary instead of the
// retryable session screen.
export function parseSessionPayload(payload: unknown): SessionData {
  if (!payload || typeof payload !== "object") throw new SessionPayloadError();
  const value = payload as Record<string, unknown>;
  const user = value.user;
  if (!user || typeof user !== "object") throw new SessionPayloadError();
  const userRecord = user as Record<string, unknown>;
  if (
    typeof userRecord.id !== "number" ||
    typeof userRecord.email !== "string" ||
    typeof userRecord.full_name !== "string" ||
    (value.role !== "owner_admin" && value.role !== "user")
  ) {
    throw new SessionPayloadError();
  }
  return payload as SessionData;
}
