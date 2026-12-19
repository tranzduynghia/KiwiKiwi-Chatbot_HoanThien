"""Dịch vụ cập nhật cấu hình động kèm tính toán diff, ghi Audit Log và thông báo callback."""
from __future__ import annotations

import asyncio
import copy
import logging
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Optional

from app.core.sync import WriteBehindSyncCoordinator
from app.core.utils import deep_merge
from app.features.audit.diff import compute_diff, is_sensitive_field, mask_secret_preview, merge_client_changes
from app.features.audit.service import AuditService
from app.features.config.repository import ConfigRepository, TUNNEL_LEGACY_TOP_LEVEL_KEYS

log = logging.getLogger("gemini-bot.config")

def _compute_masked_sensitive_diffs(
    old_obj: Any,
    new_obj: Any,
    prefix: str = "",
) -> list[dict[str, Any]]:
    """Phát hiện thay đổi trên trường bí mật phía server và chỉ ghi cờ giữ chỗ tĩnh `••••••••••••`."""
    diffs: list[dict[str, Any]] = []
    if isinstance(old_obj, dict) and isinstance(new_obj, dict):
        for key in sorted(set(old_obj.keys()) | set(new_obj.keys())):
            if not prefix and key in {"_id", "updated_at", "updated_by"}:
                continue
            path = f"{prefix}.{key}" if prefix else str(key)
            old_val = old_obj.get(key)
            new_val = new_obj.get(key)
            if old_val == new_val:
                continue
            if is_sensitive_field(path):
                diffs.append({
                    "field": path,
                    "before": mask_secret_preview(old_val),
                    "after": mask_secret_preview(new_val),
                    "masked": True,
                })
            elif isinstance(old_val, dict) and isinstance(new_val, dict):
                diffs.extend(_compute_masked_sensitive_diffs(old_val, new_val, path))
    return diffs


class ConfigService:
    """Điều phối đọc/cập nhật cấu hình động theo thời gian thực không cần restart bot."""

    def __init__(
        self,
        repository: ConfigRepository,
        audit_service: AuditService,
        sync_coordinator: WriteBehindSyncCoordinator,
    ):
        self._repository = repository
        self._audit = audit_service
        self._sync = sync_coordinator
        self._callbacks: list[Callable[[dict[str, Any]], None]] = []
        self._external_sync_hook: Optional[Callable[[], Awaitable[dict[str, Any]]]] = None
        self._update_lock = asyncio.Lock()
        self._background_sync_task: Optional[asyncio.Task] = None

    def on_update(self, callback: Callable[[dict[str, Any]], None]) -> None:
        """Đăng ký hàm callback chạy mỗi khi cấu hình toàn cục được cập nhật."""
        self._callbacks.append(callback)

    def set_external_sync_hook(self, hook: Optional[Callable[[], Awaitable[dict[str, Any]]]]) -> None:
        """Gắn hàm đồng bộ nóng từ MongoDB Atlas để mọi lần đọc `force=True` không bỏ sót hook áp dụng nóng."""
        self._external_sync_hook = hook

    def notify_callbacks(self) -> None:
        """Kích hoạt toàn bộ callback lắng nghe thay đổi cấu hình với `current_config` mới nhất trong RAM."""
        for callback in self._callbacks:
            try:
                callback(self._repository.current)
            except Exception as exc:
                log.warning("Lỗi callback cập nhật cấu hình: %s", type(exc).__name__)

    async def get_config(self, force: bool = False) -> dict[str, Any]:
        """Lấy bản sao cấu hình hiện hành (nếu `force=True` và có Atlas watcher thì đồng bộ qua watcher trước)."""
        if self._external_sync_hook is not None and self._repository.connected:
            if force and self._repository.pending_count == 0:
                await self._external_sync_hook()
            return copy.deepcopy(self._repository.current)
        return await self._repository.get_config(force=force)

    async def get_config_for_update(self) -> dict[str, Any]:
        """Chỉ dùng snapshot cho lần ghi khi không có lỗi xác thực cấu hình Atlas."""
        current = await self.get_config(force=True)
        self._repository.require_tunnel_storage_readable()
        return current

    async def update_config(
        self,
        patch: dict[str, Any] | Callable[[dict[str, Any]], dict[str, Any]],
        updated_by: str = "dashboard",
        *,
        actor_type: str = "dashboard",
        actor_meta: dict[str, Any] | None = None,
        section: str = "config",
        summary: str = "Cập nhật cấu hình bot",
        client_changes: dict[str, dict[str, Any]] | None = None,
        record_audit: bool = True,
        confirm_tunnel_write: bool = False,
        background_persist: bool = False,
    ) -> dict[str, Any]:
        """Apply config to RAM; optionally persist and flush its audit record in the background."""
        async with self._update_lock:
            if background_persist:
                # Model preferences are a RAM-first setting. Avoid a forced Atlas
                # read here so a dashboard selection is not held behind network I/O.
                self._repository.require_tunnel_storage_readable()
                current = copy.deepcopy(self._repository.current)
            else:
                current = await self.get_config_for_update()
            if callable(patch):
                patch = patch(current)
            merged = deep_merge(current, patch)
            tunnel_patch = patch.get("tunnel")
            if isinstance(tunnel_patch, dict):
                # Chỉ bỏ khóa phẳng đã được thay thế, không làm mất token legacy khi cập nhật riêng WARP.
                for stray_key in TUNNEL_LEGACY_TOP_LEVEL_KEYS:
                    if stray_key in tunnel_patch:
                        merged.pop(stray_key, None)

            server_changes = compute_diff(current, merged) + _compute_masked_sensitive_diffs(current, merged)
            changes = server_changes if confirm_tunnel_write else merge_client_changes(server_changes, client_changes)

            now_iso = datetime.now(timezone.utc).isoformat()
            merged["_id"] = "global"
            merged["updated_at"] = now_iso
            merged["updated_by"] = updated_by

            if confirm_tunnel_write:
                await self._repository.commit_tunnel_config(merged)
            else:
                self._repository.stage_config(merged)

            if record_audit and changes:
                await self._audit.record(
                    actor=updated_by,
                    actor_type=actor_type,
                    actor_meta=actor_meta,
                    action="update_config",
                    section=section,
                    summary=f"{summary} ({len(changes)} thay đổi)",
                    changes=changes,
                    timestamp=now_iso,
                    flush=False,
                )

            if background_persist:
                self.notify_callbacks()
                self._schedule_background_sync()
                return copy.deepcopy(self._repository.current)

            await self._sync.flush_pending()
            if not confirm_tunnel_write:
                self._repository.require_pending_tunnel_storage_readable()
            self.notify_callbacks()

            return copy.deepcopy(merged if confirm_tunnel_write else self._repository.current)

    def _schedule_background_sync(self) -> None:
        """Start one bounded write-behind flush for a RAM-first dashboard update."""
        if not self._sync.connected:
            return
        task = self._background_sync_task
        if task is not None and not task.done():
            return
        scheduled_seq = self._repository.pending_seq
        task = asyncio.create_task(self._sync.flush_pending())
        self._background_sync_task = task

        def _finished(done: asyncio.Task) -> None:
            if self._background_sync_task is done:
                self._background_sync_task = None
            try:
                done.result()
            except asyncio.CancelledError:
                return
            except Exception as exc:
                log.warning("Lỗi lưu cấu hình/audit nền lên MongoDB Atlas: %s", type(exc).__name__)
                return
            # A config edit can arrive while replace_one is in flight. The
            # repository keeps that newer sequence pending, so flush it once the
            # current write completes. The regular sync worker handles failures.
            if (
                self._repository.pending_count > 0
                and self._repository.pending_seq != scheduled_seq
                and self._sync.connected
                and not self._sync.sync_status().get("last_flush_error")
            ):
                self._schedule_background_sync()

        task.add_done_callback(_finished)

    async def flush_background_updates(self) -> None:
        """Wait for a scheduled RAM-first update before shutting down the database."""
        while self._background_sync_task is not None:
            await asyncio.gather(self._background_sync_task, return_exceptions=True)
