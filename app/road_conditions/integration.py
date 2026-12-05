"""Ports supplied by the account, navigation and notification backends."""

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from sqlite3 import Connection
from typing import Protocol
from uuid import UUID, uuid4

from .matching import SegmentIndex


@dataclass(frozen=True)
class Actor:
    user_id: UUID
    is_admin: bool = False


@dataclass(frozen=True)
class RoadEvent:
    event_id: UUID
    graph_version: str
    starts_at: datetime
    ends_at: datetime
    segments: SegmentIndex | Callable[[], SegmentIndex]
    congestion_ttl_seconds: int = 1800
    congestion_multiplier: float = 2.0
    road_congestion_high_multiplier: float = 2.5
    road_congestion_reporter_threshold: int = 2
    gps_max_accuracy_m: float = 30
    gps_max_age_seconds: int = 60
    enabled: bool = True

    def segment_index(self):
        return self.segments() if callable(self.segments) else self.segments


@dataclass(frozen=True)
class ActiveRoute:
    route_id: UUID
    user_id: UUID
    edge_ids: tuple[str, ...]


class NavigationPort(Protocol):
    def event(self, conn: Connection, event_id: UUID) -> RoadEvent | None: ...

    def inside_taipei(self, lat: float, lon: float) -> bool: ...

    def revision(self, conn: Connection, event_id: UUID) -> int: ...

    def set_traffic(
        self, conn: Connection, event_id: UUID, edge_id: str, status: str, multiplier: float | None
    ) -> int: ...

    def active_routes(
        self, conn: Connection, event_id: UUID, edge_id: str, *, include_connectors: bool
    ) -> Iterable[ActiveRoute]: ...

    def mark_reroute(
        self, conn: Connection, route_id: UUID, reason: str, revision: int
    ) -> bool: ...


class NotificationPort(Protocol):
    def enqueue(self, conn: Connection, user_id: UUID, data: dict[str, str]) -> None: ...


def publish_road_change(conn, navigation, notifications, event_id, edge_id, reason, revision):
    for route in navigation.active_routes(
        conn, event_id, edge_id, include_connectors=reason == 'road_closed'
    ):
        if edge_id in route.edge_ids and navigation.mark_reroute(
            conn, route.route_id, reason, revision
        ):
            notifications.enqueue(
                conn,
                route.user_id,
                {
                    'type': 'route_changed',
                    'notification_id': str(uuid4()),
                    'event_id': str(event_id),
                    'route_id': str(route.route_id),
                    'reason': reason,
                    'routing_revision': str(revision),
                },
            )
