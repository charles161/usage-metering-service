import hashlib
import time
from collections import OrderedDict
from collections.abc import Callable

import asyncpg


class TtlCache[K, V]:
    """Bounded least-recently-used cache whose entries expire `ttl_seconds` after being stored."""

    def __init__(
        self, ttl_seconds: float, max_size: int, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._ttl_seconds = ttl_seconds
        self._max_size = max_size
        self._clock = clock
        self._entries: OrderedDict[K, tuple[float, V]] = OrderedDict()

    def get(self, key: K) -> V | None:
        entry = self._entries.get(key)
        if entry is None:
            return None
        expires_at, value = entry
        if expires_at <= self._clock():
            del self._entries[key]
            return None
        self._entries.move_to_end(key)
        return value

    def put(self, key: K, value: V) -> None:
        self._entries[key] = (self._clock() + self._ttl_seconds, value)
        self._entries.move_to_end(key)
        if len(self._entries) > self._max_size:
            self._entries.popitem(last=False)


class ApiKeyAuthenticator:
    """Resolves an API key to its tenant id. Only SHA-256 hashes are stored or compared.

    Unsalted SHA-256 is appropriate because keys are high-entropy random tokens, not passwords.
    A revoked key keeps working for at most the cache TTL.
    """

    def __init__(self, pool: asyncpg.Pool, cache: TtlCache[bytes, int]) -> None:
        self._pool = pool
        self._cache = cache

    async def tenant_id(self, api_key: str) -> int | None:
        key_hash = hashlib.sha256(api_key.encode()).digest()
        cached = self._cache.get(key_hash)
        if cached is not None:
            return cached
        tenant_id: int | None = await self._pool.fetchval(
            "SELECT authenticate_api_key($1)", key_hash
        )
        if tenant_id is not None:
            self._cache.put(key_hash, tenant_id)
        return tenant_id
