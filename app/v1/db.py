"""SQLite schema and helpers for ANXING v0.2 events, shelters, routes, and idempotency."""

import json
import uuid
from datetime import timedelta

from ..public_data import DISTRICTS
from .common import format_utc, parse_utc, utc_now
from .errors import ApiV1Error
from .models import Policy

DEFAULT_POLICY = Policy().model_dump()

V1_SCHEMA = """
CREATE TABLE IF NOT EXISTS v1_users (
    user_id TEXT PRIMARY KEY,
    google_sub TEXT UNIQUE,
    role TEXT NOT NULL CHECK(role IN ('member','admin')),
    status TEXT NOT NULL CHECK(status IN ('active','disabled')),
    version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS v1_sessions (
    session_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES v1_users(user_id) ON DELETE CASCADE,
    device_id TEXT NOT NULL,
    access_token_hash TEXT UNIQUE NOT NULL,
    refresh_token_hash TEXT UNIQUE NOT NULL,
    access_expires_at TEXT NOT NULL,
    refresh_expires_at TEXT NOT NULL,
    revoked_at TEXT
);

CREATE TABLE IF NOT EXISTS v1_events (
    event_id TEXT PRIMARY KEY,
    mode TEXT NOT NULL CHECK(mode IN ('drill')),
    title TEXT NOT NULL,
    starts_at TEXT NOT NULL,
    ends_at TEXT NOT NULL,
    graph_version TEXT NOT NULL,
    catalog_version TEXT NOT NULL,
    routing_revision INTEGER NOT NULL DEFAULT 1,
    policy_json TEXT NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS v1_event_shelters (
    event_id TEXT NOT NULL REFERENCES v1_events(event_id) ON DELETE CASCADE,
    shelter_id TEXT NOT NULL,
    name TEXT NOT NULL,
    district TEXT NOT NULL,
    lat REAL,
    lon REAL,
    operational_status TEXT NOT NULL CHECK(operational_status IN ('open','closed','unknown')),
    status_source TEXT NOT NULL CHECK(status_source IN ('drill','catalog')),
    crowd_status TEXT NOT NULL DEFAULT 'unknown' CHECK(crowd_status IN ('unknown','reported','paused')),
    crowd_override_action TEXT NOT NULL DEFAULT 'auto' CHECK(crowd_override_action IN ('auto','force_pause','force_allow')),
    crowd_override_expires_at TEXT,
    entrance_step_free TEXT NOT NULL DEFAULT 'unknown' CHECK(entrance_step_free IN ('yes','no','unknown')),
    entrance_json TEXT,
    status_updated_at TEXT NOT NULL,
    PRIMARY KEY (event_id, shelter_id)
);

CREATE TABLE IF NOT EXISTS v1_routes (
    route_id TEXT PRIMARY KEY,
    event_id TEXT NOT NULL REFERENCES v1_events(event_id) ON DELETE CASCADE,
    user_id TEXT NOT NULL REFERENCES v1_users(user_id) ON DELETE CASCADE,
    shelter_id TEXT NOT NULL,
    shelter_name TEXT NOT NULL,
    graph_version TEXT NOT NULL,
    routing_revision INTEGER NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('active','reroute_required','superseded','completed','expired')),
    reroute_reason TEXT CHECK(reroute_reason IN ('road_closed','road_congested','shelter_crowded','shelter_unavailable') OR reroute_reason IS NULL),
    check_in_id TEXT,
    previous_route_id TEXT,
    superseded_by_route_id TEXT,
    distance_m REAL NOT NULL,
    duration_seconds INTEGER NOT NULL,
    geometry_json TEXT NOT NULL,
    steps_json TEXT NOT NULL,
    warnings_json TEXT NOT NULL,
    attribution TEXT NOT NULL,
    created_at TEXT NOT NULL,
    valid_until TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS v1_route_edges (
    route_id TEXT NOT NULL REFERENCES v1_routes(route_id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    edge_id TEXT NOT NULL,
    baseline_status TEXT NOT NULL DEFAULT 'clear',
    baseline_weight REAL NOT NULL DEFAULT 1.0,
    PRIMARY KEY (route_id, seq)
);

CREATE TABLE IF NOT EXISTS v1_road_status (
    event_id TEXT NOT NULL REFERENCES v1_events(event_id) ON DELETE CASCADE,
    edge_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('clear','closed','congested')),
    weight_multiplier REAL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (event_id, edge_id)
);

CREATE TABLE IF NOT EXISTS v1_idempotency_keys (
    user_id TEXT NOT NULL,
    method TEXT NOT NULL,
    path TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('in_progress','completed')),
    status_code INTEGER,
    response_json TEXT,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    PRIMARY KEY (user_id, method, path, idempotency_key)
);

CREATE INDEX IF NOT EXISTS idx_v1_route_edges_edge ON v1_route_edges(edge_id, route_id);
CREATE INDEX IF NOT EXISTS idx_v1_routes_user_event ON v1_routes(user_id, event_id, status);
CREATE INDEX IF NOT EXISTS idx_v1_sessions_user ON v1_sessions(user_id);
CREATE INDEX IF NOT EXISTS idx_v1_shelters_district ON v1_event_shelters(event_id, district, shelter_id);
"""


def init_v1_schema(conn) -> None:
    """Create all v0.2 tables and indexes if they do not exist."""
    conn.executescript(V1_SCHEMA)
    # Older routes have no historical traffic snapshot. A clear baseline makes
    # current congestion trigger a new recommendation on the next route check.
    with conn:
        conn.execute('BEGIN IMMEDIATE')
        columns = {row[1] for row in conn.execute('PRAGMA table_info(v1_route_edges)')}
        if 'baseline_status' not in columns:
            conn.execute(
                "ALTER TABLE v1_route_edges ADD COLUMN baseline_status TEXT NOT NULL DEFAULT 'clear'"
            )
        if 'baseline_weight' not in columns:
            conn.execute(
                'ALTER TABLE v1_route_edges ADD COLUMN baseline_weight REAL NOT NULL DEFAULT 1.0'
            )


def bump_event_revision(conn, event_id: str) -> int:
    """Increment ``routing_revision`` for ``event_id`` and return the updated value."""
    conn.execute(
        'UPDATE v1_events SET routing_revision = routing_revision + 1 WHERE event_id = ?',
        (event_id,),
    )
    row = conn.execute(
        'SELECT routing_revision FROM v1_events WHERE event_id = ?',
        (event_id,),
    ).fetchone()
    if not row:
        raise ApiV1Error(404, 'NOT_FOUND', '查無指定演練事件。')
    return int(row['routing_revision'])


def is_event_window_active(event_row, now=None) -> bool:
    now = now or utc_now()
    if not event_row['is_active']:
        return False
    starts_at = parse_utc(event_row['starts_at'])
    ends_at = parse_utc(event_row['ends_at'])
    return starts_at <= now < ends_at


def get_active_event_row(conn, now=None):
    """Return the unique currently active drill event row, or raise ``404 NO_ACTIVE_EVENT``."""
    now = now or utc_now()
    rows = conn.execute(
        'SELECT * FROM v1_events WHERE is_active = 1 ORDER BY starts_at DESC'
    ).fetchall()
    for row in rows:
        if is_event_window_active(row, now):
            return row
    raise ApiV1Error(404, 'NO_ACTIVE_EVENT', '目前沒有進行中的演練事件。')


def require_event_active(conn, event_id: str, now=None):
    """Fetch ``event_id`` and verify ``starts_at <= now < ends_at``."""
    row = conn.execute('SELECT * FROM v1_events WHERE event_id = ?', (event_id,)).fetchone()
    if not row:
        raise ApiV1Error(404, 'NOT_FOUND', '查無指定演練事件。')
    if not is_event_window_active(row, now):
        raise ApiV1Error(409, 'EVENT_NOT_ACTIVE', '此演練事件目前非進行中狀態。')
    return row


def serialize_event(row) -> dict:
    return {
        'event_id': row['event_id'],
        'mode': row['mode'],
        'title': row['title'],
        'starts_at': row['starts_at'],
        'ends_at': row['ends_at'],
        'graph_version': row['graph_version'],
        'catalog_version': row['catalog_version'],
        'routing_revision': int(row['routing_revision']),
        'policy': json.loads(row['policy_json']),
    }


def effective_crowd_status(row, now=None) -> str:
    now = now or utc_now()
    action = row['crowd_override_action']
    exp = row['crowd_override_expires_at']
    if action in ('force_pause', 'force_allow') and exp and parse_utc(exp) > now:
        return 'paused' if action == 'force_pause' else 'reported'
    return row['crowd_status']


def navigation_state(row, now=None) -> tuple[bool, str | None, str]:
    """Return ``(navigation_enabled, navigation_disabled_reason, effective_crowd_status)``."""
    crowd = effective_crowd_status(row, now)
    op = row['operational_status']
    if op == 'closed':
        return False, 'closed', crowd
    if op == 'unknown':
        return False, 'unknown_status', crowd
    if row['lat'] is None or row['lon'] is None:
        return False, 'unmapped', crowd
    if crowd == 'paused':
        return False, 'crowd_paused', crowd
    return True, None, crowd


def serialize_shelter(row, now=None) -> dict:
    enabled, reason, crowd = navigation_state(row, now)
    location = (
        {'lat': float(row['lat']), 'lon': float(row['lon'])}
        if row['lat'] is not None and row['lon'] is not None
        else None
    )
    entrance = json.loads(row['entrance_json']) if row['entrance_json'] else None
    return {
        'shelter_id': row['shelter_id'],
        'name': row['name'],
        'district': row['district'],
        'location': location,
        'operational_status': row['operational_status'],
        'status_source': row['status_source'],
        'crowd_status': crowd,
        'navigation_enabled': enabled,
        'navigation_disabled_reason': reason,
        'entrance_step_free': row['entrance_step_free'],
        'entrance': entrance,
        'status_updated_at': row['status_updated_at'],
    }


def road_routing_constraints(conn, event_id: str) -> tuple[set[str], dict[str, float]]:
    """Return ``(blocked_edges, edge_weights)`` from ``v1_road_status`` for ``event_id``."""
    blocked: set[str] = set()
    weights: dict[str, float] = {}
    for row in conn.execute(
        'SELECT edge_id, status, weight_multiplier FROM v1_road_status WHERE event_id = ?',
        (event_id,),
    ).fetchall():
        if row['status'] == 'closed' or row['weight_multiplier'] is None:
            if row['status'] == 'closed':
                blocked.add(row['edge_id'])
        elif row['status'] == 'congested':
            weights[row['edge_id']] = float(row['weight_multiplier'])
    return blocked, weights


def require_graph_version(graph, version: str) -> None:
    """Timestamp-based event versions must refer to the loaded OSM snapshot."""
    try:
        parse_utc(version)
    except ValueError:
        # Local/test events also accept legacy, non-timestamp graph labels.
        return
    if graph.meta.get('timestamp') != version:
        raise ApiV1Error(409, 'GRAPH_VERSION_MISMATCH', '演練指定的路網快照尚未載入。')


def seed_drill_event_from_catalog(
    conn,
    catalog_items: list[dict],
    graph_version: str,
    catalog_version: str,
    *,
    event_id: str | None = None,
    title: str = '臺北市避難演練',
    duration_hours: int = 24,
    open_all_located: bool = True,
) -> str:
    """Populate a drill event and Taipei earthquake shelters from ``catalog.json``."""
    now = utc_now()
    eid = event_id or str(uuid.uuid4())
    starts_at = format_utc(now - timedelta(hours=1))
    ends_at = format_utc(now + timedelta(hours=duration_hours))
    now_str = format_utc(now)
    conn.execute(
        'INSERT INTO v1_events VALUES (?,?,?,?,?,?,?,?,?,1)',
        (
            eid,
            'drill',
            title,
            starts_at,
            ends_at,
            graph_version,
            catalog_version,
            1,
            json.dumps(DEFAULT_POLICY, ensure_ascii=False),
        ),
    )
    valid_districts = set(DISTRICTS)
    for item in catalog_items:
        if not item.get('earthquake') or item.get('district') not in valid_districts:
            continue
        lat, lon = item.get('lat'), item.get('lon')
        if item.get('status') == 'closed':
            op_status = 'closed'
        elif open_all_located and lat is not None and lon is not None:
            op_status = 'open'
        else:
            op_status = 'unknown'
        entrance = None
        if lat is not None and lon is not None:
            entrance = {
                'location': {'lat': float(lat), 'lon': float(lon)},
                'stairs': 'unknown',
                'verification': 'field_verified'
                if item.get('entrance_verified')
                else 'map_reference',
                'source': item.get('coordinate_method') or '官方名冊座標',
                'verified_at': None,
            }
        step_free = 'no' if item.get('accessible_facility') is False else 'unknown'
        conn.execute(
            'INSERT INTO v1_event_shelters VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (
                eid,
                item['id'],
                item['name'],
                item['district'],
                lat,
                lon,
                op_status,
                'drill' if op_status == 'open' else 'catalog',
                'unknown',
                'auto',
                None,
                step_free,
                json.dumps(entrance, ensure_ascii=False) if entrance else None,
                now_str,
            ),
        )
    return eid


def update_shelter_crowd_state(
    conn,
    event_id: str,
    shelter_id: str,
    *,
    crowd_status: str | None = None,
    crowd_override_action: str | None = None,
    crowd_override_expires_at: str | None = None,
) -> int:
    """Shared hook for Part 3 to update shelter crowd state and bump ``routing_revision``."""
    now_str = format_utc(utc_now())
    if crowd_status is not None:
        conn.execute(
            'UPDATE v1_event_shelters SET crowd_status = ?, status_updated_at = ? '
            'WHERE event_id = ? AND shelter_id = ?',
            (crowd_status, now_str, event_id, shelter_id),
        )
    if crowd_override_action is not None:
        conn.execute(
            'UPDATE v1_event_shelters SET crowd_override_action = ?, '
            'crowd_override_expires_at = ?, status_updated_at = ? '
            'WHERE event_id = ? AND shelter_id = ?',
            (crowd_override_action, crowd_override_expires_at, now_str, event_id, shelter_id),
        )
    return bump_event_revision(conn, event_id)


def set_road_status(
    conn,
    event_id: str,
    edge_id: str,
    *,
    status: str,
    congestion_level: int | None = None,
    weight_multiplier: float | None = None,
) -> int:
    """Shared hook for Part 4 to persist edge closure/congestion and bump ``routing_revision``."""
    now_str = format_utc(utc_now())
    if status == 'closed':
        weight: float | None = None
    elif status == 'congested':
        weight = weight_multiplier
        if weight is None:
            weight = 2.5 if congestion_level == 5 else 2.0 if congestion_level == 4 else 1.0
    else:
        weight = 1.0
    conn.execute(
        'INSERT OR REPLACE INTO v1_road_status VALUES (?,?,?,?,?)',
        (event_id, edge_id, status, weight, now_str),
    )
    return bump_event_revision(conn, event_id)
