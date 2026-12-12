"""Short-term conversation context, so the assistant can follow a chat ("and when will it arrive?").

Kept in process memory only - never written to the database or logs - and bounded:
the last ``max_turns`` messages per user, dropped after ``ttl_s`` of inactivity, at most
``max_users`` conversations (least recently used dropped first). Only text that already
passed the guardrails is stored: the PII-redacted user message (after L2 rails) and the
final answer (after L6 rails). Long-term memory stays the strictly-typed ``MemoryGuard`` store
(control 11); ``clear`` is called by "new conversation" and by the right-to-erasure endpoint.
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict, deque
from typing import Callable, Literal

Role = Literal["user", "assistant"]
MAX_TURN_CHARS = 1000


class ConversationBuffer:
    def __init__(
        self, *, max_turns: int = 6, ttl_s: float = 1800, max_users: int = 5000,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_turns, self.ttl_s, self.max_users = max_turns, ttl_s, max_users
        self._clock = clock
        self._data: OrderedDict[str, tuple[float, deque[dict[str, str]]]] = OrderedDict()
        self._lock = threading.Lock()

    def history(self, user_id: str) -> list[dict[str, str]]:
        with self._lock:
            entry = self._data.get(user_id)
            if entry is None:
                return []
            if self._clock() - entry[0] > self.ttl_s:
                del self._data[user_id]
                return []
            return list(entry[1])

    def add_exchange(self, user_id: str, user_text: str, assistant_text: str) -> None:
        with self._lock:
            entry = self._data.pop(user_id, None)
            turns = entry[1] if entry and self._clock() - entry[0] <= self.ttl_s else deque(maxlen=self.max_turns)
            turns.append({"role": "user", "content": user_text[:MAX_TURN_CHARS]})
            turns.append({"role": "assistant", "content": assistant_text[:MAX_TURN_CHARS]})
            self._data[user_id] = (self._clock(), turns)
            while len(self._data) > self.max_users:
                self._data.popitem(last=False)

    def clear(self, user_id: str) -> int:
        with self._lock:
            entry = self._data.pop(user_id, None)
            return len(entry[1]) if entry else 0
