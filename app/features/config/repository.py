"""Kho lưu trữ cấu hình động (`bot_config`) kèm bộ đệm RAM và cơ chế Write-Behind."""
from __future__ import annotations

import asyncio
import copy
import fnmatch
import logging
import time
from typing import Any, Callable, Iterator, Optional

from app.core.security import ConfigSecretError, decrypt_config_secret, encrypt_config_secret, validate_cloudflare_tunnel_token
from app.core.settings import build_default_config, build_env_tunnel_defaults, has_env_tunnel_overrides
from app.core.utils import deep_merge

log = logging.getLogger("gemini-bot.config")

_TUNNEL_TOKEN_KEYS = frozenset({"cf_tunnel_token", "cloudflare_tunnel_token", "tunnel_token"})
_TUNNEL_BRANCH_TOKEN_KEYS = _TUNNEL_TOKEN_KEYS | {"token"}
_TUNNEL_BOOLEAN_KEYS = ("cf_tunnel_enabled", "tunnel_only_inbound", "proxy_headers", "warp_outbound_enabled")
TUNNEL_LEGACY_TOP_LEVEL_KEYS = ("cf_tunnel_mode", "cf_tunnel_token", *_TUNNEL_BOOLEAN_KEYS)


def resolve_effective_tunnel_cfg(cfg: dict[str, Any]) -> dict[str, Any]:
    branch = cfg.get("tunnel")
    base = dict(branch) if isinstance(branch, dict) else {}
    base.update((key, cfg[key]) for key in TUNNEL_LEGACY_TOP_LEVEL_KEYS if key in cfg)
    return base


def _validate_tunnel_snapshot(doc: dict[str, Any]) -> None:
    for key, branch in doc.items():
        if key.lower() != "tunnel":
            continue
        if not isinstance(branch, dict):
            raise ConfigSecretError("Nhánh cấu hình Cloudflare Tunnel không hợp lệ.")
        _validate_tunnel_controls(branch)
    _validate_tunnel_controls(doc)
    for node, key in _tunnel_token_fields(doc):
        token = node[key]
        if token is None:
            continue
        try:
            if not isinstance(token, str):
                raise ValueError
            validate_cloudflare_tunnel_token(token)
        except ValueError:
            raise ConfigSecretError("Cloudflare Tunnel Token đã lưu không hợp lệ.") from None
    effective = resolve_effective_tunnel_cfg(doc)
    if (effective.get("cf_tunnel_enabled") is True
            and effective.get("cf_tunnel_mode", "named").strip().lower() == "named"
            and not (effective.get("cf_tunnel_token") or "").strip()):
        raise ConfigSecretError("Cấu hình Named Tunnel đã bật nhưng không có token hợp lệ.")


def _validate_tunnel_controls(node: dict[str, Any]) -> None:
    for key in _TUNNEL_BOOLEAN_KEYS:
        if key in node and type(node[key]) is not bool:
            raise ConfigSecretError("Kiểu dữ liệu chính sách Cloudflare Tunnel không hợp lệ.")
    if "cf_tunnel_mode" in node:
        mode = node["cf_tunnel_mode"]
        if not isinstance(mode, str) or mode.strip().lower() not in ("named", "quick"):
            raise ConfigSecretError("Chế độ Cloudflare Tunnel đã lưu không hợp lệ.")


def _atlas_defaults() -> dict[str, Any]:
    defaults = build_default_config()
    # Không lấy process/token/proxy headers từ env làm cấu hình Atlas khi chưa ACK seed.
    # Giữ CF_TUNNEL_ONLY do operator áp đặt cục bộ và mặc định WARP như trước.
    defaults["tunnel"].update(cf_tunnel_enabled=False, cf_tunnel_mode="named", cf_tunnel_token="", proxy_headers=False)
    return defaults


def _nested_tunnel_token_fields(node: Any) -> Iterator[tuple[dict[str, Any], str]]:
    if isinstance(node, dict):
        for key, value in node.items():
            if key.lower() in _TUNNEL_BRANCH_TOKEN_KEYS:
                yield node, key
            else:
                yield from _nested_tunnel_token_fields(value)
    elif isinstance(node, (list, tuple)):
        for value in node:
            yield from _nested_tunnel_token_fields(value)


def _tunnel_token_fields(doc: dict[str, Any]) -> Iterator[tuple[dict[str, Any], str]]:
    """Liệt kê token chuẩn và các tên legacy ở gốc hoặc trong nhánh tunnel."""
    for key in doc:
        name = key.lower()
        if name in _TUNNEL_TOKEN_KEYS or (
            name.startswith("tunnel.") and name[7:] in _TUNNEL_BRANCH_TOKEN_KEYS
        ):
            yield doc, key
        elif name == "tunnel":
            yield from _nested_tunnel_token_fields(doc[key])


def _transform_tunnel_tokens(doc: dict[str, Any], transform: Callable[[str], str]) -> dict[str, Any]:
    out = copy.deepcopy(doc)
    for node, key in _tunnel_token_fields(out):
        value = node[key]
        if value is not None:
            if not isinstance(value, str):
                raise ConfigSecretError("Kiểu dữ liệu Cloudflare Tunnel Token không hợp lệ trong cấu hình.")
            node[key] = transform(value)
    return out


class ConfigRepository:
    """Quản lý tài liệu cấu hình toàn cục `_id: "global"` trong RAM và MongoDB Atlas."""

    sync_key = "config"

    def __init__(self, cache_ttl: float = 5.0, *, atlas_configured: bool = False):
        self.collection: Any = None
        self.cache_ttl = cache_ttl
        self._config = _atlas_defaults() if atlas_configured else build_default_config()
        try:
            _validate_tunnel_snapshot(self._config)
        except ConfigSecretError:
            self._config = _atlas_defaults()
        self._loaded_at: float = 0.0
        self._pending_config: Optional[dict[str, Any]] = None
        self._pending_seq = 0
        self._remote_needs_check = atlas_configured
        self._write_lock = asyncio.Lock()
        self._tunnel_commit_epoch = 0

    def remote_read_revision(self) -> tuple[int, int] | None:
        if self._write_lock.locked() or self.pending_count:
            return None
        return self._pending_seq, self._tunnel_commit_epoch

    @staticmethod
    def merge_remote_config(doc: dict[str, Any]) -> dict[str, Any]:
        return deep_merge(_atlas_defaults(), doc)

    @property
    def connected(self) -> bool:
        """Cho biết collection `bot_config` đã được gắn MongoDB hay chưa."""
        return self.collection is not None

    @property
    def pending_count(self) -> int:
        """Trả về 1 nếu có bản cấu hình mới trong RAM chưa đồng bộ lên Atlas, ngược lại 0."""
        return 1 if self._pending_config is not None else 0

    @property
    def pending_seq(self) -> int:
        """Monotonic sequence identifying the latest staged config snapshot."""
        return self._pending_seq

    @property
    def current(self) -> dict[str, Any]:
        """Truy cập nhanh cấu hình hiện tại trong RAM (không gọi mạng)."""
        return self._config

    @property
    def current_config(self) -> dict[str, Any]:
        """Bí danh đọc trực tiếp cấu hình hiện tại trong RAM cho middleware và watcher."""
        return self._config

    @staticmethod
    def _encrypt_doc_for_db(doc: dict[str, Any]) -> dict[str, Any]:
        """Mã hóa AEAD `cf_tunnel_token` trên bản sao tài liệu trước khi ghi xuống MongoDB Atlas."""
        return _transform_tunnel_tokens(doc, encrypt_config_secret)

    @staticmethod
    def _decrypt_doc_from_db(doc: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
        """Giải mã AEAD `cf_tunnel_token` khi đọc từ MongoDB Atlas về RAM (tương thích ngược plaintext cũ)."""
        if doc is None:
            return None
        decoded = _transform_tunnel_tokens(doc, decrypt_config_secret)
        _validate_tunnel_snapshot(decoded)
        return decoded

    def require_tunnel_storage_readable(self) -> None:
        if self._remote_needs_check:
            raise ConfigSecretError("Chưa xác thực được cấu hình Cloudflare Tunnel đã lưu; từ chối ghi đè.")

    def require_pending_tunnel_storage_readable(self) -> None:
        """Không báo lưu thành công nếu khóa đổi trong lúc coordinator chờ flush."""
        self.require_tunnel_storage_readable()
        if self._pending_config is not None:
            for node, key in _tunnel_token_fields(self._pending_config):
                if node[key]:
                    decrypt_config_secret(node[key])

    async def _replace_config(self, doc: dict[str, Any]) -> None:
        try:
            result = await self.collection.replace_one({"_id": "global"}, doc, upsert=True)
        except Exception as exc:
            # Thông báo của driver có thể chứa dữ liệu tài liệu; không chuyển lên sync/log.
            raise RuntimeError(f"Không ghi được bot_config ({type(exc).__name__}).") from None
        if getattr(result, "acknowledged", None) is not True:
            raise RuntimeError("MongoDB không xác nhận lần ghi bot_config.")

    async def attach_db(self, db: Any) -> None:
        """Gắn collection `bot_config`, nạp cấu hình và áp dụng biến môi trường Tunnel nếu MongoDB chưa lưu token."""
        async with self._write_lock:
            self._tunnel_commit_epoch += 1
            try:
                await self._attach_db_locked(db)
            finally:
                self._tunnel_commit_epoch += 1

    async def _attach_db_locked(self, db: Any) -> None:
        if not self.connected and self._pending_seq == 0:
            self._config = _atlas_defaults()
        self.collection = db["bot_config"]
        self._remote_needs_check = True
        seq = self._pending_seq
        try:
            existing = await self.fetch_remote_doc()
            if self._pending_config is not None:
                return
            if existing is None:
                merged = build_default_config()
                merged = await self._write_verified_config(merged)
                log.info("Đã khởi tạo cấu hình mặc định trong MongoDB collection `bot_config`.")
            else:
                merged = self.merge_remote_config(existing)
                tunnel_node = merged.get("tunnel") if isinstance(merged.get("tunnel"), dict) else {}
                saved_token = any(node[key] for node, key in _tunnel_token_fields(existing))
                if not saved_token and has_env_tunnel_overrides():
                    env_tunnel = build_env_tunnel_defaults()
                    if env_tunnel.get("cf_tunnel_token") or not tunnel_node.get("cf_tunnel_enabled"):
                        merged["tunnel"] = {**tunnel_node, **env_tunnel}
                        if env_tunnel.get("cf_tunnel_token"):
                            merged.pop("cf_tunnel_token", None)  # Không cho token phẳng rỗng che token vừa seed.
                        merged = await self._write_verified_config(merged)
                        log.info("Đã nạp sẵn cấu hình Cloudflare Tunnel từ biến môi trường vào `bot_config` (chưa có token trong MongoDB).")
            if self._pending_config is None and self._pending_seq == seq:
                self.apply_external_config(merged)
        except ConfigSecretError as exc:
            self._remote_needs_check = True
            log.warning("Không khởi tạo được cấu hình Tunnel từ MongoDB: %s", exc)
        except Exception as exc:
            self._remote_needs_check = True
            log.warning("Lỗi khởi tạo dữ liệu bot_config trên MongoDB: %s", type(exc).__name__)

    async def flush_pending(self) -> int:
        """Đẩy bản cấu hình đang đệm trong RAM lên MongoDB Atlas rồi giải phóng bản đệm."""
        async with self._write_lock:
            return await self._flush_pending_locked()

    async def _flush_pending_locked(self) -> int:
        if not self.connected or self._pending_config is None:
            return 0
        if self._remote_needs_check:
            # Có thể đã stage trước khi gắn DB; không được ghi đè ciphertext chưa đọc được.
            await self.fetch_remote_doc()
            if self._pending_config is None:
                return 0
        seq = self._pending_seq
        doc = self._encrypt_doc_for_db(self._pending_config)
        await self._replace_config(doc)
        if self._pending_seq == seq:
            self._pending_config = None
        return 1

    async def _write_verified_config(self, merged_doc: dict[str, Any]) -> dict[str, Any]:
        sealed = self._encrypt_doc_for_db(merged_doc)
        self._decrypt_doc_from_db(sealed)  # Kiểm cả shape và plaintext trước khi ghi.
        await self._replace_config(sealed)
        verified = self._decrypt_doc_from_db(sealed)  # Khóa có thể đổi trong lúc chờ ACK.
        assert verified is not None
        return verified

    async def commit_tunnel_config(self, merged_doc: dict[str, Any]) -> None:
        """Chỉ công bố cấu hình Tunnel HTTP sau ACK; không đặt ứng viên vào write-behind."""
        seq, epoch = self._pending_seq, self._tunnel_commit_epoch
        async with self._write_lock:
            if not self.connected:
                raise ConfigSecretError("Kho cấu hình Cloudflare Tunnel chưa kết nối.")
            self.require_tunnel_storage_readable()
            if (self._pending_seq, self._tunnel_commit_epoch) != (seq, epoch):
                raise ConfigSecretError("Cấu hình đã thay đổi trong lúc chờ lưu Cloudflare Tunnel.")
            self._tunnel_commit_epoch += 1
            try:
                verified = await self._write_verified_config(merged_doc)
            except (ConfigSecretError, asyncio.CancelledError):
                # Lỗi hoặc hủy sau khi gửi lệnh có thể đã ghi: yêu cầu đọc xác thực lại.
                self._remote_needs_check = True
                raise
            except RuntimeError as exc:
                self._remote_needs_check = True
                raise ConfigSecretError(str(exc)) from None
            finally:
                self._tunnel_commit_epoch += 1
            if self._pending_seq != seq:
                raise ConfigSecretError("Có cấu hình mới hơn trong lúc lưu Cloudflare Tunnel.")
            self._pending_seq += 1
            self._pending_config = None
            self.apply_external_config(verified)

    async def fetch_remote_doc(self) -> Optional[dict[str, Any]]:
        """Đọc tài liệu `bot_config` (`_id: "global"`) mới nhất từ MongoDB Atlas mà không ghi đè RAM."""
        if not self.connected:
            return None
        epoch = self._tunnel_commit_epoch
        try:
            remote = await self.collection.find_one({"_id": "global"})
        except Exception as exc:
            if epoch == self._tunnel_commit_epoch:
                self._remote_needs_check = True
            raise RuntimeError(f"Không đọc được bot_config ({type(exc).__name__}).") from None
        try:
            decoded = self._decrypt_doc_from_db(remote)
        except ConfigSecretError:
            if epoch == self._tunnel_commit_epoch:
                self._remote_needs_check = True
            raise
        if epoch == self._tunnel_commit_epoch:
            self._remote_needs_check = False
        return decoded

    def apply_external_config(self, merged_doc: dict[str, Any]) -> None:
        """Cập nhật ngay `current_config` trong RAM từ thay đổi bên ngoài trên Atlas (không đưa vào hàng đợi đẩy ngược)."""
        self._config = copy.deepcopy(merged_doc)
        self._loaded_at = time.monotonic()

    def mark_synced(self) -> None:
        """Cập nhật mốc thời gian kiểm tra đồng bộ gần nhất khi cấu hình Atlas trùng khớp với RAM."""
        self._loaded_at = time.monotonic()

    async def get_config(self, force: bool = False) -> dict[str, Any]:
        """Đọc cấu hình mới nhất (ưu tiên bản RAM nếu đang có thay đổi chờ đẩy lên Atlas)."""
        if self._pending_config is not None or not self.connected:
            return copy.deepcopy(self._config)
        now = time.monotonic()
        if not force and (now - self._loaded_at) < self.cache_ttl:
            return copy.deepcopy(self._config)
        try:
            revision = self.remote_read_revision()
            doc = await self.fetch_remote_doc() if revision is not None else None
            if doc and self.remote_read_revision() == revision:
                self._config = self.merge_remote_config(doc)
                self._loaded_at = now
        except (ConfigSecretError, RuntimeError) as exc:
            log.warning("Không đọc được bot_config từ MongoDB (dùng cache): %s", exc)
        return copy.deepcopy(self._config)

    def stage_config(self, merged_doc: dict[str, Any]) -> None:
        """Áp dụng ngay cấu hình mới lên RAM và đưa vào hàng đợi chờ đồng bộ Atlas."""
        self.require_tunnel_storage_readable()
        sealed = self._encrypt_doc_for_db(merged_doc)
        decoded = self._decrypt_doc_from_db(sealed)
        assert decoded is not None
        self._config = decoded
        self._loaded_at = time.monotonic()
        self._pending_config = sealed
        self._pending_seq += 1

    def ask_cfg(self) -> dict[str, Any]:
        """Trả về nhánh cấu hình lệnh `/ask` hiện hành."""
        return self._config.get("ask", {})

    def session_cfg(self) -> dict[str, Any]:
        """Trả về nhánh cấu hình phiên chat hiện hành."""
        return self._config.get("session", {})

    def models_cfg(self) -> dict[str, Any]:
        """Trả về nhánh cấu hình danh sách model Gemini hiện hành."""
        return self._config.get("models", {})

    def presence_cfg(self) -> dict[str, Any]:
        """Trả về nhánh cấu hình trạng thái hiển thị & hoạt động Discord của bot."""
        return self._config.get("presence", {})

    def tunnel_cfg(self) -> dict[str, Any]:
        """Trả về nhánh cấu hình Cloudflare Tunnel & WARP hiện hành (hỗ trợ cả trường lồng `tunnel.*` lẫn trường phẳng ở gốc tài liệu)."""
        return resolve_effective_tunnel_cfg(self._config)

    def is_tunnel_only_inbound(self) -> bool:
        """Đọc động cờ `tunnel_only_inbound` trực tiếp từ `current_config` trong RAM trên mỗi yêu cầu HTTP."""
        if "tunnel_only_inbound" in self._config:
            return bool(self._config.get("tunnel_only_inbound", False))
        tunnel = self._config.get("tunnel")
        if isinstance(tunnel, dict):
            return bool(tunnel.get("tunnel_only_inbound", False))
        return False

    def model_override(self, model_id: str) -> dict[str, Any]:
        """Lấy cấu hình ghi đè (tên hiển thị, tag, ẩn/hiện) của một model cụ thể."""
        overrides = self.models_cfg().get("overrides") or {}
        override = overrides.get(model_id)
        return override if isinstance(override, dict) else {}

    def is_model_hidden(self, model_id: str) -> bool:
        """Kiểm tra model có đang bị ẩn theo override riêng hoặc mẫu wildcard `hidden_models` hay không."""
        mcfg = self.models_cfg()
        override = self.model_override(model_id)
        if override.get("hidden") is not None:
            return bool(override["hidden"])
        patterns = mcfg.get("hidden_models") or []
        return any(fnmatch.fnmatch(model_id.lower(), pattern.lower()) for pattern in patterns if pattern)
