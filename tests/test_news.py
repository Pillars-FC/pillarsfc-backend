from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.news import routes as news_routes

NEWS_SLUG = "club-update"
GALLERY_URL = "https://images.example.com/old-gallery.jpg"
NEWS_DOCUMENT = {
    "slug": NEWS_SLUG,
    "title": "Club Update",
    "category": "CLUB NEWS",
    "summary": "The club has shared an important update.",
    "content": "The full story explains the latest club news in detail.",
    "cover_image_url": "https://images.example.com/old-cover.jpg",
    "cover_image_public_id": "pillars-fc/news/old-cover",
    "gallery": [
        {
            "url": GALLERY_URL,
            "public_id": "pillars-fc/news/old-gallery",
            "alt": "Old gallery photo",
        },
        {
            "url": "https://images.example.com/kept-gallery.jpg",
            "public_id": "pillars-fc/news/kept-gallery",
            "alt": "Kept gallery photo",
        },
    ],
    "published_at": datetime(2026, 1, 1, tzinfo=timezone.utc),
}


def admin_news_app(collection: SimpleNamespace) -> FastAPI:
    app = FastAPI()
    app.state.database = {"news": collection}
    app.dependency_overrides[news_routes.require_admin] = lambda: "admin"
    app.include_router(news_routes.admin_news_router, prefix="/api/v1/admin/news")
    return app


@pytest.mark.anyio
async def test_admin_update_changes_article_and_gallery_media(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    collection = SimpleNamespace(
        find_one=AsyncMock(return_value=NEWS_DOCUMENT),
        update_one=AsyncMock(return_value=SimpleNamespace(matched_count=1)),
    )
    upload_image = AsyncMock(
        return_value={
            "secure_url": "https://images.example.com/new-cover.jpg",
            "public_id": "pillars-fc/news/new-cover",
        }
    )
    upload_gallery_media = AsyncMock(
        return_value={
            "secure_url": "https://videos.example.com/new-highlight.mp4",
            "public_id": "pillars-fc/news/new-highlight",
            "resource_type": "video",
        }
    )
    cleanup_images = AsyncMock()
    monkeypatch.setattr(news_routes, "upload_member_image", upload_image)
    monkeypatch.setattr(news_routes, "upload_gallery_media", upload_gallery_media)
    monkeypatch.setattr(news_routes, "cleanup_uploaded_media", cleanup_images)
    app = admin_news_app(collection)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        response = await client.patch(
            f"/api/v1/admin/news/{NEWS_SLUG}",
            files=[
                ("title", (None, "Updated Club Update")),
                ("category", (None, "club news")),
                ("summary", (None, "The club has shared a newer important update.")),
                (
                    "content",
                    (None, "The updated story explains the latest club news in detail."),
                ),
                (
                    "cover_image",
                    ("cover.jpg", b"\xff\xd8\xfftest-image", "image/jpeg"),
                ),
                (
                    "gallery",
                    (
                        "highlight.mp4",
                        b"\x00\x00\x00\x18ftypisomvideo",
                        "video/mp4",
                    ),
                ),
                ("remove_gallery_urls", (None, GALLERY_URL)),
            ],
            headers={"origin": "http://testserver"},
        )

    assert response.status_code == 200
    article = response.json()["data"]
    assert article["title"] == "Updated Club Update"
    assert article["slug"] == NEWS_SLUG
    assert article["cover_image_url"] == "https://images.example.com/new-cover.jpg"
    assert [image["url"] for image in article["gallery"]] == [
        "https://images.example.com/kept-gallery.jpg",
        "https://videos.example.com/new-highlight.mp4",
    ]
    assert article["gallery"][1]["type"] == "video"
    assert article["published_at"].startswith("2026-01-01")
    update_query, update_document = collection.update_one.await_args.args
    assert update_query == {"slug": NEWS_SLUG}
    assert "slug" not in update_document["$set"]
    upload_image.assert_awaited_once()
    upload_gallery_media.assert_awaited_once()
    media_args = upload_gallery_media.await_args.args
    assert media_args[:2] == (b"\x00\x00\x00\x18ftypisomvideo", "video")
    assert media_args[2].startswith("club-update-gallery-1-")
    cleanup_images.assert_awaited_once_with(
        [
            {"public_id": "pillars-fc/news/old-cover", "resource_type": "image"},
            {"public_id": "pillars-fc/news/old-gallery", "resource_type": "image"},
        ]
    )


@pytest.mark.anyio
async def test_admin_delete_removes_article_and_its_cloudinary_images(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    document = {
        **NEWS_DOCUMENT,
        "gallery": [
            *NEWS_DOCUMENT["gallery"],
            {
                "url": "https://videos.example.com/old-highlight.mp4",
                "public_id": "pillars-fc/news/old-highlight",
                "alt": "Old gallery video",
                "type": "video",
            },
        ],
    }
    collection = SimpleNamespace(
        find_one=AsyncMock(return_value=document),
        delete_one=AsyncMock(return_value=SimpleNamespace(deleted_count=1)),
    )
    cleanup_images = AsyncMock()
    monkeypatch.setattr(news_routes, "cleanup_uploaded_media", cleanup_images)
    app = admin_news_app(collection)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        response = await client.delete(
            f"/api/v1/admin/news/{NEWS_SLUG}",
            headers={"origin": "http://testserver"},
        )

    assert response.status_code == 200
    assert response.json() == {"status": "success", "slug": NEWS_SLUG}
    collection.delete_one.assert_awaited_once_with({"slug": NEWS_SLUG})
    cleanup_images.assert_awaited_once_with(
        [
            {"public_id": "pillars-fc/news/old-cover", "resource_type": "image"},
            {"public_id": "pillars-fc/news/old-gallery", "resource_type": "image"},
            {"public_id": "pillars-fc/news/kept-gallery", "resource_type": "image"},
            {"public_id": "pillars-fc/news/old-highlight", "resource_type": "video"},
        ]
    )
