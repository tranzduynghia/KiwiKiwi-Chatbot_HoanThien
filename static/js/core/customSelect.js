/* Dropdown dùng chung cho biểu mẫu và bộ lọc. */
let activeInstance = null;
let globalObserverInitialized = false;
let globalListenersInitialized = false;
let nextSearchListId = 0;

function isCompactSelect(selectEl) {
  if (!selectEl) return false;
  if (selectEl.classList.contains("text-xs")) return true;
  if (selectEl.classList.contains("py-1") || selectEl.classList.contains("py-1.5")) return true;
  if (selectEl.dataset.field === "tag_preset") return true;
  return false;
}

function getSelectedOption(selectEl) {
  if (!selectEl || !selectEl.options || selectEl.options.length === 0) return null;
  const idx = selectEl.selectedIndex >= 0 ? selectEl.selectedIndex : 0;
  return selectEl.options[idx] || selectEl.options[0] || null;
}

function getSelectedLabel(selectEl) {
  const opt = getSelectedOption(selectEl);
  return opt ? opt.textContent.trim() : "";
}

function copyLayoutClasses(selectEl, wrapEl) {
  const layoutPrefixes = ["w-", "min-w-", "max-w-", "flex-", "basis-", "shrink", "grow", "xs:", "sm:", "fold:", "md:", "lg:", "xl:", "2xl:"];
  const preserved = [];
  selectEl.classList.forEach((cls) => {
    if (layoutPrefixes.some((p) => cls.startsWith(p))) {
      preserved.push(cls);
    }
  });
  if (preserved.length) {
    wrapEl.classList.add(...preserved);
  }
  if (selectEl.classList.contains("inp") || selectEl.classList.contains("stepup-select")) {
    if (!preserved.some((c) => c.startsWith("w-") && c !== "w-auto")) {
      wrapEl.classList.add("ox-select-wrap--block");
    }
  }
}

function closeActiveInstance(restoreFocus = false) {
  if (!activeInstance) return;
  const inst = activeInstance;
  activeInstance = null;
  inst.close(restoreFocus);
}

export function positionViewportPopover(triggerEl, popoverEl, { minWidth = 0, maxHeight = 300 } = {}) {
  const rect = triggerEl.getBoundingClientRect();
  const viewport = window.visualViewport;
  const viewportWidth = Math.min(document.documentElement.clientWidth, viewport?.width ?? window.innerWidth);
  const viewportHeight = viewport?.height ?? window.innerHeight;
  const margin = 12;
  const gap = 6;
  const leftEdge = (viewport?.offsetLeft ?? 0) + margin;
  const topEdge = (viewport?.offsetTop ?? 0) + margin;
  const visibleWidth = Math.max(0, viewportWidth - margin * 2);
  const bottomEdge = topEdge + Math.max(0, viewportHeight - margin * 2);

  popoverEl.style.maxWidth = `min(calc(100vw - 24px), ${visibleWidth}px)`;
  popoverEl.style.minWidth = `${Math.min(minWidth, visibleWidth)}px`;

  const below = Math.max(topEdge, rect.bottom + gap);
  const above = Math.min(bottomEdge, rect.top - gap);
  const spaceBelow = Math.max(0, bottomEdge - below);
  const spaceAbove = Math.max(0, above - topEdge);
  const openUpward = spaceBelow < Math.min(180, maxHeight) && spaceAbove > spaceBelow;
  popoverEl.style.maxHeight = `${Math.min(maxHeight, openUpward ? spaceAbove : spaceBelow)}px`;

  const left = Math.max(leftEdge, Math.min(rect.left, leftEdge + visibleWidth - popoverEl.offsetWidth));
  const preferredTop = openUpward ? above - popoverEl.offsetHeight : below;
  const top = Math.max(topEdge, Math.min(preferredTop, bottomEdge - popoverEl.offsetHeight));
  popoverEl.style.left = `${left}px`;
  popoverEl.style.top = `${top}px`;
  popoverEl.style.bottom = "auto";
  popoverEl.dataset.placement = openUpward ? "top" : "bottom";
}

function positionPopover(triggerEl, popoverEl) {
  positionViewportPopover(triggerEl, popoverEl, { minWidth: Math.max(triggerEl.offsetWidth, 160) });
}

function initGlobalListeners() {
  if (globalListenersInitialized) return;
  globalListenersInitialized = true;

  document.addEventListener("pointerdown", (e) => {
    if (!activeInstance) return;
    const { wrap, popover } = activeInstance;
    if (wrap.contains(e.target) || popover.contains(e.target)) return;
    closeActiveInstance(false);
  });

  document.addEventListener("keydown", (e) => {
    if (!activeInstance) return;
    if (e.key === "Escape") {
      e.preventDefault();
      e.stopPropagation();
      closeActiveInstance(true);
    }
  });

  function repositionActivePopover() {
    if (!activeInstance) return;
    if (!activeInstance.trigger.isConnected) {
      closeActiveInstance();
      return;
    }
    positionPopover(activeInstance.trigger, activeInstance.popover);
  }
  window.addEventListener("resize", repositionActivePopover, { passive: true });
  window.addEventListener("orientationchange", repositionActivePopover, { passive: true });
  window.visualViewport?.addEventListener("resize", repositionActivePopover, { passive: true });
  window.visualViewport?.addEventListener("scroll", repositionActivePopover, { passive: true });

  window.addEventListener(
    "scroll",
    (e) => {
      if (!activeInstance) return;
      if (activeInstance.popover.contains(e.target)) return;
      repositionActivePopover();
    },
    { passive: true, capture: true },
  );
}

export function enhanceSelect(selectEl) {
  if (!selectEl || selectEl.tagName !== "SELECT" || selectEl.closest(".ql-toolbar")) return null;
  if (selectEl.dataset.oxSelectEnhanced === "1") return null;
  const NATIVE_VALUE_DESC = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value");
  const NATIVE_INDEX_DESC = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "selectedIndex");

  initGlobalListeners();
  selectEl.dataset.oxSelectEnhanced = "1";

  const compact = isCompactSelect(selectEl);
  const searchPlaceholder = selectEl.getAttribute("data-search-placeholder");

  const wrap = document.createElement("div");
  wrap.className = "ox-select-wrap";
  copyLayoutClasses(selectEl, wrap);

  const parent = selectEl.parentNode;
  if (parent) {
    parent.insertBefore(wrap, selectEl);
  }
  wrap.appendChild(selectEl);

  selectEl.classList.add("ox-select-native");
  selectEl.tabIndex = -1;
  selectEl.setAttribute("aria-hidden", "true");

  const trigger = document.createElement("button");
  trigger.type = "button";
  trigger.className = compact ? "ox-select-trigger ox-select-trigger--compact" : "ox-select-trigger";
  trigger.setAttribute("aria-haspopup", searchPlaceholder ? "dialog" : "listbox");
  trigger.setAttribute("aria-expanded", "false");

  const labelEl = document.createElement("span");
  labelEl.className = "ox-select-label";

  const chevronSvg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  chevronSvg.setAttribute("width", "13");
  chevronSvg.setAttribute("height", "13");
  chevronSvg.setAttribute("viewBox", "0 0 24 24");
  chevronSvg.setAttribute("fill", "none");
  chevronSvg.setAttribute("stroke", "currentColor");
  chevronSvg.setAttribute("stroke-width", "2");
  chevronSvg.setAttribute("aria-hidden", "true");
  chevronSvg.classList.add("ox-select-chevron");
  const poly = document.createElementNS("http://www.w3.org/2000/svg", "polyline");
  poly.setAttribute("points", "6 9 12 15 18 9");
  chevronSvg.appendChild(poly);

  trigger.appendChild(labelEl);
  trigger.appendChild(chevronSvg);
  wrap.appendChild(trigger);

  const popover = document.createElement("div");
  popover.className = "ox-select-popover hidden";
  popover.style.width = "max-content";
  const optionList = searchPlaceholder ? document.createElement("div") : popover;
  optionList.setAttribute("role", "listbox");

  let searchInput = null;
  let suggestions = null;
  if (searchPlaceholder) {
    optionList.id = `ox-select-search-list-${++nextSearchListId}`;
    popover.id = `${optionList.id}-popup`;
    popover.setAttribute("role", "dialog");
    trigger.setAttribute("aria-controls", popover.id);

    const controls = document.createElement("div");
    controls.className = "p-2 space-y-2";
    searchInput = document.createElement("input");
    searchInput.type = "search";
    searchInput.className = "inp w-full";
    searchInput.placeholder = searchPlaceholder;
    searchInput.autocomplete = "off";
    searchInput.setAttribute("role", "combobox");
    searchInput.setAttribute("aria-label", searchPlaceholder);
    searchInput.setAttribute("aria-autocomplete", "list");
    searchInput.setAttribute("aria-controls", optionList.id);
    searchInput.setAttribute("aria-expanded", "false");

    suggestions = document.createElement("div");
    suggestions.className = "flex flex-wrap gap-1.5";
    controls.append(searchInput, suggestions);
    popover.append(controls, optionList);
  }

  let isOpen = false;
  let focusedIndex = -1;
  let optionButtons = [];
  let typeBuffer = "";
  let typeTimer = null;

  function syncTriggerState() {
    const label = getSelectedLabel(selectEl);
    labelEl.textContent = label;
    const baseTitle = selectEl.getAttribute("title");
    trigger.title = baseTitle && baseTitle !== label ? `${baseTitle}: ${label}` : label;
    const ariaLabel = selectEl.getAttribute("aria-label");
    if (ariaLabel) {
      trigger.setAttribute("aria-label", ariaLabel);
    }
    if (ariaLabel || searchInput) {
      popover.setAttribute("aria-label", ariaLabel || searchPlaceholder);
    }
    if (searchInput) optionList.setAttribute("aria-label", ariaLabel || searchPlaceholder);
    const isDisabled = Boolean(selectEl.disabled);
    trigger.disabled = isDisabled;
    trigger.setAttribute("aria-disabled", String(isDisabled));
    wrap.classList.toggle("is-disabled", isDisabled);
    if (isDisabled && isOpen) {
      closePopover(false);
    }
  }

  function highlightFocused(index) {
    if (!optionButtons.length) {
      focusedIndex = -1;
      return;
    }
    const clamped = Math.max(0, Math.min(optionButtons.length - 1, index));
    focusedIndex = clamped;
    optionButtons.forEach((btn, i) => {
      btn.classList.toggle("is-focused", i === clamped);
    });
    const target = optionButtons[clamped];
    if (searchInput) searchInput.setAttribute("aria-activedescendant", target.id);
    if (target) {
      target.scrollIntoView({ block: "nearest" });
    }
  }

  function buildOptionButton(optEl) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "ox-select-option";
    btn.setAttribute("role", "option");
    btn.dataset.value = optEl.value;
    btn.disabled = Boolean(optEl.disabled || (searchInput && optEl.closest("optgroup")?.disabled));
    if (searchInput) {
      btn.id = `${optionList.id}-option-${optionButtons.length}`;
      btn.tabIndex = -1;
    }

    const isSelected = optEl.selected;
    btn.setAttribute("aria-selected", String(isSelected));
    if (isSelected) btn.classList.add("is-selected");

    const textSpan = document.createElement("span");
    textSpan.className = "ox-select-option-text";
    textSpan.textContent = optEl.textContent.trim();
    btn.title = textSpan.textContent;

    const checkSpan = document.createElement("span");
    checkSpan.className = "ox-select-check";
    checkSpan.setAttribute("aria-hidden", "true");
    checkSpan.textContent = isSelected ? "✓" : "";

    btn.appendChild(textSpan);
    btn.appendChild(checkSpan);

    btn.addEventListener("click", (e) => {
      e.preventDefault();
      e.stopPropagation();
      if (btn.disabled) return;
      selectOptionByElement(optEl);
    });

    return btn;
  }

  function isVisibleSearchOption(option) {
    return !option.hidden && !option.closest("optgroup")?.hidden;
  }

  function renderSuggestions() {
    if (!suggestions) return;
    const focusedChip = suggestions.contains(document.activeElement) ? document.activeElement.dataset.value : null;
    const choices = Array.from(selectEl.options)
      .filter((option) => isVisibleSearchOption(option) && !option.disabled && !option.closest("optgroup")?.disabled)
      .slice(0, 5);
    const chips = choices.map((option) => {
      const chip = document.createElement("button");
      chip.type = "button";
      chip.className = "rounded-full border border-slate-600 px-2 py-1 text-xs hover:bg-slate-700";
      chip.dataset.value = option.value;
      chip.textContent = option.textContent.trim();
      chip.addEventListener("click", () => selectOptionByElement(option));
      return chip;
    });
    suggestions.replaceChildren(...chips);
    if (focusedChip !== null) {
      (chips.find((chip) => chip.dataset.value === focusedChip) || searchInput).focus({ preventScroll: true });
    }
  }

  function renderPopoverOptions(updateSuggestions = true) {
    const previousFocus = searchInput && optionButtons[focusedIndex]?.dataset.value;
    const query = searchInput?.value.trim().toLowerCase() || "";
    optionList.replaceChildren();
    optionButtons = [];
    focusedIndex = -1;

    function appendOption(option) {
      const btn = buildOptionButton(option);
      optionButtons.push(btn);
      optionList.appendChild(btn);
    }

    function matches(option) {
      return option.tagName === "OPTION" && (!searchInput || (
        isVisibleSearchOption(option) &&
        (option.value.toLowerCase().includes(query) || option.textContent.toLowerCase().includes(query))
      ));
    }

    const children = Array.from(selectEl.children);
    children.forEach((child) => {
      if (child.tagName === "OPTGROUP") {
        const options = Array.from(child.children).filter(matches);
        if (searchInput && !options.length) return;
        const groupLabel = document.createElement("div");
        groupLabel.className = "ox-select-group-label";
        groupLabel.textContent = child.label || "";
        optionList.appendChild(groupLabel);
        options.forEach(appendOption);
      } else if (matches(child)) {
        appendOption(child);
      }
    });

    const selectedIdx = optionButtons.findIndex((b) => b.classList.contains("is-selected"));
    focusedIndex = selectedIdx;
    if (searchInput) {
      const previousIdx = optionButtons.findIndex((button) => !button.disabled && button.dataset.value === previousFocus);
      if (previousIdx >= 0) focusedIndex = previousIdx;
      else if (focusedIndex < 0 || optionButtons[focusedIndex].disabled) {
        focusedIndex = optionButtons.findIndex((button) => !button.disabled);
      }
      if (focusedIndex >= 0) searchInput.setAttribute("aria-activedescendant", optionButtons[focusedIndex].id);
      else searchInput.removeAttribute("aria-activedescendant");
      if (updateSuggestions) renderSuggestions();
    }
    optionButtons[focusedIndex]?.classList.add("is-focused");
  }

  function selectOptionByElement(optEl) {
    const prevValue = NATIVE_VALUE_DESC.get.call(selectEl);
    const nextValue = optEl.value;
    NATIVE_VALUE_DESC.set.call(selectEl, nextValue);
    optEl.selected = true;
    syncTriggerState();
    closePopover(true);
    if (prevValue !== nextValue) {
      selectEl.dispatchEvent(new Event("change", { bubbles: true }));
    }
  }

  function openPopover() {
    if (selectEl.disabled || isOpen) return;
    if (activeInstance && activeInstance !== instanceApi) {
      closeActiveInstance(false);
    }
    if (searchInput) {
      searchInput.value = "";
      focusedIndex = -1;
      searchInput.setAttribute("aria-expanded", "true");
    }
    renderPopoverOptions();
    if (!document.body.contains(popover)) {
      document.body.appendChild(popover);
    }
    isOpen = true;
    activeInstance = instanceApi;
    popover.classList.remove("hidden", "is-open");
    positionPopover(trigger, popover);
    trigger.setAttribute("aria-expanded", "true");
    wrap.classList.add("is-open");
    searchInput?.focus({ preventScroll: true });
    requestAnimationFrame(() => {
      if (!isOpen) return;
      popover.classList.add("is-open");
      const selectedBtn = optionButtons[focusedIndex];
      if (selectedBtn && !searchInput) selectedBtn.scrollIntoView({ block: "nearest" });
    });
  }

  function closePopover(restoreFocus = false) {
    if (!isOpen) return;
    isOpen = false;
    if (activeInstance === instanceApi) {
      activeInstance = null;
    }
    popover.classList.remove("is-open");
    popover.classList.add("hidden");
    if (popover.parentNode === document.body) {
      document.body.removeChild(popover);
    }
    trigger.setAttribute("aria-expanded", "false");
    searchInput?.setAttribute("aria-expanded", "false");
    wrap.classList.remove("is-open");
    if (restoreFocus) {
      trigger.focus();
    }
  }

  function moveFocus(delta) {
    if (!optionButtons.length) return;
    let idx = focusedIndex;
    const len = optionButtons.length;
    for (let step = 0; step < len; step += 1) {
      idx = (idx + delta + len) % len;
      if (!optionButtons[idx].disabled) {
        highlightFocused(idx);
        return;
      }
    }
  }

  function handleTypeAhead(key) {
    if (key.length !== 1 || /\s/.test(key)) return;
    typeBuffer += key.toLowerCase();
    clearTimeout(typeTimer);
    typeTimer = setTimeout(() => {
      typeBuffer = "";
    }, 450);

    const matchIdx = optionButtons.findIndex(
      (btn) => !btn.disabled && btn.textContent.trim().toLowerCase().startsWith(typeBuffer),
    );
    if (matchIdx >= 0) {
      highlightFocused(matchIdx);
    }
  }

  function chooseFocusedOption() {
    const focused = optionButtons[focusedIndex];
    if (!focused || focused.disabled) return;
    const option = Array.from(selectEl.options).find((entry) => entry.value === focused.dataset.value);
    if (option) selectOptionByElement(option);
  }

  if (searchInput) {
    searchInput.addEventListener("input", () => {
      renderPopoverOptions(false);
      positionPopover(trigger, popover);
    });
    searchInput.addEventListener("keydown", (event) => {
      if (event.isComposing) return;
      if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        event.preventDefault();
        moveFocus(event.key === "ArrowDown" ? 1 : -1);
      } else if (event.key === "Enter") {
        event.preventDefault();
        chooseFocusedOption();
      }
    });
    popover.addEventListener("focusout", (event) => {
      if (event.relatedTarget && !popover.contains(event.relatedTarget) && event.relatedTarget !== trigger) {
        closePopover(false);
      }
    });
  }

  trigger.addEventListener("click", (e) => {
    e.preventDefault();
    e.stopPropagation();
    if (isOpen) closePopover(false);
    else openPopover();
  });

  trigger.addEventListener("keydown", (e) => {
    if (selectEl.disabled) return;
    if (e.key === "ArrowDown") {
      e.preventDefault();
      if (!isOpen) openPopover();
      else moveFocus(1);
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      if (!isOpen) openPopover();
      else moveFocus(-1);
    } else if (e.key === "Home" && isOpen) {
      e.preventDefault();
      const first = optionButtons.findIndex((b) => !b.disabled);
      if (first >= 0) highlightFocused(first);
    } else if (e.key === "End" && isOpen) {
      e.preventDefault();
      for (let i = optionButtons.length - 1; i >= 0; i -= 1) {
        if (!optionButtons[i].disabled) {
          highlightFocused(i);
          break;
        }
      }
    } else if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      if (!isOpen) {
        openPopover();
      } else chooseFocusedOption();
    } else if (isOpen) {
      handleTypeAhead(e.key);
    }
  });

  selectEl.addEventListener("change", () => {
    syncTriggerState();
    if (isOpen) renderPopoverOptions();
  });

  // Ghi đè getter/setter value & selectedIndex trên instance để đồng bộ khi JS gán .value = "..."
  Object.defineProperty(selectEl, "value", {
    configurable: true,
    get() {
      return NATIVE_VALUE_DESC.get.call(this);
    },
    set(val) {
      NATIVE_VALUE_DESC.set.call(this, val);
      syncTriggerState();
      if (isOpen) renderPopoverOptions();
    },
  });

  Object.defineProperty(selectEl, "selectedIndex", {
    configurable: true,
    get() {
      return NATIVE_INDEX_DESC.get.call(this);
    },
    set(idx) {
      NATIVE_INDEX_DESC.set.call(this, idx);
      syncTriggerState();
      if (isOpen) renderPopoverOptions();
    },
  });

  const selectObserver = new MutationObserver(() => {
    syncTriggerState();
    if (isOpen) {
      renderPopoverOptions();
      positionPopover(trigger, popover);
    }
  });
  selectObserver.observe(selectEl, {
    childList: true,
    subtree: true,
    attributes: true,
    characterData: Boolean(searchInput),
    attributeFilter: searchInput
      ? ["disabled", "title", "aria-label", "class", "hidden", "value", "label", "selected"]
      : ["disabled", "title", "aria-label", "class"],
  });

  const instanceApi = {
    wrap,
    trigger,
    popover,
    close: closePopover,
  };

  syncTriggerState();
  return instanceApi;
}

export function enhanceAllSelects(root = document) {
  if (!root || typeof root.querySelectorAll !== "function") return;
  const selects = root.querySelectorAll("select:not([data-ox-select-enhanced='1'])");
  selects.forEach((sel) => enhanceSelect(sel));
}

export function initCustomSelects(root = document) {
  enhanceAllSelects(root);
  if (globalObserverInitialized || !document.body) return;
  globalObserverInitialized = true;

  const domObserver = new MutationObserver((mutations) => {
    for (const mut of mutations) {
      for (const node of mut.addedNodes) {
        if (node.nodeType !== 1) continue;
        if (node.tagName === "SELECT") {
          enhanceSelect(node);
        } else if (node.querySelectorAll) {
          enhanceAllSelects(node);
        }
      }
    }
  });
  domObserver.observe(document.body, { childList: true, subtree: true });
}
