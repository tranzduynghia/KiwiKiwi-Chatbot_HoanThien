import { apiRequest } from "../../core/api.js";

const ROOT = "/api/weather-advisory-rules";
const MAX_CONDITIONS = 8;

function displayName(rule) {
  return rule.name || String(rule.id || "Advisory").replaceAll("_", " ");
}

function text(element, value) {
  element.textContent = String(value ?? "");
}

function makeOption(label, value) {
  const option = document.createElement("option");
  option.value = value;
  option.textContent = label;
  return option;
}

function formatUpdatedAt(value) {
  if (!value) return "—";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "—" : date.toLocaleString("vi-VN");
}

export function createWeatherAdvisoriesTabController({ isAdmin, isUnlocked, requestUnlock }) {
  const panel = document.getElementById("tab-weather-advisories");
  if (!panel) return null;
  const get = (id) => document.getElementById(id);
  const status = get("weather-rules-status");
  const metadata = get("weather-rules-metadata");
  const list = get("weather-rules-list");
  const editor = get("weather-rule-editor");
  const fields = get("weather-rule-fields");
  const editorStatus = get("weather-rule-editor-status");
  const editorTitle = get("weather-rule-editor-title");
  const conditionsRoot = get("weather-rule-conditions");
  const newButton = get("weather-rules-new");
  const unlockButton = get("weather-rules-unlock");
  let capabilities = null;
  let version = null;
  let rules = [];
  let editing = null;
  let editorKind = "custom";
  let conditionDrafts = [];
  let busy = false;
  let debounceId = 0;

  function announce(message, error = false) {
    text(status, message);
    status.classList.toggle("text-rose-300", error);
    status.classList.toggle("text-slate-400", !error);
  }

  function announceEditor(message, error = false) {
    text(editorStatus, message);
    editorStatus.classList.toggle("text-rose-300", error);
    editorStatus.classList.toggle("text-slate-400", !error);
  }

  function setBusy(value) {
    busy = Boolean(value);
    fields.disabled = busy || !isAdmin;
    get("weather-rules-reload").disabled = busy;
    newButton.disabled = busy || !isAdmin;
    unlockButton.classList.toggle("hidden", !isAdmin || isUnlocked());
  }

  function handleFailure(error, where = "rules") {
    if (error?.code === "STEP_UP_REQUIRED") {
      announce(where === "editor" ? "Xác thực lại để lưu thay đổi; bản nháp vẫn được giữ." : "Xác thực lại để thực hiện thao tác.", true);
      if (where === "editor") announceEditor("Xác thực hết hạn. Nội dung chưa lưu vẫn còn trên biểu mẫu.", true);
      return;
    }
    if (error?.status === 409 || error?.code === "CONFLICT") {
      const message = "Quy tắc đã đổi trên MongoDB. Bản nháp chưa bị xóa; hãy sao chép nội dung rồi tải bản mới nhất trước khi thử lại.";
      announce(message, true);
      if (where === "editor") announceEditor(message, true);
      return;
    }
    const message = error?.message || "Thao tác thất bại. Hãy thử lại.";
    announce(message, true);
    if (where === "editor") announceEditor(message, true);
  }

  async function loadCapabilities() {
    const response = await apiRequest(`${ROOT}/capabilities`, { cache: "no-store" });
    if (!response?.fields || !response?.limits) throw new Error("Máy chủ không trả về capabilities hợp lệ.");
    capabilities = response;
  }

  function queryString() {
    const params = new URLSearchParams();
    const q = get("weather-rules-search").value.trim();
    const kind = get("weather-rules-kind").value;
    const severity = get("weather-rules-severity").value;
    if (q) params.set("q", q);
    if (kind !== "all") params.set("kind", kind);
    if (severity) params.set("severity", severity);
    const enabled = get("weather-rules-state").value;
    if (enabled) params.set("enabled", enabled);
    return params.toString();
  }

  function renderMetadata(response) {
    const persistence = response.persistence === "connected" ? "MongoDB connected · persisted reads confirmed" : "MongoDB unavailable";
    text(metadata, `${persistence} · Version ${response.version} · Updated ${formatUpdatedAt(response.updated_at)} · By ${response.updated_by || "—"}`);
  }

  function makeButton(label, className, handler) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = className;
    button.textContent = label;
    button.addEventListener("click", handler);
    return button;
  }

  function renderRules(response) {
    version = Number(response.version) || null;
    rules = Array.isArray(response.rules) ? response.rules : [];
    renderMetadata(response);
    text(get("weather-rules-count"), `${response.total} quy tắc · tối đa ${capabilities?.limits?.custom_rules ?? 32} quy tắc tùy chỉnh`);
    list.replaceChildren();
    if (!rules.length) {
      const empty = document.createElement("p");
      empty.className = "rounded-lg border border-dashed border-slate-700 p-4 text-xs text-slate-400";
      empty.textContent = "Không tìm thấy quy tắc phù hợp. Hãy xóa bộ lọc hoặc tạo quy tắc tùy chỉnh.";
      list.append(empty);
      return;
    }

    for (const rule of rules) {
      const item = document.createElement("article");
      item.className = "min-w-0 rounded-lg border border-slate-800 bg-slate-950/40 p-3";
      const top = document.createElement("div");
      top.className = "flex min-w-0 flex-wrap items-start justify-between gap-3";
      const summary = document.createElement("div");
      summary.className = "min-w-0 flex-1";
      const title = document.createElement("h3");
      title.className = "break-words text-xs font-semibold text-slate-100";
      title.textContent = `${rule.emoji || "ℹ️"} ${displayName(rule)}`;
      const subtitle = document.createElement("p");
      subtitle.className = "mt-1 break-words text-[10px] text-slate-500";
      subtitle.textContent = `${rule.kind === "custom" ? "Custom" : "Default"} · ${rule.id} · ${rule.severity} · Priority ${rule.priority} · ${rule.enabled ? "Enabled" : "Disabled"}`;
      const copy = document.createElement("p");
      copy.className = "mt-2 break-words text-[11px] leading-relaxed text-slate-400";
      copy.textContent = `${rule.text?.vi || ""} / ${rule.text?.en || ""}`;
      summary.append(title, subtitle, copy);

      const actions = document.createElement("div");
      actions.className = "flex min-w-0 flex-wrap items-center gap-2";
      if (isAdmin) {
        actions.append(makeButton("Edit", "btn-ghost", () => openEditor(rule)));
        actions.append(makeButton(rule.enabled ? "Disable" : "Enable", "btn-ghost", () => changeState(rule, { enabled: !rule.enabled })));
        const priority = document.createElement("input");
        priority.className = "inp w-20";
        priority.type = "number";
        priority.min = "0";
        priority.max = "100";
        priority.step = "1";
        priority.value = String(rule.priority);
        priority.setAttribute("aria-label", `Priority for ${displayName(rule)}`);
        actions.append(priority, makeButton("Set priority", "btn-ghost", () => changeState(rule, { priority: Number(priority.value) })));
        if (rule.kind === "custom") {
          actions.append(makeButton("Delete", "btn-ghost text-rose-300", () => deleteRule(rule)));
        } else {
          actions.append(makeButton("Restore default", "btn-ghost", () => restoreDefault(rule)));
        }
      }
      top.append(summary, actions);
      item.append(top);
      list.append(item);
    }
  }

  async function load({ force = false } = {}) {
    if (!isAdmin) {
      announce("Weather advisory management requires a Dashboard Admin account.", true);
      list.replaceChildren();
      newButton.classList.add("hidden");
      unlockButton.classList.add("hidden");
      return;
    }
    if (busy && !force) return;
    setBusy(true);
    announce("Loading advisory rules from MongoDB…");
    try {
      if (!capabilities) await loadCapabilities();
      const query = queryString();
      const response = await apiRequest(`${ROOT}${query ? `?${query}` : ""}`, { cache: "no-store", signal: AbortSignal.timeout(15000) });
      renderRules(response);
      announce(response.persistence === "connected" ? "Loaded the latest persisted MongoDB rule document." : "MongoDB is unavailable; rule changes are disabled.", response.persistence !== "connected");
    } catch (error) {
      handleFailure(error);
      if (!rules.length) {
        const retry = document.createElement("p");
        retry.className = "rounded-lg border border-rose-500/30 p-3 text-xs text-rose-300";
        retry.textContent = "Rules could not be loaded. Use Reload latest to retry.";
        list.replaceChildren(retry);
      }
    } finally {
      setBusy(false);
    }
  }

  function fieldInfo(field) {
    return capabilities?.fields?.[field] || capabilities?.fields?.temperature;
  }

  function updateConditionDraft(index, key, value) {
    const condition = conditionDrafts[index];
    if (!condition) return;
    const needsRender = key === "field" || key === "scope" || key === "operator";
    condition[key] = key === "value" || key === "value_to" || key === "window_hours" || key === "window_days"
      ? (value === "" ? null : Number(value)) : value;
    if (key === "field") {
      const info = fieldInfo(value);
      if (!info.scopes.includes(condition.scope)) condition.scope = info.scopes[0];
      if (!info.units.includes(condition.unit)) condition.unit = info.units[0];
      if (!info.operators.includes(condition.operator)) condition.operator = info.operators[0];
      if (!info.aggregations.includes(condition.aggregation)) condition.aggregation = info.aggregations[0];
      condition.window_hours = condition.scope === "hourly" ? Math.max(1, condition.window_hours || 1) : 0;
      condition.window_days = condition.scope === "daily" ? Math.max(1, condition.window_days || 1) : 0;
    }
    if (key === "scope") {
      condition.window_hours = value === "hourly" ? Math.max(1, condition.window_hours || 1) : 0;
      condition.window_days = value === "daily" ? Math.max(1, condition.window_days || 1) : 0;
      if (value === "current") condition.aggregation = "latest";
    }
    if (needsRender) renderConditions();
  }

  function addLabeledControl(parent, labelText, control) {
    const label = document.createElement("label");
    label.className = "min-w-0";
    const caption = document.createElement("span");
    caption.className = "mb-1 block text-[10px] text-slate-500";
    caption.textContent = labelText;
    label.append(caption, control);
    parent.append(label);
  }

  function selectControl(options, value, handler) {
    const control = document.createElement("select");
    control.className = "inp min-w-0";
    for (const option of options) control.add(makeOption(option.label ?? option, option.value ?? option));
    control.value = value;
    control.addEventListener("change", () => handler(control.value));
    return control;
  }

  function numberControl(value, handler, { min = 0, max = 1000, step = "any" } = {}) {
    const control = document.createElement("input");
    control.className = "inp min-w-0";
    control.type = "number";
    control.min = String(min);
    control.max = String(max);
    control.step = String(step);
    control.value = value ?? "";
    control.addEventListener("input", () => handler(control.value));
    return control;
  }

  function renderConditions() {
    conditionsRoot.replaceChildren();
    conditionDrafts.forEach((condition, index) => {
      const info = fieldInfo(condition.field);
      const row = document.createElement("div");
      row.className = "grid min-w-0 gap-2 rounded-lg border border-slate-800 p-2 sm:grid-cols-2 lg:grid-cols-4";
      const fieldOptions = Object.entries(capabilities.fields).map(([value, entry]) => ({ value, label: entry.label }));
      addLabeledControl(row, "Field", selectControl(fieldOptions, condition.field, (value) => updateConditionDraft(index, "field", value)));
      addLabeledControl(row, "Scope", selectControl(info.scopes, condition.scope, (value) => updateConditionDraft(index, "scope", value)));
      addLabeledControl(row, "Operator", selectControl(info.operators, condition.operator, (value) => updateConditionDraft(index, "operator", value)));
      addLabeledControl(row, "Unit", selectControl(info.units, condition.unit, (value) => updateConditionDraft(index, "unit", value)));
      const lower = info.bounds?.[0] ?? -1000;
      const upper = info.bounds?.[1] ?? 1000;
      addLabeledControl(row, "Threshold", numberControl(condition.value, (value) => updateConditionDraft(index, "value", value), { min: lower, max: upper }));
      if (condition.operator === "between") {
        addLabeledControl(row, "Upper threshold", numberControl(condition.value_to, (value) => updateConditionDraft(index, "value_to", value), { min: lower, max: upper }));
      } else {
        const aggregationOptions = info.aggregations.map((value) => ({ value, label: value }));
        addLabeledControl(row, "Aggregation", selectControl(aggregationOptions, condition.aggregation, (value) => updateConditionDraft(index, "aggregation", value)));
      }
      if (condition.scope === "hourly") {
        addLabeledControl(row, "Window · hours", numberControl(condition.window_hours, (value) => updateConditionDraft(index, "window_hours", value), { min: 1, max: 48, step: 1 }));
      }
      if (condition.scope === "daily") {
        addLabeledControl(row, "Window · days", numberControl(condition.window_days, (value) => updateConditionDraft(index, "window_days", value), { min: 1, max: 7, step: 1 }));
      }
      const remove = makeButton("Remove condition", "btn-ghost text-rose-300", () => {
        conditionDrafts.splice(index, 1);
        renderConditions();
      });
      row.append(remove);
      conditionsRoot.append(row);
    });
    get("weather-rule-add-condition").disabled = conditionDrafts.length >= Math.min(MAX_CONDITIONS, capabilities?.limits?.conditions_per_rule || MAX_CONDITIONS);
  }

  function defaultCondition() {
    const info = capabilities?.fields?.temperature;
    return { field: "temperature", operator: "gte", value: 35, value_to: null, unit: info?.units?.[0] || "celsius",
      scope: "current", aggregation: "latest", window_hours: 0, window_days: 0 };
  }

  function setEditorVisibility(defaultMode) {
    document.querySelectorAll("#weather-rule-conditions, #weather-rule-add-condition").forEach((element) => {
      element.closest("div.space-y-2")?.classList.toggle("hidden", defaultMode);
    });
    get("weather-rule-condition-mode").closest("label")?.classList.toggle("hidden", defaultMode);
    get("weather-rule-test").closest("section")?.classList.toggle("hidden", false);
    get("weather-rule-name").disabled = defaultMode;
    get("weather-rule-name").readOnly = defaultMode;
    get("weather-rule-name").closest("label")?.classList.toggle("opacity-60", defaultMode);
  }

  function openEditor(rule = null) {
    if (!isAdmin) return;
    editing = rule ? { ...rule } : null;
    editorKind = rule?.kind === "default" ? "default" : "custom";
    editor.classList.remove("hidden");
    editorTitle.textContent = rule ? `${editorKind === "default" ? "Edit default advisory" : "Edit custom rule"} · ${displayName(rule)}` : "New custom advisory";
    get("weather-rule-name").value = rule ? displayName(rule) : "";
    get("weather-rule-name").disabled = editorKind === "default";
    get("weather-rule-name").readOnly = editorKind === "default";
    get("weather-rule-enabled").checked = rule?.enabled !== false;
    get("weather-rule-severity").value = rule?.severity || "moderate";
    get("weather-rule-priority").value = String(rule?.priority ?? 50);
    get("weather-rule-emoji").value = rule?.emoji || "ℹ️";
    get("weather-rule-tags").value = Array.isArray(rule?.tags) ? rule.tags.join(", ") : "";
    get("weather-rule-condition-mode").value = rule?.condition_mode || "all";
    get("weather-rule-text-vi").value = rule?.text?.vi || "";
    get("weather-rule-text-en").value = rule?.text?.en || "";
    conditionDrafts = editorKind === "custom" && Array.isArray(rule?.conditions)
      ? rule.conditions.map((condition) => ({ ...condition })) : (editorKind === "custom" ? [defaultCondition()] : []);
    setEditorVisibility(editorKind === "default");
    renderConditions();
    text(get("weather-rule-save-state"), rule ? `MongoDB version ${version} · changes remain unsaved.` : "Edits remain local until saved.");
    announceEditor("Edits remain in this form until MongoDB confirms the save.");
    editor.scrollIntoView({ block: "nearest", behavior: "smooth" });
  }

  function closeEditor() {
    editor.classList.add("hidden");
    editing = null;
    conditionDrafts = [];
    announceEditor("");
  }

  function collectDraft() {
    return {
      name: get("weather-rule-name").value.trim(),
      enabled: get("weather-rule-enabled").checked,
      severity: get("weather-rule-severity").value,
      priority: Number(get("weather-rule-priority").value),
      tags: get("weather-rule-tags").value.split(",").map((tag) => tag.trim()).filter(Boolean),
      emoji: get("weather-rule-emoji").value.trim(),
      condition_mode: get("weather-rule-condition-mode").value,
      conditions: conditionDrafts.map((condition) => ({ ...condition })),
      text: { vi: get("weather-rule-text-vi").value, en: get("weather-rule-text-en").value },
    };
  }

  function collectDefaultPatch() {
    return {
      enabled: get("weather-rule-enabled").checked,
      severity: get("weather-rule-severity").value,
      priority: Number(get("weather-rule-priority").value),
      tags: get("weather-rule-tags").value.split(",").map((tag) => tag.trim()).filter(Boolean),
      emoji: get("weather-rule-emoji").value.trim(),
      text: { vi: get("weather-rule-text-vi").value, en: get("weather-rule-text-en").value },
    };
  }

  function withStepUp(action, where = "rules") {
    if (!isAdmin) return;
    if (isUnlocked()) return action();
    announce("Xác thực lại để tiếp tục. Bản nháp hiện tại vẫn được giữ.");
    requestUnlock(() => {
      setBusy(false);
      if (where === "editor") announceEditor("Đã xác thực. Nội dung chưa lưu được giữ nguyên.");
      action();
    });
  }

  async function saveEditor() {
    withStepUp(async () => {
      if (busy) return;
      const payload = editorKind === "default" ? collectDefaultPatch() : collectDraft();
      if (editorKind === "default") payload.version = version;
      else if (editing) payload.version = version;
      setBusy(true);
      announce("Saving and verifying the MongoDB write…");
      announceEditor("Writing the version-checked document to MongoDB…");
      try {
        const url = editorKind === "default" ? `${ROOT}/defaults/${encodeURIComponent(editing.id)}`
          : (editing ? `${ROOT}/${encodeURIComponent(editing.id)}` : ROOT);
        const response = await apiRequest(url, {
          method: editorKind === "default" || editing ? "PUT" : "POST",
          body: JSON.stringify(payload),
        });
        if (response.persisted !== true || !Number(response.version)) throw new Error("Máy chủ chưa xác nhận MongoDB đã lưu dữ liệu.");
        closeEditor();
        await load({ force: true });
        announce(`Đã lưu và xác minh MongoDB · phiên bản ${response.version}.`);
      } catch (error) {
        handleFailure(error, "editor");
      } finally {
        setBusy(false);
      }
    }, "editor");
  }

  async function changeState(rule, patch) {
    withStepUp(async () => {
      if (busy) return;
      const priority = patch.priority;
      if (priority !== undefined && (!Number.isInteger(priority) || priority < 0 || priority > 100)) {
        announce("Priority must be an integer from 0 to 100.", true);
        return;
      }
      setBusy(true);
      announce("Saving rule state…");
      try {
        const response = await apiRequest(`${ROOT}/${encodeURIComponent(rule.id)}/state`, {
          method: "PATCH", body: JSON.stringify({ ...patch, version }),
        });
        if (response.persisted !== true) throw new Error("MongoDB save was not confirmed.");
        await load({ force: true });
        announce(`State saved · MongoDB version ${response.version}.`);
      } catch (error) {
        handleFailure(error);
      } finally {
        setBusy(false);
      }
    });
  }

  async function deleteRule(rule) {
    if (!window.confirm(`Delete custom rule “${displayName(rule)}”?`)) return;
    withStepUp(async () => {
      if (busy) return;
      setBusy(true);
      try {
        const response = await apiRequest(`${ROOT}/${encodeURIComponent(rule.id)}?version=${encodeURIComponent(version)}`, {
          method: "DELETE",
        });
        if (response.persisted !== true) throw new Error("MongoDB delete was not confirmed.");
        await load({ force: true });
        announce("Custom rule deleted from MongoDB.");
      } catch (error) {
        handleFailure(error);
      } finally {
        setBusy(false);
      }
    });
  }

  async function restoreDefault(rule) {
    if (!window.confirm(`Restore “${displayName(rule)}” to its maintained default text and settings?`)) return;
    withStepUp(async () => {
      if (busy) return;
      setBusy(true);
      try {
        const response = await apiRequest(`${ROOT}/defaults/${encodeURIComponent(rule.id)}/restore`, {
          method: "POST", body: JSON.stringify({ version }),
        });
        if (response.persisted !== true) throw new Error("MongoDB restore was not confirmed.");
        await load({ force: true });
        announce("Default advisory restored and verified in MongoDB.");
      } catch (error) {
        handleFailure(error);
      } finally {
        setBusy(false);
      }
    });
  }

  async function preview() {
    try {
      if (editorKind === "default") {
        text(get("weather-rule-preview-vi"), get("weather-rule-text-vi").value);
        text(get("weather-rule-preview-en"), get("weather-rule-text-en").value);
        announceEditor("Default copy previewed locally.");
        return;
      }
      const response = await apiRequest(`${ROOT}/preview`, { method: "POST", body: JSON.stringify(collectDraft()) });
      text(get("weather-rule-preview-vi"), response.preview?.vi || "—");
      text(get("weather-rule-preview-en"), response.preview?.en || "—");
      announceEditor("Both languages rendered locally by the deterministic backend.");
    } catch (error) {
      handleFailure(error, "editor");
    }
  }

  function numberValue(id) {
    const value = Number(get(id).value);
    return Number.isFinite(value) ? value : null;
  }

  async function testSample() {
    const current = {
      temperature: numberValue("weather-test-temperature"),
      temperature_max: numberValue("weather-test-temperature"),
      temperature_min: numberValue("weather-test-temperature"),
      precipitation: numberValue("weather-test-precipitation"),
      precipitation_probability: numberValue("weather-test-rain"),
      humidity: numberValue("weather-test-humidity"),
      wind_speed: numberValue("weather-test-wind"),
      wind_gust: numberValue("weather-test-wind"),
      uv_index: numberValue("weather-test-uv"),
      weather_code: numberValue("weather-test-code"),
    };
    const hourly = Array.from({ length: 48 }, () => ({ ...current }));
    const daily = Array.from({ length: 7 }, () => ({ ...current }));
    const draft = editorKind === "custom" ? collectDraft() : null;
    const selectedRuleId = editing?.id || "__draft__";
    try {
      const response = await apiRequest(`${ROOT}/test`, {
        method: "POST",
        body: JSON.stringify({ selected_rule_id: selectedRuleId, ...(draft ? { draft } : {}), current, hourly, daily }),
      });
      const result = response.test;
      const selected = result.selected;
      const resultEl = get("weather-rule-test-result");
      resultEl.replaceChildren();
      const summary = document.createElement("p");
      summary.textContent = `Selected ${selected.id}: ${selected.matched ? "MATCH" : "no match"}${selected.rank ? ` · priority rank ${selected.rank}` : ""}.`;
      resultEl.append(summary);
      const competitors = document.createElement("p");
      competitors.className = "mt-1 text-slate-500";
      competitors.textContent = result.competing.length
        ? `Competing matches by priority: ${result.competing.map((item) => `${item.name} (${item.priority})`).join(" · ")}`
        : "No enabled rule matched this sample.";
      resultEl.append(competitors);
      announceEditor("Sample tested locally against the selected rule and competing priorities.");
    } catch (error) {
      handleFailure(error, "editor");
    }
  }

  get("weather-rules-reload").addEventListener("click", load);
  newButton.addEventListener("click", () => openEditor());
  unlockButton.addEventListener("click", () => requestUnlock(() => {
    setBusy(false);
    announce("Đã xác thực. Có thể lưu các chỉnh sửa.");
  }));
  get("weather-rule-editor-close").addEventListener("click", closeEditor);
  get("weather-rule-cancel").addEventListener("click", closeEditor);
  get("weather-rule-save").addEventListener("click", saveEditor);
  get("weather-rule-preview").addEventListener("click", preview);
  get("weather-rule-test").addEventListener("click", testSample);
  get("weather-rule-add-condition").addEventListener("click", () => {
    if (conditionDrafts.length >= MAX_CONDITIONS) return;
    conditionDrafts.push(defaultCondition());
    renderConditions();
  });
  for (const id of ["weather-rules-kind", "weather-rules-severity", "weather-rules-state"]) {
    get(id).addEventListener("change", () => load());
  }
  get("weather-rules-search").addEventListener("input", () => {
    clearTimeout(debounceId);
    debounceId = window.setTimeout(load, 250);
  });

  return {
    load,
    syncAccess: () => setBusy(false),
    clear: () => {
      clearTimeout(debounceId);
      version = null;
      rules = [];
      capabilities = null;
      closeEditor();
      announce("Weather advisory rules are not loaded.");
      list.replaceChildren();
    },
  };
}
