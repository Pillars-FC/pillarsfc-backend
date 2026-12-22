import logging
import re
import secrets
from datetime import datetime, timezone
from typing import Any

import cloudinary
import cloudinary.uploader
from cloudinary.exceptions import Error as CloudinaryError
from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Path,
    Query,
    Request,
    UploadFile,
    status,
)
from pydantic import ValidationError
from pymongo.errors import DuplicateKeyError, PyMongoError
from starlette.concurrency import run_in_threadpool

from app.admin.auth import require_admin, verify_origin
from app.core.config import get_settings
from app.members.routes import read_member_image, upload_member_image
from app.news.schemas import (
    NewsArticle,
    NewsArticleResponse,
    NewsCard,
    NewsCreate,
    NewsCreatedResponse,
    NewsDeletedResponse,
    NewsGalleryMedia,
    NewsListResponse,
    NewsUpdate,
    NewsUpdatedResponse,
)

logger = logging.getLogger(__name__)
news_router = APIRouter()
admin_news_router = APIRouter(dependencies=[Depends(require_admin)])
MAX_GALLERY_IMAGES = 10
MAX_VIDEO_SIZE = 50 * 1024 * 1024
ALLOWED_GALLERY_VIDEO_TYPES = {
    "video/mp4": ["mp4"],
    "video/quicktime": ["mov"],
    "video/webm": ["webm"],
}


def create_slug(title: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", title.casefold()).strip("-")
    return slug or f"news-{secrets.token_hex(4)}"


def serialize_news_card(document: dict[str, Any]) -> NewsCard:
    published_at = document["published_at"]
    if published_at.tzinfo is None:
        published_at = published_at.replace(tzinfo=timezone.utc)
    return NewsCard(
        slug=document["slug"],
        title=document["title"],
        category=document["category"],
        summary=document["summary"],
        cover_image_url=document["cover_image_url"],
        published_at=published_at,
    )


def serialize_news_article(document: dict[str, Any]) -> NewsArticle:
    return NewsArticle(
        **serialize_news_card(document).model_dump(),
        content=document["content"],
        gallery=[
            NewsGalleryMedia(
                url=image["url"],
                alt=image["alt"],
                type=image.get("type", "image"),
            )
            for image in document.get("gallery", [])
        ],
    )


async def read_gallery_media(
    media: UploadFile,
) -> tuple[str, bytes] | None:
    if not media.filename and media.size in (0, None):
        if not await media.read(1):
            return None
        await media.seek(0)

    content_type = media.content_type or ""
    if content_type.startswith("image/"):
        content = await read_member_image(media)
        return ("image", content) if content is not None else None

    if content_type not in ALLOWED_GALLERY_VIDEO_TYPES:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail="Upload a JPEG, PNG, WebP, MP4, MOV, or WebM gallery file",
        )

    if media.size is not None and media.size > MAX_VIDEO_SIZE:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"Video must be {MAX_VIDEO_SIZE // (1024 * 1024)} MB or smaller",
        )
    content = await media.read(MAX_VIDEO_SIZE + 1)
    if len(content) > MAX_VIDEO_SIZE:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"Video must be {MAX_VIDEO_SIZE // (1024 * 1024)} MB or smaller",
        )

    signature_matches = (
        content_type == "video/webm" and content.startswith(b"\x1a\x45\xdf\xa3")
    ) or (
        content_type in {"video/mp4", "video/quicktime"}
        and len(content) >= 8
        and content[4:8] == b"ftyp"
    )
    if not signature_matches:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail="The uploaded file does not match its video type",
        )
    return ("video", content)


async def upload_gallery_media(
    content: bytes,
    media_type: str,
    public_id: str,
) -> dict[str, Any]:
    if media_type == "image":
        result = await upload_member_image(
            content,
            public_id,
            folder="pillars-fc/news",
        )
        return {**result, "resource_type": "image"}

    settings = get_settings()
    credentials = (
        settings.CLOUDINARY_CLOUD_NAME,
        settings.CLOUDINARY_API_KEY,
        settings.CLOUDINARY_API_SECRET,
    )
    if not all(credentials):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="News media uploads are not configured",
        )

    cloudinary.config(
        cloud_name=settings.CLOUDINARY_CLOUD_NAME,
        api_key=settings.CLOUDINARY_API_KEY,
        api_secret=settings.CLOUDINARY_API_SECRET,
        secure=True,
    )
    try:
        result = await run_in_threadpool(
            cloudinary.uploader.upload,
            content,
            public_id=public_id,
            folder="pillars-fc/news",
            resource_type="video",
            overwrite=False,
            unique_filename=True,
            allowed_formats=sorted(
                {
                    format_name
                    for formats in ALLOWED_GALLERY_VIDEO_TYPES.values()
                    for format_name in formats
                }
            ),
        )
    except CloudinaryError as error:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="The video upload failed",
        ) from error

    if not isinstance(result.get("secure_url"), str):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="The media service returned an invalid response",
        )
    return {**result, "resource_type": "video"}


async def cleanup_uploaded_media(media_items: list[dict[str, Any]]) -> None:
    for media in media_items:
        try:
            await run_in_threadpool(
                cloudinary.uploader.destroy,
                media["public_id"],
                resource_type=media.get("resource_type", "image"),
            )
        except CloudinaryError:
            logger.exception(
                "Could not remove an uncommitted news asset from Cloudinary"
            )


@news_router.get(
    "",
    summary="List published news articles",
    response_model=NewsListResponse,
)
async def list_news(
    request: Request,
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=20, ge=1, le=100),
) -> NewsListResponse:
    collection = request.app.state.database["news"]
    total = await collection.count_documents({})
    cursor = (
        collection.find(
            {},
            {
                "_id": 0,
                "slug": 1,
                "title": 1,
                "category": 1,
                "summary": 1,
                "cover_image_url": 1,
                "published_at": 1,
            },
        )
        .sort("published_at", -1)
        .skip(skip)
        .limit(limit)
    )
    articles = [serialize_news_card(document) async for document in cursor]
    return NewsListResponse(
        status="success",
        data=articles,
        total=total,
    )


@news_router.get(
    "/{slug}",
    summary="Get a published news article",
    response_model=NewsArticleResponse,
)
async def get_news_article(
    request: Request,
    slug: str = Path(min_length=1, max_length=200),
) -> NewsArticleResponse:
    document = await request.app.state.database["news"].find_one(
        {"slug": slug},
        {"_id": 0},
    )
    if document is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="News article not found",
        )
    return NewsArticleResponse(
        status="success",
        data=serialize_news_article(document),
    )


@admin_news_router.post(
    "",
    summary="Create and publish a news article",
    response_model=NewsCreatedResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_news_article(
    request: Request,
    title: str = Form(),
    category: str = Form(),
    summary: str = Form(),
    content: str = Form(),
    cover_image: UploadFile = File(),
    gallery: list[UploadFile] | None = File(default=None),
) -> NewsCreatedResponse:
    verify_origin(request)
    gallery_files = gallery or []
    if len(gallery_files) > MAX_GALLERY_IMAGES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"A news gallery can contain at most {MAX_GALLERY_IMAGES} items",
        )

    try:
        news_data = NewsCreate.model_validate(
            {
                "title": title,
                "category": category,
                "summary": summary,
                "content": content,
            }
        )
    except ValidationError as error:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=error.errors(include_input=False, include_context=False),
        ) from error

    cover_content = await read_member_image(cover_image)
    if cover_content is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="A cover image is required",
        )

    gallery_contents: list[tuple[str, bytes]] = []
    for gallery_media in gallery_files:
        media_content = await read_gallery_media(gallery_media)
        if media_content is not None:
            gallery_contents.append(media_content)

    collection = request.app.state.database["news"]
    base_slug = create_slug(news_data.title)
    slug = base_slug
    if await collection.find_one({"slug": slug}, {"_id": 1}) is not None:
        slug = f"{base_slug}-{secrets.token_hex(3)}"

    upload_key = secrets.token_hex(4)
    uploaded_media: list[dict[str, Any]] = []
    cover_result: dict[str, Any] | None = None
    try:
        cover_result = await upload_member_image(
            cover_content,
            f"{slug}-cover-{upload_key}",
            folder="pillars-fc/news",
        )
        gallery_results: list[dict[str, Any]] = []
        for index, (media_type, media_content) in enumerate(gallery_contents, start=1):
            media_result = await upload_gallery_media(
                media_content,
                media_type,
                f"{slug}-gallery-{index}-{upload_key}",
            )
            uploaded_media.append(media_result)
            gallery_results.append({**media_result, "type": media_type})
    except HTTPException:
        await cleanup_uploaded_media(
            [*uploaded_media, *([cover_result] if cover_result else [])]
        )
        raise

    if cover_result is None:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="The cover image upload failed",
        )

    published_at = datetime.now(timezone.utc)
    document = {
        "slug": slug,
        "title": news_data.title,
        "category": news_data.category,
        "summary": news_data.summary,
        "content": news_data.content,
        "cover_image_url": cover_result["secure_url"],
        "cover_image_public_id": cover_result["public_id"],
        "gallery": [
            {
                "url": media["secure_url"],
                "public_id": media["public_id"],
                "alt": f"{news_data.title} gallery {media['type']} {index}",
                "type": media["type"],
            }
            for index, media in enumerate(gallery_results, start=1)
        ],
        "published_at": published_at,
    }
    try:
        await collection.insert_one(document)
    except DuplicateKeyError as error:
        await cleanup_uploaded_media(
            [
                *uploaded_media,
                {"public_id": cover_result["public_id"], "resource_type": "image"},
            ]
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A news article with this URL already exists; please retry",
        ) from error
    except PyMongoError as error:
        await cleanup_uploaded_media(
            [
                *uploaded_media,
                {"public_id": cover_result["public_id"], "resource_type": "image"},
            ]
        )
        logger.exception("Could not save a news article")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to save this news article right now",
        ) from error

    return NewsCreatedResponse(
        status="success",
        data=serialize_news_article(document),
    )


@admin_news_router.patch(
    "/{slug}",
    summary="Update a published news article",
    response_model=NewsUpdatedResponse,
)
async def update_news_article(
    request: Request,
    slug: str = Path(min_length=1, max_length=200),
    title: str = Form(),
    category: str = Form(),
    summary: str = Form(),
    content: str = Form(),
    cover_image: UploadFile | None = File(default=None),
    gallery: list[UploadFile] | None = File(default=None),
    remove_gallery_urls: list[str] | None = Form(default=None),
) -> NewsUpdatedResponse:
    verify_origin(request)
    gallery_files = gallery or []
    if len(gallery_files) > MAX_GALLERY_IMAGES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"A news gallery can contain at most {MAX_GALLERY_IMAGES} items",
        )

    try:
        news_data = NewsUpdate.model_validate(
            {
                "title": title,
                "category": category,
                "summary": summary,
                "content": content,
            }
        )
    except ValidationError as error:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=error.errors(include_input=False, include_context=False),
        ) from error

    collection = request.app.state.database["news"]
    try:
        document = await collection.find_one({"slug": slug})
    except PyMongoError as error:
        logger.exception("Could not load news article %s for editing", slug)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to load this news article right now",
        ) from error
    if document is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="News article not found",
        )

    existing_gallery = document.get("gallery", [])
    existing_gallery_urls = {image["url"] for image in existing_gallery}
    requested_removals = set(remove_gallery_urls or [])
    if not requested_removals.issubset(existing_gallery_urls):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="The article gallery changed. Reload the article and try again.",
        )
    remaining_gallery = [
        image for image in existing_gallery if image["url"] not in requested_removals
    ]

    cover_content = await read_member_image(cover_image)
    gallery_contents: list[tuple[str, bytes]] = []
    for gallery_media in gallery_files:
        media_content = await read_gallery_media(gallery_media)
        if media_content is not None:
            gallery_contents.append(media_content)

    if (requested_removals or gallery_contents) and (
        len(remaining_gallery) + len(gallery_contents) > MAX_GALLERY_IMAGES
    ):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"A news gallery can contain at most {MAX_GALLERY_IMAGES} items",
        )

    uploaded_media: list[dict[str, Any]] = []
    cover_result: dict[str, Any] | None = None
    new_gallery: list[dict[str, Any]] = []
    upload_key = secrets.token_hex(4)
    try:
        if cover_content is not None:
            cover_result = await upload_member_image(
                cover_content,
                f"{slug}-cover-{upload_key}",
                folder="pillars-fc/news",
            )
        for index, (media_type, media_content) in enumerate(gallery_contents, start=1):
            media_result = await upload_gallery_media(
                media_content,
                media_type,
                f"{slug}-gallery-{index}-{upload_key}",
            )
            uploaded_media.append(media_result)
            new_gallery.append(
                {
                    "url": media_result["secure_url"],
                    "public_id": media_result["public_id"],
                    "alt": f"{news_data.title} gallery {media_type} {len(remaining_gallery) + index}",
                    "type": media_type,
                }
            )
    except HTTPException:
        await cleanup_uploaded_media(
            [*uploaded_media, *([cover_result] if cover_result else [])]
        )
        raise

    updated_gallery = [*remaining_gallery, *new_gallery]
    updates: dict[str, Any] = {
        "title": news_data.title,
        "category": news_data.category,
        "summary": news_data.summary,
        "content": news_data.content,
        "gallery": updated_gallery,
    }
    if cover_result is not None:
        updates["cover_image_url"] = cover_result["secure_url"]
        updates["cover_image_public_id"] = cover_result["public_id"]

    try:
        result = await collection.update_one(
            {"slug": slug},
            {"$set": updates},
        )
    except PyMongoError as error:
        await cleanup_uploaded_media(
            [*uploaded_media, *([cover_result] if cover_result else [])]
        )
        logger.exception("Could not update news article %s", slug)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to save this news article right now",
        ) from error
    if result.matched_count != 1:
        await cleanup_uploaded_media(
            [*uploaded_media, *([cover_result] if cover_result else [])]
        )
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="News article not found",
        )

    old_media: list[dict[str, Any]] = []
    if cover_result is not None and document.get("cover_image_public_id"):
        old_media.append(
            {"public_id": document["cover_image_public_id"], "resource_type": "image"}
        )
    old_media.extend(
        {
            "public_id": image["public_id"],
            "resource_type": image.get("type", "image"),
        }
        for image in existing_gallery
        if image["url"] in requested_removals and image.get("public_id")
    )
    await cleanup_uploaded_media(old_media)

    updated_document = {**document, **updates}
    return NewsUpdatedResponse(
        status="success",
        data=serialize_news_article(updated_document),
    )


@admin_news_router.delete(
    "/{slug}",
    summary="Delete a published news article",
    response_model=NewsDeletedResponse,
)
async def delete_news_article(
    request: Request,
    slug: str = Path(min_length=1, max_length=200),
) -> NewsDeletedResponse:
    verify_origin(request)
    collection = request.app.state.database["news"]
    try:
        document = await collection.find_one({"slug": slug})
    except PyMongoError as error:
        logger.exception("Could not load news article %s for deletion", slug)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to load this news article right now",
        ) from error
    if document is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="News article not found",
        )

    try:
        result = await collection.delete_one({"slug": slug})
    except PyMongoError as error:
        logger.exception("Could not delete news article %s", slug)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to delete this news article right now",
        ) from error
    if result.deleted_count != 1:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="News article not found",
        )

    media_items: list[dict[str, Any]] = []
    if document.get("cover_image_public_id"):
        media_items.append(
            {
                "public_id": document["cover_image_public_id"],
                "resource_type": "image",
            }
        )
    media_items.extend(
        {
            "public_id": image["public_id"],
            "resource_type": image.get("type", "image"),
        }
        for image in document.get("gallery", [])
        if image.get("public_id")
    )
    await cleanup_uploaded_media(media_items)
    return NewsDeletedResponse(status="success", slug=slug)
