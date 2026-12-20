// Optional Chromium smoke test: provide the installed Playwright package path as argv[2].
const assert = require("node:assert/strict");
const { existsSync } = require("node:fs");
const { join } = require("node:path");
const { chromium } = require(process.argv[2] || "playwright");

async function main() {
  const browser = await chromium.launch();
  const root = join(__dirname, "..");
  try {
    for (const width of [390, 1440]) {
      const page = await browser.newPage({ viewport: { width, height: 850 } });
      page.setDefaultTimeout(10000);
      let unlocked = false;
      let initialFetch = true;
      let saved = { enabled: true, default_timezone: "Asia/Ho_Chi_Minh", provider: "system" };
      await page.route("**/*", async (route) => {
        const request = route.request();
        const url = new URL(request.url());
        if (url.hostname !== "time.test") return route.abort();
        const { pathname } = url;
        if (pathname === "/dashboard") return route.fulfill({ path: join(root, "static/spa/dashboard.html") });
        if (pathname.startsWith("/static/")) {
          const path = join(root, pathname.slice(1));
          return existsSync(path) ? route.fulfill({ path }) : route.fulfill({ status: 404 });
        }
        if (pathname === "/api/dashboard-bootstrap") return route.fulfill({ json: { is_admin: true } });
        if (pathname === "/api/csrf-token") return route.fulfill({ json: { csrf_token: "test-only" } });
        if (pathname === "/api/auth/step-up/status") return route.fulfill({ json: { unlocked, remaining_seconds: 60 } });
        if (pathname === "/api/auth/step-up/password") {
          unlocked = true;
          return route.fulfill({ json: { ok: true, expires_in: 60 } });
        }
        if (pathname === "/api/config/time") {
          if (initialFetch) {
            initialFetch = false;
            return route.fulfill({ status: 503, json: { detail: "Tạm thời không khả dụng." } });
          }
          if (request.method() === "PUT") {
            assert.equal(unlocked, true);
            const patch = request.postDataJSON();
            if (patch.default_timezone === "CST") return route.fulfill({ status: 400, json: { detail: "Múi giờ không hợp lệ." } });
            assert.deepEqual(patch, { enabled: false, default_timezone: "Asia/Tokyo", provider: "timeapi" });
            saved = { ...saved, ...patch };
          }
          return route.fulfill({ json: { ok: true, time: saved, persisted: true, timezones: ["Asia/Ho_Chi_Minh", "Asia/Tokyo", "UTC"] } });
        }
        return route.fulfill({ json: {} });
      });

      await page.goto("https://time.test/dashboard#ask", { waitUntil: "domcontentloaded" });
      const panel = page.locator("#ask-time-config");
      const status = panel.locator("#time-config-status");
      const enabled = panel.locator("#time-ask-enabled");
      await panel.getByRole("button", { name: "Tải lại" }).waitFor();
      assert.match(await status.textContent(), /Không tải được/);
      await panel.getByRole("button", { name: "Tải lại" }).click();
      const unlock = panel.getByRole("button", { name: "Xác thực để chỉnh sửa" });
      await unlock.waitFor();
      assert.equal(await enabled.isDisabled(), true);
      await unlock.click();
      await page.locator("#stepup-password-input").fill("only-a-fixture");
      await page.locator("#stepup-password-input").press("Enter");
      await enabled.uncheck();
      await panel.locator("#time-default-timezone").fill("CST");
      await panel.locator("#time-provider").selectOption("timeapi");
      const save = () => panel.getByRole("button", { name: "Lưu Time Integration" }).click();
      await save();
      await page.locator("#btn-submit-confirm-save").click();
      await panel.getByText(/Múi giờ không hợp lệ/).waitFor();
      await panel.locator("#time-default-timezone").fill("Asia/Tokyo");
      await save();
      await page.locator("#btn-submit-confirm-save").click();
      await panel.getByText("Đã lưu cấu hình thời gian toàn cục.", { exact: true }).waitFor();
      await page.reload({ waitUntil: "domcontentloaded" });
      await page.waitForFunction(() => document.getElementById("time-default-timezone").value === "Asia/Tokyo");
      assert.equal(await enabled.isChecked(), false);
      assert.equal(await panel.locator("#time-provider").inputValue(), "timeapi");
      assert.equal(await panel.evaluate((el) => el.scrollWidth <= el.clientWidth + 1), true);
      console.log(`Time Integration Dashboard passed at ${width}px`);
      await page.close();
    }
  } finally {
    await browser.close();
  }
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
