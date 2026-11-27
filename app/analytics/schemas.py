from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

AnalyticsEventName = Literal[
    "page_view",
    "application_started",
    "application_submitted",
    "engaged_session",
    "client_error",
    "web_vital",
]
AnalyticsDevice = Literal["mobile", "tablet", "desktop"]
AnalyticsSource = Literal["direct", "search", "social", "referral"]
WebVitalName = Literal["CLS", "FCP", "INP", "LCP", "TTFB"]


class AnalyticsEventRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event: AnalyticsEventName
    visitor_id: UUID
    session_id: UUID
    path: str = Field(min_length=1, max_length=200)
    source: AnalyticsSource | None = None
    device: AnalyticsDevice | None = None
    metric_name: WebVitalName | None = None
    metric_value: float | None = Field(default=None, ge=0, le=120_000)

    @model_validator(mode="after")
    def validate_event_fields(self) -> "AnalyticsEventRequest":
        if not self.path.startswith("/") or "?" in self.path or "#" in self.path:
            raise ValueError("Path must be a URL pathname without a query or fragment")
        if self.path == "/admin" or self.path.startswith("/admin/"):
            raise ValueError("Admin page views are not collected")
        if self.event == "page_view":
            if self.source is None or self.device is None:
                raise ValueError("Page views require a source and device category")
        elif self.source is not None or self.device is not None:
            raise ValueError("Source and device are only accepted for page views")

        if self.event == "web_vital":
            if self.metric_name is None or self.metric_value is None:
                raise ValueError("Web vital events require a name and value")
        elif self.metric_name is not None or self.metric_value is not None:
            raise ValueError("Metric fields are only accepted for web vital events")
        return self


class DailyMetrics(BaseModel):
    date: str
    views: int = 0
    visitors: int = 0
    applications: int = 0
    members: int = 0
    subscriptions: int = 0
    articles: int = 0
    api_requests: int = 0


class MetricBreakdown(BaseModel):
    name: str
    count: int


class PageViewsMetric(BaseModel):
    path: str
    views: int


class WebVitalMetric(BaseModel):
    name: WebVitalName
    average: float
    samples: int


class MetricsPeriod(BaseModel):
    days: int
    start: str
    end: str


class AudienceMetrics(BaseModel):
    page_views: int
    visitors: int
    new_visitors: int
    returning_visitors: int
    sessions: int
    engaged_sessions: int
    top_pages: list[PageViewsMetric]
    sources: list[MetricBreakdown]
    devices: list[MetricBreakdown]


class MembershipMetrics(BaseModel):
    active_members: int
    inactive_members: int
    total_members: int
    applications_submitted: int
    application_starts: int
    application_conversion_percent: float
    approval_rate_percent: float
    average_review_hours: float
    applications_by_status: dict[str, int]
    positions: list[MetricBreakdown]


class CommunityMetrics(BaseModel):
    subscribers: int
    new_subscribers: int
    contact_submissions: int
    quiz_completions: int


class ContentMetrics(BaseModel):
    published_articles: int
    categories: list[MetricBreakdown]
    top_articles: list[PageViewsMetric]


class HealthMetrics(BaseModel):
    api_status: Literal["operational"]
    api_requests: int
    failed_requests: int
    api_errors: int
    api_success_percent: float
    slow_requests: int
    average_response_ms: float
    client_errors: int
    web_vitals: list[WebVitalMetric]


class MetricsResponse(BaseModel):
    status: Literal["success"]
    period: MetricsPeriod
    daily: list[DailyMetrics]
    audience: AudienceMetrics
    membership: MembershipMetrics
    community: CommunityMetrics
    content: ContentMetrics
    health: HealthMetrics
