import { expect, test, type Page } from "@playwright/test";

// The registration form must never sign the user in: the account is created only
// after the emailed six-digit code is verified server-side. These tests pin the
// two-step UI contract against a stubbed auth API (no real account is created).

const SESSION = {
  user: {
    id: 12,
    email: "otp.spec@retailmind.example",
    full_name: "Otp Spec",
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

async function stubLoginPage(page: Page) {
  await page.route("**/api/retailmind/auth/session", (route) =>
    route.fulfill(json(401, { detail: "Sign in to continue." })),
  );
}

async function openRegistration(page: Page) {
  await page.goto("/login", { waitUntil: "domcontentloaded" });
  await page.waitForLoadState("networkidle");
  // Two controls share the label: the mode toggle and the submit button.
  await page.locator(".login-mode-toggle button", { hasText: "Create account" }).click();
  await expect(page.getByLabel("Full name")).toBeVisible();
}

async function fillRegistration(page: Page, email = SESSION.user.email) {
  await page.getByLabel("Full name").fill(SESSION.user.full_name);
  await page.getByLabel("Work email").fill(email);
  // The register label also contains "(12 characters minimum)", so target the field by id.
  await page.locator("#password").fill("CorrectHorse123!");
  await page.locator("button.login-submit").click();
}

async function enterOtp(page: Page, code: string) {
  for (const [index, digit] of Array.from(code).entries()) {
    await page.getByLabel(`Digit ${index + 1} of 6`).fill(digit);
  }
}

test("registration asks for the emailed code before creating a session", async ({ page }) => {
  await stubLoginPage(page);
  let registrationBody: Record<string, unknown> | null = null;
  let verifyBody: Record<string, unknown> | null = null;

  await page.route("**/api/retailmind/auth/register", async (route) => {
    registrationBody = route.request().postDataJSON();
    await route.fulfill(json(202, {
      verification_required: true,
      message: "Check your email for a six-digit verification code. It expires in 5 minutes.",
      expires_in_seconds: 300,
      resend_after_seconds: 60,
    }));
  });
  await page.route("**/api/retailmind/auth/register/verify", async (route) => {
    verifyBody = route.request().postDataJSON();
    await route.fulfill(json(201, SESSION));
  });
  await page.route("**/api/retailmind/datasets", (route) => route.fulfill(json(200, { datasets: [] })));

  await openRegistration(page);
  await fillRegistration(page);

  // Step 2: the verification screen, and still no session cookie / workspace.
  await expect(page.getByRole("heading", { name: "Check your email" })).toBeVisible();
  await expect(page.getByText(SESSION.user.email)).toBeVisible();
  await expect(page.getByRole("heading", { name: "Welcome back" })).toHaveCount(0);
  expect(registrationBody).toMatchObject({ full_name: SESSION.user.full_name, email: SESSION.user.email });
  // The start step never sends a code: only the email/password payload does.
  expect(registrationBody).not.toHaveProperty("otp");

  // Resend is on cooldown and the expiry countdown is visible.
  const resend = page.getByRole("button", { name: /Resend code in \d+s/ });
  await expect(resend).toBeDisabled();
  await expect(page.getByText(/Code expires in \d:\d\d/)).toBeVisible();

  await enterOtp(page, "482913");
  await expect(page.getByRole("button", { name: "Verify and create account" })).toBeEnabled();
  await page.getByRole("button", { name: "Verify and create account" }).click();

  await expect(page).toHaveURL(/\/overview$/, { timeout: 15_000 });
  await expect(page.getByRole("heading", { name: "Overview dashboard" })).toBeVisible({ timeout: 15_000 });
  expect(verifyBody).toMatchObject({ email: SESSION.user.email, otp: "482913" });
});

test("an incorrect code keeps the user on the verification step with an error", async ({ page }) => {
  await stubLoginPage(page);
  let verifyCalls = 0;
  await page.route("**/api/retailmind/auth/register", (route) =>
    route.fulfill(json(202, { verification_required: true, expires_in_seconds: 300, resend_after_seconds: 60 })),
  );
  await page.route("**/api/retailmind/auth/register/verify", (route) => {
    verifyCalls += 1;
    return route.fulfill(json(422, { detail: "That code is incorrect. Check the email and try again." }));
  });

  await openRegistration(page);
  await fillRegistration(page);
  await enterOtp(page, "000000");
  await page.getByRole("button", { name: "Verify and create account" }).click();

  await expect(page.locator(".login-error")).toContainText("incorrect");
  await expect(page).toHaveURL(/\/login$/);
  await expect(page.getByRole("heading", { name: "Check your email" })).toBeVisible();
  // The entered code is cleared so it cannot be resubmitted by accident.
  await expect(page.getByLabel("Digit 1 of 6")).toHaveValue("");
  expect(verifyCalls).toBe(1);
});

test("the six-digit field accepts a pasted code", async ({ page }) => {
  await stubLoginPage(page);
  await page.route("**/api/retailmind/auth/register", (route) =>
    route.fulfill(json(202, { verification_required: true, expires_in_seconds: 300, resend_after_seconds: 60 })),
  );

  await openRegistration(page);
  await fillRegistration(page);

  await page.getByLabel("Digit 1 of 6").evaluate((element: HTMLInputElement) => {
    const transfer = new DataTransfer();
    transfer.setData("text", "135790");
    element.dispatchEvent(new ClipboardEvent("paste", { clipboardData: transfer, bubbles: true }));
  });

  const digits = await Promise.all(
    [1, 2, 3, 4, 5, 6].map((index) => page.getByLabel(`Digit ${index} of 6`).inputValue()),
  );
  expect(digits.join("")).toBe("135790");
});

test("email can be corrected from the verification step", async ({ page }) => {
  await stubLoginPage(page);
  await page.route("**/api/retailmind/auth/register", (route) =>
    route.fulfill(json(202, { verification_required: true, expires_in_seconds: 300, resend_after_seconds: 60 })),
  );

  await openRegistration(page);
  await fillRegistration(page, "wrong@retailmind.example");
  await expect(page.getByRole("heading", { name: "Check your email" })).toBeVisible();

  await page.getByRole("button", { name: "Use a different email" }).click();
  await expect(page.getByRole("heading", { name: "Create your account" })).toBeVisible();
  await expect(page.getByLabel("Work email")).toBeVisible();
});
