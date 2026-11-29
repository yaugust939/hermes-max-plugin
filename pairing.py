"""
Pairing flow for MAX Messenger — new user verification.

When dm_policy is "pairing":
1. Unknown user sends a message
2. Bot generates a 6-digit code and sends it back
3. User sends the code back or owner approves via /approve <code>
4. User ID is added to allow_from, access granted

Adapted from openclaw-max-messenger pairing implementation.
"""

from __future__ import annotations

import logging
import secrets
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)

PAIRING_CODE_LENGTH = 6
PAIRING_CODE_TTL = 3600  # 1 hour
APPROVE_MAX_ATTEMPTS = 5
APPROVE_WINDOW_SECONDS = 600
_DIGITS = "0123456789"


@dataclass
class PendingPairing:
    user_id: str
    chat_id: str
    user_name: str
    code: str
    created_at: float = field(default_factory=time.time)

    @property
    def expired(self) -> bool:
        return time.time() - self.created_at > PAIRING_CODE_TTL


class PairingStore:
    """In-memory store for pending pairing requests."""

    def __init__(self):
        self._by_user: Dict[str, PendingPairing] = {}
        self._by_code: Dict[str, PendingPairing] = {}
        self._attempts: Dict[str, List[float]] = {}

    def _generate_code(self) -> str:
        while True:
            # secrets: код не должен предсказываться (random — Mersenne Twister).
            code = "".join(secrets.choice(_DIGITS) for _ in range(PAIRING_CODE_LENGTH))
            if code not in self._by_code:
                return code

    def attempts_allowed(self, user_id: str) -> bool:
        """Не больше APPROVE_MAX_ATTEMPTS попыток ввода кода за окно."""
        now = time.time()
        hits = [t for t in self._attempts.get(user_id, []) if now - t < APPROVE_WINDOW_SECONDS]
        self._attempts[user_id] = hits
        return len(hits) < APPROVE_MAX_ATTEMPTS

    def note_attempt(self, user_id: str) -> None:
        self._attempts.setdefault(user_id, []).append(time.time())

    def _cleanup_expired(self) -> None:
        now = time.time()
        expired_users = [
            uid for uid, p in self._by_user.items()
            if now - p.created_at > PAIRING_CODE_TTL
        ]
        for uid in expired_users:
            pending = self._by_user.pop(uid, None)
            if pending:
                self._by_code.pop(pending.code, None)

    def register(
        self,
        user_id: str,
        chat_id: str,
        user_name: str = "",
    ) -> PendingPairing:
        self._cleanup_expired()

        existing = self._by_user.get(user_id)
        if existing and not existing.expired:
            return existing

        self._by_user.pop(user_id, None)
        if existing:
            self._by_code.pop(existing.code, None)

        code = self._generate_code()
        pairing = PendingPairing(
            user_id=user_id,
            chat_id=chat_id,
            user_name=user_name,
            code=code,
        )
        self._by_user[user_id] = pairing
        self._by_code[code] = pairing
        # Код в лог не пишем: лог — не место для секрета авторизации.
        logger.info("MAX pairing: запрос от user=%s, код выдан", user_id)
        return pairing

    def get_by_user(self, user_id: str) -> Optional[PendingPairing]:
        self._cleanup_expired()
        return self._by_user.get(user_id)

    def get_by_code(self, code: str) -> Optional[PendingPairing]:
        self._cleanup_expired()
        return self._by_code.get(code)

    def approve(self, code: str) -> Optional[PendingPairing]:
        pairing = self.get_by_code(code)
        if pairing and not pairing.expired:
            self._by_user.pop(pairing.user_id, None)
            self._by_code.pop(pairing.code, None)
            logger.info("MAX pairing: approved user=%s", pairing.user_id)
            return pairing
        return None

    def reject(self, code: str) -> Optional[PendingPairing]:
        pairing = self.get_by_code(code)
        if pairing:
            self._by_user.pop(pairing.user_id, None)
            self._by_code.pop(pairing.code, None)
            logger.info("MAX pairing: rejected user=%s", pairing.user_id)
        return pairing

    def pending_count(self) -> int:
        self._cleanup_expired()
        return len(self._by_user)
