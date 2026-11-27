from collections.abc import Generator
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.admin import auth as admin_auth
from app.analytics.routes import admin_analytics_router, analytics_router
from app.middlewares.rate_limit import limiter, set_up_limiter


class AnalyticsCollection:
    def __init__(self) -> None:
        self.documents: list[dict[str, object]] = []

    async def insert_one(self, document: dict[str, object]) -> None:
        self.documents.append(document)


class EmptyAggregateCursor:
    async def to_list(self, length: int | None = None) -> list[dict[str, object]]:
        return []


class EmptyMetricsCollection:
    async def count_documents(self, _query: dict[str, object]) -> int:
        return 0

    async def distinct(
        self, _field: str, _query: dict[str, object]
    ) -> list[str]:
        return []

    async def aggregate(self, _pipeline: list[dict[str, object]]) -> EmptyAggregateCursor:
        return EmptyAggregateCursor()


class EmptyMetricsDatabase:
    def __getitem__(self, _name: str) -> EmptyMetricsCollection:
        return EmptyMetricsCollection()


@pytest.fixture
def app(monkeypatch: pytest.MonkeyPatch) -> Generator[FastAPI, None, None]:
    analytics_collection = AnalyticsCollection()
    test_app = FastAPI()
    test_app.state.database = {"analytics_events": analytics_collection}
    set_up_limiter(test_app)
    test_app.include_router(analytics_router, prefix="/api/v1/analytics")
    test_app.include_router(
        admin_analytics_router,
        prefix="/api/v1/admin/metrics",
    )
    monkeypatch.setattr(
        admin_auth,
        "get_settings",
        lambda: SimpleNamespace(
            ADMIN_USERNAME="admin",
            ADMIN_SESSION_SECRET="x" * 32,
            ADMIN_SESSION_TTL_SECONDS=28_800,
        ),
    )
    yield test_app
    limiter.reset()


@pytest.mark.anyio
async def test_tracking_endpoint_stores_only_allowed_analytics_fields(
    app: FastAPI,
) -> None:
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        response = await client.post(
            "/api/v1/analytics/events",
            json={
                "event": "page_view",
                "visitor_id": "d4c77c64-9e83-4d2e-8e5e-bb81b26540e6",
                "session_id": "84fba17c-88a5-4db8-a824-4f20ee267ad5",
                "path": "/news/club-update",
                "source": "social",
                "device": "mobile",
            },
        )

    assert response.status_code == 202
    document = app.state.database["analytics_events"].documents[0]
    assert document["event"] == "page_view"
    assert document["path"] == "/news/club-update"
    assert "ip_address" not in document
    assert "user_agent" not in document


@pytest.mark.anyio
async def test_tracking_endpoint_rejects_personal_and_admin_page_data(
    app: FastAPI,
) -> None:
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        personal_data_response = await client.post(
            "/api/v1/analytics/events",
            json={
                "event": "page_view",
                "visitor_id": "d4c77c64-9e83-4d2e-8e5e-bb81b26540e6",
                "session_id": "84fba17c-88a5-4db8-a824-4f20ee267ad5",
                "path": "/news/club-update",
                "source": "social",
                "device": "mobile",
                "email": "visitor@example.com",
            },
        )
        admin_page_response = await client.post(
            "/api/v1/analytics/events",
            json={
                "event": "page_view",
                "visitor_id": "d4c77c64-9e83-4d2e-8e5e-bb81b26540e6",
                "session_id": "84fba17c-88a5-4db8-a824-4f20ee267ad5",
                "path": "/admin/metrics",
                "source": "direct",
                "device": "desktop",
            },
        )

    assert personal_data_response.status_code == 422
    assert admin_page_response.status_code == 422
    assert app.state.database["analytics_events"].documents == []


@pytest.mark.anyio
async def test_metrics_endpoint_requires_an_admin_session(app: FastAPI) -> None:
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        response = await client.get("/api/v1/admin/metrics")

    assert response.status_code == 401


@pytest.mark.anyio
async def test_admin_metrics_returns_a_complete_empty_period(app: FastAPI) -> None:
    from app.admin.auth import require_admin

    app.state.database = EmptyMetricsDatabase()
    app.dependency_overrides[require_admin] = lambda: "admin"

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        response = await client.get("/api/v1/admin/metrics", params={"days": 7})

    assert response.status_code == 200
    result = response.json()
    assert result["status"] == "success"
    assert len(result["daily"]) == 7
    assert result["audience"]["page_views"] == 0
    assert result["membership"]["approval_rate_percent"] == 0
    assert result["health"]["api_status"] == "operational"
