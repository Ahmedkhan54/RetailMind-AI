import { expect, test } from "@playwright/test";

// Regression coverage for session *recovery* (as opposed to the first check in
// session-bootstrap.spec.ts):
//
//   1. signing out and pressing Back must land on a real sign-in form, not a
//      skeleton that never resolves;
//   2. a cookie that expires while the tab is open must be detected from a data
//      401 and redirect to sign-in instead of leaving broken panels;
//   3. a 500 from a data endpoint is not an expired session and must not
//      redirect or trigger another session check;
//   4. `?next=/login` must never trap an authenticated user on the login page.

const SESSION = {
  user: {
    id: 7,
    email: "recovery.spec@retailmind.example",
    full_name: "Recovery Spec",
    phone: null,
    account_status: "active",
  },
  role: "user",
};

const json = (status: number, payload: unknown) => ({
  status,
  contentType: "application/json",
  body: JSON.stringify(payload),
});

/** Stable stubs every protected page in this spec needs. */
async function stubWorkspace(page: import("@playwright/test").Page) {
  await page.route("**/api/retailmind/datasets", (route) =>
    route.fulfill(json(200, { datasets: [] })),
  );
  await page.route("**/api/retailmind/datasets/history", (route) =>
    route.fulfill(json(200, { history: [] })),
  );
}

test("signing out then going Back resolves to sign in instead of a stuck skeleton", async ({ page }) => {
  let signedIn = true;
  await page.route("**/api/retailmind/auth/session", (route) =>
    route.fulfill(signedIn ? json(200, SESSION) : json(401, { detail: "Sign in to continue." })),
  );
  await page.route("**/api/retailmind/auth/logout", (route) => {
    signedIn = false;
    return route.fulfill(json(200, { ok: true }));
  });
  await stubWorkspace(page);

  await page.goto("/overview", { waitUntil: "domcontentloaded" });
  await expect(page.locator("main.workspace-content")).toHaveAttribute("aria-busy", "false", { timeout: 15_000 });

  // Push a second history entry so Back has a protected route to return to.
  await page.getByRole("link", { name: "Data Upload" }).first().click();
  await expect(page.getByRole("heading", { name: "Data Upload" })).toBeVisible();

  await page.getByRole("button", { name: "Sign out" }).click();
  await expect(page).toHaveURL(/\/login$/, { timeout: 15_000 });
  await expect(page.getByRole("heading", { name: "Welcome back" })).toBeVisible();

  // Back now restores /overview, whose session is gone.
  await page.goBack();

  await expect(page).toHaveURL(/\/login(\?|$)/, { timeout: 15_000 });
  await expect(page.getByRole("heading", { name: "Welcome back" })).toBeVisible();
  await expect(page.locator(".session-skeleton")).toHaveCount(0);
  await expect(page.getByText("Loading your workspace")).toHaveCount(0);
});

test("a session that expires while the tab is open redirects to sign in", async ({ page }) => {
  let sessionCalls = 0;
  await page.route("**/api/retailmind/auth/session", (route) => {
    sessionCalls += 1;
    // Valid on the first check, expired for every later one.
    return route.fulfill(sessionCalls === 1 ? json(200, SESSION) : json(401, { detail: "Sign in to continue." }));
  });
  await page.route("**/api/retailmind/datasets/history", (route) =>
    route.fulfill(json(401, { detail: "Sign in to continue." })),
  );
  await page.route("**/api/retailmind/datasets", (route) =>
    route.fulfill(json(200, { datasets: [] })),
  );

  await page.goto("/overview", { waitUntil: "domcontentloaded" });
  await expect(page.locator("main.workspace-content")).toHaveAttribute("aria-busy", "false", { timeout: 15_000 });

  // A protected page whose data request is rejected with 401.
  await page.getByRole("link", { name: "Data Upload" }).first().click();

  await expect(page).toHaveURL(/\/login\?next=%2Fupload$/, { timeout: 15_000 });
  await expect(page.getByRole("heading", { name: "Welcome back" })).toBeVisible();

  // One initial check plus the single expiry re-check, not a redirect loop.
  await page.waitForTimeout(2_000);
  expect(sessionCalls).toBeLessThanOrEqual(3);
});

test("a 500 from a data endpoint is not treated as an expired session", async ({ page }) => {
  let sessionCalls = 0;
  await page.route("**/api/retailmind/auth/session", (route) => {
    sessionCalls += 1;
    return route.fulfill(json(200, SESSION));
  });
  await page.route("**/api/retailmind/datasets/history", (route) =>
    route.fulfill(json(500, { detail: "Internal server error" })),
  );
  await page.route("**/api/retailmind/datasets", (route) =>
    route.fulfill(json(200, { datasets: [] })),
  );

  await page.goto("/overview", { waitUntil: "domcontentloaded" });
  await expect(page.locator("main.workspace-content")).toHaveAttribute("aria-busy", "false", { timeout: 15_000 });

  await page.getByRole("link", { name: "Data Upload" }).first().click();
  await expect(page.getByRole("heading", { name: "Data Upload" })).toBeVisible();

  // The page may show an error, but the user stays signed in on the page.
  await page.waitForTimeout(3_000);
  await expect(page).toHaveURL(/\/upload$/);
  expect(sessionCalls).toBe(1);
});

test("an authenticated user is never sent back to the login page by ?next=/login", async ({ page }) => {
  await page.route("**/api/retailmind/auth/session", (route) =>
    route.fulfill(json(401, { detail: "Sign in to continue." })),
  );
  await page.route("**/api/retailmind/auth/login", (route) =>
    route.fulfill(json(200, SESSION)),
  );
  await stubWorkspace(page);

  await page.goto("/login?next=/login", { waitUntil: "domcontentloaded" });
  // Wait for the session request (and therefore hydration) to settle: clicking
  // before hydration submits the form natively and reloads the page.
  await page.waitForLoadState("networkidle");
  await page.getByLabel("Work email").fill(SESSION.user.email);
  await page.getByLabel("Password", { exact: true }).fill("correct horse battery staple");
  await page.getByRole("button", { name: "Sign in to workspace" }).click();

  // The sign-in page is rejected as a destination: the fallback route wins.
  await expect(page).toHaveURL(/\/overview$/, { timeout: 15_000 });
  await expect(page.getByRole("heading", { name: "Overview dashboard" })).toBeVisible({ timeout: 15_000 });
});
