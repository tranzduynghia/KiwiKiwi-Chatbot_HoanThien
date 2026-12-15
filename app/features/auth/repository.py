"""Kho lưu trữ tài khoản Dashboard (`dashboard_users`) kèm đệm RAM và hàng đợi đồng bộ Atlas."""
from __future__ import annotations

import asyncio
import copy
import logging
import os
import secrets
from datetime import datetime, timezone
from typing import Any, Optional

from app.core.security import hash_password, redact_secrets

log = logging.getLogger("gemini-bot.auth")


def _safe_username_key(username: Any) -> str:
    """Chuẩn hóa username dạng chuỗi an toàn, chặn khóa bắt đầu bằng `$` hoặc chứa ký tự null."""
    if not isinstance(username, str):
        return ""
    cleaned = username.strip().lower()
    if not cleaned or len(cleaned) > 64 or "$" in cleaned or "\x00" in cleaned:
        return ""
    return cleaned


class PasswordChangeConflict(Exception):
    """Tài khoản đã đổi trạng thái kể từ snapshot của thao tác reset."""


class CredentialStorageUnavailable(Exception):
    """Không đọc hoặc xác nhận được credential trên Atlas."""


class UserRepository:
    """Quản lý tài khoản đăng nhập mật khẩu trên RAM cache và collection `dashboard_users`."""

    sync_key = "users"

    def __init__(self, on_initial_admin_created=None, *, atlas_configured: bool = False):
        self.collection: Any = None
        self._atlas_configured = atlas_configured
        self._cache: dict[str, dict[str, Any]] = {}
        # Chỉ tạo tài khoản mới dùng upsert; đổi/nâng cấp mật khẩu dùng CAS.
        self._pending: dict[str, dict[str, Any]] = {}
        self._db_lock = asyncio.Lock()
        self._on_initial_admin_created = on_initial_admin_created
        self._seed_from_env()

    def _seed_from_env(self) -> None:
        """Chuẩn bị tài khoản bootstrap; chỉ xác thực từ RAM khi không cấu hình Atlas."""
        init_user = _safe_username_key(os.getenv("INITIAL_ADMIN_USERNAME") or "")
        init_pass = (os.getenv("INITIAL_ADMIN_PASSWORD") or "").strip()
        if init_user and init_pass:
            self._cache[init_user] = {
                "username": init_user,
                "password_hash": hash_password(init_pass),
                "session_version": secrets.token_hex(8),
                "role": "admin",
                "created_at": datetime.now(timezone.utc).isoformat(),
                "last_login_at": None,
            }

    @property
    def connected(self) -> bool:
        """Cho biết collection `dashboard_users` đã sẵn sàng hay chưa."""
        return self.collection is not None

    @property
    def pending_count(self) -> int:
        """Số thao tác tài khoản đang nằm trong hàng đợi RAM chờ đồng bộ lên Atlas."""
        return len(self._pending)

    async def attach_db(self, db: Any) -> None:
        """Gắn collection `dashboard_users`, tạo unique index và đồng bộ cache đúng theo nguồn MongoDB."""
        async with self._db_lock:
            await self._attach_db_locked(db)

    async def _attach_db_locked(self, db: Any) -> None:
        self.collection = db["dashboard_users"]
        try:
            await self.collection.create_index("username", unique=True)
        except Exception as exc:
            log.warning("Không tạo được index cho dashboard_users: %s", redact_secrets(str(exc)))

        try:
            init_user = _safe_username_key(os.getenv("INITIAL_ADMIN_USERNAME") or "")
            init_pass = (os.getenv("INITIAL_ADMIN_PASSWORD") or "").strip()
            user_count = await self.collection.count_documents({})
            if user_count == 0 and init_user and init_pass:
                doc = self._cache.get(init_user) or {
                    "username": init_user,
                    "password_hash": hash_password(init_pass),
                    "session_version": secrets.token_hex(8),
                    "role": "admin",
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "last_login_at": None,
                }
                await self.collection.insert_one(copy.deepcopy(doc))
                if self._on_initial_admin_created is not None:
                    await self._on_initial_admin_created(init_user)
                log.info("Đã tự động tạo tài khoản admin đầu tiên `%s` trên MongoDB Atlas.", init_user)

            # Thay thế cache theo dữ liệu MongoDB thực tế (giữ lại thao tác đang chờ đồng bộ) để loại bỏ tài khoản đã xóa
            db_users = await self.collection.find({}).to_list(200)
            merged: dict[str, dict[str, Any]] = {}
            for user_doc in db_users:
                uname = _safe_username_key(user_doc.get("username"))
                if uname:
                    merged[uname] = user_doc
            self._merge_pending(merged)
        except Exception as exc:
            log.warning("Lỗi khởi tạo dữ liệu dashboard_users trên MongoDB: %s", redact_secrets(str(exc)))

    async def flush_pending(self) -> int:
        """Đẩy các thao tác tạo/xóa tài khoản lên MongoDB Atlas rồi giải phóng hàng đợi."""
        flushed = 0
        async with self._db_lock:
            if self.connected:
                for uname in list(self._pending):
                    await self._flush_entry(uname, self._pending[uname])
                    flushed += 1
        return flushed

    async def _flush_entry(self, uname: str, entry: dict[str, Any]) -> None:
        if entry["op"] == "delete":
            await self.collection.delete_one({"username": uname})
        else:
            doc = copy.deepcopy(entry["doc"])
            doc.pop("_id", None)
            await self.collection.replace_one({"username": uname}, doc, upsert=True)
        # stage_upsert/delete có thể chạy trong lúc I/O; không xóa thao tác mới hơn.
        if self._pending.get(uname) is entry:
            self._pending.pop(uname)

    @staticmethod
    def _password_state(doc: dict[str, Any]) -> dict[str, Any]:
        state = {key: doc.get(key) for key in ("username", "created_at", "session_version", "password_hash")}
        if "_id" in doc:
            state["_id"] = doc["_id"]
        return state

    @staticmethod
    def _matches_state(doc: Optional[dict[str, Any]], state: dict[str, Any]) -> bool:
        return doc is not None and all(doc.get(key) == value for key, value in state.items())

    def _merge_pending(self, merged: dict[str, dict[str, Any]]) -> None:
        for uname, entry in self._pending.items():
            if entry["op"] == "delete":
                merged.pop(uname, None)
            else:
                merged[uname] = copy.deepcopy(entry["doc"])
        self._cache = merged

    async def refresh_all(self) -> dict[str, dict[str, Any]]:
        """Đồng bộ danh sách tài khoản từ MongoDB về RAM cache, bảo toàn các thay đổi đang chờ đẩy."""
        async with self._db_lock:
            if self.connected:
                try:
                    docs = await self.collection.find({}).to_list(200)
                    self._merge_pending({doc["username"]: doc for doc in docs if doc.get("username")})
                except Exception as exc:
                    log.warning("Không đọc được dashboard_users từ MongoDB (dùng cache): %s", redact_secrets(str(exc)))
            return copy.deepcopy(self._cache)

    async def find_by_username(self, username: str, *, require_storage: bool = False) -> Optional[dict[str, Any]]:
        """Đọc credential có thẩm quyền; khi có Atlas, không xác thực bằng cache cũ."""
        uname = _safe_username_key(username)
        if not uname:
            return None
        async with self._db_lock:
            try:
                return copy.deepcopy(await self._find_by_username_locked(uname))
            except CredentialStorageUnavailable:
                if require_storage:
                    raise
                return None

    async def _find_by_username_locked(self, uname: str) -> Optional[dict[str, Any]]:
        entry = self._pending.get(uname)
        if not self.connected and not self._atlas_configured:
            return self._cache.get(uname)
        if not self.connected or (entry is not None and entry["op"] == "upsert"):
            raise CredentialStorageUnavailable("Kho tài khoản Atlas chưa sẵn sàng.")
        if entry is not None:  # Tombstone: không cấp phiên trong lúc chờ xóa.
            return None
        try:
            doc = await self.collection.find_one({"username": uname})
        except Exception:
            raise CredentialStorageUnavailable("Không đọc được tài khoản từ Atlas.") from None
        if self._pending.get(uname) is not entry:
            return None
        if doc is None:
            self._cache.pop(uname, None)
        else:
            self._cache[uname] = doc
        return doc

    async def current_password_account(self, expected: dict[str, Any]) -> Optional[dict[str, Any]]:
        """Chỉ trả tài khoản nếu vòng đời, phiên bản và hash vẫn khớp bản đã kiểm."""
        doc = await self.find_by_username(expected["username"])
        return doc if self._matches_state(doc, self._password_state(expected)) else None

    async def record_last_login(self, expected: dict[str, Any], timestamp_iso: str) -> Optional[dict[str, Any]]:
        """Ghi metadata có điều kiện rồi tái kiểm tra trước khi cấp phiên."""
        where = self._password_state(expected)
        uname = where["username"]
        async with self._db_lock:
            if not self._matches_state(self._cache.get(uname), where):
                return None
            entry = self._pending.get(uname)
            if self.connected and entry is None:
                try:
                    result = await self.collection.update_one(
                        where, {"$set": {"last_login_at": timestamp_iso}}, upsert=False,
                    )
                    if result.acknowledged and result.matched_count == 0:
                        return None
                except Exception:
                    # Metadata không bắt buộc; chỉ chấp nhận lần đọc credential có thẩm quyền bên dưới.
                    pass
            try:
                doc = await self._find_by_username_locked(uname)
            except CredentialStorageUnavailable:
                return None
            if doc is None or not self._matches_state(doc, where):
                return None
            doc["last_login_at"] = timestamp_iso
            entry = self._pending.get(uname)
            if entry is not None and entry["op"] == "upsert":
                entry["doc"]["last_login_at"] = timestamp_iso
            return copy.deepcopy(doc)

    async def update_password_if_current(
        self, expected: dict[str, Any], new_password_hash: str, *, session_version: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        """Áp dụng đúng một CAS có ACK; không stage/retry lần ghi có kết quả không rõ."""
        uname = expected["username"]
        async with self._db_lock:
            where = self._password_state(expected)
            changes = {"password_hash": new_password_hash}
            if session_version is not None:
                changes["session_version"] = session_version
            entry = self._pending.get(uname)
            if entry is not None and not self._matches_state(self._cache.get(uname), where):
                return None
            doc = await self._find_by_username_locked(uname)
            if doc is None or not self._matches_state(doc, where):
                return None
            updated = {**doc, **changes}
            if self.connected:
                try:
                    result = await self.collection.update_one(where, {"$set": changes}, upsert=False)
                    if result.acknowledged is not True or result.matched_count not in (0, 1):
                        raise CredentialStorageUnavailable("Atlas không xác nhận lần ghi mật khẩu.")
                except CredentialStorageUnavailable:
                    raise
                except Exception:
                    raise CredentialStorageUnavailable("Không xác nhận được lần ghi mật khẩu trên Atlas.") from None
                if result.matched_count == 0 or self._pending.get(uname) is not entry:
                    return None
            elif entry is not None:
                # RAM-only: gộp vào lệnh tạo đã có, không tạo upsert từ snapshot cũ.
                entry["doc"] = copy.deepcopy(updated)
            self._cache[uname] = updated
            return copy.deepcopy(updated)

    def stage_upsert(self, doc: dict[str, Any]) -> None:
        """Lưu tài khoản đã băm scrypt vào RAM và hàng đợi đồng bộ Atlas."""
        uname = doc["username"]
        self._cache[uname] = copy.deepcopy(doc)
        self._pending[uname] = {"op": "upsert", "doc": copy.deepcopy(doc)}

    def stage_delete(self, username: str) -> None:
        """Xóa tài khoản khỏi RAM cache và xếp lệnh xóa vào hàng đợi đồng bộ Atlas."""
        uname = _safe_username_key(username)
        if not uname:
            return
        self._cache.pop(uname, None)
        self._pending[uname] = {"op": "delete"}
