"""Connect road reports to the shared v0.2 event, route and notification tables."""

import json
from threading import Lock
from uuid import UUID

from fastapi import Depends, HTTPException

from ..road_conditions.integration import ActiveRoute, Actor, RoadEvent
from ..road_conditions.matching import SegmentIndex
from ..road_conditions.models import RoadError
from .common import format_utc, parse_utc, utc_now
from .crowd import enqueue
from .db import DEFAULT_POLICY, require_graph_version, set_road_status
from .deps import get_current_user
from .geo import is_in_taipei
from .road_connectors import ClosedRoadConnectors
from .routing_access import taipei_road_network


def road_actor(user: dict = Depends(get_current_user)) -> Actor:
    return Actor(UUID(user['user_id']), user['role'] == 'admin')


class RoadAdapter:
    def __init__(self, repository):
        self.repository = repository
        self._segments = None
        self._lock = Lock()

    def _segment_index(self, version):
        with self._lock:
            try:
                graph = self.repository.graph
            except (HTTPException, OSError, ValueError) as error:
                raise RoadError(503, 'SERVICE_UNAVAILABLE', 'OSM 路網快照尚未就緒') from error
            require_graph_version(graph, version)
            if self._segments is None or self._segments.graph is not graph:
                self._segments = SegmentIndex(graph, taipei_road_network(graph).allows_edge)
            return self._segments

    def event(self, conn, event_id):
        row = conn.execute('SELECT * FROM v1_events WHERE event_id=?', (str(event_id),)).fetchone()
        if not row:
            return None
        policy = {**DEFAULT_POLICY, **json.loads(row['policy_json'])}
        version = row['graph_version']
        return RoadEvent(
            event_id,
            version,
            parse_utc(row['starts_at']),
            parse_utc(row['ends_at']),
            lambda: self._segment_index(version),
            congestion_ttl_seconds=policy['congestion_ttl_seconds'],
            congestion_multiplier=policy['congestion_multiplier'],
            road_congestion_high_multiplier=policy['road_congestion_high_multiplier'],
            road_congestion_reporter_threshold=policy['road_congestion_reporter_threshold'],
            gps_max_accuracy_m=policy['gps_max_accuracy_m'],
            gps_max_age_seconds=policy['gps_max_age_seconds'],
            enabled=bool(row['is_active']),
        )

    inside_taipei = staticmethod(is_in_taipei)

    @staticmethod
    def revision(conn, event_id):
        return conn.execute(
            'SELECT routing_revision FROM v1_events WHERE event_id=?', (str(event_id),)
        ).fetchone()[0]

    @staticmethod
    def set_traffic(conn, event_id, edge_id, status, multiplier):
        return set_road_status(
            conn, str(event_id), edge_id, status=status, weight_multiplier=multiplier
        )

    def active_routes(self, conn, event_id, edge_id, *, include_connectors):
        now = format_utc(utc_now())
        rows = conn.execute(
            """WITH candidates AS (
                   SELECT r.route_id, r.user_id, r.geometry_json, r.steps_json,
                          EXISTS (SELECT 1 FROM v1_route_edges re
                                  WHERE re.edge_id=? AND re.route_id=r.route_id) AS on_road
                   FROM v1_routes r
                   JOIN v1_events e ON e.event_id=r.event_id AND e.graph_version=r.graph_version
                   WHERE r.event_id=?
                     AND r.status IN ('active','reroute_required') AND r.valid_until>?
                     AND r.superseded_by_route_id IS NULL AND r.check_in_id IS NULL
                     AND NOT EXISTS (
                         SELECT 1 FROM v1_check_ins c WHERE c.event_id=r.event_id
                         AND c.user_id=r.user_id AND c.departed_at IS NULL
                     )
               )
               SELECT * FROM candidates WHERE on_road OR ?""",
            (edge_id, str(event_id), now, include_connectors),
        ).fetchall()
        connectors = (
            ClosedRoadConnectors(self.repository.graph, {edge_id}) if include_connectors else None
        )
        return [
            ActiveRoute(UUID(row['route_id']), UUID(row['user_id']), (edge_id,))
            for row in rows
            if row['on_road']
            or (
                connectors is not None
                and connectors.affects_route(
                    json.loads(row['geometry_json'])['coordinates'], json.loads(row['steps_json'])
                )
            )
        ]

    @staticmethod
    def mark_reroute(conn, route_id, reason, revision):
        return bool(
            conn.execute(
                """UPDATE v1_routes SET status='reroute_required',reroute_reason=?,routing_revision=?
                   WHERE route_id=? AND (status='active' OR
                   (status='reroute_required' AND ?='road_closed' AND reroute_reason IS NOT 'road_closed'))""",
                (reason, revision, str(route_id), reason),
            ).rowcount
        )

    @staticmethod
    def enqueue(conn, user_id, data):
        route = conn.execute(
            'SELECT valid_until FROM v1_routes WHERE route_id=?', (data['route_id'],)
        ).fetchone()
        enqueue(
            conn,
            str(user_id),
            data['event_id'],
            data['type'],
            route['valid_until'],
            notification_id=data['notification_id'],
            route_id=data['route_id'],
            reason=data['reason'],
            routing_revision=data['routing_revision'],
        )
