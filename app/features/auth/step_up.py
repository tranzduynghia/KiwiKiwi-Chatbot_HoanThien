"""Grant và challenge Step-up ngắn hạn của một tiến trình Dashboard."""
from __future__ import annotations

import secrets
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass


@dataclass(slots=True)
class _StepUpRecord:
    uid: str
    challenge: str = ""
    challenge_until: float = 0.0
    grant: str = ""
    grant_until: float = 0.0


class StepUpStore:
    """Bộ nhớ hữu hạn theo SID, dọn TTL khi truy cập và loại mục cũ khi đầy."""

    def __init__(self, *, max_entries: int = 1024, clock: Callable[[], float] | None = None):
        if max_entries < 1:
            raise ValueError("max_entries must be positive")
        self._max_entries = max_entries
        self._clock = clock if clock is not None else time.monotonic
        self._records: OrderedDict[str, _StepUpRecord] = OrderedDict()

    def _get(self, uid: str, sid: str, now: float) -> _StepUpRecord | None:
        record = self._records.get(sid)
        if record is None or record.uid != uid:
            return None
        if now >= max(record.challenge_until, record.grant_until):
            del self._records[sid]
            return None
        return record

    def begin(self, uid: str, sid: str, ttl: int) -> str | None:
        # Các phép đọc/ghi không await, nên chuyển trạng thái nguyên tử trên event loop.
        if not uid or not sid:
            return None
        now = self._clock()
        record = self._get(uid, sid, now)
        if record is None:
            if sid in self._records:  # Không thay thế một record thuộc UID khác.
                return None
            record = self._records[sid] = _StepUpRecord(uid)
        record.challenge = secrets.token_urlsafe(24)
        record.challenge_until = now + ttl
        self._records.move_to_end(sid)
        if len(self._records) > self._max_entries:
            self._records.popitem(last=False)
        return record.challenge

    def _pending(
        self, uid: str, sid: str, challenge: str, now: float,
    ) -> _StepUpRecord | None:
        record = self._get(uid, sid, now)
        if record and challenge and record.challenge == challenge and now < record.challenge_until:
            return record
        return None

    def is_pending(self, uid: str, sid: str, challenge: str) -> bool:
        return self._pending(uid, sid, challenge, self._clock()) is not None

    def complete(self, uid: str, sid: str, challenge: str, ttl: int) -> str | None:
        now = self._clock()
        record = self._pending(uid, sid, challenge, now)
        if record is None:
            return None
        record.grant = secrets.token_urlsafe(24)
        record.grant_until = now + ttl
        record.challenge = ""
        record.challenge_until = 0.0
        self._records.move_to_end(sid)
        return record.grant

    def _active(self, uid: str, sid: str, grant: str, now: float) -> _StepUpRecord | None:
        record = self._get(uid, sid, now)
        if record and grant and record.grant == grant and now < record.grant_until:
            return record
        return None

    def remaining(self, uid: str, sid: str, grant: str) -> float | None:
        now = self._clock()
        record = self._active(uid, sid, grant, now)
        return record.grant_until - now if record is not None else None

    def renew(self, uid: str, sid: str, grant: str, ttl: int) -> bool:
        now = self._clock()
        record = self._active(uid, sid, grant, now)
        if record is None:
            return False
        record.grant_until = now + ttl
        self._records.move_to_end(sid)
        return True

    def revoke(self, uid: str, sid: str) -> None:
        record = self._records.get(sid)
        if record is not None and record.uid == uid:
            del self._records[sid]
