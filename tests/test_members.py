from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.members import routes as member_routes

MEMBERSHIP_ID = "PFC-2600000001"
ADMIN_MEMBER_DOCUMENT = {
    "_id": MEMBERSHIP_ID,
    "name": "Alex Defender",
    "email": "alex@example.com",
    "phone": "+15551234567",
    "address": "10 Club Street",
    "joined_at": datetime(2026, 1, 1, tzinfo=timezone.utc),
    "status": "active",
    "preferred_position": "Defender",
    "image_url": None,
    "image_public_id": None,
    "registrations": [{"year": 2026, "registered_at": datetime(2026, 1, 1, tzinfo=timezone.utc)}],
}


class MemberCursor:
    def sort(self, *_args: object) -> MemberCursor:
        return self

    def skip(self, _skip: int) -> MemberCursor:
        return self

    def limit(self, _limit: int) -> MemberCursor:
        return self

    async def __aiter__(self) -> AsyncIterator[dict[str, object]]:
        yield {
            "_id": MEMBERSHIP_ID,
            "name": "Alex Defender",
            "joined_at": datetime(2026, 1, 1, tzinfo=timezone.utc),
            "status": "active",
            "preferred_position": "Defender",
        }


class AdminMemberCursor:
    def sort(self, *_args: object) -> AdminMemberCursor:
        return self

    def skip(self, _skip: int) -> AdminMemberCursor:
        return self

    def limit(self, _limit: int) -> AdminMemberCursor:
        return self

    async def __aiter__(self) -> AsyncIterator[dict[str, object]]:
        yield ADMIN_MEMBER_DOCUMENT


def admin_members_app(database: dict[str, object]) -> FastAPI:
    app = FastAPI()
    app.state.database = database
    app.dependency_overrides[member_routes.require_admin] = lambda: "admin"
    app.include_router(member_routes.admin_members_router, prefix="/api/v1/admin/members")
    return app


@pytest.mark.anyio
async def test_list_members_filters_by_preferred_position() -> None:
    collection = SimpleNamespace(
        count_documents=AsyncMock(return_value=1),
        find=Mock(return_value=MemberCursor()),
    )
    app = FastAPI()
    app.state.database = {"members": collection}
    app.include_router(member_routes.members_router, prefix="/api/v1/members")

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        response = await client.get(
            "/api/v1/members", params={"preferred_position": "Defender"}
        )

    expected_query = {
        "status": {"$in": ["active", "inactive"]},
        "preferred_position": "Defender",
    }
    assert response.status_code == 200
    assert response.json()["total"] == 1
    collection.count_documents.assert_awaited_once_with(expected_query)
    collection.find.assert_called_once()
    assert collection.find.call_args.args[0] == expected_query


@pytest.mark.anyio
async def test_list_members_rejects_unknown_position() -> None:
    app = FastAPI()
    app.include_router(member_routes.members_router, prefix="/api/v1/members")

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        response = await client.get(
            "/api/v1/members", params={"preferred_position": "Sweeper"}
        )

    assert response.status_code == 422


@pytest.mark.anyio
async def test_admin_member_list_includes_editable_private_fields() -> None:
    members = SimpleNamespace(
        count_documents=AsyncMock(return_value=1),
        find=Mock(return_value=AdminMemberCursor()),
    )
    app = admin_members_app({"members": members})

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        response = await client.get("/api/v1/admin/members")

    assert response.status_code == 200
    assert response.json()["data"][0]["email"] == "alex@example.com"
    assert response.json()["data"][0]["phone"] == "+15551234567"
    assert "image_public_id" not in response.json()["data"][0]
    assert members.find.call_args.args[1] == {
        "_id": 1,
        "name": 1,
        "email": 1,
        "phone": 1,
        "address": 1,
        "preferred_position": 1,
        "image_url": 1,
        "joined_at": 1,
        "status": 1,
    }


@pytest.mark.anyio
async def test_admin_update_syncs_linked_account_email_and_member_fields() -> None:
    members = SimpleNamespace(
        find_one=AsyncMock(return_value=ADMIN_MEMBER_DOCUMENT),
        update_one=AsyncMock(return_value=SimpleNamespace(matched_count=1)),
    )
    accounts = SimpleNamespace(update_many=AsyncMock())
    app = admin_members_app({"members": members, "member_accounts": accounts})

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        response = await client.patch(
            f"/api/v1/admin/members/{MEMBERSHIP_ID}",
            data={
                "name": "Alex Updated",
                "email": "new@example.com",
                "phone": "+15557654321",
                "address": "20 Club Street",
                "preferred_position": "Midfielder",
                "status": "inactive",
            },
            headers={"origin": "http://testserver"},
        )

    assert response.status_code == 200
    assert response.json()["data"]["name"] == "Alex Updated"
    assert response.json()["data"]["status"] == "inactive"
    members.update_one.assert_awaited_once()
    assert members.update_one.await_args.args[1]["$set"]["email"] == "new@example.com"
    accounts.update_many.assert_awaited_once_with(
        {"membership_id": MEMBERSHIP_ID},
        {"$set": {"email_normalized": "new@example.com"}},
    )


@pytest.mark.anyio
async def test_admin_update_rejects_duplicate_account_email_without_changing_member() -> None:
    members = SimpleNamespace(
        find_one=AsyncMock(return_value=ADMIN_MEMBER_DOCUMENT),
        update_one=AsyncMock(return_value=SimpleNamespace(matched_count=1)),
    )
    accounts = SimpleNamespace(
        update_many=AsyncMock(side_effect=member_routes.DuplicateKeyError("duplicate"))
    )
    app = admin_members_app({"members": members, "member_accounts": accounts})

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        response = await client.patch(
            f"/api/v1/admin/members/{MEMBERSHIP_ID}",
            data={
                "name": "Alex Updated",
                "email": "taken@example.com",
                "phone": "+15557654321",
                "address": "20 Club Street",
                "preferred_position": "Midfielder",
                "status": "active",
            },
            headers={"origin": "http://testserver"},
        )

    assert response.status_code == 409
    members.update_one.assert_not_awaited()


@pytest.mark.anyio
async def test_admin_delete_removes_member_and_linked_account() -> None:
    members = SimpleNamespace(
        find_one=AsyncMock(
            return_value={"_id": MEMBERSHIP_ID, "image_public_id": None}
        ),
        delete_one=AsyncMock(return_value=SimpleNamespace(deleted_count=1)),
    )
    accounts = SimpleNamespace(delete_many=AsyncMock())
    app = admin_members_app({"members": members, "member_accounts": accounts})

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        response = await client.delete(
            f"/api/v1/admin/members/{MEMBERSHIP_ID}",
            headers={"origin": "http://testserver"},
        )

    assert response.status_code == 200
    assert response.json()["membership_id"] == MEMBERSHIP_ID
    accounts.delete_many.assert_awaited_once_with({"membership_id": MEMBERSHIP_ID})
    members.delete_one.assert_awaited_once_with({"_id": MEMBERSHIP_ID})


@pytest.mark.anyio
async def test_admin_update_keeps_source_application_photo_when_removed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    member = {
        **ADMIN_MEMBER_DOCUMENT,
        "source_application_id": "APP-2600000001",
        "image_url": "https://images.example.com/member.jpg",
        "image_public_id": "pillars-fc/applications/APP-2600000001",
    }
    members = SimpleNamespace(
        find_one=AsyncMock(return_value=member),
        update_one=AsyncMock(return_value=SimpleNamespace(matched_count=1)),
    )
    accounts = SimpleNamespace(update_many=AsyncMock())
    destroy_image = AsyncMock()
    monkeypatch.setattr(member_routes, "destroy_member_image", destroy_image)
    app = admin_members_app({"members": members, "member_accounts": accounts})

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        response = await client.patch(
            f"/api/v1/admin/members/{MEMBERSHIP_ID}",
            data={
                "name": "Alex Defender",
                "email": "alex@example.com",
                "phone": "+15551234567",
                "address": "10 Club Street",
                "preferred_position": "Defender",
                "status": "active",
                "remove_image": "true",
            },
            headers={"origin": "http://testserver"},
        )

    assert response.status_code == 200
    assert response.json()["data"]["image_url"] is None
    assert members.update_one.await_args.args[1]["$unset"] == {
        "image_url": "",
        "image_public_id": "",
    }
    destroy_image.assert_not_awaited()
