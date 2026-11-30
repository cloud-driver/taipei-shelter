"""Road API input validation and domain errors."""

from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, model_validator

EdgeId = Annotated[str, Field(pattern=r'^[A-Za-z0-9._:-]+$', min_length=1, max_length=120)]
ReportStatus = Literal['pending', 'confirmed', 'rejected', 'resolved', 'expired']


def utc_timestamp(value):
    if not isinstance(value, str) or not value.endswith('Z'):
        raise ValueError('時間須使用 UTC RFC 3339 並以 Z 結尾')
    return value


UtcTimestamp = Annotated[datetime, BeforeValidator(utc_timestamp)]


def utc_iso(epoch):
    return datetime.fromtimestamp(epoch, UTC).isoformat().replace('+00:00', 'Z')


class RoadError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


class Input(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)


class Coordinates(Input):
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)


class GpsFix(Input):
    location: Coordinates
    accuracy_m: float = Field(gt=0)
    observed_at: UtcTimestamp


class RoadReportInput(Input):
    event_id: UUID
    graph_version: EdgeId
    edge_id: EdgeId
    kind: Literal['closure', 'congestion']
    congestion_level: int | None = Field(default=None, strict=True, ge=1, le=5)
    gps_fix: GpsFix | None = None
    observed_at: UtcTimestamp
    note: str | None = Field(default=None, min_length=1, max_length=280)

    @model_validator(mode='after')
    def kind_fields(self):
        if self.kind == 'congestion' and self.congestion_level is None:
            raise ValueError('擁擠回報須填寫 1 至 5 級')
        if self.kind == 'closure' and 'congestion_level' in self.model_fields_set:
            raise ValueError('封閉回報須省略擁擠級數')
        for name in ('gps_fix', 'note'):
            if name in self.model_fields_set and getattr(self, name) is None:
                raise ValueError(f'{name} 若提供即須有值')
        return self


class RoadReviewInput(Input):
    status: Literal['confirmed', 'rejected', 'resolved']
    expected_version: int = Field(strict=True, ge=1)
    reason: str = Field(min_length=1, max_length=200)

    @model_validator(mode='after')
    def review_reason(self):
        if not self.reason.strip():
            raise ValueError('請填寫審核理由')
        return self


class RoadReport(BaseModel):
    report_id: UUID
    event_id: UUID
    graph_version: EdgeId
    edge_id: EdgeId
    kind: Literal['closure', 'congestion']
    congestion_level: int | None
    status: ReportStatus
    observed_at: datetime
    created_at: datetime
    version: int
    expires_at: datetime | None


class AdminRoadReport(RoadReport):
    note: str | None
    review_reason: str | None


class AdminRoadReportPage(BaseModel):
    items: list[AdminRoadReport]
    next_cursor: str | None


class LineString(BaseModel):
    type: Literal['LineString']
    coordinates: list[tuple[float, float]]


class RoadSegment(BaseModel):
    edge_id: EdgeId
    name: str
    distance_m: float
    matched_location: Coordinates
    geometry: LineString


class RoadSegments(BaseModel):
    graph_version: EdgeId
    items: list[RoadSegment]


class RoadTraffic(BaseModel):
    event_id: UUID
    graph_version: EdgeId
    edge_id: EdgeId
    status: Literal['clear', 'closed', 'congested']
    confirmed_closure_count: int
    congestion_counts: dict[str, int]
    effective_congestion_level: int | None
    weight_multiplier: float | None
    routing_revision: int
    as_of: datetime
