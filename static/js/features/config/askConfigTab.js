/**
 * Bộ điều khiển Tab 2: Điền dữ liệu và lưu cấu hình lệnh /ask cùng cấu hình phiên chat (qua hộp thoại xác nhận Before/After).
 */

import { apiRequest, showToast } from "../../core/api.js";
import { confirmSaveChanges } from "../../core/confirmSave.js";

const DEFAULT_BUDGET_MODEL = "__default__";
const ELEMENT_MODEL_NAME = /(?:^|[^a-z])(hydrogen|helium|lithium)(?:$|[^a-z])/i;

function getModelList(runtime) {
  if (Array.isArray(runtime)) return runtime;
  return runtime?.all_models ?? runtime?.models_runtime?.all_models ?? runtime?.models?.all_models ??
    (Array.isArray(runtime?.models) ? runtime.models : undefined);
}

export function createAskConfigTabController({ onConfigSaved }) {
  let initialState = null;
  let thinkingBudgets = {};
  let modelsConfig = null;
  let modelCatalog = [];
  let activeModels = [];
  let modelsRequestId = 0;

  function updateBudgetFields() {
    const modelId = document.getElementById("ask-tb-model-select").value;
    const model = activeModels.find((entry) => entry.id === modelId);
    for (const tier of ["low", "medium", "high"]) {
      document.getElementById(`ask-tb-${tier}`).disabled = Boolean(model);
    }
    document.getElementById("ask-tb-status").textContent = model ? "Đang kế thừa ngân sách từ Chung (Mặc định)." : "";
    document.getElementById("ask-tb-xhigh-wrap").classList.toggle(
      "hidden",
      !model || !ELEMENT_MODEL_NAME.test(model.id)
    );
  }

  function renderModelOptions() {
    const select = document.getElementById("ask-tb-model-select");
    const selected = select.value;
    const query = document.getElementById("ask-tb-model-search").value.trim().toLowerCase();
    const options = [new Option("Chung (Mặc định)", DEFAULT_BUDGET_MODEL)];
    for (const model of activeModels) {
      if (model.id.toLowerCase().includes(query) || model.label.toLowerCase().includes(query)) {
        options.push(new Option(model.label, model.id));
      }
    }
    select.replaceChildren(...options);
    select.value = options.some((option) => option.value === selected) ? selected : DEFAULT_BUDGET_MODEL;
    updateBudgetFields();
  }

  function applyModels(models) {
    modelCatalog = models;
    const overrides = modelsConfig?.overrides || {};
    const hiddenNames = new Set(
      (modelsConfig?.hidden_models || []).map((id) => id.toLowerCase().replace(/^models\//, ""))
    );
    activeModels = [];
    for (const entry of models) {
      const model = typeof entry === "string" ? { id: entry } : entry;
      if (!model?.id || model.id === DEFAULT_BUDGET_MODEL) continue;
      const override = Object.hasOwn(overrides, model.id) ? overrides[model.id] : null;
      const id = model.id.toLowerCase().replace(/^models\//, "");
      const hidden = override?.hidden ?? (model.hidden || hiddenNames.has(id));
      if (!hidden) {
        const label = override?.display_name || model.display_name || model.id;
        activeModels.push({ id: model.id, label });
      }
    }
    renderModelOptions();
  }

  async function refreshModels() {
    if (!modelsConfig) return;
    const requestId = ++modelsRequestId;
    let runtime;
    try {
      runtime = await apiRequest("/api/models");
    } catch {
      return;
    }
    const models = getModelList(runtime);
    if (requestId === modelsRequestId && Array.isArray(models)) {
      applyModels(models);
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
        thinking_budgets: {
          ...thinkingBudgets,
          low: Number(document.getElementById("ask-tb-low").value),
          medium: Number(document.getElementById("ask-tb-medium").value),
          high: Number(document.getElementById("ask-tb-high").value),
        },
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
    thinkingBudgets = ask.thinking_budgets || {};
    modelsConfig = config.models || {};
    const models = getModelList(modelsRuntime ?? modelsConfig);
    if (Array.isArray(models)) {
      modelsRequestId += 1;
      applyModels(models);
    } else {
      applyModels(modelCatalog);
      void refreshModels();
    }

    document.getElementById("ask-cooldown").value = ask.user_cooldown ?? 5;
    document.getElementById("ask-concurrent").value = ask.max_concurrent ?? 2;
    document.getElementById("ask-max-file-mb").value = ask.max_file_mb ?? 10;
    document.getElementById("ask-timeout").value = ask.gemini_timeout_seconds ?? 170;
    document.getElementById("ask-retries").value = ask.max_retries ?? 3;
    document.getElementById("ask-default-thinking").value = ask.default_thinking_level || "";
    document.getElementById("ask-chunk-limit").value = ask.chunk_char_limit ?? 1900;
    document.getElementById("ask-max-chunks").value = ask.max_reply_chunks ?? 6;
    document.getElementById("ask-tb-low").value = ask.thinking_budgets?.low ?? 1024;
    document.getElementById("ask-tb-medium").value = ask.thinking_budgets?.medium ?? 8192;
    document.getElementById("ask-tb-high").value = ask.thinking_budgets?.high ?? 24576;
    document.getElementById("ask-tb-xhigh").value = ask.thinking_budgets?.xhigh ?? "";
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
      if (visible && !wasVisible) void refreshModels();
      wasVisible = visible;
    });
    tabObserver.observe(tab, { attributes: true, attributeFilter: ["class", "hidden"] });

    document.getElementById("ask-tb-model-select").addEventListener("change", updateBudgetFields);
    document.getElementById("ask-tb-model-search").addEventListener("input", renderModelOptions);

    document.getElementById("btn-save-ask").addEventListener("click", async () => {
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
    modelsRequestId += 1;
    modelsConfig = null;
    modelCatalog = [];
    activeModels = [];
    document.getElementById("ask-tb-model-search").value = "";
    renderModelOptions();
    const form = document.getElementById("form-ask");
    if (form && typeof form.reset === "function") {
      form.reset();
    }
  }

  return { fill, bindEvents, clearSensitiveData };
}
