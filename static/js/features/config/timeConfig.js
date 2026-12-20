import { apiRequest } from "../../core/api.js";
import { confirmSaveChanges } from "../../core/confirmSave.js";

const ENDPOINT = "/api/config/time";

export function createTimeConfigController({ isAdmin, isUnlocked, requestUnlock }) {
  const get = (id) => document.getElementById(id);
  if (!get("ask-time-config")) return null;
  const fields = get("time-config-fields");
  const enabled = get("time-ask-enabled");
  const timezone = get("time-default-timezone");
  const provider = get("time-provider");
  const options = get("time-timezone-options");
  const status = get("time-config-status");
  const retry = get("btn-time-retry");
  const unlock = get("btn-time-unlock");
  let saved = null;
  let busy = false;
  let confirming = false;
  let generation = 0;

  function announce(message, error = false) {
    status.textContent = message;
    status.classList.toggle("text-rose-300", error);
    status.classList.toggle("text-slate-400", !error);
  }

  function syncAccess() {
    const canEdit = isAdmin && Boolean(saved) && isUnlocked();
    fields.disabled = busy || confirming || !canEdit;
    fields.setAttribute("aria-busy", String(busy));
    unlock.classList.toggle("hidden", busy || confirming || !isAdmin || !saved || canEdit);
  }

  function fill(value) {
    if (typeof value?.enabled !== "boolean" || typeof value.default_timezone !== "string"
      || !["system", "timeapi"].includes(value.provider)) {
      throw new Error("Máy chủ trả về cấu hình không hợp lệ.");
    }
    saved = value;
    enabled.checked = saved.enabled;
    timezone.value = saved.default_timezone;
    provider.value = saved.provider;
  }

  async function run(message, errorMessage, operation) {
    if (busy) return;
    const captured = generation;
    const isCurrent = () => captured === generation;
    busy = true;
    syncAccess();
    announce(message);
    try {
      await operation(isCurrent);
    } catch (error) {
      if (!isCurrent()) return;
      announce(`${errorMessage} ${error.code === "STEP_UP_REQUIRED" ? "Hãy xác thực lại." : error.message}`, true);
      if (!saved) retry.classList.remove("hidden");
    } finally {
      if (isCurrent()) {
        busy = false;
        syncAccess();
      }
    }
  }

  function load() {
    if (!isAdmin) {
      announce("Chỉ quản trị viên Dashboard mới có thể quản lý Time Integration.");
      return;
    }
    if (saved || busy) return;
    retry.classList.add("hidden");
    return run("Đang tải cấu hình thời gian…", "Không tải được cấu hình.", async (isCurrent) => {
      const data = await apiRequest(ENDPOINT, { cache: "no-store", signal: AbortSignal.timeout(15000) });
      if (!isCurrent()) return;
      fill(data.time);
      const zones = Array.isArray(data.timezones) ? data.timezones.slice(0, 1000) : [];
      options.replaceChildren(...zones.map((zone) => new Option(zone, zone)));
      announce(isUnlocked() ? "Đã tải cấu hình toàn cục." : "Xác thực lại để chỉnh sửa cấu hình.");
    });
  }

  retry.addEventListener("click", load);
  unlock.addEventListener("click", () => requestUnlock(() => {
    syncAccess();
    announce("Đã xác thực. Bạn có thể chỉnh sửa cấu hình.");
  }));
  get("btn-save-time").addEventListener("click", async () => {
    if (!isAdmin || !isUnlocked() || !saved || busy || confirming) return;
    const before = saved;
    const after = { enabled: enabled.checked, default_timezone: timezone.value.trim(), provider: provider.value };
    if (!after.default_timezone) return announce("Hãy nhập múi giờ mặc định.", true);
    const patch = Object.fromEntries(Object.entries(after).filter(([key, value]) => before[key] !== value));
    if (!Object.keys(patch).length) return announce("Không có thay đổi để lưu.");
    const captured = generation;
    confirming = true;
    syncAccess();
    try {
      await confirmSaveChanges({
        title: "Xác nhận lưu Time Integration",
        subtitle: "Thay đổi áp dụng cho /ask trên mọi máy chủ Discord.",
        before, after,
        labels: { enabled: "Tra cứu giờ hiện tại", default_timezone: "Múi giờ mặc định", provider: "Nguồn thời gian" },
        onConfirm: () => {
          if (captured !== generation) return;
          if (!isUnlocked()) return announce("Hãy xác thực lại trước khi lưu.", true);
          return run("Đang lưu cấu hình…", "Không lưu được cấu hình.", async (isCurrent) => {
            const data = await apiRequest(ENDPOINT, {
              method: "PUT", body: JSON.stringify(patch), signal: AbortSignal.timeout(15000),
            });
            if (!isCurrent()) return;
            fill(data.time);
            announce(data.persisted ? "Đã lưu cấu hình thời gian toàn cục."
              : "Đã áp dụng nhưng chưa đồng bộ lên Atlas. Cấu hình có thể mất nếu khởi động lại bot.");
          });
        },
      });
    } finally {
      if (captured === generation) {
        confirming = false;
        syncAccess();
      }
    }
  });

  function clear() {
    generation += 1;
    saved = null;
    busy = false;
    confirming = false;
    enabled.checked = false;
    timezone.value = "";
    provider.selectedIndex = 0;
    options.replaceChildren();
    retry.classList.add("hidden");
    announce("Xác thực để tải cấu hình.");
    syncAccess();
  }

  return { load, clear, syncAccess };
}
