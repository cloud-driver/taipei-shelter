"""Core routing, shelter listing, and route-status state machine for ANXING v0.2."""

import json
import uuid
from datetime import timedelta

from .common import decode_cursor, encode_cursor, format_utc, parse_utc, utc_now
from .db import (
    navigation_state,
    require_event_active,
    road_routing_constraints,
    serialize_shelter,
)
from .errors import ApiV1Error
from .geo import is_in_taipei
from .models import RouteInput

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


def _route_warnings(shelter_row, has_stairs: bool) -> list[str]:
    warnings: list[str] = []
    entrance = json.loads(shelter_row['entrance_json']) if shelter_row['entrance_json'] else None
    if not entrance or entrance.get('verification') != 'field_verified':
        warnings.append('入口條件待查核。')
    if has_stairs:
        warnings.append('路線包含樓梯路段，行動不便者需由現場人員協助。')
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

    blocked_edges, edge_weights = road_routing_constraints(conn, event_id)
    starts = graph.nearest(
        body.origin.lat, body.origin.lon, needs=None, max_distance=ORIGIN_SNAP_MAX_M, limit=1
    )
    if not starts:
        raise ApiV1Error(
            409,
            'NO_ROUTE',
            '起點附近找不到可步行路網節點，請移動至鄰近道路後重試。',
        )
    origin_node = starts[0][1]

    targets: dict[str, list] = {}
    for srow in candidate_rows:
        slat, slon = _shelter_reference_coords(srow)
        snaps = graph.nearest(slat, slon, needs=None, max_distance=SHELTER_SNAP_MAX_M, limit=1)
        if snaps:
            targets.setdefault(snaps[0][1], []).append(srow)

    if not targets:
        raise ApiV1Error(409, 'NO_ROUTE', '可導航場所附近找不到連接的步行路網。')

    costs, distances, prev_map = graph.weighted_dijkstra(
        origin_node,
        blocked=blocked_edges,
        edge_weights=edge_weights,
        targets=targets,
        base_speed_mps=BASE_WALK_SPEED_MPS,
    )

    # Spec: minimum weighted travel time per shelter, then shortest actual distance_m across shelters.
    best = None
    for target_node, shelter_list in targets.items():
        if target_node not in costs:
            continue
        actual_dist = distances[target_node]
        weighted_sec = costs[target_node]
        for srow in shelter_list:
            key = (actual_dist, srow['shelter_id'])
            if best is None or key < best[0]:
                best = (key, target_node, srow, actual_dist, weighted_sec)

    if best is None:
        raise ApiV1Error(409, 'NO_ROUTE', '因道路封閉或路網不連通，找不到可行步行路線。')

    _, target_node, chosen_shelter, actual_dist, weighted_sec = best
    node_ids, edge_ids = graph.path(origin_node, target_node, prev_map)
    coords = graph.geometry(edge_ids, node_ids)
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
        'warnings': _route_warnings(chosen_shelter, has_stairs),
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
        raise ApiV1Error(
            409, 'ROUTING_STATE_CHANGED', '演練路況或場所狀態已更新，請重新規劃路線。'
        )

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
    for seq, eid in enumerate(planned['edge_ids']):
        conn.execute(
            'INSERT INTO v1_route_edges VALUES (?,?,?)',
            (planned['route_id'], seq, eid),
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
    if (
        not event
        or not event['is_active']
        or parse_utc(event['ends_at']) <= now
        or parse_utc(row['valid_until']) <= now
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
    edge_statuses = [
        r['status']
        for r in conn.execute(
            """
            SELECT rs.status
            FROM v1_route_edges re
            JOIN v1_road_status rs ON rs.edge_id = re.edge_id AND rs.event_id = ?
            WHERE re.route_id = ?
            """,
            (route_row['event_id'], route_row['route_id']),
        ).fetchall()
    ]
    if 'closed' in edge_statuses:
        return 'road_closed'
    if 'congested' in edge_statuses:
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
