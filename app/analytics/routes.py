import logging
from datetime import datetime, time, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from pymongo.errors import PyMongoError

from app.admin.auth import require_admin
from app.analytics.schemas import (
    AnalyticsEventRequest,
    DailyMetrics,
    MetricsResponse,
    WebVitalMetric,
)
from app.middlewares.rate_limit import limiter

logger = logging.getLogger(__name__)
analytics_router = APIRouter()
admin_analytics_router = APIRouter(dependencies=[Depends(require_admin)])
SLOW_REQUEST_THRESHOLD_MS = 1_000


def _daily_pipeline(match: dict[str, Any], date_field: str) -> list[dict[str, Any]]:
    return [
        {"$match": match},
        {
            "$group": {
                "_id": {
                    "$dateToString": {
                        "format": "%Y-%m-%d",
                        "date": f"${date_field}",
                    }
                },
                "count": {"$sum": 1},
            }
        },
    ]


async def _aggregate(
    collection: Any, pipeline: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    cursor = await collection.aggregate(pipeline)
    return await cursor.to_list(length=None)


async def record_server_event(
    database: Any | None,
    event: str,
    path: str,
) -> None:
    if database is None:
        logger.warning(
            "Skipped recording a server-side analytics event without a database: %s",
            event,
        )
        return
    try:
        await database["analytics_events"].insert_one(
            {
                "event": event,
                "path": path,
                "occurred_at": datetime.now(timezone.utc),
            }
        )
    except PyMongoError:
        logger.exception("Could not record a server-side analytics event: %s", event)


@analytics_router.post(
    "/events",
    summary="Record an opted-in, privacy-limited analytics event",
    status_code=202,
)
@limiter.limit("120/minute")
async def record_analytics_event(
    request: Request,
    event: AnalyticsEventRequest,
) -> dict[str, str]:
    document = event.model_dump(mode="json", exclude_none=True)
    document["occurred_at"] = datetime.now(timezone.utc)
    await request.app.state.database["analytics_events"].insert_one(document)
    return {"status": "success"}


@admin_analytics_router.get(
    "",
    summary="Get aggregated website and club metrics",
    response_model=MetricsResponse,
)
async def get_metrics(
    request: Request,
    days: int = Query(default=30, ge=7, le=90),
) -> MetricsResponse:
    now = datetime.now(timezone.utc)
    first_day = now.date() - timedelta(days=days - 1)
    start = datetime.combine(first_day, time.min, tzinfo=timezone.utc)
    database = request.app.state.database

    analytics = database["analytics_events"]
    page_filter = {"event": "page_view", "occurred_at": {"$gte": start}}
    page_rows = await _aggregate(
        analytics,
        [
            {"$match": page_filter},
            {
                "$group": {
                    "_id": {
                        "$dateToString": {
                            "format": "%Y-%m-%d",
                            "date": "$occurred_at",
                        }
                    },
                    "views": {"$sum": 1},
                    "visitors": {"$addToSet": "$visitor_id"},
                }
            },
            {
                "$project": {
                    "views": 1,
                    "visitors": {"$size": "$visitors"},
                }
            },
        ],
    )
    page_views = sum(row["views"] for row in page_rows)
    visitors = await analytics.distinct("visitor_id", page_filter)
    prior_visitors = (
        await analytics.distinct(
            "visitor_id",
            {
                "event": "page_view",
                "occurred_at": {"$lt": start},
                "visitor_id": {"$in": visitors},
            },
        )
        if visitors
        else []
    )
    returning_visitors = len(set(visitors).intersection(prior_visitors))
    sessions = await analytics.distinct("session_id", page_filter)
    engaged_sessions = await analytics.distinct(
        "session_id",
        {"event": "engaged_session", "occurred_at": {"$gte": start}},
    )
    sources = await _aggregate(
        analytics,
        [
            {"$match": {**page_filter, "source": {"$exists": True}}},
            {"$group": {"_id": "$source", "count": {"$sum": 1}}},
            {"$sort": {"count": -1}},
        ],
    )
    devices = await _aggregate(
        analytics,
        [
            {"$match": {**page_filter, "device": {"$exists": True}}},
            {"$group": {"_id": "$device", "count": {"$sum": 1}}},
            {"$sort": {"count": -1}},
        ],
    )
    top_pages = await _aggregate(
        analytics,
        [
            {"$match": page_filter},
            {"$group": {"_id": "$path", "views": {"$sum": 1}}},
            {"$sort": {"views": -1}},
            {"$limit": 10},
        ],
    )
    top_articles = await _aggregate(
        analytics,
        [
            {
                "$match": {
                    **page_filter,
                    "path": {"$regex": r"^/news/"},
                }
            },
            {"$group": {"_id": "$path", "views": {"$sum": 1}}},
            {"$sort": {"views": -1}},
            {"$limit": 10},
        ],
    )

    event_rows = await _aggregate(
        analytics,
        [
            {
                "$match": {
                    "occurred_at": {"$gte": start},
                    "event": {
                        "$in": [
                            "application_started",
                            "application_submitted",
                            "contact_submitted",
                            "quiz_completed",
                            "client_error",
                        ]
                    },
                }
            },
            {"$group": {"_id": "$event", "count": {"$sum": 1}}},
        ],
    )
    event_counts = {row["_id"]: row["count"] for row in event_rows}
    vital_rows = await _aggregate(
        analytics,
        [
            {
                "$match": {
                    "event": "web_vital",
                    "occurred_at": {"$gte": start},
                }
            },
            {
                "$group": {
                    "_id": "$metric_name",
                    "average": {"$avg": "$metric_value"},
                    "samples": {"$sum": 1},
                }
            },
            {"$sort": {"_id": 1}},
        ],
    )

    members = database["members"]
    active_members = await members.count_documents({"status": "active"})
    inactive_members = await members.count_documents({"status": "inactive"})
    member_daily_rows = await _aggregate(
        members, _daily_pipeline({"joined_at": {"$gte": start}}, "joined_at")
    )
    positions = await _aggregate(
        members,
        [
            {"$match": {"status": "active", "preferred_position": {"$ne": None}}},
            {"$group": {"_id": "$preferred_position", "count": {"$sum": 1}}},
            {"$sort": {"count": -1}},
        ],
    )

    applications = database["member_applications"]
    application_rows = await _aggregate(
        applications,
        [
            {"$group": {"_id": "$status", "count": {"$sum": 1}}},
        ],
    )
    applications_by_status = {
        row["_id"]: row["count"] for row in application_rows
    }
    submitted_applications = await applications.count_documents(
        {"submitted_at": {"$gte": start, "$lt": now}}
    )
    application_daily_rows = await _aggregate(
        applications,
        _daily_pipeline({"submitted_at": {"$gte": start, "$lt": now}}, "submitted_at"),
    )
    review_rows = await _aggregate(
        applications,
        [
            {
                "$match": {
                    "status": {"$in": ["approved", "rejected"]},
                    "submitted_at": {"$gte": start},
                }
            },
            {
                "$project": {
                    "reviewed_at": {
                        "$ifNull": ["$approved_at", "$reviewed_at"]
                    },
                    "submitted_at": 1,
                }
            },
            {
                "$match": {
                    "reviewed_at": {"$type": "date"},
                    "submitted_at": {"$type": "date"},
                }
            },
            {
                "$group": {
                    "_id": None,
                    "average_ms": {
                        "$avg": {"$subtract": ["$reviewed_at", "$submitted_at"]}
                    },
                }
            },
        ],
    )
    average_review_hours = (
        round(review_rows[0]["average_ms"] / 3_600_000, 2)
        if review_rows
        else 0
    )
    application_starts = event_counts.get("application_started", 0)
    application_conversion = (
        round(
            event_counts.get("application_submitted", 0) / application_starts * 100,
            1,
        )
        if application_starts
        else 0
    )
    reviewed_applications = applications_by_status.get(
        "approved", 0
    ) + applications_by_status.get("rejected", 0)
    approval_rate = (
        round(
            applications_by_status.get("approved", 0)
            / reviewed_applications
            * 100,
            1,
        )
        if reviewed_applications
        else 0
    )

    subscriptions = database["event_subscriptions"]
    subscriber_count = await subscriptions.count_documents({"status": "active"})
    new_subscribers = await subscriptions.count_documents(
        {"subscribed_at": {"$gte": start, "$lt": now}, "status": "active"}
    )
    subscription_daily_rows = await _aggregate(
        subscriptions,
        _daily_pipeline(
            {"subscribed_at": {"$gte": start, "$lt": now}, "status": "active"},
            "subscribed_at",
        ),
    )

    news = database["news"]
    published_articles = await news.count_documents({})
    article_daily_rows = await _aggregate(
        news,
        _daily_pipeline({"published_at": {"$gte": start, "$lt": now}}, "published_at"),
    )
    categories = await _aggregate(
        news,
        [
            {"$group": {"_id": "$category", "count": {"$sum": 1}}},
            {"$sort": {"count": -1}},
        ],
    )

    requests = database["api_request_metrics"]
    request_rows = await _aggregate(
        requests,
        [
            {"$match": {"occurred_at": {"$gte": start}}},
            {
                "$group": {
                    "_id": None,
                    "total": {"$sum": 1},
                    "failed": {
                        "$sum": {"$cond": [{"$gte": ["$status_code", 400]}, 1, 0]}
                    },
                    "errors": {
                        "$sum": {"$cond": [{"$gte": ["$status_code", 500]}, 1, 0]}
                    },
                    "successful": {
                        "$sum": {"$cond": [{"$lt": ["$status_code", 400]}, 1, 0]}
                    },
                    "slow": {
                        "$sum": {
                            "$cond": [
                                {"$gte": ["$duration_ms", SLOW_REQUEST_THRESHOLD_MS]},
                                1,
                                0,
                            ]
                        }
                    },
                    "average_ms": {"$avg": "$duration_ms"},
                }
            },
        ],
    )
    request_stats = request_rows[0] if request_rows else {}
    api_requests = request_stats.get("total", 0)
    api_errors = request_stats.get("errors", 0)
    api_daily_rows = await _aggregate(
        requests,
        _daily_pipeline({"occurred_at": {"$gte": start}}, "occurred_at"),
    )

    daily_data: dict[str, dict[str, int]] = {}
    for offset in range(days):
        date_key = (first_day + timedelta(days=offset)).isoformat()
        daily_data[date_key] = {
            "views": 0,
            "visitors": 0,
            "applications": 0,
            "members": 0,
            "subscriptions": 0,
            "articles": 0,
            "api_requests": 0,
        }
    for row in page_rows:
        daily_data[row["_id"]]["views"] = row["views"]
        daily_data[row["_id"]]["visitors"] = row["visitors"]
    for rows, field in (
        (application_daily_rows, "applications"),
        (member_daily_rows, "members"),
        (subscription_daily_rows, "subscriptions"),
        (article_daily_rows, "articles"),
        (api_daily_rows, "api_requests"),
    ):
        for row in rows:
            if row["_id"] in daily_data:
                daily_data[row["_id"]][field] = row["count"]

    return MetricsResponse(
        status="success",
        period={
            "days": days,
            "start": start.isoformat(),
            "end": now.isoformat(),
        },
        daily=[
            DailyMetrics(date=day, **values)
            for day, values in daily_data.items()
        ],
        audience={
            "page_views": page_views,
            "visitors": len(visitors),
            "new_visitors": len(visitors) - returning_visitors,
            "returning_visitors": returning_visitors,
            "sessions": len(sessions),
            "engaged_sessions": len(engaged_sessions),
            "top_pages": [
                {"path": row["_id"], "views": row["views"]}
                for row in top_pages
            ],
            "sources": [
                {"name": row["_id"], "count": row["count"]}
                for row in sources
            ],
            "devices": [
                {"name": row["_id"], "count": row["count"]}
                for row in devices
            ],
        },
        membership={
            "active_members": active_members,
            "inactive_members": inactive_members,
            "total_members": active_members + inactive_members,
            "applications_submitted": submitted_applications,
            "application_starts": application_starts,
            "application_conversion_percent": application_conversion,
            "approval_rate_percent": approval_rate,
            "average_review_hours": average_review_hours,
            "applications_by_status": applications_by_status,
            "positions": [
                {"name": row["_id"], "count": row["count"]}
                for row in positions
            ],
        },
        community={
            "subscribers": subscriber_count,
            "new_subscribers": new_subscribers,
            "contact_submissions": event_counts.get("contact_submitted", 0),
            "quiz_completions": event_counts.get("quiz_completed", 0),
        },
        content={
            "published_articles": published_articles,
            "categories": [
                {"name": row["_id"], "count": row["count"]}
                for row in categories
            ],
            "top_articles": [
                {"path": row["_id"], "views": row["views"]}
                for row in top_articles
            ],
        },
        health={
            "api_status": "operational",
            "api_requests": api_requests,
            "failed_requests": request_stats.get("failed", 0),
            "api_errors": api_errors,
            "api_success_percent": (
                round(request_stats.get("successful", 0) / api_requests * 100, 1)
                if api_requests
                else 100.0
            ),
            "slow_requests": request_stats.get("slow", 0),
            "average_response_ms": round(request_stats.get("average_ms", 0), 1),
            "client_errors": event_counts.get("client_error", 0),
            "web_vitals": [
                WebVitalMetric(
                    name=row["_id"],
                    average=round(row["average"], 2),
                    samples=row["samples"],
                )
                for row in vital_rows
            ],
        },
    )
