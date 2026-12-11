import httpx
from asgi_lifespan import LifespanManager

from app.config import Settings
from app.main import create_app


async def test_health_reports_database_and_pool_state(client: httpx.AsyncClient) -> None:
    response = await client.get("/health")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["pools"]["app"]["max_size"] >= body["pools"]["app"]["size"] >= 1
    assert body["pools"]["admin"]["size"] >= 1


async def test_health_returns_503_when_the_database_is_unreachable(settings: Settings) -> None:
    app = create_app(settings)
    async with LifespanManager(app):
        await app.state.ctx.pools.app.close()
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            response = await http.get("/health")

    assert response.status_code == 503
