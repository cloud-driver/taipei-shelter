"""Pydantic models matching ``docs/anxing-openapi-v0.2.yaml`` for Part 2 endpoints."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

TaipeiDistrict = Literal[
    '北投區',
    '士林區',
    '內湖區',
    '中山區',
    '松山區',
    '南港區',
    '信義區',
    '大安區',
    '中正區',
    '萬華區',
    '大同區',
    '文山區',
]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True, allow_inf_nan=False)


class Coordinates(StrictModel):
    lat: float = Field(strict=True, ge=-90, le=90)
    lon: float = Field(strict=True, ge=-180, le=180)


class RouteInput(StrictModel):
    event_id: UUID
    origin: Coordinates
    destination_shelter_id: str | None = Field(
        None, min_length=1, max_length=120, pattern=r'^[A-Za-z0-9._:-]+$'
    )
    previous_route_id: UUID | None = None


class Policy(StrictModel):
    crowd_level_5_threshold: int = Field(3, ge=2)
    crowd_window_seconds: int = Field(900, ge=1)
    rating_window_seconds: int = Field(1800, ge=1)
    route_lifetime_seconds: int = Field(3600, ge=1)
    congestion_ttl_seconds: int = Field(1800, ge=1)
    congestion_multiplier: float = Field(2, ge=1)
    road_congestion_high_multiplier: float = Field(2.5, ge=1)
    road_congestion_reporter_threshold: int = Field(2, ge=1)
    road_congestion_level_threshold: Literal[4] = 4
    route_poll_seconds: int = Field(15, ge=1)
    arrival_radius_m: int = Field(75, ge=1)
    departure_radius_m: int = Field(120, ge=1)
    gps_max_accuracy_m: int = Field(30, ge=1)
    gps_max_age_seconds: int = Field(60, ge=1)
    gps_min_sample_gap_seconds: int = Field(5, ge=1)


class Event(StrictModel):
    event_id: str
    mode: Literal['drill']
    title: str
    starts_at: str
    ends_at: str
    graph_version: str
    catalog_version: str
    routing_revision: int
    policy: Policy


class ShelterEntrance(StrictModel):
    location: Coordinates
    stairs: Literal['yes', 'no', 'unknown']
    verification: Literal['field_verified', 'map_reference']
    source: str = Field(min_length=1, max_length=200)
    verified_at: str | None = None


class Shelter(StrictModel):
    shelter_id: str
    name: str
    district: TaipeiDistrict
    location: Coordinates | None
    operational_status: Literal['open', 'closed', 'unknown']
    status_source: Literal['drill', 'catalog']
    crowd_status: Literal['unknown', 'reported', 'paused']
    navigation_enabled: bool
    navigation_disabled_reason: (
        Literal['closed', 'unknown_status', 'unmapped', 'crowd_paused'] | None
    )
    entrance_step_free: Literal['yes', 'no', 'unknown']
    entrance: ShelterEntrance | None
    status_updated_at: str


class ShelterPage(StrictModel):
    items: list[Shelter]
    next_cursor: str | None
    routing_revision: int


class LineString(StrictModel):
    type: Literal['LineString'] = 'LineString'
    coordinates: list[list[float]]


class RouteStep(StrictModel):
    name: str
    start: Coordinates
    maneuver: Literal['depart', 'continue', 'turn_left', 'turn_right', 'u_turn']
    distance_m: float = Field(ge=0)
    edge_ids: list[str] = Field(min_length=1)
    has_stairs: bool


class Route(StrictModel):
    route_id: str
    event_id: str
    shelter_id: str
    shelter_name: str
    graph_version: str
    routing_revision: int
    status: Literal['active', 'reroute_required', 'superseded', 'completed', 'expired']
    reroute_reason: (
        Literal['road_closed', 'road_congested', 'shelter_crowded', 'shelter_unavailable'] | None
    )
    check_in_id: str | None
    distance_m: float = Field(ge=0)
    duration_seconds: int = Field(ge=0)
    geometry: LineString
    steps: list[RouteStep]
    warnings: list[str]
    attribution: str
    created_at: str
    valid_until: str


class Health(StrictModel):
    status: Literal['ready'] = 'ready'
    api_version: str = '0.2.0'
