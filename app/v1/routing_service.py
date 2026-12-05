"""Core routing, shelter listing, and route-status state machine for ANXING v0.2."""

import json
import uuid
from datetime import timedelta
from itertools import pairwise

from .common import decode_cursor, encode_cursor, format_utc, parse_utc, utc_now
from .db import (
    navigation_state,
    require_event_active,
    require_graph_version,
    road_routing_constraints,
    serialize_shelter,
)
from .errors import ApiV1Error
from .geo import is_in_taipei
from .models import RouteInput
from .road_connectors import ClosedRoadConnectors
from .routing_access import taipei_road_network

BASE_WALK_SPEED_MPS = 1.2
ORIGIN_SNAP_MAX_M = 150.0
SHELTER_SNAP_MAX_M = 300.0
DEFAULT_ATTRIBUTION = '© OpenStreetMap contributors'


def list_event_shelters(
    conn,
    event_id: str,
    *,
    district: str | None = None,
    limit: int = 50,
    cursor: str | None = None,
) -> dict:
    """List shelters for an active drill event with cursor pagination."""
    event = require_event_active(conn, event_id)
    offset = decode_cursor(cursor)
    params: list = [event_id]
    where = 'WHERE event_id = ?'
    if district is not None:
        where += ' AND district = ?'
        params.append(district)
    rows = conn.execute(
        f'SELECT * FROM v1_event_shelters {where} ORDER BY shelter_id LIMIT ? OFFSET ?',
        (*params, limit + 1, offset),
    ).fetchall()
    has_more = len(rows) > limit
    page_rows = rows[:limit]
    now = utc_now()
    return {
        'items': [serialize_shelter(r, now) for r in page_rows],
        'next_cursor': encode_cursor(offset + limit) if has_more else None,
        'routing_revision': int(event['routing_revision']),
    }


def _shelter_reference_coords(row) -> tuple[float, float]:
    """Prefer verified/configured entrance coordinates; fall back to shelter coordinates."""
    if row['entrance_json']:
        entrance = json.loads(row['entrance_json'])
        loc = entrance.get('location')
        if loc and loc.get('lat') is not None and loc.get('lon') is not None:
            return float(loc['lat']), float(loc['lon'])
    return float(row['lat']), float(row['lon'])


def _route_warnings(
    shelter_row,
    has_stairs: bool,
    *,
    origin_connector_m: float = 0.0,
    dest_connector_m: float = 0.0,
    has_confirmed_edges: bool = True,
) -> list[str]:
    warnings: list[str] = []
    entrance = json.loads(shelter_row['entrance_json']) if shelter_row['entrance_json'] else None
    if not entrance or entrance.get('verification') != 'field_verified':
        warnings.append('\u5165\u53e3\u689d\u4ef6\u5f85\u67e5\u6838\u3002')
    if has_stairs:
        warnings.append(
            '\u8def\u7dda\u5305\u542b\u6a13\u68af\u8def\u6bb5\uff0c\u884c\u52d5\u4e0d\u4fbf\u8005\u9700\u7531\u73fe\u5834\u4eba\u54e1\u5354\u52a9\u3002'
        )
    unverified_parts: list[str] = []
    if origin_connector_m > 1.0:
        unverified_parts.append(
            f'\u8d77\u9ede\u81f3\u8def\u7db2\u63a5\u99c1\u6bb5\u7d04 {round(origin_connector_m)} \u516c\u5c3a'
        )
    if dest_connector_m > 1.0:
        unverified_parts.append(
            f'\u8def\u7db2\u81f3\u907f\u96e3\u6240\u5165\u53e3\u63a5\u99c1\u6bb5\u7d04 {round(dest_connector_m)} \u516c\u5c3a'
        )
    if unverified_parts:
        road_note = (
            '\u4e3b\u7dda\u9053\u8def\u6bb5\u5df2\u4f9d OSM \u6b65\u884c\u8def\u7db2\u78ba\u8a8d\uff1b'
            if has_confirmed_edges
            else ''
        )
        joined = '\u3001'.join(unverified_parts)
        warnings.append(
            f'{road_note}{joined}\u70ba\u7121\u8def\u7db2\u63a5\u99c1\u4f30\u7b97\uff0c\u4ecd\u5f85\u73fe\u5834\u78ba\u8a8d\u901a\u884c\u689d\u4ef6\u3002'
        )
    return warnings


def serialize_route_row(row) -> dict:
    return {
        'route_id': row['route_id'],
        'event_id': row['event_id'],
        'shelter_id': row['shelter_id'],
        'shelter_name': row['shelter_name'],
        'graph_version': row['graph_version'],
        'routing_revision': int(row['routing_revision']),
        'status': row['status'],
        'reroute_reason': row['reroute_reason'],
        'check_in_id': row['check_in_id'],
        'distance_m': float(row['distance_m']),
        'duration_seconds': int(row['duration_seconds']),
        'geometry': json.loads(row['geometry_json']),
        'steps': json.loads(row['steps_json']),
        'warnings': json.loads(row['warnings_json']),
        'attribution': row['attribution'],
        'created_at': row['created_at'],
        'valid_until': row['valid_until'],
    }


def plan_route_candidate(
    conn,
    graph,
    body: RouteInput,
    user_id: str,
) -> dict:
    """Compute a unified pedestrian route against current event state without mutating DB."""
    now = utc_now()
    event_id = str(body.event_id)
    event = require_event_active(conn, event_id, now)
    require_graph_version(graph, event['graph_version'])
    if not is_in_taipei(body.origin.lat, body.origin.lon):
        raise ApiV1Error(422, 'OUTSIDE_TAIPEI', '起點位於臺北市服務範圍外，請在臺北市內重新選點。')

    if body.previous_route_id is not None:
        prev_id = str(body.previous_route_id)
        prev = conn.execute(
            'SELECT * FROM v1_routes WHERE route_id = ? AND user_id = ?',
            (prev_id, user_id),
        ).fetchone()
        if not prev:
            raise ApiV1Error(404, 'NOT_FOUND', '查無指定的先前路線。')
        if prev['event_id'] != event_id:
            raise ApiV1Error(409, 'ROUTE_NOT_ACTIVE', '先前路線不屬於目前演練事件。')
        if (
            prev['status'] not in ('active', 'reroute_required')
            or prev['superseded_by_route_id'] is not None
            or parse_utc(prev['valid_until']) <= now
        ):
            raise ApiV1Error(409, 'ROUTE_NOT_ACTIVE', '先前路線已結束或已被取代，無法重算。')

    if body.destination_shelter_id is not None:
        srow = conn.execute(
            'SELECT * FROM v1_event_shelters WHERE event_id = ? AND shelter_id = ?',
            (event_id, body.destination_shelter_id),
        ).fetchone()
        if not srow:
            raise ApiV1Error(404, 'NOT_FOUND', '查無指定的演練場所。')
        enabled, reason, _ = navigation_state(srow, now)
        if not enabled:
            raise ApiV1Error(
                409,
                'DESTINATION_UNAVAILABLE',
                '此場所目前暫停導航，請選擇其他場所。',
                details={'reason': reason},
            )
        candidate_rows = [srow]
    else:
        rows = conn.execute(
            'SELECT * FROM v1_event_shelters WHERE event_id = ? ORDER BY shelter_id',
            (event_id,),
        ).fetchall()
        candidate_rows = [r for r in rows if navigation_state(r, now)[0]]
        if not candidate_rows:
            raise ApiV1Error(409, 'NO_ROUTE', '目前沒有可導航的避難場所。')

    blocked, edge_weights = road_routing_constraints(conn, event_id)
    blocked_edges = frozenset(blocked)
    connectors = ClosedRoadConnectors(graph, blocked_edges)
    network = taipei_road_network(graph)
    origin = (body.origin.lat, body.origin.lon)

    def _candidate_snaps(location, max_distance):
        return [
            (distance, node)
            for distance, node in graph.nearest(*location, max_distance=max_distance, limit=12)
            if network.allows_connector(location, node)
        ]

    def _usable_snaps(location, candidates, limit, *, arriving=False):
        if not candidates:
            return
        anchor = candidates[0][1]
        accepted = 0
        for distance, node in candidates:
            if connectors.allows(location, node) and network.can_change_anchor(
                anchor, node, blocked_edges, arriving=arriving
            ):
                yield distance, node
                accepted += 1
                if accepted >= limit:
                    break

    start_candidates = _candidate_snaps(origin, ORIGIN_SNAP_MAX_M)
    if not start_candidates:
        raise ApiV1Error(
            409,
            'NO_ROUTE',
            '起點附近找不到可接入的步行道路，請確認目前位置。',
        )

    shelter_snaps = []
    for srow in candidate_rows:
        location = _shelter_reference_coords(srow)
        if is_in_taipei(*location):
            shelter_snaps.append((srow, location, _candidate_snaps(location, SHELTER_SNAP_MAX_M)))

    def _solve_with_limits(origin_limit: int, shelter_limit: int):
        targets: dict[str, list[tuple[dict, float, tuple[float, float]]]] = {}
        for srow, location, snaps in shelter_snaps:
            for snap_dist, snap_node in _usable_snaps(
                location, snaps, shelter_limit, arriving=True
            ):
                targets.setdefault(snap_node, []).append((srow, float(snap_dist), location))
        if not targets:
            return None

        best_cand = None
        for origin_snap_dist, cand_origin_node in _usable_snaps(
            origin, start_candidates, origin_limit
        ):
            costs, distances, prev_map = graph.weighted_dijkstra(
                cand_origin_node,
                blocked=blocked_edges,
                edge_weights=edge_weights,
                targets=targets,
                base_speed_mps=BASE_WALK_SPEED_MPS,
                edge_filter=network.allows_edge,
            )
            origin_snap_m = float(origin_snap_dist)
            origin_snap_sec = origin_snap_m / BASE_WALK_SPEED_MPS
            for target_node, shelter_entries in targets.items():
                if target_node not in costs:
                    continue
                net_dist = float(distances[target_node])
                net_sec = float(costs[target_node])
                for srow, dest_snap_m, dest_coords in shelter_entries:
                    if (
                        target_node == cand_origin_node
                        and origin != dest_coords
                        and (
                            (origin_snap_m > 0.5 and dest_snap_m > 0.5)
                            or (
                                target_node in connectors.closed_nodes
                                and origin_snap_m + dest_snap_m > 0.5
                            )
                        )
                    ):
                        # Two inferred connectors alone are not an OSM walking route.
                        continue
                    total_dist = origin_snap_m + net_dist + dest_snap_m
                    total_weighted_sec = (
                        origin_snap_sec + net_sec + (dest_snap_m / BASE_WALK_SPEED_MPS)
                    )
                    key = (round(total_weighted_sec, 3), round(total_dist, 3), srow['shelter_id'])
                    if best_cand is None or key < best_cand[0]:
                        best_cand = (
                            key,
                            cand_origin_node,
                            origin_snap_m,
                            prev_map,
                            target_node,
                            srow,
                            dest_snap_m,
                            dest_coords,
                            total_dist,
                            total_weighted_sec,
                        )
        return best_cand

    best = _solve_with_limits(1, 1) or _solve_with_limits(5, 5)
    if best is None:
        raise ApiV1Error(409, 'NO_ROUTE', '目前找不到可通行的替代路線，請勿沿用已失效的路線。')

    (
        _,
        origin_node,
        origin_snap_m,
        prev_map,
        target_node,
        chosen_shelter,
        dest_snap_m,
        dest_coords,
        actual_dist,
        weighted_sec,
    ) = best
    node_ids, edge_ids = graph.path(origin_node, target_node, prev_map)
    coords = list(graph.geometry(edge_ids, node_ids))
    origin_pt = [float(body.origin.lon), float(body.origin.lat)]
    dest_pt = [float(dest_coords[1]), float(dest_coords[0])]
    if not edge_ids and origin_pt == dest_pt:
        coords = [origin_pt, dest_pt]
        origin_snap_m = dest_snap_m = actual_dist = weighted_sec = 0.0
    else:
        if origin_snap_m > 0.5 and (not coords or coords[0] != origin_pt):
            coords.insert(0, origin_pt)
        if dest_snap_m > 0.5 and (not coords or coords[-1] != dest_pt):
            coords.append(dest_pt)

    steps = graph.route_steps_v1(edge_ids, node_ids) if edge_ids else []
    has_stairs = any(step['has_stairs'] for step in steps)
    duration_seconds = max(1, round(weighted_sec)) if actual_dist > 0 else 0

    policy = json.loads(event['policy_json'])
    lifetime_seconds = int(policy.get('route_lifetime_seconds', 3600))
    ends_dt = parse_utc(event['ends_at'])
    valid_until_dt = min(now + timedelta(seconds=lifetime_seconds), ends_dt)

    return {
        'route_id': str(uuid.uuid4()),
        'event_id': event_id,
        'shelter_id': chosen_shelter['shelter_id'],
        'shelter_name': chosen_shelter['name'],
        'graph_version': event['graph_version'],
        'routing_revision': int(event['routing_revision']),
        'status': 'active',
        'reroute_reason': None,
        'check_in_id': None,
        'previous_route_id': str(body.previous_route_id) if body.previous_route_id else None,
        'distance_m': round(actual_dist, 1),
        'duration_seconds': duration_seconds,
        'geometry': {'type': 'LineString', 'coordinates': coords},
        'steps': steps,
        'warnings': _route_warnings(
            chosen_shelter,
            has_stairs,
            origin_connector_m=origin_snap_m,
            dest_connector_m=dest_snap_m,
            has_confirmed_edges=bool(edge_ids),
        ),
        'attribution': graph.meta.get('attribution') or DEFAULT_ATTRIBUTION,
        'created_at': format_utc(now),
        'valid_until': format_utc(valid_until_dt),
        'edge_ids': edge_ids,
    }


def persist_planned_route(conn, planned: dict, user_id: str) -> dict:
    """Verify revision stability, supersede previous route if requested, and insert the new route."""
    now = utc_now()
    event = require_event_active(conn, planned['event_id'], now)
    if int(event['routing_revision']) != planned['routing_revision']:
        raise ApiV1Error(409, 'ROUTING_STATE_CHANGED', '演練路況或場所狀態已更新，請重新規劃路線。')

    prev_id = planned['previous_route_id']
    if prev_id is not None:
        prev = conn.execute(
            'SELECT * FROM v1_routes WHERE route_id = ? AND user_id = ?',
            (prev_id, user_id),
        ).fetchone()
        if (
            not prev
            or prev['event_id'] != planned['event_id']
            or prev['status'] not in ('active', 'reroute_required')
            or prev['superseded_by_route_id'] is not None
            or parse_utc(prev['valid_until']) <= now
        ):
            raise ApiV1Error(409, 'ROUTE_NOT_ACTIVE', '先前路線已結束或已被取代，無法重算。')
        conn.execute(
            "UPDATE v1_routes SET status = 'superseded', superseded_by_route_id = ? WHERE route_id = ?",
            (planned['route_id'], prev_id),
        )

    conn.execute(
        'INSERT INTO v1_routes VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
        (
            planned['route_id'],
            planned['event_id'],
            user_id,
            planned['shelter_id'],
            planned['shelter_name'],
            planned['graph_version'],
            planned['routing_revision'],
            planned['status'],
            planned['reroute_reason'],
            planned['check_in_id'],
            prev_id,
            None,
            planned['distance_m'],
            planned['duration_seconds'],
            json.dumps(planned['geometry'], ensure_ascii=False),
            json.dumps(planned['steps'], ensure_ascii=False),
            json.dumps(planned['warnings'], ensure_ascii=False),
            planned['attribution'],
            planned['created_at'],
            planned['valid_until'],
        ),
    )
    road_snapshot = {
        r['edge_id']: (r['status'], float(r['weight_multiplier'] or 1.0))
        for r in conn.execute(
            'SELECT edge_id, status, weight_multiplier FROM v1_road_status WHERE event_id = ?',
            (planned['event_id'],),
        ).fetchall()
    }
    for seq, eid in enumerate(planned['edge_ids']):
        b_status, b_weight = road_snapshot.get(eid, ('clear', 1.0))
        conn.execute(
            'INSERT INTO v1_route_edges(route_id,seq,edge_id,baseline_status,baseline_weight) VALUES (?,?,?,?,?)',
            (planned['route_id'], seq, eid, b_status, b_weight),
        )
    row = conn.execute(
        'SELECT * FROM v1_routes WHERE route_id = ?', (planned['route_id'],)
    ).fetchone()
    return serialize_route_row(row)


def refresh_and_get_route(conn, route_id: str, user_id: str) -> dict:
    """Re-evaluate ``route_id`` against current event, road, and shelter states."""
    row = conn.execute(
        'SELECT * FROM v1_routes WHERE route_id = ? AND user_id = ?',
        (route_id, user_id),
    ).fetchone()
    if not row:
        raise ApiV1Error(404, 'NOT_FOUND', '查無指定路線。')

    if row['status'] in ('superseded', 'completed', 'expired'):
        return serialize_route_row(row)

    now = utc_now()
    event = conn.execute(
        'SELECT * FROM v1_events WHERE event_id = ?', (row['event_id'],)
    ).fetchone()
    # Routes saved by older releases can contain two straight connectors and
    # no walking edges. Do not resume an active route with that geometry.
    connector_only_route = False
    if row['status'] == 'active' and not json.loads(row['steps_json']):
        coordinates = json.loads(row['geometry_json'])['coordinates']
        connector_only_route = (
            bool(coordinates)
            and coordinates[0] != coordinates[-1]
            and sum(a != b for a, b in pairwise(coordinates)) > 1
        )
    if (
        not event
        or not event['is_active']
        or parse_utc(event['ends_at']) <= now
        or parse_utc(row['valid_until']) <= now
        or connector_only_route
    ):
        conn.execute("UPDATE v1_routes SET status = 'expired' WHERE route_id = ?", (route_id,))
        updated = conn.execute('SELECT * FROM v1_routes WHERE route_id = ?', (route_id,)).fetchone()
        return serialize_route_row(updated)

    # Once reroute_required, keep that status even if traffic later clears.
    if row['status'] == 'reroute_required':
        return serialize_route_row(row)

    current_rev = int(event['routing_revision'])
    reason = _detect_reroute_reason(conn, row, now)
    if reason is not None:
        conn.execute(
            "UPDATE v1_routes SET status = 'reroute_required', reroute_reason = ?, routing_revision = ? WHERE route_id = ?",
            (reason, current_rev, route_id),
        )
        row = conn.execute('SELECT * FROM v1_routes WHERE route_id = ?', (route_id,)).fetchone()
    return serialize_route_row(row)


def _detect_reroute_reason(conn, route_row, now) -> str | None:
    edge_rows = conn.execute(
        """
        SELECT re.baseline_status, re.baseline_weight, rs.status, rs.weight_multiplier
        FROM v1_route_edges re
        JOIN v1_road_status rs ON rs.edge_id = re.edge_id AND rs.event_id = ?
        WHERE re.route_id = ?
        """,
        (route_row['event_id'], route_row['route_id']),
    ).fetchall()
    if any(r['status'] == 'closed' for r in edge_rows):
        return 'road_closed'
    for r in edge_rows:
        if r['status'] == 'congested':
            cur_w = float(r['weight_multiplier'] or 1.0)
            base_w = float(r['baseline_weight'] or 1.0)
            if r['baseline_status'] != 'congested' or cur_w > base_w:
                return 'road_congested'
    srow = conn.execute(
        'SELECT * FROM v1_event_shelters WHERE event_id = ? AND shelter_id = ?',
        (route_row['event_id'], route_row['shelter_id']),
    ).fetchone()
    if not srow:
        return 'shelter_unavailable'
    enabled, reason, _ = navigation_state(srow, now)
    if not enabled:
        return 'shelter_crowded' if reason == 'crowd_paused' else 'shelter_unavailable'
    return None
