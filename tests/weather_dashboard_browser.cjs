// Optional Chromium smoke test. Pass the path to an installed playwright package if needed.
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
      page.setDefaultTimeout(8000);
      let unlocked = false;
      let firstLoad = true;
      let weather = {
        enabled: true, features: { current: true, forecast: true, air_quality: true },
        language: "vi", unit: "celsius", forecast_days: 3, fallback_city: "ho_chi_minh",
        default_location: null,
      };
      const location = { location_id: "verified-hanoi", name: "Hanoi", admin: "Hanoi", country: "Vietnam" };
      await page.route("**/*", async (route) => {
        const request = route.request();
        const url = new URL(request.url());
        if (url.hostname !== "weather.test") return route.abort();
        const { pathname } = url;
        if (pathname === "/dashboard") return route.fulfill({ path: join(root, "static/spa/dashboard.html") });
        if (pathname.startsWith("/static/")) {
          const path = join(root, pathname.slice(1));
          return existsSync(path) ? route.fulfill({ path }) : route.fulfill({ status: 404 });
        }
        if (pathname === "/api/dashboard-bootstrap") return route.fulfill({ json: { is_admin: true } });
        if (pathname === "/api/csrf-token") return route.fulfill({ json: { csrf_token: "test-only" } });
        if (pathname === "/api/auth/step-up/status") {
          return route.fulfill({ json: { unlocked, remaining_seconds: 60 } });
        }
        if (pathname === "/api/auth/step-up/password") {
          unlocked = true;
          return route.fulfill({ json: { ok: true, expires_in: 60 } });
        }
        if (pathname === "/api/config/weather") {
          if (request.method() === "PUT") {
            assert.equal(unlocked, true);
            const { default_location_id, ...patch } = request.postDataJSON();
            assert.equal(default_location_id, location.location_id);
            weather = { ...weather, ...patch, default_location: location };
          } else if (firstLoad) {
            firstLoad = false;
            return route.fulfill({ status: 503, json: { detail: "Tạm thời không khả dụng." } });
          }
          return route.fulfill({ json: { ok: true, weather } });
        }
        if (pathname === "/api/config/weather/location-search") {
          assert.equal(request.postDataJSON().query, "Hanoi");
          return route.fulfill({ json: { ok: true, candidates: [{ ...location, candidate_id: "hanoi" }] } });
        }
        if (pathname === "/api/config/weather/location-resolve") {
          assert.equal(request.postDataJSON().candidate_id, "hanoi");
          return route.fulfill({ json: { ok: true, location } });
        }
        return route.fulfill({ json: {} });
      });

      await page.goto("https://weather.test/dashboard#ask", { waitUntil: "domcontentloaded" });
      const panel = page.locator("#ask-weather-config");
      const status = panel.locator("#weather-config-status");
      const checkbox = panel.locator("#weather-ask-enabled");
      const retry = panel.getByRole("button", { name: "Thử tải lại" });
      await retry.waitFor();
      assert.match(await status.textContent(), /Không tải được/);
      await retry.click();
      const unlock = panel.getByRole("button", { name: "Xác thực để chỉnh sửa" });
      await unlock.waitFor();
      assert.equal(await checkbox.isDisabled(), true);
      await unlock.click();
      await page.locator("#stepup-password-input").fill("only-a-fixture");
      await page.locator("#stepup-password-input").press("Enter");
      await panel.locator('label[for="weather-ask-enabled"]').click();
      await panel.locator("#weather-feature-forecast").uncheck();
      for (const [id, value] of [["language", "en"], ["unit", "fahrenheit"], ["forecast-days", "7"]]) {
        await panel.locator(`#weather-${id}`).selectOption(value);
      }
      await panel.getByRole("searchbox").fill("Hanoi");
      await panel.getByRole("button", { name: "Tìm địa điểm thời tiết" }).click();
      await panel.locator("#weather-location-results").selectOption("hanoi");
      await panel.getByRole("button", { name: "Chọn kết quả" }).click();
      await panel.getByText("Chưa lưu", { exact: true }).waitFor();
      await panel.getByRole("button", { name: "Lưu Weather Integration" }).click();
      await page.locator("#btn-submit-confirm-save").click();
      await page.waitForFunction(() => document.getElementById("weather-config-status").textContent === "Đã lưu cấu hình thời tiết toàn cục.");

      await page.reload({ waitUntil: "domcontentloaded" });
      await panel.getByText("Hanoi, Vietnam", { exact: true }).waitFor();
      assert.equal(await checkbox.isChecked(), false);
      assert.equal(await panel.locator("#weather-feature-forecast").isChecked(), false);
      assert.equal(await panel.locator("#weather-language").inputValue(), "en");
      assert.equal(await panel.locator("#weather-unit").inputValue(), "fahrenheit");
      assert.equal(await panel.locator("#weather-forecast-days").inputValue(), "7");
      assert.equal(await panel.evaluate((el) => el.scrollWidth <= el.clientWidth + 1), true);
      console.log(`Weather Dashboard smoke passed at ${width}px`);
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
