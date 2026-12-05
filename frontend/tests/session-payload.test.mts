import { test } from "node:test";
import assert from "node:assert/strict";

import { SessionPayloadError, parseSessionPayload } from "../src/lib/session-payload.ts";

const valid = {
  user: {
    id: 7,
    email: "auditor@example.com",
    full_name: "Audit User",
    phone: null,
    account_status: "active",
  },
  role: "user" as const,
};

test("accepts a well-formed session payload", () => {
  assert.deepEqual(parseSessionPayload(valid), valid);
});

test("accepts the owner_admin role", () => {
  assert.equal(parseSessionPayload({ ...valid, role: "owner_admin" }).role, "owner_admin");
});

test("rejects an HTML error page served with HTTP 200", () => {
  assert.throws(() => parseSessionPayload("<html>not json</html>"), SessionPayloadError);
});

test("rejects empty and non-object payloads", () => {
  for (const payload of [null, undefined, "", 0, true]) {
    assert.throws(() => parseSessionPayload(payload), SessionPayloadError);
  }
});

test("rejects a payload without a user record", () => {
  assert.throws(() => parseSessionPayload({ role: "user" }), SessionPayloadError);
  assert.throws(() => parseSessionPayload({ user: null, role: "user" }), SessionPayloadError);
  assert.throws(() => parseSessionPayload({ user: "someone", role: "user" }), SessionPayloadError);
});

test("rejects a user record with missing or mistyped fields", () => {
  const broken = [
    { ...valid.user, id: "7" },
    { ...valid.user, email: 7 },
    { ...valid.user, full_name: null },
    { ...valid.user, id: undefined },
  ];
  for (const user of broken) {
    assert.throws(() => parseSessionPayload({ user, role: "user" }), SessionPayloadError);
  }
});

test("rejects unknown roles", () => {
  assert.throws(() => parseSessionPayload({ ...valid, role: "admin" }), SessionPayloadError);
  assert.throws(() => parseSessionPayload({ ...valid, role: undefined }), SessionPayloadError);
});

test("the error is retryable and never echoes the response body", () => {
  const error = new SessionPayloadError();
  assert.equal(error.status, 502);
  assert.ok(!error.message.includes("<html>"));
  assert.ok(!error.message.includes("auditor@example.com"));
});
