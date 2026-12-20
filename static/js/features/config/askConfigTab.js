/**
 * Bộ điều khiển Tab 2: Điền dữ liệu và lưu cấu hình lệnh /ask cùng cấu hình phiên chat (qua hộp thoại xác nhận Before/After).
 */

import { apiRequest, showToast } from "../../core/api.js";
import { confirmSaveChanges } from "../../core/confirmSave.js";

const DEFAULT_BUDGET_MODEL = "__default__";
const ELEMENT_MODEL_NAME = /(?:^|[^a-z])(hydrogen|helium|lithium)(?:$|[^a-z])/i;
const BUDGET_TIERS = ["low", "medium", "high", "xhigh"];

function normalizeThinkingBudgetProfiles(rawBudgets) {
  const budgets = structuredClone(rawBudgets || {});
  if (!budgets.models || typeof budgets.models !== "object" || Array.isArray(budgets.models)) return budgets;

  const normalized = {};
  for (const [rawId, profile] of Object.entries(budgets.models)) {
    const modelId = rawId.toLowerCase() === "gemini-4-helium" ? "gemini-helium" : rawId;
    const existing = normalized[modelId] || {};
    normalized[modelId] = modelId === rawId ? { ...existing, ...profile } : { ...profile, ...existing };
  }
  budgets.models = normalized;
  return budgets;
}

export function createAskConfigTabController({ onConfigSaved, isAdmin = false }) {
  let initialState = null;
  let thinkingBudgets = {};
  let modelsReady = false;
  let modelCatalog = new Map();
  let weatherInitialState = null;
  let weatherProjection = null;
  let weatherCandidates = new Map();
  let stagedDefaultLocationId = null;
  let stagedLocationLabel = "";
  let weatherLocationTouched = false;
  let weatherRequestSequence = 0;

  function weatherLocationLabel(location) {
    if (!location || typeof location !== "object") return "";
    return [location.name, location.admin, location.country].filter((part) => typeof part === "string" && part.trim()).join(" · ");
  }

  function weatherReadFormState() {
    const baseLocation = weatherLocationLabel(weatherProjection?.default_location);
    return {
      enabled: document.getElementById("weather-ask-enabled").checked,
      features: {
        current: document.getElementById("weather-feature-current").checked,
        forecast: document.getElementById("weather-feature-forecast").checked,
        air_quality: document.getElementById("weather-feature-air-quality").checked,
      },
      language: document.getElementById("weather-language").value,
      unit: document.getElementById("weather-unit").value,
      forecast_days: Number(document.getElementById("weather-forecast-days").value),
      fallback_city: document.getElementById("weather-fallback-city").value,
      default_location_label: weatherLocationTouched
        ? stagedLocationLabel
        : baseLocation,
    };
  }

  function renderWeatherProjection(weather) {
    weatherProjection = weather || {};
    document.getElementById("weather-ask-enabled").checked = weatherProjection.enabled !== false;
    document.getElementById("weather-feature-current").checked = weatherProjection.features?.current !== false;
    document.getElementById("weather-feature-forecast").checked = weatherProjection.features?.forecast !== false;
    document.getElementById("weather-feature-air-quality").checked = weatherProjection.features?.air_quality !== false;
    document.getElementById("weather-language").value = weatherProjection.language || "follow_user";
    document.getElementById("weather-unit").value = weatherProjection.unit || "celsius";
    document.getElementById("weather-forecast-days").value = String(weatherProjection.forecast_days || 3);
    document.getElementById("weather-fallback-city").value = weatherProjection.fallback_city || "ho_chi_minh";
    stagedDefaultLocationId = null;
    stagedLocationLabel = "";
    weatherLocationTouched = false;
    renderWeatherLocation();
    const ttl = weatherProjection.ttl_seconds || {};
    const minutes = (seconds) => Number.isFinite(Number(seconds)) ? `${Math.round(Number(seconds) / 60)} min` : "—";
    const askStatus = weatherProjection.status?.ask_policy === "disabled" ? "ASK tool policy: tắt" : "ASK tool policy: bật";
    const locationStatus = weatherProjection.status?.default_location === "configured" ? "đã đặt mặc định toàn cục" : "chưa đặt địa điểm mặc định";
    document.getElementById("weather-readonly-info").textContent =
      `${askStatus} · ${locationStatus} · Cache: hiện tại ${minutes(ttl.current)}, dự báo ${minutes(ttl.forecast)}, AQI ${minutes(ttl.air_quality)} · vị trí đã xác minh ${minutes(ttl.verified_location)} · lựa chọn tìm kiếm ${minutes(ttl.search_selection)}.`;
    weatherInitialState = weatherReadFormState();
  }

  function renderWeatherLocation() {
    const display = document.getElementById("weather-default-location-display");
    const region = document.getElementById("weather-default-location-region");
    if (weatherLocationTouched) {
      display.textContent = stagedLocationLabel || "Chưa đặt · dùng thành phố dự phòng";
      region.textContent = stagedLocationLabel ? "Lựa chọn mới · sẽ áp dụng sau khi lưu" : "Đã yêu cầu xóa mặc định toàn cục";
      return;
    }
    const location = weatherProjection?.default_location;
    display.textContent = weatherLocationLabel(location) || "Chưa đặt · dùng thành phố dự phòng";
    region.textContent = location ? `Múi giờ: ${location.timezone || "được xác minh từ kết quả địa điểm"}` : "";
  }

  function setWeatherStatus(message, kind = "info") {
    const status = document.getElementById("weather-config-status");
    status.textContent = message;
    status.className = `text-xs ${kind === "error" ? "text-rose-300" : kind === "success" ? "text-emerald-300" : "text-slate-400"}`;
  }

  async function loadWeatherConfig() {
    if (!isAdmin) {
      document.getElementById("weather-config-fields").disabled = true;
      setWeatherStatus("Weather Integration chỉ dành cho Admin.", "info");
      return;
    }
    const sequence = ++weatherRequestSequence;
    const fields = document.getElementById("weather-config-fields");
    fields.disabled = true;
    setWeatherStatus("Đang tải cấu hình Weather Integration…");
    try {
      const result = await apiRequest("/api/config/weather", { method: "GET" });
      if (sequence !== weatherRequestSequence) return;
      renderWeatherProjection(result.weather || {});
      fields.disabled = false;
      setWeatherStatus("Đã tải cấu hình mặc định toàn cục.", "success");
    } catch (err) {
      if (sequence !== weatherRequestSequence) return;
      fields.disabled = true;
      setWeatherStatus(`Không tải được cấu hình thời tiết: ${err.message}`, "error");
    }
  }

  function renderWeatherCandidates(candidates) {
    weatherCandidates = new Map(candidates.map((candidate) => [candidate.candidate_id, candidate]));
    const select = document.getElementById("weather-location-results");
    const options = [new Option(candidates.length ? "Chọn địa điểm đã xác minh…" : "Không tìm thấy địa điểm phù hợp", "")];
    for (const candidate of candidates) {
      const label = [candidate.name, candidate.admin, candidate.country].filter(Boolean).join(" · ");
      options.push(new Option(label, candidate.candidate_id));
    }
    select.replaceChildren(...options);
    document.getElementById("btn-weather-location-select").disabled = true;
    document.getElementById("weather-location-candidate-detail").textContent = candidates.length
      ? `${candidates.length} kết quả tối đa; kết quả được giữ tạm để xác minh khi lưu.`
      : "Thử tên thành phố hoặc mã bưu chính khác.";
  }

  function buildWeatherPatch(nextState) {
    const patch = {};
    if (!weatherInitialState || nextState.enabled !== weatherInitialState.enabled) patch.enabled = nextState.enabled;
    const featureChanges = {};
    for (const key of ["current", "forecast", "air_quality"]) {
      if (!weatherInitialState || nextState.features[key] !== weatherInitialState.features[key]) {
        featureChanges[key] = nextState.features[key];
      }
    }
    if (Object.keys(featureChanges).length) patch.features = featureChanges;
    for (const key of ["language", "unit", "forecast_days", "fallback_city"]) {
      if (!weatherInitialState || nextState[key] !== weatherInitialState[key]) patch[key] = nextState[key];
    }
    if (weatherLocationTouched) patch.default_location_id = stagedDefaultLocationId;
    return patch;
  }

  function weatherHasUnsavedChanges() {
    if (!weatherInitialState) return false;
    return weatherLocationTouched || JSON.stringify(weatherReadFormState()) !== JSON.stringify(weatherInitialState);
  }

  function selectedBudgetModel() {
    const modelId = document.getElementById("ask-tb-model-select").value;
    const model = modelCatalog.get(modelId);
    return modelId !== DEFAULT_BUDGET_MODEL && model && !model.hidden ? model : null;
  }

  function modelBudgetProfile(model) {
    const profiles = thinkingBudgets.models;
    return model && profiles && Object.hasOwn(profiles, model.id) ? profiles[model.id] : null;
  }

  function updateBudgetStatus(model) {
    const hasCustom = Boolean(modelBudgetProfile(model));
    const reset = document.getElementById("ask-tb-reset");
    reset.classList.toggle("hidden", !hasCustom);
    reset.disabled = !hasCustom;
    document.getElementById("ask-tb-status").textContent = !model ? "" : hasCustom
      ? "Đang dùng cấu hình riêng cho model này"
      : "Đang dùng mặc định từ Chung — nhập số để tạo cấu hình riêng";
  }

  function updateBudgetFields() {
    const model = selectedBudgetModel();
    const profile = modelBudgetProfile(model);
    for (const tier of BUDGET_TIERS) {
      document.getElementById(`ask-tb-${tier}`).value = profile?.[tier] ?? thinkingBudgets[tier] ?? "";
    }
    document.getElementById("ask-tb-xhigh-wrap").classList.toggle(
      "hidden",
      !model || !ELEMENT_MODEL_NAME.test(model.id)
    );
    updateBudgetStatus(model);
  }

  function recordBudget(tier, input) {
    const value = input.valueAsNumber;
    if (!Number.isSafeInteger(value) || value < 1) return;

    const model = selectedBudgetModel();
    if (!model) {
      if (tier !== "xhigh") thinkingBudgets[tier] = value;
      return;
    }
    if (tier === "xhigh" && !ELEMENT_MODEL_NAME.test(model.id)) return;
    const profile = modelBudgetProfile(model);
    if (profile?.[tier] === value) return;
    thinkingBudgets.models = {
      ...thinkingBudgets.models,
      [model.id]: { ...profile, [tier]: value },
    };
    updateBudgetStatus(model);
  }

  function renderModelOptions() {
    const select = document.getElementById("ask-tb-model-select");
    const selected = select.value;
    const options = [new Option("Chung (Mặc định)", DEFAULT_BUDGET_MODEL)];
    for (const model of modelCatalog.values()) {
      if (!model.hidden) options.push(new Option(model.label, model.id));
    }
    select.replaceChildren(...options);
    select.value = options.some((option) => option.value === selected) ? selected : DEFAULT_BUDGET_MODEL;
    updateBudgetFields();
  }

  function applyModels(models) {
    modelCatalog = new Map(models.map((model) => [model.id, model]));
    renderModelOptions();
  }

  function readModelRow(row) {
    const id = row.dataset.modelId;
    const displayName = row.querySelector('input[data-field="display_name"]');
    return {
      id,
      label: displayName.value.trim() || displayName.placeholder || id,
      hidden: row.querySelector('input[data-field="hidden"]').checked,
    };
  }

  function syncModelsFromDashboard({ catalogChanged = false } = {}) {
    if (!modelsReady) return;
    const roster = document.getElementById("auto-chain-select");
    const table = document.getElementById("models-tbody");
    if (!roster || !table) return;
    if (!roster.options.length) {
      if (catalogChanged) applyModels([]);
      return;
    }

    const search = document.getElementById("mod-search");
    const query = search?.value;
    const ids = Array.from(roster.options, (option) => option.value).filter(Boolean);
    const unfilter = query?.trim() && (catalogChanged || ids.some((id) => !modelCatalog.has(id)));
    if (unfilter) {
      // The Models table owns effective visibility. Read a full render when its search hides rows.
      const { selectionStart, selectionEnd, selectionDirection } = search;
      search.value = "";
      try {
        search.dispatchEvent(new Event("input"));
        applyModels(Array.from(table.querySelectorAll("tr[data-model-id]"), readModelRow));
      } finally {
        search.value = query;
        search.dispatchEvent(new Event("input"));
        if (selectionStart !== null && selectionEnd !== null) {
          search.setSelectionRange(selectionStart, selectionEnd, selectionDirection);
        }
      }
    } else {
      const rows = new Map(Array.from(table.querySelectorAll("tr[data-model-id]"), (row) => [row.dataset.modelId, readModelRow(row)]));
      applyModels(ids.map((id) => rows.get(id) ?? modelCatalog.get(id)).filter(Boolean));
    }
  }

  function readFormState() {
    const ramVal = document.getElementById("sess-ram-limit").value.trim();
    return {
      ask: {
        user_cooldown: Number(document.getElementById("ask-cooldown").value),
        max_concurrent: Number(document.getElementById("ask-concurrent").value),
        max_file_mb: Number(document.getElementById("ask-max-file-mb").value),
        gemini_timeout_seconds: Number(document.getElementById("ask-timeout").value),
        max_retries: Number(document.getElementById("ask-retries").value),
        default_thinking_level: document.getElementById("ask-default-thinking").value,
        chunk_char_limit: Number(document.getElementById("ask-chunk-limit").value),
        max_reply_chunks: Number(document.getElementById("ask-max-chunks").value),
        thinking_budgets: structuredClone(thinkingBudgets),
        allow_file: document.getElementById("ask-allow-file").checked,
        allow_ocr: document.getElementById("ask-allow-ocr").checked,
        allow_web_search: document.getElementById("ask-allow-web").checked,
        allow_thinking: document.getElementById("ask-allow-thinking").checked,
        default_web_search: document.getElementById("ask-default-web").checked,
        show_thoughts_embed: document.getElementById("ask-show-thoughts").checked,
        show_sources: document.getElementById("ask-show-sources").checked,
      },
      session: {
        session_idle_hours: Number(document.getElementById("sess-idle-hours").value),
        max_history_messages: Number(document.getElementById("sess-max-msgs").value),
        max_history_chars: Number(document.getElementById("sess-max-chars").value),
        max_stored_chars: Number(document.getElementById("sess-stored-chars").value),
        session_max_turns: Number(document.getElementById("sess-max-turns").value),
        sweep_minutes: Number(document.getElementById("sess-sweep-mins").value),
        mongodb_quota_mb: Number(document.getElementById("sess-quota-mb").value),
        ram_limit_mb: ramVal ? Number(ramVal) : null,
      },
    };
  }

  function fill(config, modelsRuntime) {
    const ask = config.ask || {};
    const session = config.session || {};
    thinkingBudgets = normalizeThinkingBudgetProfiles(ask.thinking_budgets);
    thinkingBudgets.low ??= 1024;
    thinkingBudgets.medium ??= 8192;
    thinkingBudgets.high ??= 24576;
    modelsReady = true;
    if (Array.isArray(modelsRuntime?.all_models)) {
      const overrides = config.models?.overrides || {};
      applyModels(modelsRuntime.all_models.map((model) => {
        const override = Object.hasOwn(overrides, model.id) ? overrides[model.id] : null;
        return {
          id: model.id,
          label: override?.display_name || model.display_name || model.id,
          hidden: Boolean(override?.hidden ?? model.hidden),
        };
      }));
    } else {
      // The dashboard can fill the Models tab later in this same refresh.
      updateBudgetFields();
      queueMicrotask(syncModelsFromDashboard);
    }

    document.getElementById("ask-cooldown").value = ask.user_cooldown ?? 5;
    document.getElementById("ask-concurrent").value = ask.max_concurrent ?? 2;
    document.getElementById("ask-max-file-mb").value = ask.max_file_mb ?? 10;
    document.getElementById("ask-timeout").value = ask.gemini_timeout_seconds ?? 170;
    document.getElementById("ask-retries").value = ask.max_retries ?? 3;
    document.getElementById("ask-default-thinking").value = ask.default_thinking_level || "";
    document.getElementById("ask-chunk-limit").value = ask.chunk_char_limit ?? 1900;
    document.getElementById("ask-max-chunks").value = ask.max_reply_chunks ?? 6;
    document.getElementById("ask-allow-file").checked = ask.allow_file !== false;
    document.getElementById("ask-allow-ocr").checked = ask.allow_ocr !== false;
    document.getElementById("ask-allow-web").checked = ask.allow_web_search !== false;
    document.getElementById("ask-allow-thinking").checked = ask.allow_thinking !== false;
    document.getElementById("ask-default-web").checked = Boolean(ask.default_web_search);
    document.getElementById("ask-show-thoughts").checked = ask.show_thoughts_embed !== false;
    document.getElementById("ask-show-sources").checked = ask.show_sources !== false;

    document.getElementById("sess-idle-hours").value = session.session_idle_hours ?? 2;
    document.getElementById("sess-max-msgs").value = session.max_history_messages ?? 20;
    document.getElementById("sess-max-chars").value = session.max_history_chars ?? 24000;
    document.getElementById("sess-stored-chars").value = session.max_stored_chars ?? 4000;
    document.getElementById("sess-max-turns").value = session.session_max_turns ?? 500;
    document.getElementById("sess-sweep-mins").value = session.sweep_minutes ?? 5;
    document.getElementById("sess-quota-mb").value = session.mongodb_quota_mb ?? 512;
    document.getElementById("sess-ram-limit").value = session.ram_limit_mb ?? "";

    initialState = readFormState();
    if (!weatherHasUnsavedChanges()) void loadWeatherConfig();
  }

  function bindEvents() {
    const tab = document.getElementById("tab-ask");
    const isTabVisible = () => !tab.hidden && !tab.classList.contains("hidden");
    let wasVisible = isTabVisible();
    const tabObserver = new MutationObserver(() => {
      const visible = isTabVisible();
      if (visible && !wasVisible) {
        syncModelsFromDashboard();
        if (!weatherHasUnsavedChanges()) void loadWeatherConfig();
      }
      wasVisible = visible;
    });
    tabObserver.observe(tab, { attributes: true, attributeFilter: ["class", "hidden"] });

    document.getElementById("ask-tb-model-select").addEventListener("change", updateBudgetFields);
    for (const tier of BUDGET_TIERS) {
      const input = document.getElementById(`ask-tb-${tier}`);
      input.addEventListener("input", () => recordBudget(tier, input));
      input.addEventListener("change", () => {
        recordBudget(tier, input);
        updateBudgetFields();
      });
    }
    document.getElementById("ask-tb-reset").addEventListener("click", () => {
      const model = selectedBudgetModel();
      if (!modelBudgetProfile(model)) return;
      delete thinkingBudgets.models[model.id];
      updateBudgetFields();
    });

    const roster = document.getElementById("auto-chain-select");
    const table = document.getElementById("models-tbody");
    if (roster && table) {
      const catalogObserver = new MutationObserver(() => syncModelsFromDashboard({ catalogChanged: true }));
      catalogObserver.observe(roster, { childList: true });
      table.addEventListener("change", (event) => {
        if (!modelsReady || !event.target.matches('input[data-field="hidden"], input[data-field="display_name"]')) return;
        const row = event.target.closest("tr[data-model-id]");
        if (!row) return;
        const model = readModelRow(row);
        modelCatalog.set(model.id, model);
        renderModelOptions();
      });
    }

    document.getElementById("btn-save-ask").addEventListener("click", async () => {
      updateBudgetFields();
      const nextState = readFormState();
      await confirmSaveChanges({
        title: "Xác nhận lưu cấu hình /ask & Phiên chat",
        subtitle: "Các thay đổi về giới hạn API, Thinking và bộ nhớ phiên sẽ áp dụng tức thì",
        before: initialState || {},
        after: nextState,
        onConfirm: async (changes) => {
          await apiRequest("/api/config/ask", {
            method: "PUT",
            body: JSON.stringify({ ...nextState, changes }),
          });
          showToast("✅ Đã lưu cấu hình /ask & phiên chat (áp dụng ngay)!");
          await onConfigSaved();
        },
      });
    });

    document.getElementById("btn-weather-location-search").addEventListener("click", async () => {
      const queryInput = document.getElementById("weather-location-query");
      const query = queryInput.value.trim();
      if (!query) {
        setWeatherStatus("Nhập tên thành phố hoặc mã bưu chính để tìm.", "error");
        queryInput.focus();
        return;
      }
      const button = document.getElementById("btn-weather-location-search");
      button.disabled = true;
      button.textContent = "Đang tìm…";
      setWeatherStatus("Đang tìm địa điểm qua dịch vụ xác minh dùng chung…");
      try {
        const result = await apiRequest("/api/config/weather/location-search", {
          method: "POST",
          body: JSON.stringify({ query }),
        });
        renderWeatherCandidates(Array.isArray(result.candidates) ? result.candidates.slice(0, 10) : []);
        setWeatherStatus("Tìm kiếm hoàn tất. Chọn một kết quả để đặt mặc định.", "success");
      } catch (err) {
        renderWeatherCandidates([]);
        setWeatherStatus(`Không tìm được địa điểm: ${err.message}`, "error");
      } finally {
        button.disabled = false;
        button.textContent = "Tìm địa điểm";
      }
    });

    document.getElementById("weather-location-query").addEventListener("keydown", (event) => {
      if (event.key === "Enter") {
        event.preventDefault();
        document.getElementById("btn-weather-location-search").click();
      }
    });

    document.getElementById("weather-location-results").addEventListener("change", (event) => {
      const candidate = weatherCandidates.get(event.target.value);
      document.getElementById("btn-weather-location-select").disabled = !candidate;
      document.getElementById("weather-location-candidate-detail").textContent = candidate
        ? [candidate.name, candidate.admin, candidate.country].filter(Boolean).join(" · ")
        : "";
    });

    document.getElementById("btn-weather-location-select").addEventListener("click", () => {
      const candidateId = document.getElementById("weather-location-results").value;
      const candidate = weatherCandidates.get(candidateId);
      if (!candidate) return;
      const button = document.getElementById("btn-weather-location-select");
      button.disabled = true;
      setWeatherStatus("Đang xác minh lựa chọn địa điểm…");
      apiRequest("/api/config/weather/location-resolve", {
        method: "POST",
        body: JSON.stringify({ candidate_id: candidateId }),
      }).then((result) => {
        const location = result.location || {};
        if (typeof location.location_id !== "string" || !location.location_id) {
          throw new Error("Máy chủ không trả về mã địa điểm đã xác minh.");
        }
        stagedDefaultLocationId = location.location_id;
        stagedLocationLabel = [location.name, location.admin, location.country].filter(Boolean).join(" · ");
        weatherLocationTouched = true;
        renderWeatherLocation();
        setWeatherStatus("Địa điểm đã được máy chủ xác minh; bấm lưu để áp dụng.", "success");
      }).catch((err) => {
        setWeatherStatus(`Không xác minh được địa điểm: ${err.message}`, "error");
      }).finally(() => {
        button.disabled = !document.getElementById("weather-location-results").value;
      });
    });

    document.getElementById("btn-weather-location-clear").addEventListener("click", () => {
      stagedDefaultLocationId = null;
      stagedLocationLabel = "";
      weatherLocationTouched = true;
      renderWeatherLocation();
      setWeatherStatus("Đã đánh dấu xóa mặc định địa điểm; thay đổi chưa được lưu.");
    });

    document.getElementById("btn-save-weather").addEventListener("click", async () => {
      const after = weatherReadFormState();
      const patch = buildWeatherPatch(after);
      if (!Object.keys(patch).length) {
        setWeatherStatus("Không có thay đổi Weather Integration để lưu.", "info");
        return;
      }
      const before = weatherInitialState || {};
      const saveButton = document.getElementById("btn-save-weather");
      const fields = document.getElementById("weather-config-fields");
      await confirmSaveChanges({
        title: "Xác nhận lưu Weather Integration",
        subtitle: "Chỉ cập nhật chính sách thời tiết /ask và mặc định toàn cục; không thay đổi cấu hình /ask hoặc phiên chat.",
        before,
        after,
        labels: {
          enabled: "Cho phép /ask dùng công cụ thời tiết",
          "features.current": "Thời tiết hiện tại khả dụng trong /ask",
          "features.forecast": "Dự báo khả dụng trong /ask",
          "features.air_quality": "AQI khả dụng trong /ask",
          language: "Ngôn ngữ thời tiết mặc định",
          unit: "Đơn vị nhiệt độ mặc định",
          forecast_days: "Số ngày dự báo mặc định",
          fallback_city: "Thành phố dự phòng toàn cục",
          default_location_label: "Địa điểm mặc định toàn cục",
        },
        customWarnings: ["Cập nhật yêu cầu Admin và Step-up Auth, kể cả khi mục /ask không bị khóa động."],
        onConfirm: async () => {
          saveButton.disabled = true;
          fields.disabled = true;
          setWeatherStatus("Đang lưu Weather Integration…");
          try {
            const result = await apiRequest("/api/config/weather", {
              method: "PUT",
              body: JSON.stringify(patch),
            });
            renderWeatherProjection(result.weather || {});
            setWeatherStatus("Đã lưu chính sách Weather toàn cục.", "success");
            showToast("✅ Đã lưu cấu hình Weather Integration.");
          } catch (err) {
            setWeatherStatus(err.code === "STEP_UP_REQUIRED"
              ? "Cần xác thực Step-up Auth trước khi lưu. Sau khi xác thực, bấm lưu lại."
              : `Không lưu được Weather Integration: ${err.message}`, "error");
            showToast(`Không lưu được Weather Integration: ${err.message}`, false);
          } finally {
            fields.disabled = false;
            saveButton.disabled = false;
          }
        },
      });
    });
  }

  function clearSensitiveData() {
    initialState = null;
    thinkingBudgets = {};
    modelsReady = false;
    applyModels([]);
    weatherRequestSequence += 1;
    weatherProjection = null;
    weatherInitialState = null;
    weatherCandidates.clear();
    stagedDefaultLocationId = null;
    stagedLocationLabel = "";
    weatherLocationTouched = false;
    const weatherFields = document.getElementById("weather-config-fields");
    if (weatherFields) weatherFields.disabled = true;
    const weatherStatus = document.getElementById("weather-config-status");
    if (weatherStatus) weatherStatus.textContent = "Weather Integration đã bị xóa khỏi bộ nhớ tạm khi mục /ask bị khóa.";
    const form = document.getElementById("form-ask");
    if (form && typeof form.reset === "function") {
      form.reset();
    }
  }

  return { fill, bindEvents, clearSensitiveData };
}
