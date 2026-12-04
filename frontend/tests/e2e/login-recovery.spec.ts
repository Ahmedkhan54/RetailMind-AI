import { expect, test, type Page } from "@playwright/test";

// Email links open /login with `?action=…&token=…`. The page is statically
// prerendered, so the link can only be applied after mount; reading `window`
// during the first render used to make the server HTML and the client render
// disagree (a hydration error) on every reset or verification link.
//
// These tests pin the recovery entry points: the right form appears, no
// hydration error is logged, and the token is posted to the right endpoint.

const TOKEN = "a".repeat(48);

const json = (status: number, payload: unknown) => ({
  status,
  contentType: "application/json",
  body: JSON.stringify(payload),
});

function collectErrors(page: Page): string[] {
  const errors: string[] = [];
  page.on("console", (message) => {
    if (message.type() === "error") errors.push(message.text());
    });
  page.on("pageerror", (error) => errors.push(error.message));
  return errors;
}

async function stubSignedOut(page: Page) {
  await page.route("**/api/retailmind/auth/session", (route) =>
    route.fulfill(json(401, { detail: "Sign in to continue." })),
  );
}

async function open(page: Page, query: string) {
  await stubSignedOut(page);
  await page.goto(`/login${query}`, { waitUntil: "domcontentloaded" });
  await page.waitForLoadState("networkidle");
}

test("a password-reset link renders the reset form without a hydration error", async ({ page }) => {
  const errors = collectErrors(page);
  await open(page, `?action=password-reset&token=${TOKEN}`);

  await expect(page.getByRole("heading", { name: "Choose a new password" })).toBeVisible();
  await expect(page.locator("#confirm-password")).toBeVisible();
  // The email field belongs to the request step, not the reset step.
  await expect(page.locator("#email")).toHaveCount(0);
  expect(errors.filter((text) => /hydrat/i.test(text))).toEqual([]);
});

test("the reset form posts the token and then returns to sign in", async ({ page }) => {
  const errors = collectErrors(page);
  let body: Record<string, unknown> | null = null;
  await page.route("**/api/retailmind/auth/password-reset/confirm", async (route) => {
    body = route.request().postDataJSON();
    await route.fulfill(json(200, { ok: true, message: "Password updated. Sign in with your new password." }));
  });
  await open(page, `?action=password-reset&token=${TOKEN}`);

  await page.locator("#password").fill("CorrectHorse123!");
  await page.locator("#confirm-password").fill("CorrectHorse123!");
  await page.locator("button.login-submit").click();

  await expect(page.locator(".login-notice")).toContainText("Password updated");
  expect(body).toMatchObject({ token: TOKEN, new_password: "CorrectHorse123!" });
  expect(body).not.toHaveProperty("email");
  // A completed recovery returns to the ordinary sign-in form.
  await expect(page.getByRole("heading", { name: "Welcome back" })).toBeVisible();
  expect(errors.filter((text) => /hydrat/i.test(text))).toEqual([]);
});

test("an email-verification link renders the confirm step and posts the token", async ({ page }) => {
  const errors = collectErrors(page);
  let body: Record<string, unknown> | null = null;
  await page.route("**/api/retailmind/auth/email-verification/confirm", async (route) => {
    body = route.request().postDataJSON();
    await route.fulfill(json(200, { ok: true, message: "Your email address has been confirmed." }));
  });
  await open(page, `?action=email-verification&token=${TOKEN}`);

  await expect(page.getByRole("heading", { name: "Confirm your email" })).toBeVisible();
  await expect(page.locator("#password")).toHaveCount(0);
  await page.locator("button.login-submit").click();

  await expect(page.locator(".login-notice")).toContainText("confirmed");
  expect(body).toMatchObject({ token: TOKEN });
  await expect(page.getByRole("heading", { name: "Welcome back" })).toBeVisible();
  expect(errors.filter((text) => /hydrat/i.test(text))).toEqual([]);
});

test("a token without a known action leaves the sign-in form in place", async ({ page }) => {
  await open(page, `?token=${TOKEN}`);

  await expect(page.getByRole("heading", { name: "Welcome back" })).toBeVisible();
  await expect(page.locator("#email")).toBeVisible();
});

test("a reset link without a token never shows the reset form", async ({ page }) => {
  await open(page, "?action=password-reset");

  await expect(page.getByRole("heading", { name: "Welcome back" })).toBeVisible();
  await expect(page.locator("#email")).toBeVisible();
});
