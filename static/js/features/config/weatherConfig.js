import { apiRequest } from "../../core/api.js";
import { confirmSaveChanges } from "../../core/confirmSave.js";

const ENDPOINT = "/api/config/weather";
const FEATURE_KEYS = ["current", "forecast", "air_quality"];

function locationLabel(location) {
  return [...new Set([location?.name, location?.admin, location?.country].filter(Boolean))].join(", ");
}

export function createWeatherConfigController({ isAdmin, isUnlocked, requestUnlock }) {
  const panel = document.getElementById("ask-weather-config");
  if (!panel) return null;
  const get = (id) => document.getElementById(id);
  const fields = get("weather-config-fields");
  const status = get("weather-config-status");
  const retry = get("btn-weather-retry");
  const unlock = get("btn-weather-unlock");
  const query = get("weather-location-query");
  const results = get("weather-location-results");
  const select = get("btn-weather-location-select");
  const detail = get("weather-location-candidate-detail");
  const feature = (key) => get(`weather-feature-${key.replaceAll("_", "-")}`);
  const settings = ["language", "unit", "forecast_days", "fallback_city"];
  const setting = (key) => get(`weather-${key.replaceAll("_", "-")}`);
  let saved = null;
  // undefined leaves the persisted location unchanged; null explicitly clears it.
  let draftLocation;
  let candidates = [];
  let busy = false;
  let generation = 0;

  function announce(message, error = false) {
    status.textContent = message;
    status.classList.toggle("text-rose-300", error);
    status.classList.toggle("text-slate-400", !error);
  }

  function syncAccess() {
    const canEdit = isAdmin && isUnlocked();
    fields.disabled = !saved || busy || !canEdit;
    unlock.classList.toggle("hidden", !isAdmin || !saved || canEdit || busy);
    fields.setAttribute("aria-busy", String(busy));
  }

  function showLocation() {
    const location = draftLocation === undefined ? saved?.default_location : draftLocation;
    get("weather-default-location-display").textContent = locationLabel(location) || "Chưa đặt · dùng thành phố dự phòng";
    get("weather-default-location-region").textContent = [
      location?.timezone, draftLocation !== undefined ? "Chưa lưu" : null,
    ].filter(Boolean).join(" · ");
    get("btn-weather-location-clear").disabled = !location;
  }

  function fill(weather) {
    if (typeof weather?.enabled !== "boolean" || !weather.features) {
      throw new Error("Máy chủ trả về cấu hình không hợp lệ.");
    }
    saved = weather;
    draftLocation = undefined;
    get("weather-ask-enabled").checked = saved.enabled;
    for (const key of FEATURE_KEYS) feature(key).checked = saved.features[key];
    for (const key of settings) setting(key).value = String(saved[key]);
    const ttl = saved.ttl_seconds;
    const policy = saved.enabled ? "Đang bật trong /ask" : "Đang tắt trong /ask";
    get("weather-readonly-info").textContent = ttl
      ? `${policy} · Cache (giây): hiện tại ${ttl.current}, dự báo ${ttl.forecast}, AQI ${ttl.air_quality}.`
      : policy;
    showLocation();
  }

  async function run(message, errorMessage, action) {
    if (busy) return;
    const captured = generation;
    const isCurrent = () => captured === generation;
    busy = true;
    syncAccess();
    announce(message);
    try {
      await action(isCurrent);
    } catch (error) {
      if (!isCurrent()) return;
      const reason = error?.code === "STEP_UP_REQUIRED"
        ? "Xác thực đã hết hạn. Hãy xác thực lại rồi thử lại."
        : error?.message || "Vui lòng thử lại.";
      announce(`${errorMessage} ${reason}`, true);
      if (!saved) retry.classList.remove("hidden");
    } finally {
      if (isCurrent()) {
        busy = false;
        syncAccess();
      }
    }
  }

  function load() {
    syncAccess();
    if (!isAdmin) {
      announce("Chỉ quản trị viên Dashboard mới có thể xem và thay đổi cấu hình toàn cục.");
      return;
    }
    if (saved || busy) return;
    retry.classList.add("hidden");
    return run("Đang tải cấu hình thời tiết…", "Không tải được cấu hình.", async (isCurrent) => {
      const response = await apiRequest(ENDPOINT, { cache: "no-store", signal: AbortSignal.timeout(15000) });
      if (!isCurrent()) return;
      fill(response.weather);
      announce(isUnlocked() ? "Đã tải cấu hình toàn cục." : "Xác thực lại để chỉnh sửa hoặc tìm địa điểm.");
    });
  }

  function protectedAction(message, errorMessage, action) {
    if (!isAdmin || !saved || busy || !isUnlocked()) return;
    return run(message, errorMessage, action);
  }

  function updateCandidate() {
    const candidate = candidates.find((item) => item.candidate_id === results.value);
    select.disabled = !candidate;
    detail.textContent = locationLabel(candidate);
    return candidate;
  }

  function showCandidates(items) {
    candidates = items;
    results.replaceChildren(new Option(items.length ? "Chọn địa điểm" : "Không có kết quả", ""));
    for (const item of items) results.add(new Option(locationLabel(item), item.candidate_id));
    updateCandidate();
  }

  function search() {
    const text = query.value.trim();
    if (text.length < 2) return announce("Nhập ít nhất 2 ký tự để tìm địa điểm.", true);
    return protectedAction("Đang tìm địa điểm…", "Không tìm được địa điểm.", async (isCurrent) => {
      showCandidates([]);
      const response = await apiRequest(`${ENDPOINT}/location-search`, {
        method: "POST", body: JSON.stringify({ query: text }),
      });
      if (!isCurrent()) return;
      showCandidates(Array.isArray(response.candidates) ? response.candidates.slice(0, 10) : []);
      announce(candidates.length ? "Chọn kết quả để xác minh địa điểm." : "Không tìm thấy địa điểm. Hãy thử tên khác.");
    });
  }

  retry.addEventListener("click", load);
  unlock.addEventListener("click", () => requestUnlock(() => {
    syncAccess();
    announce("Đã xác thực. Bạn có thể chỉnh sửa cấu hình.");
  }));
  get("btn-weather-location-search").addEventListener("click", search);
  query.addEventListener("keydown", (event) => {
    if (event.key !== "Enter") return;
    event.preventDefault();
    search();
  });
  results.addEventListener("change", updateCandidate);
  select.addEventListener("click", () => {
    const candidate = updateCandidate();
    if (!candidate) return;
    protectedAction("Đang xác minh địa điểm…", "Không xác minh được địa điểm.", async (isCurrent) => {
      const response = await apiRequest(`${ENDPOINT}/location-resolve`, {
        method: "POST", body: JSON.stringify({ candidate_id: candidate.candidate_id }),
      });
      if (!isCurrent()) return;
      if (typeof response.location?.location_id !== "string" || !response.location.location_id) {
        throw new Error("Máy chủ không trả về mã địa điểm đã xác minh.");
      }
      draftLocation = response.location;
      showLocation();
      showCandidates([]);
      announce("Đã xác minh địa điểm. Bấm Lưu để áp dụng.");
    });
  });
  get("btn-weather-location-clear").addEventListener("click", () => {
    draftLocation = null;
    showLocation();
    announce("Bấm Lưu để xóa địa điểm mặc định.");
  });
  get("btn-save-weather").addEventListener("click", async () => {
    if (!isAdmin || !isUnlocked() || !saved || busy) return;
    const patch = {};
    const enabled = get("weather-ask-enabled").checked;
    if (enabled !== saved.enabled) patch.enabled = enabled;
    const featureChanges = Object.fromEntries(FEATURE_KEYS.map((key) => [key, feature(key).checked])
      .filter(([key, checked]) => checked !== saved.features[key]));
    if (Object.keys(featureChanges).length) patch.features = featureChanges;
    for (const key of settings) {
      const value = key === "forecast_days" ? Number(setting(key).value) : setting(key).value;
      if (value !== saved[key]) patch[key] = value;
    }
    if (draftLocation !== undefined) patch.default_location_id = draftLocation?.location_id ?? null;
    if (!Object.keys(patch).length) return announce("Không có thay đổi để lưu.");

    const before = {
      enabled: saved.enabled, features: saved.features,
      ...Object.fromEntries(settings.map((key) => [key, saved[key]])),
      location: locationLabel(saved.default_location) || "Chưa đặt",
    };
    const after = { ...before, ...patch, features: { ...before.features, ...patch.features } };
    delete after.default_location_id;
    if (draftLocation !== undefined) {
      after.location = locationLabel(draftLocation) || "Chưa đặt";
      if (after.location === before.location && draftLocation) after.location += " (đã xác minh lại)";
    }
    const captured = generation;
    await confirmSaveChanges({
      title: "Xác nhận lưu Weather Integration",
      subtitle: "Chỉ cập nhật mặc định toàn cục và chính sách công cụ thời tiết trong /ask.",
      before, after,
      labels: {
        enabled: "Tích hợp /ask", "features.current": "Thời tiết hiện tại", "features.forecast": "Dự báo",
        "features.air_quality": "Chất lượng không khí", language: "Ngôn ngữ", unit: "Đơn vị",
        forecast_days: "Số ngày dự báo", fallback_city: "Thành phố dự phòng", location: "Địa điểm mặc định",
      },
      onConfirm: () => {
        if (captured !== generation) return;
        if (!isUnlocked()) return announce("Cần xác thực lại trước khi lưu.", true);
        return protectedAction("Đang lưu cấu hình…", "Không lưu được cấu hình.", async (isCurrent) => {
          const response = await apiRequest(ENDPOINT, { method: "PUT", body: JSON.stringify(patch) });
          if (!isCurrent()) return;
          fill(response.weather);
          announce("Đã lưu cấu hình thời tiết toàn cục.");
        });
      },
    });
  });

  function clear() {
    generation += 1;
    busy = false;
    saved = null;
    draftLocation = undefined;
    query.value = "";
    get("weather-ask-enabled").checked = false;
    for (const key of FEATURE_KEYS) feature(key).checked = false;
    for (const key of settings) setting(key).selectedIndex = 0;
    showCandidates([]);
    showLocation();
    get("weather-readonly-info").textContent = "";
    retry.classList.add("hidden");
    announce("Cấu hình thời tiết chưa được tải.");
    syncAccess();
  }

  return { load, syncAccess, clear };
}
