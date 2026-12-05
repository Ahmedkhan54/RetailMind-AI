import { expect, test } from "@playwright/test";

// Regression coverage for the initial session check.
//
// The production symptom was a full-screen "Checking your secure session…"
// message that stayed up while a sleeping free backend was contacted. These
// tests pin the replacement contract: the shell paints immediately with a
// skeleton, a slow backend is announced as a waking server with a retry, an
// expired session redirects, and the session endpoint is not called twice for
// one page load.

const SESSION = {
  user: {
    id: 7,
    email: "session.spec@retailmind.example",
    full_name: "Session Spec",
    phone: null,
    account_status: "active",
  },
  role: "user",
};

test("the workspace shell and skeleton render before the session resolves", async ({ page }) => {
  await page.route("**/api/retailmind/auth/session", async (route) => {
    await new Promise((resolve) => setTimeout(resolve, 1500));
    await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(SESSION) });
  });

  await page.goto("/overview", { waitUntil: "domcontentloaded" });

  // The chrome is visible while the request is still in flight, and the
  // placeholder is a layout skeleton rather than a blank page.
  const content = page.locator("main.workspace-content");
  await expect(page.locator(".app-sidebar")).toBeVisible({ timeout: 5_000 });
  await expect(page.locator(".session-skeleton")).toBeVisible({ timeout: 5_000 });
  await expect(content).toHaveAttribute("aria-busy", "true");
  await expect(content).toContainText("Loading your workspace");

  // Protected content stays out of the document until the session is confirmed.
  await expect(content).not.toContainText("Executive intelligence");

  // Once the session resolves the shell reports itself ready and renders the
  // real page (an overview of the active dataset, or the empty-state dashboard).
  await expect(content).toHaveAttribute("aria-busy", "false", { timeout: 15_000 });
  await expect(page.locator(".session-skeleton")).toHaveCount(0);
  await expect(content).not.toContainText("Loading your workspace");
});

test("a sleeping backend is announced with a retry instead of an endless spinner", async ({ page }) => {
  let calls = 0;
  await page.route("**/api/retailmind/auth/session", (route) => {
    calls += 1;
    return route.abort("failed");
  });

  await page.goto("/overview", { waitUntil: "domcontentloaded" });

  await expect(page.getByText("Waking up the server…")).toBeVisible({ timeout: 10_000 });
  await expect(page.getByRole("button", { name: "Retry session check" })).toBeVisible();
  await expect(page.getByText("Checking your secure session")).toHaveCount(0);
  await expect(page.locator(".session-skeleton")).toBeVisible();

  // The check retries on its own, but never loops uncontrolled.
  await page.waitForTimeout(12_000);
  expect(calls).toBeGreaterThanOrEqual(2);
  expect(calls).toBeLessThanOrEqual(4);
});

test("an expired session redirects to sign in with a return path", async ({ page }) => {
  let calls = 0;
  await page.route("**/api/retailmind/auth/session", (route) => {
    calls += 1;
    return route.fulfill({ status: 401, contentType: "application/json", body: JSON.stringify({ detail: "Sign in to continue." }) });
  });

  await page.goto("/sales-analytics", { waitUntil: "domcontentloaded" });
  await expect(page).toHaveURL(/\/login\?next=%2Fsales-analytics$/, { timeout: 10_000 });

  await expect(page.getByRole("heading", { name: "Welcome back" })).toBeVisible();

  // A 401 is an authentication decision: it must not be retried, and the
  // redirect must not trigger a second session request.
  await page.waitForTimeout(3_000);
  expect(calls).toBe(1);
});

test("signing in is never disabled while the session check is pending", async ({ page }) => {
  await page.route("**/api/retailmind/auth/session", async (route) => {
    await new Promise((resolve) => setTimeout(resolve, 9_000));
    await route.fulfill({ status: 401, contentType: "application/json", body: JSON.stringify({ detail: "Sign in to continue." }) });
  });

  await page.goto("/login", { waitUntil: "domcontentloaded" });
  await expect(page.getByRole("heading", { name: "Welcome back" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Sign in to workspace" })).toBeEnabled();
});

test("a valid session loads a directly opened protected route after refresh", async ({ page }) => {
  await page.route("**/api/retailmind/auth/session", (route) =>
    route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(SESSION) }),
  );
  await page.route("**/api/retailmind/datasets", (route) =>
    route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ datasets: [] }) }),
  );

  await page.goto("/help", { waitUntil: "domcontentloaded" });
  await expect(page.getByRole("heading", { name: "How can we help?" })).toBeVisible({ timeout: 15_000 });

  await page.reload({ waitUntil: "domcontentloaded" });
  await expect(page.getByRole("heading", { name: "How can we help?" })).toBeVisible({ timeout: 15_000 });
  await expect(page.getByRole("button", { name: "Retry session check" })).toHaveCount(0);
});
