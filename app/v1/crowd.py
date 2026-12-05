"""Transactional presence records, sliding-window ratings and route invalidation."""

import json
from datetime import timedelta
from uuid import uuid4

from ..osm_graph import haversine
from .common import format_utc, parse_utc, utc_now
from .db import navigation_state, update_shelter_crowd_state
from .errors import ApiV1Error
from .geo import is_in_taipei

SCHEMA = """
CREATE TABLE IF NOT EXISTS v1_check_ins (
    check_in_id TEXT PRIMARY KEY,
    route_id TEXT NOT NULL UNIQUE REFERENCES v1_routes(route_id) ON DELETE CASCADE,
    user_id TEXT NOT NULL REFERENCES v1_users(user_id) ON DELETE CASCADE,
    event_id TEXT NOT NULL,
    shelter_id TEXT NOT NULL,
    shelter_name TEXT NOT NULL,
    checked_in_at TEXT NOT NULL,
    arrival_method TEXT NOT NULL,
    departed_at TEXT,
    departure_method TEXT,
    rating_deadline TEXT NOT NULL,
    rating_level INTEGER CHECK(rating_level BETWEEN 1 AND 5),
    rated_at TEXT,
    rating_order INTEGER UNIQUE,
    FOREIGN KEY(event_id,shelter_id) REFERENCES v1_event_shelters ON DELETE CASCADE
);
CREATE UNIQUE INDEX IF NOT EXISTS v1_one_presence ON v1_check_ins(event_id,user_id)
    WHERE departed_at IS NULL;
CREATE INDEX IF NOT EXISTS v1_shelter_votes ON v1_check_ins(event_id,shelter_id,rated_at);
CREATE TABLE IF NOT EXISTS v1_crowd_override_log (
    id INTEGER PRIMARY KEY, event_id TEXT NOT NULL, shelter_id TEXT NOT NULL,
    actor_id TEXT NOT NULL, action TEXT NOT NULL, reason TEXT NOT NULL,
    changed_at TEXT NOT NULL, expires_at TEXT,
    FOREIGN KEY(event_id,shelter_id) REFERENCES v1_event_shelters ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS v1_crowd_expiries (
    event_id TEXT NOT NULL, shelter_id TEXT NOT NULL, due TEXT NOT NULL,
    PRIMARY KEY(event_id,shelter_id),
    FOREIGN KEY(event_id,shelter_id) REFERENCES v1_event_shelters ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS v1_crowd_push (
    notification_id TEXT NOT NULL, device_id TEXT NOT NULL REFERENCES push_devices ON DELETE CASCADE,
    user_id TEXT NOT NULL, payload TEXT NOT NULL, expires TEXT NOT NULL,
    next_attempt REAL NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(notification_id,device_id)
);
"""


def shelter_row(conn, event_id, sid):
    row = conn.execute(
        'SELECT * FROM v1_event_shelters WHERE event_id=? AND shelter_id=?', (event_id, sid)
    ).fetchone()
    if row is None:
        raise ApiV1Error(404, 'NOT_FOUND', '查無此場所。')
    return row


def check_gps(body, shelter, policy, now, *, departing=False):
    if body.method == 'manual':
        return
    fixes = body.fixes
    center = (shelter['lat'], shelter['lon'])
    entrance = json.loads(shelter['entrance_json'] or '{}')
    if entrance.get('verification') == 'field_verified':
        center = (entrance['location']['lat'], entrance['location']['lon'])
    if None in center:
        raise ApiV1Error(422, 'GPS_FIX_INVALID', '場所缺少定位參考點。')
    gap = (fixes[1].observed_at - fixes[0].observed_at).total_seconds()
    if gap < policy['gps_min_sample_gap_seconds']:
        raise ApiV1Error(422, 'GPS_FIX_INVALID', '兩次定位的間隔不足。')
    for fix in fixes:
        if not is_in_taipei(fix.location.lat, fix.location.lon):
            raise ApiV1Error(422, 'GPS_FIX_INVALID', '定位點超出臺北市演練範圍。')
        age = (now - fix.observed_at).total_seconds()
        if (
            not -10 <= age <= policy['gps_max_age_seconds']
            or fix.accuracy_m > policy['gps_max_accuracy_m']
        ):
            raise ApiV1Error(422, 'GPS_FIX_INVALID', '定位已過期或精度不足。')
        distance = haversine(*center, fix.location.lat, fix.location.lon)
        if departing and distance - fix.accuracy_m < policy['departure_radius_m']:
            raise ApiV1Error(422, 'GPS_INSIDE_DEPARTURE_ZONE', '尚未確認離開範圍。')
        if not departing and distance + fix.accuracy_m > policy['arrival_radius_m']:
            raise ApiV1Error(422, 'GPS_OUTSIDE_ARRIVAL_ZONE', '尚未確認抵達範圍。')


def enqueue(conn, uid, event_id, kind, expires, *, notification_id=None, **fields):
    nid = notification_id or str(uuid4())
    payload = dict(notification_id=nid, event_id=event_id, type=kind, **fields)
    conn.execute(
        'INSERT INTO v1_crowd_push(notification_id,device_id,user_id,payload,expires) '
        'SELECT ?,device_id,user_id,?,? FROM push_devices WHERE user_id=?',
        (nid, json.dumps(payload), expires, uid),
    )


def votes_since(conn, eid, sid, start):
    # Ratings can arrive out of visit order, including within the same server second.
    votes = conn.execute(
        """
        SELECT rating_level, rated_at FROM (
            SELECT rating_level, rated_at, ROW_NUMBER() OVER
            (PARTITION BY user_id ORDER BY rated_at DESC,rating_order DESC) AS rn
            FROM v1_check_ins WHERE event_id=? AND shelter_id=? AND rated_at>?
        ) WHERE rn=1
    """,
        (eid, sid, start),
    ).fetchall()
    return votes


def rating_counts(votes):
    counts = {f'level_{level}': 0 for level in range(1, 6)}
    for vote in votes:
        counts[f'level_{vote["rating_level"]}'] += 1
    return counts


def invalidate_crowded_routes(conn, shelter, revision, now):
    eid, sid = shelter['event_id'], shelter['shelter_id']
    if navigation_state(shelter, now)[1] == 'crowd_paused':
        for route in conn.execute(
            """
            UPDATE v1_routes SET status='reroute_required',reroute_reason='shelter_crowded',
            routing_revision=? WHERE event_id=? AND shelter_id=? AND status='active'
            AND valid_until>? RETURNING route_id,user_id,valid_until
        """,
            (revision, eid, sid, format_utc(now)),
        ).fetchall():
            enqueue(
                conn,
                route['user_id'],
                eid,
                'route_changed',
                route['valid_until'],
                route_id=route['route_id'],
                reason='shelter_crowded',
                routing_revision=str(revision),
            )


def reconcile(conn, event, sid, now):
    eid = event['event_id']
    policy = json.loads(event['policy_json'])
    window = timedelta(seconds=policy['crowd_window_seconds'])
    start = format_utc(now - window)
    votes = votes_since(conn, eid, sid, start)
    counts = rating_counts(votes)
    status = 'reported' if votes else 'unknown'
    if counts['level_5'] >= policy['crowd_level_5_threshold']:
        status = 'paused'
    shelter = shelter_row(conn, eid, sid)
    revision = event['routing_revision']
    if shelter['crowd_status'] != status:
        revision = update_shelter_crowd_state(conn, eid, sid, crowd_status=status)
        shelter = shelter_row(conn, eid, sid)
        invalidate_crowded_routes(conn, shelter, revision, now)
    conn.execute('DELETE FROM v1_crowd_expiries WHERE event_id=? AND shelter_id=?', (eid, sid))
    if votes:
        due = parse_utc(min(v['rated_at'] for v in votes)) + window
        conn.execute('INSERT INTO v1_crowd_expiries VALUES (?,?,?)', (eid, sid, format_utc(due)))
    return counts


def maintain(conn, now=None):
    now = now or utc_now()
    stamp = format_utc(now)
    conn.execute(
        """
        UPDATE v1_check_ins SET departed_at=min(?,(SELECT ends_at FROM v1_events
        WHERE event_id=v1_check_ins.event_id)), departure_method='event_ended'
        WHERE departed_at IS NULL AND event_id IN
        (SELECT event_id FROM v1_events WHERE ends_at<=? OR is_active=0)
    """,
        (stamp, stamp),
    )
    for row in conn.execute('SELECT * FROM v1_crowd_expiries WHERE due<=?', (stamp,)).fetchall():
        event = conn.execute(
            'SELECT * FROM v1_events WHERE event_id=?', (row['event_id'],)
        ).fetchone()
        reconcile(conn, event, row['shelter_id'], now)

    for row in conn.execute(
        """
        SELECT event_id,shelter_id FROM v1_event_shelters WHERE crowd_override_action!='auto'
        AND julianday(crowd_override_expires_at) <= julianday(?)
    """,
        (stamp,),
    ).fetchall():
        eid, sid = row['event_id'], row['shelter_id']
        revision = update_shelter_crowd_state(conn, eid, sid, crowd_override_action='auto')
        invalidate_crowded_routes(conn, shelter_row(conn, eid, sid), revision, now)


def owned(conn, cid, uid):
    row = conn.execute(
        'SELECT * FROM v1_check_ins WHERE check_in_id=? AND user_id=?', (cid, uid)
    ).fetchone()
    if row is None:
        raise ApiV1Error(404, 'NOT_FOUND', '查無此報到紀錄。')
    return row


def public_visit(row):
    data = dict(row)
    del data['user_id'], data['rated_at'], data['rating_order']
    data['status'] = 'departed' if data['departed_at'] else 'present'
    return data
