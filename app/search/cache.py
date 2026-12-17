"""Answer cache: the repeatable unit of work we reuse on the search path.

What is cached: the fully assembled answer (ranked evidence + cited context + composed text) for a
question in one workspace.

Key (sha256 of): firm_id, client_id, workspace index version, document filter, normalised question,
EXTRACTION_VERSION and RETRIEVAL_VERSION.
  * Scope: firm + client are in the key, so an entry can never be served to another workspace.
  * Freshness: the index version is bumped in the same transaction that makes a document searchable
    (or removes one). A lookup always reads the current version first, so a new Ready document makes
    every older entry unreachable immediately; no stale evidence is returned.
  * Filter change: a different document filter is a different key.
  * Model/pipeline change: bumping either version constant changes every key.
Bounds: LRU with at most PD_CACHE_MAX_ENTRIES entries, each living at most PD_CACHE_TTL_SECONDS.
Responses report cache.status = hit | miss | bypass, plus the key prefix and index version.
"""
from __future__ import annotations

import copy
import hashlib
import threading
import time
from collections import OrderedDict

from ..config import EXTRACTION_VERSION, RETRIEVAL_VERSION, get_settings
from .text import normalise_question


class AnswerCache:
    def __init__(self, max_entries: int, ttl_seconds: int):
        self.max_entries = max_entries
        self.ttl = ttl_seconds
        self._data: OrderedDict[str, tuple[float, dict]] = OrderedDict()
        self._lock = threading.Lock()
        self.stats = {"hits": 0, "misses": 0, "evictions": 0, "expired": 0}

    @staticmethod
    def key(firm_id: str, client_id: str, index_version: int, document_id: str | None, question: str) -> str:
        material = "|".join(
            [firm_id, client_id, str(index_version), document_id or "*", normalise_question(question), EXTRACTION_VERSION, RETRIEVAL_VERSION]
        )
        return hashlib.sha256(material.encode()).hexdigest()

    def get(self, key: str) -> dict | None:
        with self._lock:
            item = self._data.get(key)
            if item is None:
                self.stats["misses"] += 1
                return None
            ts, value = item
            if time.time() - ts >= self.ttl:
                del self._data[key]
                self.stats["expired"] += 1
                self.stats["misses"] += 1
                return None
            self._data.move_to_end(key)
            self.stats["hits"] += 1
            return copy.deepcopy(value)

    def put(self, key: str, value: dict) -> None:
        with self._lock:
            self._data[key] = (time.time(), copy.deepcopy(value))
            self._data.move_to_end(key)
            while len(self._data) > self.max_entries:
                self._data.popitem(last=False)
                self.stats["evictions"] += 1

    def clear(self) -> None:
        with self._lock:
            self._data.clear()

    def __len__(self) -> int:
        return len(self._data)


_cache: AnswerCache | None = None


def get_cache() -> AnswerCache:
    global _cache
    if _cache is None:
        s = get_settings()
        _cache = AnswerCache(s.cache_max_entries, s.cache_ttl_seconds)
    return _cache


def reset_cache() -> None:
    global _cache
    _cache = None
