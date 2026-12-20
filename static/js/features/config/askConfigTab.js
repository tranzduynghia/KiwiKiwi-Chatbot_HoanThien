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

export function createAskConfigTabController({ onConfigSaved }) {
  let initialState = null;
  let thinkingBudgets = {};
  let modelsReady = false;
  let modelCatalog = new Map();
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
  }

  function bindEvents() {
    const tab = document.getElementById("tab-ask");
    const isTabVisible = () => !tab.hidden && !tab.classList.contains("hidden");
    let wasVisible = isTabVisible();
    const tabObserver = new MutationObserver(() => {
      const visible = isTabVisible();
      if (visible && !wasVisible) {
        syncModelsFromDashboard();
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

  }

  function clearSensitiveData() {
    initialState = null;
    thinkingBudgets = {};
    modelsReady = false;
    applyModels([]);
    const form = document.getElementById("form-ask");
    if (form && typeof form.reset === "function") {
      form.reset();
    }
  }

  return { fill, bindEvents, clearSensitiveData };
}
