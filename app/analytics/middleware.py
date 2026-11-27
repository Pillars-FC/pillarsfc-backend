import logging
import time
from datetime import datetime, timezone

from fastapi import FastAPI, Request
from pymongo.errors import PyMongoError
from starlette.middleware.base import BaseHTTPMiddleware

logger = logging.getLogger(__name__)
EXCLUDED_METRICS_PATHS = {
    "/api/v1/admin/metrics",
    "/api/v1/analytics/events",
}


class ApiMetricsMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if (
            not path.startswith("/api/v1/")
            or path in EXCLUDED_METRICS_PATHS
            or request.method == "OPTIONS"
        ):
            return await call_next(request)

        started = time.perf_counter()
        status_code = 500
        try:
            response = await call_next(request)
            status_code = response.status_code
            return response
        finally:
            database = getattr(request.app.state, "database", None)
            if database is not None:
                try:
                    await database["api_request_metrics"].insert_one(
                        {
                            "occurred_at": datetime.now(timezone.utc),
                            "duration_ms": round(
                                (time.perf_counter() - started) * 1000, 1
                            ),
                            "status_code": status_code,
                        }
                    )
                except PyMongoError:
                    logger.exception("Could not save an API performance metric")


def set_up_api_metrics(app: FastAPI) -> None:
    app.add_middleware(ApiMetricsMiddleware)
