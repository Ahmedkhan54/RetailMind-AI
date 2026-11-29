import { mkdir } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { expect, request as apiRequest, test } from "@playwright/test";

// These tests register a disposable account against a LOCAL backend. They are
// opt-in so a normal `npm run test:e2e` can never write to production.
const allowRegistration = process.env.RETAILMIND_E2E_ALLOW_REGISTRATION === "1";
test.skip(!allowRegistration, "set RETAILMIND_E2E_ALLOW_REGISTRATION=1 with a disposable local backend");

const baseURL = process.env.PLAYWRIGHT_BASE_URL ?? `http://localhost:${process.env.PLAYWRIGHT_PORT ?? 3100}`;
// The saved state contains a live session cookie, so it is written outside the
// repository where it can never be committed by accident.
const statePath = path.join(tmpdir(), "retailmind-e2e", "responsive-state.json");

test.beforeAll(async () => {
  const stamp = `${Date.now()}.${Math.random().toString(36).slice(2, 8)}`;
  const api = await apiRequest.newContext({
    baseURL,
    // The shared state file does not exist yet; avoid inheriting test.use().
    storageState: { cookies: [], origins: [] },
  });
  try {
    const response = await api.post("/api/retailmind/auth/register", {
      data: {
        full_name: "Responsive Audit",
        email: `responsive.audit.${stamp}@example.com`,
        phone: null,
        password: `ResponsiveAudit!${stamp}`,
      },
      failOnStatusCode: false,
    });
    expect(response.status(), "disposable local registration should succeed").toBe(201);
    await mkdir(path.dirname(statePath), { recursive: true });
    await api.storageState({ path: statePath });
  } finally {
    await api.dispose();
  }
});

test.use({ storageState: statePath });

const viewports = [
  { name: "360px", width: 360, height: 800 },
  { name: "390px", width: 390, height: 844 },
  { name: "430px", width: 430, height: 932 },
  { name: "768px", width: 768, height: 1024 },
  { name: "1024px", width: 1024, height: 900 },
  { name: "1280px", width: 1280, height: 900 },
  { name: "1440px", width: 1440, height: 900 },
] as const;

for (const viewport of viewports) {
  test(`help, connections, and exports fit ${viewport.name} without clipping`, async ({ page }) => {
    test.setTimeout(90_000);
    await page.setViewportSize(viewport);

    for (const route of ["/help", "/data-connections", "/markdown-export"]) {
      await page.goto(route, { waitUntil: "domcontentloaded" });
      await expect(page.locator(".workspace-content")).toBeVisible();

      if (route === "/help") {
        await expect(page.getByRole("heading", { name: "How can we help?" })).toBeVisible();
        // Regression: /help used to fall through to the Data Connections page.
        await expect(page.locator(".settings-grid")).toHaveCount(0);
      }

      const metrics = await page.evaluate(() => {
        const grid = document.querySelector(".settings-grid");
        const columns = grid
          ? getComputedStyle(grid).gridTemplateColumns.split(" ").map((value) => Number.parseFloat(value))
          : [];
        const tiles = Array.from(document.querySelectorAll(".report-tile")).map((tile) => {
          const button = tile.querySelector("button");
          return {
            width: tile.getBoundingClientRect().width,
            buttonClip: button ? button.scrollWidth - button.clientWidth : 0,
          };
        });
        const clipped = Array.from(document.querySelectorAll("h1, h2, h3, button, a"))
          .filter((element) => {
            const style = getComputedStyle(element);
            return element.scrollWidth > element.clientWidth + 2 && style.overflow !== "visible";
          })
          .map((element) => (element.textContent ?? "").trim().slice(0, 40));
        return {
          pageOverflow: document.documentElement.scrollWidth - window.innerWidth,
          columns,
          tiles,
          clipped,
        };
      });

      expect(metrics.pageOverflow, `${route} page overflow`).toBeLessThanOrEqual(1);
      for (const width of metrics.columns) {
        expect(width, `${route} grid column collapsed`).toBeGreaterThanOrEqual(240);
      }
      for (const tile of metrics.tiles) {
        expect(tile.width, `${route} report tile width`).toBeGreaterThanOrEqual(250);
        expect(tile.buttonClip, `${route} report button clipping`).toBeLessThanOrEqual(1);
      }
      expect(metrics.clipped, `${route} clipped labels`).toEqual([]);
    }
  });
}

test("mobile drawer stays readable and traps the page behind it", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });

  for (const route of ["/overview", "/data-connections", "/markdown-export"]) {
    await page.goto(route, { waitUntil: "domcontentloaded" });
    await expect(page.locator(".workspace-content")).toBeVisible();
    await page.getByRole("button", { name: "Open navigation" }).click();

    const sheet = page.locator('[data-slot="sheet-content"]');
    await expect(sheet).toBeVisible();

    const state = await page.evaluate(() => {
      const sheetEl = document.querySelector('[data-slot="sheet-content"]');
      if (!sheetEl) return null;
      const style = getComputedStyle(sheetEl);
      const link = document.querySelector('.navigation-link:not([data-active="true"])');
      const channel = (value: number) => {
        const scaled = value / 255;
        return scaled <= 0.03928 ? scaled / 12.92 : ((scaled + 0.055) / 1.055) ** 2.4;
      };
      const luminance = (rgb: number[]) => 0.2126 * channel(rgb[0]) + 0.7152 * channel(rgb[1]) + 0.0722 * channel(rgb[2]);
      const parse = (value: string) => (value.match(/[\d.]+/g) ?? []).slice(0, 3).map(Number);
      const foreground = link ? luminance(parse(getComputedStyle(link).color)) : 0;
      // The sheet is either opaque or paints a dark gradient; both palettes are
      // dark greens, so contrast is checked against the lighter of the two.
      const backgrounds = style.backgroundColor === "rgba(0, 0, 0, 0)"
        ? [[26, 58, 42], [14, 61, 46]]
        : [parse(style.backgroundColor)];
      const ratios = backgrounds.map((rgb) => {
        const background = luminance(rgb);
        return (Math.max(foreground, background) + 0.05) / (Math.min(foreground, background) + 0.05);
      });
      const close = document.querySelector('[data-slot="sheet-close"]');
      return {
        background: style.backgroundColor,
        backgroundImage: style.backgroundImage,
        ratios,
        bodyOverflow: getComputedStyle(document.body).overflow,
        scrollY: window.scrollY,
        closeVisible: close ? close.getBoundingClientRect().width > 0 : false,
      };
    });

    expect(state).not.toBeNull();
    if (!state) continue;
    expect(state.background, `${route} sheet must not stay white`).not.toBe("rgb(255, 255, 255)");
    for (const ratio of state.ratios) {
      expect(ratio, `${route} drawer contrast`).toBeGreaterThanOrEqual(4.5);
    }
    expect(state.bodyOverflow, `${route} background scroll lock`).toBe("hidden");
    expect(state.closeVisible, `${route} close button visibility`).toBe(true);

    await page.mouse.move(370, 700);
    await page.mouse.wheel(0, 300);
    await page.waitForTimeout(200);
    expect(await page.evaluate(() => window.scrollY)).toBe(state.scrollY);

    await page.keyboard.press("Escape");
    await expect(sheet).toHaveCount(0);
  }
});

test("a non-JSON 200 session response is retryable instead of an error boundary", async ({ page }) => {
  await page.route("**/api/retailmind/auth/session", (route) =>
    route.fulfill({ status: 200, contentType: "text/html", body: "<html>gateway</html>" }),
  );
  await page.goto("/overview", { waitUntil: "domcontentloaded" });
  await expect(page.getByRole("button", { name: "Retry session check" })).toBeVisible({ timeout: 15_000 });
  await expect(page.getByText(/This page couldn.t load/i)).toHaveCount(0);
});

test("an unreachable session endpoint is retryable instead of spinning forever", async ({ page }) => {
  await page.route("**/api/retailmind/auth/session", (route) => route.abort("failed"));
  await page.goto("/overview", { waitUntil: "domcontentloaded" });
  await expect(page.getByRole("button", { name: "Retry session check" })).toBeVisible({ timeout: 15_000 });
  await expect(page.getByText("Checking your secure session")).toHaveCount(0);
});
