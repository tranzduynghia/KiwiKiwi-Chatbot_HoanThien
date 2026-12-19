/**
 * Bộ điều khiển trang nháp độc lập `/temp` với Step-up Auth (60s idle auto-lock) và True DOM Destruction.
 * - Tuyệt đối không tải nội dung `/temp` khi chưa xác thực Step-up.
 * - Khi hết 60s hoặc khóa thủ công: xóa sạch toàn bộ DOM bằng `replaceChildren()` và mở lại modal xác thực.
 */

import { apiRequest, escapeHtml, setStepUpRefreshedHandler, setStepUpRequiredHandler } from "../../core/api.js";
import { initCustomSelects } from "../../core/customSelect.js";
import { createStepUpController, buildLockCardElement } from "../../core/stepUp.js";
import { initThemeSwitcher } from "../../core/themeSwitcher.js";
import { createLegalCmsTabController } from "./legalCmsTab.js";

const rawBootstrap = await apiRequest("/api/dashboard-bootstrap", { cache: "no-store" });
const publicTos = await apiRequest("/api/legal/tos", { cache: "no-store", redirectOn401: false }).catch(() => ({}));
const bootstrap = {
  isAdmin: Boolean(rawBootstrap.is_admin),
  authType: rawBootstrap.auth_type || "password",
  discordOauthEnabled: Boolean(rawBootstrap.discord_oauth_enabled),
  stepUpTimeoutSeconds: Number(rawBootstrap.step_up_timeout_seconds) || 60,
  activeTosVersion: publicTos.doc?.active_tos_version || "v1.0",
};
const isAdmin = Boolean(bootstrap.isAdmin);
let activeController = null;

function renderLockedState(onUnlockClick) {
  const root = document.getElementById("temp-content-root");
  if (!root) return;
  root.replaceChildren();
  root.appendChild(
    buildLockCardElement({
      title: "Trang nháp (/temp) đang được khóa",
      description:
        "Nội dung nháp được bảo vệ bằng Step-up Auth và tự hủy hoàn toàn khỏi bộ nhớ và DOM khi không thao tác.",
      headingTag: "h2",
      onUnlockClick,
    })
  );
}

function mountTempEditorDom() {
  const root = document.getElementById("temp-content-root");
  if (!root) return;
  root.replaceChildren();

  const disabledAttr = isAdmin ? "" : "disabled";
  const activeVer = bootstrap.activeTosVersion || "v1.0";
  const safeActiveVer = escapeHtml(activeVer);

  root.innerHTML = `
    <div class="card p-5 space-y-4">
      <div class="flex flex-wrap items-center justify-between gap-3 border-b border-[var(--border-subtle)] pb-3">
        <div>
          <h2 class="font-semibold text-sm text-rose-400">Trình soạn thảo Rich-Text · Trang nháp (/temp)</h2>
          <p class="text-[11px] text-[#8b95a7] mt-0.5">Lưu trực tiếp trên MongoDB (0 MB RAM đệm) · Đẩy sang 1 trong 5 trang công khai khi sẵn sàng.</p>
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <span id="legal-active-version-badge" class="text-[11px] font-mono font-semibold px-2.5 py-1 rounded-full bg-rose-500/15 text-rose-300 border border-rose-500/35">Phiên bản: ${safeActiveVer}</span>
          <span id="legal-updated-badge" class="text-[11px] font-mono px-2.5 py-1 rounded-full bg-[var(--bg-elevated)] text-[var(--text-secondary)] border border-[var(--border-subtle)]">Cập nhật: —</span>
        </div>
      </div>

      <div class="grid grid-cols-1 lg:grid-cols-12 gap-3">
        <div class="lg:col-span-5">
          <label for="legal-doc-title" class="block text-xs text-[#8b95a7] mb-1">Tiêu đề trang nháp</label>
          <input id="legal-doc-title" type="text" maxlength="160" class="inp" placeholder="Nhập tiêu đề bản nháp..." ${disabledAttr} />
        </div>
        <div class="lg:col-span-4">
          <label for="legal-doc-subtitle" class="block text-xs text-[#8b95a7] mb-1">Mô tả ngắn (phụ đề)</label>
          <input id="legal-doc-subtitle" type="text" maxlength="240" class="inp" placeholder="Tóm tắt ngắn..." ${disabledAttr} />
        </div>
        <div class="lg:col-span-3">
          <label for="legal-tos-version" class="block text-xs text-[#8b95a7] mb-1">Phiên bản ToS khi đẩy</label>
          <input id="legal-tos-version" type="text" value="${safeActiveVer}" placeholder="v1.0" class="inp font-mono" ${disabledAttr} />
        </div>
      </div>

      <div class="flex flex-wrap items-center justify-between gap-2 pt-1">
        <div class="inline-flex items-center p-0.5 rounded-lg bg-[var(--bg-input)] border border-[var(--border-subtle)]" role="group" aria-label="Chế độ soạn thảo">
          <button type="button" id="btn-rte-mode-edit" class="ox-theme-btn" aria-pressed="true">✏️ Soạn thảo</button>
          <button type="button" id="btn-rte-mode-preview" class="ox-theme-btn" aria-pressed="false">👁️ Xem trước</button>
        </div>
        <div class="flex items-center gap-2 text-[11px] font-mono text-[#8b95a7]">
          <span id="legal-current-route-badge" class="text-rose-400">/temp</span>
          <span>·</span>
          <span id="legal-body-chars">0 ký tự HTML</span>
        </div>
      </div>

      <div id="legal-rte-container" class="ox-legal-quill">
        <div id="legal-rte-editor" data-editor-label="Nội dung trang nháp"></div>
      </div>

      <div id="legal-rte-preview-wrap" class="hidden rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-base)] p-5 space-y-3">
        <div class="border-b border-[var(--border-subtle)] pb-3 space-y-1">
          <span id="legal-preview-version" class="inline-block text-[10px] font-mono px-2 py-0.5 rounded-full bg-rose-500/15 text-rose-400 border border-rose-500/35">${safeActiveVer}</span>
          <h3 id="legal-preview-title" class="text-base font-bold">—</h3>
          <p id="legal-preview-subtitle" class="text-xs text-[var(--text-secondary)]"></p>
        </div>
        <div id="legal-preview-body" class="ox-legal-prose text-sm leading-7"></div>
      </div>

      ${
        isAdmin
          ? `<div class="flex flex-wrap items-center justify-between gap-2 pt-1">
              <div id="legal-temp-push-wrap" class="flex flex-wrap items-center gap-2">
                <select id="legal-temp-push-target" class="text-xs" aria-label="Chọn trang đích để ghi đè">
                  <option value="toslinks">/toslinks · Danh mục</option>
                  <option value="legal">/legal · Pháp lý</option>
                  <option value="terms">/terms · Điều khoản</option>
                  <option value="policies">/policies · Bảo mật</option>
                  <option value="guidelines">/guidelines · Cộng đồng</option>
                </select>
                <button type="button" id="btn-push-temp-legal" class="btn-primary text-xs">🚀 Đẩy sang trang</button>
              </div>
              <div class="flex flex-wrap items-center justify-end gap-2 ml-auto">
                <button type="button" id="btn-reload-legal" class="btn-ghost text-xs">↻ Tải lại từ MongoDB</button>
                <button type="button" id="btn-save-legal" class="btn-primary text-xs">💾 Lưu bản nháp /temp</button>
              </div>
            </div>`
          : ""
      }
    </div>
  `;
}

const stepUp = createStepUpController({
  authType: bootstrap.authType || "password",
  timeoutSeconds: Number(bootstrap.stepUpTimeoutSeconds) || 60,
  getActiveTab: () => "temp-page",
  onLockAll: () => {
    if (!stepUp.isSectionLocked("temp")) return;
    activeController?.lockTempIfActive();
    activeController = null;
    renderLockedState(() => stepUp.openModal("temp-page"));
  },
  onUnlockedTab: async (_tab, afterUnlock) => {
    mountTempEditorDom();
    activeController = createLegalCmsTabController({
      isAdmin,
      isStepUpUnlocked: () => !stepUp.isSectionLocked("temp") || stepUp.isUnlocked(),
      onRequestUnlock: (_t, opts) => stepUp.openModal("temp-page", opts),
    });
    // Khởi tạo editor và tải nội dung /temp từ MongoDB sau khi xác thực thành công
    activeController.initEditor();
    await activeController.loadPage("temp");
    if (typeof afterUnlock === "function") afterUnlock();
  },
});

setStepUpRequiredHandler(() => {
  stepUp.lock({ notifyServer: false, openModalIfSensitive: true, reason: "server_403" });
});

setStepUpRefreshedHandler((expiresInSec) => {
  stepUp.refreshExpiration(expiresInSec);
});

async function initTempDraftPage() {
  document.getElementById("btn-stepup-discord")?.classList.toggle("hidden", !bootstrap.discordOauthEnabled);
  document.getElementById("stepup-discord-disabled")?.classList.toggle("hidden", bootstrap.discordOauthEnabled);
  initThemeSwitcher();
  initCustomSelects();
  try {
    const policy = await apiRequest("/api/dashboard-security-policy", { cache: "no-store" });
    stepUp.setLockedSections(policy.locked_sections);
    stepUp.setTimeoutSeconds(policy.step_up_cooldown_sec);
  } catch {
    // Không đọc được chính sách: giữ các khóa mặc định an toàn.
  }
  stepUp.bindEvents();
  if (!stepUp.isSectionLocked("temp")) {
    document.getElementById("temp-security-summary").textContent = "Trang nháp nội bộ · Step-up Auth đã tắt cho mục này";
    document.getElementById("temp-security-description").textContent = "Ẩn hoàn toàn khỏi công chúng & /toslinks · Chỉ dành cho người đã đăng nhập";
    mountTempEditorDom();
    activeController = createLegalCmsTabController({ isAdmin, isStepUpUnlocked: () => true });
    activeController.initEditor();
    await activeController.loadPage("temp");
    return;
  }
  renderLockedState(() => stepUp.openModal("temp-page"));

  const cb = stepUp.handleCallbackQueryParams();
  const unlockedNow = await stepUp.syncStatusFromServer("temp-page");
  if (!unlockedNow) {
    stepUp.openModal("temp-page", { errorMessage: cb.errorMessage || "" });
  }
}

initTempDraftPage();
