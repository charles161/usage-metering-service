import asyncpg

from app.auth import ApiKeyAuthenticator, TtlCache


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _authenticator(
    app_pool: asyncpg.Pool, clock: FakeClock, max_size: int = 100
) -> ApiKeyAuthenticator:
    return ApiKeyAuthenticator(app_pool, TtlCache(ttl_seconds=60, max_size=max_size, clock=clock))


async def test_known_key_resolves_to_its_tenant(
    app_pool: asyncpg.Pool, api_keys: dict[int, str]
) -> None:
    authenticator = _authenticator(app_pool, FakeClock())

    assert await authenticator.tenant_id(api_keys[1]) == 1
    assert await authenticator.tenant_id(api_keys[2]) == 2


async def test_unknown_key_resolves_to_nothing(app_pool: asyncpg.Pool) -> None:
    authenticator = _authenticator(app_pool, FakeClock())

    assert await authenticator.tenant_id("umk_demo_1_not-a-real-key") is None


async def test_only_the_key_hash_is_stored(admin: asyncpg.Pool, api_keys: dict[int, str]) -> None:
    stored = await admin.fetchval("SELECT api_key_hash FROM tenants WHERE id = 1")

    assert stored == await admin.fetchval("SELECT sha256(convert_to($1, 'UTF8'))", api_keys[1])
    assert api_keys[1].encode() not in stored


async def test_revoked_key_is_served_from_cache_until_the_ttl_expires(
    admin: asyncpg.Pool, app_pool: asyncpg.Pool, api_keys: dict[int, str]
) -> None:
    clock = FakeClock()
    authenticator = _authenticator(app_pool, clock)
    assert await authenticator.tenant_id(api_keys[3]) == 3
    original_hash = await admin.fetchval("SELECT api_key_hash FROM tenants WHERE id = 3")

    await admin.execute("UPDATE tenants SET api_key_hash = '\\x00' WHERE id = 3")
    try:
        clock.now = 59.0
        still_cached = await authenticator.tenant_id(api_keys[3])
        clock.now = 61.0
        after_expiry = await authenticator.tenant_id(api_keys[3])
    finally:
        await admin.execute("UPDATE tenants SET api_key_hash = $1 WHERE id = 3", original_hash)

    assert (still_cached, after_expiry) == (3, None)


def test_cache_evicts_least_recently_used_entry_beyond_max_size() -> None:
    cache: TtlCache[str, int] = TtlCache(ttl_seconds=60, max_size=2, clock=FakeClock())
    cache.put("a", 1)
    cache.put("b", 2)
    assert cache.get("a") == 1

    cache.put("c", 3)

    assert (cache.get("a"), cache.get("b"), cache.get("c")) == (1, None, 3)
