/**
 * Bộ điều khiển Tab "Điều khoản & Pháp lý" (5-Page Legal CMS với Rich-Text Editor khởi tạo lười)
 * + Danh sách chấp thuận ToS theo múi giờ IP + Cổng đồng thuận Web toàn màn hình.
 */

import { apiRequest, escapeHtml, showToast } from "../../core/api.js";
import { confirmSaveChanges, showConfirmModal } from "../../core/confirmSave.js";
import { closeModalAnimated, openModalAnimated } from "../../core/modalTransition.js";
import { createLegalQuill, loadLegalContentFonts, sanitizeLegalHref } from "./legalQuill.js";

const TOS_VERSION_RE = /^v\d+\.\d+(?:\.\d+)?$/;
const ALLOWED_PREVIEW_TAGS = new Set([
  "P",
  "BR",
  "H1",
  "H2",
  "H3",
  "H4",
  "STRONG",
  "B",
  "EM",
  "I",
  "U",
  "S",
  "SPAN",
  "DIV",
  "UL",
  "OL",
  "LI",
  "BLOCKQUOTE",
  "HR",
  "A",
]);
const DROP_PREVIEW_TAGS = new Set([
  "SCRIPT", "STYLE", "IFRAME", "OBJECT", "EMBED", "APPLET", "SVG", "MATH", "NOSCRIPT", "TEMPLATE",
]);
const PREVIEW_STYLE_PROPERTIES = ["fontFamily", "fontSize", "textAlign", "color", "backgroundColor"];

function detectBrowserTimezone() {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || "";
  } catch {
    return "";
  }
}

/**
 * Lọc an toàn HTML ở phía client trước khi đổ vào khung Xem trước (Live Preview)
 * đồng bộ quy tắc allowlist với bộ lọc nh3 trên server.
 */
function sanitizePreviewHtml(rawHtml) {
  const template = document.createElement("template");
  template.innerHTML = String(rawHtml || "");

  function cleanNode(node) {
    if (node.nodeType === Node.TEXT_NODE) {
      return document.createTextNode(node.textContent || "");
    }
    if (node.nodeType !== Node.ELEMENT_NODE) {
      return document.createDocumentFragment();
    }
    const tag = node.tagName.toUpperCase();
    if (DROP_PREVIEW_TAGS.has(tag)) {
      return document.createDocumentFragment();
    }
    if (!ALLOWED_PREVIEW_TAGS.has(tag)) {
      const frag = document.createDocumentFragment();
      Array.from(node.childNodes).forEach((child) => frag.appendChild(cleanNode(child)));
      return frag;
    }

    const el = document.createElement(tag.toLowerCase());
    PREVIEW_STYLE_PROPERTIES.forEach((property) => {
      if (node.style?.[property]) el.style[property] = node.style[property];
    });
    for (const cls of node.classList) {
      if (/^ql-indent-[1-8]$/.test(cls)) el.classList.add(cls);
      if (/^ql-align-(center|right|justify)$/.test(cls) && !el.style.textAlign) {
        el.style.textAlign = cls.slice("ql-align-".length);
      }
    }

    if (tag === "A") {
      const href = sanitizeLegalHref(node.getAttribute("href"));
      if (href) {
        el.setAttribute("href", href);
        if (/^https:\/\//i.test(href)) {
          el.setAttribute("target", "_blank");
          el.setAttribute("rel", "noopener noreferrer");
        }
      }
    }

    Array.from(node.childNodes).forEach((child) => el.appendChild(cleanNode(child)));
    return el;
  }

  const wrapper = document.createElement("div");
  Array.from(template.content.childNodes).forEach((child) => wrapper.appendChild(cleanNode(child)));
  return wrapper.innerHTML;
}

export function createLegalCmsTabController({
  isAdmin,
  isStepUpUnlocked = () => true,
  onRequestUnlock = null,
} = {}) {
  let editorInitialized = false;
  let currentDocKey = "toslinks";
  let activeTosVersion = "v1.0";
  let initialSnapshot = null;
  let viewMode = "edit";
  let editor = null;
  let loadRevision = 0;

  let currentCursor = "0";
  let nextCursor = null;
  let prevCursor = null;
  let currentSearch = "";
  let discordPromptBaseUrl = "https://kiwikiwi.dpdns.org";
  let discordPreviewMode = "welcome";
  let initialDiscordPromptSnapshot = null;

  function renderDiscordPromptPreview() {
    const welcomeEl = document.getElementById("legal-discord-welcome-tpl");
    const updateEl = document.getElementById("legal-discord-update-tpl");
    const btnLabelEl = document.getElementById("legal-discord-btn-label");
    const previewTextEl = document.getElementById("legal-discord-preview-text");
    const previewBtnEl = document.getElementById("legal-discord-preview-btn");
    const modeBadgeEl = document.getElementById("legal-discord-preview-mode-badge");
    const welcomeTab = document.getElementById("btn-discord-preview-welcome");
    const updateTab = document.getElementById("btn-discord-preview-update");

    if (welcomeTab) welcomeTab.setAttribute("aria-pressed", String(discordPreviewMode === "welcome"));
    if (updateTab) updateTab.setAttribute("aria-pressed", String(discordPreviewMode === "update"));
    if (modeBadgeEl) {
      modeBadgeEl.textContent = discordPreviewMode === "update" ? "Cập nhật phiên bản" : "Lần đầu";
    }

    const verVal = (document.getElementById("legal-tos-version")?.value || "").trim() || activeTosVersion || "v1.0";
    const rawTpl =
      discordPreviewMode === "update"
        ? (updateEl?.value || "").trim()
        : (welcomeEl?.value || "").trim();
    const rendered = rawTpl
      .replace(/\{version\}/g, verVal)
      .replace(/\{previous_version\}/g, "v1.0")
      .replace(/\{base_url\}/g, discordPromptBaseUrl);

    if (previewTextEl) previewTextEl.textContent = rendered || "(Chưa nhập mẫu tin nhắn)";
    const btnLabel = (btnLabelEl?.value || "").trim() || "Tôi đồng ý (Accept Terms)";
    if (previewBtnEl) previewBtnEl.textContent = `✅ ${btnLabel}`;
  }

  function getEditorHtml() {
    if (!editor || editor.getLength() === 1) return "";
    const template = document.createElement("template");
    template.innerHTML = editor.getSemanticHTML();

    // Quill exports nonbreaking spaces for every space and omits list item alignment.
    const walker = document.createTreeWalker(template.content, NodeFilter.SHOW_TEXT);
    while (walker.nextNode()) {
      walker.currentNode.data = walker.currentNode.data.replace(/\u00a0+/g, (spaces) =>
        " " + spaces.slice(1)
      );
    }
    const listItems = template.content.querySelectorAll("li");
    const editorItems = editor.root.querySelectorAll("li");
    if (listItems.length === editorItems.length) {
      listItems.forEach((item, index) => {
        const align = editorItems[index].style.textAlign;
        if (align) item.style.textAlign = align;
      });
    }
    return template.innerHTML.trim();
  }

  function setEditorHtml(html) {
    if (!editor) return;
    const tooltip = editor.theme.tooltip;
    if (tooltip) {
      tooltip.hide();
      tooltip.textbox.value = "";
      tooltip.preview.removeAttribute("href");
      tooltip.preview.textContent = "";
    }
    const safeHtml = sanitizePreviewHtml(html);
    loadLegalContentFonts(safeHtml);
    editor.clipboard.dangerouslyPasteHTML(safeHtml, "silent");
    editor.history.clear();
    updateCharCount();
  }

  function updateCharCount() {
    const charEl = document.getElementById("legal-body-chars");
    if (charEl && editor) {
      charEl.textContent = `${getEditorHtml().length.toLocaleString("vi-VN")} ký tự HTML`;
    }
  }

  function setViewMode(mode) {
    viewMode = mode === "preview" ? "preview" : "edit";
    const rteWrap = document.getElementById("legal-rte-container");
    const previewWrap = document.getElementById("legal-rte-preview-wrap");
    const editBtn = document.getElementById("btn-rte-mode-edit");
    const prevBtn = document.getElementById("btn-rte-mode-preview");

    if (editBtn) editBtn.setAttribute("aria-pressed", String(viewMode === "edit"));
    if (prevBtn) prevBtn.setAttribute("aria-pressed", String(viewMode === "preview"));

    if (viewMode === "preview") {
      const titleVal = (document.getElementById("legal-doc-title")?.value || "").trim();
      const subVal = (document.getElementById("legal-doc-subtitle")?.value || "").trim();
      const verVal = (document.getElementById("legal-tos-version")?.value || "").trim() || activeTosVersion;

      const pTitle = document.getElementById("legal-preview-title");
      const pSub = document.getElementById("legal-preview-subtitle");
      const pVer = document.getElementById("legal-preview-version");
      const pBody = document.getElementById("legal-preview-body");
      if (pTitle) pTitle.textContent = titleVal || "(Chưa có tiêu đề)";
      if (pSub) pSub.textContent = subVal;
      if (pVer) pVer.textContent = verVal;
      if (pBody) pBody.innerHTML = sanitizePreviewHtml(getEditorHtml());

      if (rteWrap) rteWrap.classList.add("hidden");
      if (previewWrap) previewWrap.classList.remove("hidden");
    } else {
      if (previewWrap) previewWrap.classList.add("hidden");
      if (rteWrap) rteWrap.classList.remove("hidden");
    }
  }

  function setTempLockedView(isLocked) {
    const lockedCard = document.getElementById("legal-temp-locked-card");
    const workspace = document.getElementById("legal-editor-workspace");
    if (lockedCard) lockedCard.classList.toggle("hidden", !isLocked);
    if (workspace) workspace.classList.toggle("hidden", isLocked);
  }

  function lockTempIfActive() {
    if (currentDocKey !== "temp") return;
    initialSnapshot = null;
    loadRevision++;
    const titleEl = document.getElementById("legal-doc-title");
    const subEl = document.getElementById("legal-doc-subtitle");
    const previewTitleEl = document.getElementById("legal-preview-title");
    const previewSubEl = document.getElementById("legal-preview-subtitle");
    const previewBody = document.getElementById("legal-preview-body");
    const stepUpBar = document.getElementById("temp-stepup-bar");
    if (titleEl) titleEl.value = "";
    if (subEl) subEl.value = "";
    if (previewTitleEl) previewTitleEl.textContent = "—";
    if (previewSubEl) previewSubEl.textContent = "";
    setEditorHtml("");
    editor?.blur();
    if (previewBody) previewBody.replaceChildren();
    if (stepUpBar) stepUpBar.replaceChildren();
    setTempLockedView(true);
  }

  function syncPageTabs() {
    document.querySelectorAll(".ox-legal-page-tab").forEach((btn) => {
      btn.dataset.active = String(btn.dataset.legalPage === currentDocKey);
    });
    const routeBadge = document.getElementById("legal-current-route-badge");
    if (routeBadge) routeBadge.textContent = `/${currentDocKey}`;
    const tempPushWrap = document.getElementById("legal-temp-push-wrap");
    if (tempPushWrap) {
      tempPushWrap.classList.toggle("hidden", currentDocKey !== "temp");
    }
    const saveBtn = document.getElementById("btn-save-legal");
    if (saveBtn) {
      saveBtn.textContent = currentDocKey === "temp" ? "💾 Lưu bản nháp /temp" : "💾 Lưu trang & Phiên bản ToS";
    }
    const stepUpBar = document.getElementById("temp-stepup-bar");
    if (stepUpBar) {
      stepUpBar.classList.toggle("hidden", currentDocKey !== "temp");
    }
  }

  async function loadPage(docKey = currentDocKey) {
    const revision = ++loadRevision;
    const saveButtons = ["btn-save-legal", "btn-push-temp-legal"]
      .map((id) => document.getElementById(id)).filter(Boolean);
    saveButtons.forEach((button) => { button.disabled = true; });
    currentDocKey = docKey;
    syncPageTabs();
    if (currentDocKey === "temp" && !isStepUpUnlocked()) {
      lockTempIfActive();
      if (typeof onRequestUnlock === "function") {
        onRequestUnlock("temp", { afterUnlock: () => loadPage("temp") });
      }
      return;
    }
    setTempLockedView(false);
    try {
      const tz = detectBrowserTimezone();
      const params = new URLSearchParams();
      if (tz) params.set("tz", tz);
      let endpoint;
      if (currentDocKey === "temp") {
        const qs = params.toString();
        endpoint = qs ? `/api/legal/temp?${qs}` : "/api/legal/temp";
      } else {
        params.set("doc_key", currentDocKey);
        endpoint = `/api/legal?${params.toString()}`;
      }
      const data = await apiRequest(endpoint, { cache: "no-store" });
      if (revision !== loadRevision) return;

      activeTosVersion = data.active_tos_version || "v1.0";
      const doc = data.doc || { title: "", subtitle: "", body: "" };

      const verBadge = document.getElementById("legal-active-version-badge");
      if (verBadge) verBadge.textContent = `Phiên bản: ${activeTosVersion}`;
      const updBadge = document.getElementById("legal-updated-badge");
      if (updBadge) updBadge.textContent = `Cập nhật: ${doc.tos_updated_at_formatted || data.tos_updated_at_formatted || "—"}`;
      const tzBadge = document.getElementById("legal-timezone-badge");
      if (tzBadge && data.timezone_label) {
        tzBadge.textContent = `🕒 Múi giờ IP truy cập: ${data.timezone_label}`;
      }

      const titleEl = document.getElementById("legal-doc-title");
      const subEl = document.getElementById("legal-doc-subtitle");
      const verEl = document.getElementById("legal-tos-version");

      if (titleEl) titleEl.value = doc.title || "";
      if (subEl) subEl.value = doc.subtitle || "";
      if (verEl) verEl.value = activeTosVersion;
      setEditorHtml(doc.body || "");

      // Nạp cấu hình mẫu tin nhắn yêu cầu đồng ý ToS trên Discord
      const dp = data.discord_prompt || {};
      discordPromptBaseUrl = dp.base_url || "https://kiwikiwi.dpdns.org";
      const welcomeEl = document.getElementById("legal-discord-welcome-tpl");
      const updateEl = document.getElementById("legal-discord-update-tpl");
      const btnLabelEl = document.getElementById("legal-discord-btn-label");
      if (welcomeEl && dp.discord_tos_welcome_template !== undefined) {
        welcomeEl.value = dp.discord_tos_welcome_template || "";
      }
      if (updateEl && dp.discord_tos_update_template !== undefined) {
        updateEl.value = dp.discord_tos_update_template || "";
      }
      if (btnLabelEl && dp.discord_tos_button_label !== undefined) {
        btnLabelEl.value = dp.discord_tos_button_label || "";
      }
      initialDiscordPromptSnapshot = {
        "legal.discord_tos_welcome_template": welcomeEl ? welcomeEl.value : "",
        "legal.discord_tos_update_template": updateEl ? updateEl.value : "",
        "legal.discord_tos_button_label": btnLabelEl ? btnLabelEl.value : "",
      };
      renderDiscordPromptPreview();

      initialSnapshot = {
        "legal.active_tos_version": activeTosVersion,
        [`legal.docs.${currentDocKey}.title`]: doc.title || "",
        [`legal.docs.${currentDocKey}.subtitle`]: doc.subtitle || "",
        [`legal.docs.${currentDocKey}.body`]: editor ? getEditorHtml() : doc.body || "",
      };
      saveButtons.forEach((button) => { button.disabled = false; });
      if (viewMode === "preview") setViewMode("preview");
    } catch (err) {
      showToast("Không tải được tài liệu Pháp lý: " + err.message, false);
    }
  }

  async function loadAcceptances(cursor = "0") {
    const tbody = document.getElementById("tos-accept-tbody");
    try {
      const tz = detectBrowserTimezone();
      const params = new URLSearchParams({
        limit: "15",
        cursor: String(cursor || "0"),
      });
      if (currentSearch) params.set("q", currentSearch);
      if (tz) params.set("tz", tz);

      const data = await apiRequest(`/api/legal/acceptances?${params.toString()}`);
      currentCursor = data.cursor || "0";
      nextCursor = data.next_cursor;
      prevCursor = data.prev_cursor;

      const tzBadge = document.getElementById("legal-timezone-badge");
      if (tzBadge && data.timezone_label) {
        tzBadge.textContent = `🕒 Múi giờ IP truy cập: ${data.timezone_label}`;
      }
      const countEl = document.getElementById("tos-accept-count");
      if (countEl) countEl.textContent = `${data.total || 0} lượt chấp thuận`;

      const pageNum = Math.floor(Number(currentCursor || 0) / (data.limit || 15)) + 1;
      const pageInfo = document.getElementById("tos-accept-page-info");
      if (pageInfo) pageInfo.textContent = `Trang ${pageNum} · Hiển thị ${data.items.length}/${data.total || 0}`;

      const prevBtn = document.getElementById("btn-tos-prev");
      const nextBtn = document.getElementById("btn-tos-next");
      if (prevBtn) prevBtn.disabled = prevCursor === null || prevCursor === undefined;
      if (nextBtn) nextBtn.disabled = !data.has_more;

      if (!tbody) return;
      if (!data.items.length) {
        tbody.innerHTML =
          '<tr><td colspan="6" class="py-6 text-center ox-text-secondary">Chưa có người dùng nào ghi nhận chấp thuận ToS.</td></tr>';
        return;
      }

      tbody.innerHTML = data.items
        .map((item) => {
          const verBadgeClass = item.is_current_version
            ? "ox-badge-emerald"
            : "ox-badge-amber";
          const verNote = item.is_current_version ? "Hiện hành" : `Cũ (cần ${escapeHtml(data.active_tos_version)})`;
          const sourceBadge =
            item.consent_source === "web"
              ? '<span class="px-2 py-0.5 rounded-full text-[10px] bg-sky-500/15 text-sky-300 border border-sky-500/30">Web</span>'
              : '<span class="px-2 py-0.5 rounded-full text-[10px] bg-indigo-500/15 text-indigo-300 border border-indigo-500/30">Discord</span>';
          const revokeBtn = isAdmin
            ? `<button type="button" data-revoke-tos-uid="${escapeHtml(item.discord_user_id)}" data-revoke-tos-ver="${escapeHtml(item.tos_accepted_version)}" data-revoke-tos-name="${escapeHtml(item.discord_username || item.discord_user_id)}" class="btn-danger text-[11px] px-2 py-1 whitespace-nowrap">Thu hồi</button>`
            : "—";
          return `
            <tr class="ox-table-row">
              <td class="py-2.5 pr-3 font-mono ox-text-primary">${escapeHtml(item.discord_user_id)}</td>
              <td class="py-2.5 pr-3 ox-text-primary font-medium">${escapeHtml(item.discord_username || "—")}</td>
              <td class="py-2.5 pr-3">
                <span class="inline-flex items-center gap-1.5 px-2 py-0.5 rounded-full border font-mono text-[10px] ${verBadgeClass}">
                  ${escapeHtml(item.tos_accepted_version)} · ${verNote}
                </span>
              </td>
              <td class="py-2.5 pr-3">${sourceBadge}</td>
              <td class="py-2.5 pr-3 text-right font-mono ox-text-secondary">${escapeHtml(item.tos_accepted_at_formatted || "—")}</td>
              <td class="py-2.5 text-right whitespace-nowrap">${revokeBtn}</td>
            </tr>
          `;
        })
        .join("");
    } catch (err) {
      if (tbody) {
        tbody.innerHTML = `<tr><td colspan="6" class="py-6 text-center text-rose-400">${escapeHtml(err.message)}</td></tr>`;
      }
    }
  }

  /**
   * Khởi tạo lười toàn bộ trình lắng nghe Rich-Text Editor chỉ khi Admin mở tab "Điều khoản & Pháp lý".
   */
  function ensureEditorInitialized() {
    if (editorInitialized) return;
    editorInitialized = true;

    const unlockTempBtn = document.getElementById("btn-unlock-temp-draft");
    if (unlockTempBtn) {
      unlockTempBtn.addEventListener("click", () => {
        if (typeof onRequestUnlock === "function") {
          onRequestUnlock("temp", { afterUnlock: () => loadPage("temp") });
        }
      });
    }

    const tabsWrap = document.getElementById("legal-page-tabs");
    if (tabsWrap) {
      tabsWrap.addEventListener("click", (event) => {
        const btn = event.target.closest("button[data-legal-page]");
        if (!btn) return;
        loadPage(btn.dataset.legalPage);
      });
    }

    const editModeBtn = document.getElementById("btn-rte-mode-edit");
    const previewModeBtn = document.getElementById("btn-rte-mode-preview");
    if (editModeBtn) editModeBtn.addEventListener("click", () => setViewMode("edit"));
    if (previewModeBtn) previewModeBtn.addEventListener("click", () => setViewMode("preview"));

    const editorMount = document.getElementById("legal-rte-editor");
    if (editorMount) {
      editor = createLegalQuill(editorMount, isAdmin);
      editor.on("text-change", updateCharCount);
    }

    const reloadBtn = document.getElementById("btn-reload-legal");
    if (reloadBtn) reloadBtn.addEventListener("click", () => loadPage(currentDocKey));

    const saveBtn = document.getElementById("btn-save-legal");
    if (saveBtn && isAdmin) {
      saveBtn.addEventListener("click", async () => {
        const titleVal = (document.getElementById("legal-doc-title")?.value || "").trim();
        const subVal = (document.getElementById("legal-doc-subtitle")?.value || "").trim();
        const verVal = (document.getElementById("legal-tos-version")?.value || "").trim();
        const bodyHtml = getEditorHtml();
        const docKey = currentDocKey;
        const revision = loadRevision;

        if (docKey === "temp") {
          const nextTempSnapshot = {
            "legal.docs.temp.title": titleVal,
            "legal.docs.temp.subtitle": subVal,
            "legal.docs.temp.body": bodyHtml,
          };
          await confirmSaveChanges({
            title: "Xác nhận lưu bản nháp nội bộ /temp",
            subtitle: "Nội dung được lọc an toàn trên server và lưu vào MongoDB (ẩn hoàn toàn khỏi công chúng)",
            before: initialSnapshot || {},
            after: nextTempSnapshot,
            confirmLabel: "Xác nhận lưu nháp",
            confirmTone: "primary",
            onConfirm: async (changes) => {
              await apiRequest("/api/legal/temp", {
                method: "PUT",
                cache: "no-store",
                body: JSON.stringify({
                  title: titleVal,
                  subtitle: subVal,
                  body: bodyHtml,
                  changes,
                }),
              });
              showToast("✅ Đã lưu bản nháp nội bộ /temp!");
              if (revision === loadRevision) await loadPage("temp");
            },
          });
          return;
        }

        if (!TOS_VERSION_RE.test(verVal)) {
          showToast("Phiên bản ToS phải theo định dạng vX.Y hoặc vX.Y.Z (ví dụ: v1.0, v1.1).", false);
          return;
        }

        const nextSnapshot = {
          "legal.active_tos_version": verVal,
          [`legal.docs.${docKey}.title`]: titleVal,
          [`legal.docs.${docKey}.subtitle`]: subVal,
          [`legal.docs.${docKey}.body`]: bodyHtml,
        };
        const isBump = verVal !== activeTosVersion;

        await confirmSaveChanges({
          title: isBump
            ? `Xác nhận lưu /${docKey} & nâng ToS lên ${verVal}`
            : `Xác nhận lưu nội dung Rich-Text /${docKey}`,
          subtitle: "Nội dung sẽ được lọc allowlist chống XSS trên server, lưu MongoDB và ghi vào Nhật ký chỉnh sửa",
          before: initialSnapshot || {},
          after: nextSnapshot,
          confirmLabel: isBump ? "Xác nhận nâng phiên bản ToS" : "Xác nhận lưu trang",
          confirmTone: isBump ? "danger" : "primary",
          onConfirm: async (changes) => {
            await apiRequest("/api/legal", {
              method: "PUT",
              cache: "no-store",
              body: JSON.stringify({
                doc_key: docKey,
                title: titleVal,
                subtitle: subVal,
                body: bodyHtml,
                active_tos_version: verVal,
                changes,
              }),
            });
            showToast(
              isBump
                ? `✅ Đã nâng phiên bản ToS lên ${verVal} và lưu trang /${docKey}!`
                : `✅ Đã lưu nội dung Rich-Text cho /${docKey}!`
            );
            await Promise.all([revision === loadRevision && loadPage(docKey), loadAcceptances("0")]);
          },
        });
      });
    }

    const pushTempBtn = document.getElementById("btn-push-temp-legal");
    if (pushTempBtn && isAdmin) {
      pushTempBtn.addEventListener("click", async () => {
        if (currentDocKey !== "temp") return;
        const revision = loadRevision;
        const targetSelect = document.getElementById("legal-temp-push-target");
        const targetKey = (targetSelect?.value || "toslinks").trim().toLowerCase();
        const titleVal = (document.getElementById("legal-doc-title")?.value || "").trim();
        const subVal = (document.getElementById("legal-doc-subtitle")?.value || "").trim();
        const verVal = (document.getElementById("legal-tos-version")?.value || "").trim();
        const bodyHtml = getEditorHtml();

        if (!TOS_VERSION_RE.test(verVal)) {
          showToast("Phiên bản ToS phải theo định dạng vX.Y hoặc vX.Y.Z (ví dụ: v1.0, v1.1).", false);
          return;
        }

        const isBump = verVal !== activeTosVersion;
        await confirmSaveChanges({
          title: `Xác nhận đẩy bản nháp /temp sang /${targetKey}`,
          subtitle: `Nội dung hiện tại trên /temp sẽ ghi đè lên trang công khai /${targetKey}, lưu MongoDB và xóa cache CDN`,
          before: { [`legal.docs.${targetKey}.source`]: `Trang /${targetKey} hiện hành` },
          after: {
            [`legal.docs.${targetKey}.source`]: "Ghi đè từ /temp",
            [`legal.docs.${targetKey}.title`]: titleVal,
            [`legal.docs.${targetKey}.body`]: bodyHtml,
            "legal.active_tos_version": verVal,
          },
          confirmLabel: `Xác nhận đẩy sang /${targetKey}`,
          confirmTone: isBump ? "danger" : "primary",
          onConfirm: async (changes) => {
            await apiRequest("/api/legal/temp/push", {
              method: "POST",
              cache: "no-store",
              body: JSON.stringify({
                target_doc_key: targetKey,
                title: titleVal,
                subtitle: subVal,
                body: bodyHtml,
                active_tos_version: verVal,
                changes,
              }),
            });
            showToast(`🚀 Đã đẩy nội dung từ /temp sang /${targetKey}!`);
            await Promise.all([revision === loadRevision && loadPage("temp"), loadAcceptances("0")]);
          },
        });
      });
    }

    // Bộ tìm kiếm & phân trang cursor cho Danh sách chấp thuận ToS
    const searchInput = document.getElementById("tos-accept-search");
    const searchBtn = document.getElementById("btn-search-tos-accept");
    const refreshBtn = document.getElementById("btn-refresh-tos-accept");
    const triggerSearch = () => {
      currentSearch = searchInput ? searchInput.value.trim() : "";
      loadAcceptances("0");
    };
    if (searchBtn) searchBtn.addEventListener("click", triggerSearch);
    if (searchInput) {
      searchInput.addEventListener("keydown", (event) => {
        if (event.key === "Enter") {
          event.preventDefault();
          triggerSearch();
        }
      });
    }
    if (refreshBtn) refreshBtn.addEventListener("click", () => loadAcceptances(currentCursor));

    const prevBtn = document.getElementById("btn-tos-prev");
    const nextBtn = document.getElementById("btn-tos-next");
    if (prevBtn) {
      prevBtn.addEventListener("click", () => {
        if (prevCursor !== null && prevCursor !== undefined) loadAcceptances(prevCursor);
      });
    }
    if (nextBtn) {
      nextBtn.addEventListener("click", () => {
        if (nextCursor !== null && nextCursor !== undefined) loadAcceptances(nextCursor);
      });
    }

    // Xem trước trực tiếp & lưu mẫu tin nhắn yêu cầu đồng ý ToS trên Discord
    const previewWelcomeBtn = document.getElementById("btn-discord-preview-welcome");
    const previewUpdateBtn = document.getElementById("btn-discord-preview-update");
    if (previewWelcomeBtn) {
      previewWelcomeBtn.addEventListener("click", () => {
        discordPreviewMode = "welcome";
        renderDiscordPromptPreview();
      });
    }
    if (previewUpdateBtn) {
      previewUpdateBtn.addEventListener("click", () => {
        discordPreviewMode = "update";
        renderDiscordPromptPreview();
      });
    }
    ["legal-discord-welcome-tpl", "legal-discord-update-tpl", "legal-discord-btn-label", "legal-tos-version"].forEach(
      (id) => {
        const el = document.getElementById(id);
        if (el) el.addEventListener("input", renderDiscordPromptPreview);
      }
    );

    const saveDiscordPromptBtn = document.getElementById("btn-save-discord-prompt");
    if (saveDiscordPromptBtn && isAdmin) {
      saveDiscordPromptBtn.addEventListener("click", async () => {
        const welcomeVal = (document.getElementById("legal-discord-welcome-tpl")?.value || "").trim();
        const updateVal = (document.getElementById("legal-discord-update-tpl")?.value || "").trim();
        const labelVal = (document.getElementById("legal-discord-btn-label")?.value || "").trim();
        if (welcomeVal.length < 10 || updateVal.length < 10) {
          showToast("Mỗi mẫu tin nhắn Discord phải có ít nhất 10 ký tự.", false);
          return;
        }
        if (!labelVal || labelVal.length > 60) {
          showToast("Nhãn nút đồng ý phải từ 1 đến 60 ký tự.", false);
          return;
        }

        const nextPromptSnapshot = {
          "legal.discord_tos_welcome_template": welcomeVal,
          "legal.discord_tos_update_template": updateVal,
          "legal.discord_tos_button_label": labelVal,
        };
        await confirmSaveChanges({
          title: "Xác nhận lưu mẫu tin nhắn ToS trên Discord",
          subtitle: "Áp dụng nóng cho mọi thông báo ephemeral yêu cầu đồng ý ToS và ghi vào Nhật ký chỉnh sửa",
          before: initialDiscordPromptSnapshot || {},
          after: nextPromptSnapshot,
          confirmLabel: "Xác nhận lưu mẫu Discord",
          onConfirm: async (changes) => {
            await apiRequest("/api/legal/discord-prompt", {
              method: "PUT",
              body: JSON.stringify({
                discord_tos_welcome_template: welcomeVal,
                discord_tos_update_template: updateVal,
                discord_tos_button_label: labelVal,
                changes,
              }),
            });
            initialDiscordPromptSnapshot = { ...nextPromptSnapshot };
            showToast("✅ Đã lưu mẫu tin nhắn đồng ý ToS trên Discord!");
          },
        });
      });
    }

    // Ủy quyền sự kiện cho nút Thu hồi (Revoke) trên từng dòng Danh sách chấp thuận ToS
    const acceptTbody = document.getElementById("tos-accept-tbody");
    if (acceptTbody && isAdmin) {
      acceptTbody.addEventListener("click", async (event) => {
        const btn = event.target.closest("button[data-revoke-tos-uid]");
        if (!btn) return;
        const uid = btn.dataset.revokeTosUid || "";
        const prevVer = btn.dataset.revokeTosVer || "—";
        const displayName = btn.dataset.revokeTosName || uid;
        if (!uid) return;

        await showConfirmModal({
          title: `Thu hồi chấp thuận ToS của ${displayName}`,
          subtitle: "Người dùng sẽ bị yêu cầu bấm đồng ý Điều khoản lại ở lượt dùng /ask, phiên AI hoặc /me tiếp theo",
          warning: `Hành động này xóa ngay bản ghi chấp thuận phiên bản ${prevVer} của ID ${uid} khỏi MongoDB và bộ đệm RAM (ghi Audit Log TOS_CONSENT_REVOKED).`,
          changes: [
            {
              key: `tos_acceptances.${uid}.tos_accepted_version`,
              label: `Trạng thái đồng ý ToS (${uid})`,
              before: prevVer,
              after: "(Đã thu hồi — cần đồng ý lại)",
              isHighImpact: true,
            },
          ],
          confirmLabel: "Xác nhận thu hồi",
          confirmTone: "danger",
          onConfirm: async () => {
            await apiRequest(`/api/legal/acceptances/${encodeURIComponent(uid)}/revoke`, {
              method: "POST",
            });
            showToast(`🔄 Đã thu hồi chấp thuận ToS của ${displayName}.`);
            await loadAcceptances(currentCursor);
          },
        });
      });
    }
  }

  async function onTabActivated() {
    ensureEditorInitialized();
    await Promise.all([loadPage(currentDocKey), loadAcceptances("0")]);
  }

  return {
    onTabActivated,
    initEditor: ensureEditorInitialized,
    loadPage,
    loadAcceptances,
    lockTempIfActive,
    isTempActive: () => currentDocKey === "temp",
  };
}

/**
 * Cổng đồng thuận Điều khoản toàn màn hình trên Web Dashboard.
 */
export async function initWebTosConsentGate() {
  const modal = document.getElementById("tos-consent-modal");
  const panel = document.getElementById("tos-consent-panel");
  const acceptBtn = document.getElementById("btn-accept-tos-web");
  const versionEl = document.getElementById("tos-consent-version");
  const descEl = document.getElementById("tos-consent-desc");
  if (!modal || !panel || !acceptBtn) return;

  try {
    const status = await apiRequest("/api/legal/consent-status");
    if (!status.requires_consent) return;

    if (versionEl) versionEl.textContent = status.active_tos_version || "v1.0";
    if (descEl) {
      descEl.textContent = status.is_update
        ? `Điều khoản Sử dụng đã được nâng cấp lên phiên bản ${status.active_tos_version} (phiên bản trước: ${status.accepted_version}). Vui lòng xem lại và xác nhận để tiếp tục.`
        : `Trước khi tiếp tục sử dụng bảng điều khiển KiwiKiwi, vui lòng đọc và đồng ý Điều khoản Sử dụng phiên bản ${status.active_tos_version}.`;
    }

    openModalAnimated(modal, panel);

    acceptBtn.addEventListener(
      "click",
      async () => {
        acceptBtn.disabled = true;
        acceptBtn.textContent = "Đang ghi nhận...";
        try {
          await apiRequest("/api/legal/accept", {
            method: "POST",
            body: JSON.stringify({ source: "web" }),
          });
          closeModalAnimated(modal, panel);
          showToast(`✅ Đã xác nhận Điều khoản Sử dụng ${status.active_tos_version}!`);
        } catch (err) {
          acceptBtn.disabled = false;
          acceptBtn.textContent = "✅ Tôi đồng ý (Accept Terms)";
          showToast(err.message || "Không ghi nhận được đồng thuận ToS.", false);
        }
      },
      { once: true }
    );
  } catch {
    // Bỏ qua nếu không kiểm tra được trạng thái đồng thuận
  }
}
