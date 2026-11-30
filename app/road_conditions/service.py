"""Road reports, effective routing state and transactional road-change notifications."""

import hashlib
import json
import math
import time
from base64 import b64decode, urlsafe_b64encode
from contextlib import closing, contextmanager
from dataclasses import dataclass
from threading import Lock
from uuid import UUID, uuid4

from .integration import publish_road_change
from .matching import MATCH_RADIUS_M
from .models import RoadError, utc_iso
from .store import apply_review, collect_traffic, install_schema, report_json, summarize

DAY = 24 * 60 * 60
ALLOWED_TRANSITIONS = {'pending': ('confirmed', 'rejected'), 'confirmed': ('resolved',)}


@dataclass(frozen=True)
class RoutingSnapshot:
    graph_version: str
    revision: int
    blocked_edges: frozenset[str]
    edge_weights: dict[str, float]


class RoadService:
    def __init__(self, db, navigation, notifications, *, clock=time.time):
        self.db = db
        self.navigation = navigation
        self.notifications = notifications
        self.clock = clock
        self._lock = Lock()
        self._submissions = set()
        install_schema(db)

    def _active_event(self, conn, event_id, now, graph_version=None):
        event = self.navigation.event(conn, event_id)
        if event is None:
            raise RoadError(404, 'NOT_FOUND', '找不到此演練事件')
        if not event.starts_at.timestamp() <= now < event.ends_at.timestamp():
            raise RoadError(409, 'EVENT_NOT_ACTIVE', '此演練事件未進行')
        if graph_version is not None and graph_version != event.graph_version:
            raise RoadError(409, 'GRAPH_VERSION_MISMATCH', '路網版本已變更，請重新選擇路段')
        return event

    def _check_location(self, lat, lon):
        if not self.navigation.inside_taipei(lat, lon):
            raise RoadError(422, 'OUTSIDE_TAIPEI', '位置超出臺北市範圍')

    def _check_gps(self, event, edge_id, fix, now):
        if fix is None:
            return
        lat, lon = fix.location.lat, fix.location.lon
        self._check_location(lat, lon)
        if fix.accuracy_m > event.gps_max_accuracy_m or not (
            now - event.gps_max_age_seconds <= fix.observed_at.timestamp() <= now + 10
        ):
            raise RoadError(422, 'GPS_FIX_INVALID', '定位樣本過舊、時間不符或精度不足，請重新定位')
        distance, _, _ = event.segments.project(edge_id, lat, lon)
        if distance > MATCH_RADIUS_M:
            raise RoadError(422, 'GPS_EDGE_MISMATCH', '定位點距選定路段超過 60 公尺')

    @staticmethod
    def _check_edge(event, edge_id):
        if edge_id not in event.segments.graph.edges:
            raise RoadError(404, 'NOT_FOUND', '找不到此版本的 OSM 路段')

    def nearby(self, event_id, graph_version, lat, lon, limit):
        with closing(self.db.connect()) as conn:
            conn.execute('BEGIN')
            event = self._active_event(conn, event_id, self.clock(), graph_version)
        self._check_location(lat, lon)
        return {
            'graph_version': event.graph_version,
            'items': event.segments.nearby(lat, lon, limit),
        }

    @contextmanager
    def _submission(self, owner_id, key):
        identity = (owner_id, key)
        with self._lock:
            if identity in self._submissions:
                raise RoadError(409, 'REQUEST_IN_PROGRESS', '回報正在處理，請以同一識別重試')
            self._submissions.add(identity)
        try:
            yield
        finally:
            with self._lock:
                self._submissions.remove(identity)

    def submit(self, actor, key, body):
        owner_id, key = str(actor.user_id), str(key)
        fingerprint = hashlib.sha256(
            json.dumps(body.model_dump(mode='json', exclude_unset=True), sort_keys=True).encode()
        ).hexdigest()
        with self._submission(owner_id, key), self.db.transaction() as conn:
            now = self.clock()
            conn.execute('DELETE FROM road_report_replays WHERE expires_at<=?', (now,))
            replay = conn.execute(
                'SELECT * FROM road_report_replays WHERE owner_id=? AND key=?', (owner_id, key)
            ).fetchone()
            if replay:
                if replay['fingerprint'] != fingerprint:
                    raise RoadError(409, 'IDEMPOTENCY_KEY_REUSED', '同一請求識別不可用於不同回報')
                return replay['response_status'], json.loads(replay['response_json'])
            event = self._active_event(conn, body.event_id, now, body.graph_version)
            self._check_edge(event, body.edge_id)
            observed_at = body.observed_at.timestamp()
            if not now - DAY <= observed_at <= now + 60:
                raise RoadError(422, 'VALIDATION_ERROR', '回報觀測時間超出有效範圍')
            self._check_gps(event, body.edge_id, body.gps_fix, now)
            row = conn.execute(
                """SELECT * FROM road_reports
                   WHERE event_id=? AND graph_version=? AND owner_id=? AND edge_id=? AND kind=?
                     AND created_at>? AND (status='pending'
                       OR (status='confirmed' AND (expires_at IS NULL OR expires_at>?)))
                   ORDER BY created_at DESC, rowid DESC LIMIT 1""",
                (
                    str(body.event_id),
                    event.graph_version,
                    owner_id,
                    body.edge_id,
                    body.kind,
                    now - 300,
                    now,
                ),
            ).fetchone()
            status = 200
            if row is None:
                report_id = str(uuid4())
                conn.execute(
                    """INSERT INTO road_reports
                       (report_id,event_id,graph_version,owner_id,edge_id,kind,congestion_level,
                        status,observed_at,created_at,version,note)
                       VALUES (?,?,?,?,?,?,?,'pending',?,?,1,?)""",
                    (
                        report_id,
                        str(body.event_id),
                        event.graph_version,
                        owner_id,
                        body.edge_id,
                        body.kind,
                        body.congestion_level,
                        observed_at,
                        now,
                        body.note,
                    ),
                )
                row = self._find_report(conn, report_id)
                status = 201
            response = report_json(row)
            conn.execute(
                'INSERT INTO road_report_replays VALUES (?, ?, ?, ?, ?, ?)',
                (owner_id, key, fingerprint, status, json.dumps(response), now + DAY),
            )
            return status, response

    @staticmethod
    def _find_report(conn, report_id):
        return conn.execute(
            'SELECT * FROM road_reports WHERE report_id=?', (str(report_id),)
        ).fetchone()

    def report(self, actor, report_id):
        with self.db.transaction() as conn:
            row = self._find_report(conn, report_id)
            if row is None or row['owner_id'] != str(actor.user_id):
                raise RoadError(404, 'NOT_FOUND', '找不到本人的道路回報')
            event = self.navigation.event(conn, UUID(row['event_id']))
            if event is not None and row['graph_version'] == event.graph_version:
                if self.expire_due(conn, event, self.clock()):
                    row = self._find_report(conn, report_id)
            return report_json(row)

    @staticmethod
    def require_admin(actor):
        if not actor.is_admin:
            raise RoadError(403, 'FORBIDDEN', '需要管理員權限')

    def review_queue(self, actor, event_id, status, limit, cursor):
        self.require_admin(actor)
        params = [str(event_id), status]
        query = 'SELECT * FROM road_reports WHERE event_id=? AND status=?'
        if cursor:
            try:
                raw = b64decode(cursor, altchars=b'-_', validate=True)
                cursor_event, cursor_status, created, report_id = json.loads(raw)
                if (
                    cursor_event != str(event_id)
                    or cursor_status != status
                    or type(created) not in (float, int)
                    or not math.isfinite(created)
                    or str(UUID(report_id)) != report_id
                ):
                    raise ValueError
            except (ValueError, TypeError, AttributeError, OverflowError) as error:
                raise RoadError(400, 'BAD_REQUEST', '分頁游標格式錯誤') from error
            query += ' AND (created_at, report_id) < (?, ?)'
            params.extend((created, report_id))
        params.append(limit + 1)
        with self.db.transaction() as conn:
            now = self.clock()
            event = self.navigation.event(conn, event_id)
            if event is None:
                raise RoadError(404, 'NOT_FOUND', '找不到此演練事件')
            self.expire_due(conn, event, now)
            rows = conn.execute(query + ' ORDER BY created_at DESC, report_id DESC LIMIT ?', params)
            items = rows.fetchall()
        next_cursor = None
        if len(items) > limit:
            last = items[limit - 1]
            payload = [str(event_id), status, last['created_at'], last['report_id']]
            next_cursor = urlsafe_b64encode(json.dumps(payload).encode()).decode()
        return {
            'items': [report_json(row, admin=True) for row in items[:limit]],
            'next_cursor': next_cursor,
        }

    def review(self, actor, report_id, body):
        self.require_admin(actor)
        with self.db.transaction() as conn:
            now = self.clock()
            row = self._find_report(conn, report_id)
            if row is None:
                raise RoadError(404, 'NOT_FOUND', '找不到此道路回報')
            event = self._active_event(conn, UUID(row['event_id']), now, row['graph_version'])
            if self.expire_due(conn, event, now):
                row = self._find_report(conn, report_id)
            if body.expected_version != row['version']:
                problem = RoadError(409, 'VERSION_CONFLICT', '回報版本已變更，請重新讀取')
            elif body.status not in ALLOWED_TRANSITIONS.get(row['status'], ()):
                problem = RoadError(409, 'INVALID_TRANSITION', '此回報無法變更為指定狀態')
            else:
                edge_id = row['edge_id']
                before = self._traffic(conn, event, edge_id)
                expires_at = None
                if body.status == 'confirmed' and row['kind'] == 'congestion':
                    expires_at = min(now + event.congestion_ttl_seconds, event.ends_at.timestamp())
                row = apply_review(
                    conn, row, body.status, str(actor.user_id), body.reason.strip(), now, expires_at
                )
                after = self._traffic(conn, event, edge_id)
                self._publish_change(conn, event, edge_id, before.multiplier, after.multiplier)
                return report_json(row, admin=True)
        # An expired report remains expired even when the attempted review fails.
        raise problem

    @staticmethod
    def _traffic(conn, event, edge_id):
        return collect_traffic(conn, event, edge_id).get(edge_id) or summarize(event)

    def _publish_change(self, conn, event, edge_id, before, after):
        if before == after:
            return
        reason = None
        if after is None:
            reason = 'road_closed'
        elif before is not None and after > before:
            reason = 'road_congested'
        publish_road_change(
            conn, self.navigation, self.notifications, event.event_id, edge_id, reason
        )

    def expire_due(self, conn, event, now):
        """Called by road reads, routing snapshots and the host's expiry worker."""
        due = conn.execute(
            """SELECT * FROM road_reports WHERE event_id=? AND graph_version=?
               AND status='confirmed' AND kind='congestion' AND expires_at<=?""",
            (str(event.event_id), event.graph_version, now),
        ).fetchall()
        if not due:
            return 0
        active = event.starts_at.timestamp() <= now < event.ends_at.timestamp()
        edges = sorted({row['edge_id'] for row in due})
        before = (
            {edge: self._traffic(conn, event, edge).multiplier for edge in edges} if active else {}
        )
        for row in due:
            apply_review(conn, row, 'expired', None, '擁擠回報有效期限結束', now, row['expires_at'])
        for edge, previous in before.items():
            self._publish_change(
                conn, event, edge, previous, self._traffic(conn, event, edge).multiplier
            )
        return len(due)

    def routing_snapshot(self, conn, event_id, graph_version, *, now=None):
        """Use the caller's transaction so traffic and the shared revision are consistent."""
        now = self.clock() if now is None else now
        event = self._active_event(conn, event_id, now, graph_version)
        self.expire_due(conn, event, now)
        traffic = collect_traffic(conn, event)
        return RoutingSnapshot(
            event.graph_version,
            self.navigation.revision(conn, event_id),
            frozenset(edge for edge, state in traffic.items() if state.multiplier is None),
            {
                edge: state.multiplier
                for edge, state in traffic.items()
                if state.multiplier not in (None, 1)
            },
        )

    def traffic(self, event_id, graph_version, edge_id):
        with self.db.transaction() as conn:
            now = self.clock()
            event = self._active_event(conn, event_id, now, graph_version)
            self._check_edge(event, edge_id)
            self.expire_due(conn, event, now)
            traffic = self._traffic(conn, event, edge_id)
            return {
                'event_id': str(event_id),
                'graph_version': graph_version,
                'edge_id': edge_id,
                'status': traffic.status,
                'confirmed_closure_count': traffic.count_closed,
                'congestion_counts': traffic.counts,
                'effective_congestion_level': traffic.effective_level,
                'weight_multiplier': traffic.multiplier,
                'routing_revision': self.navigation.revision(conn, event_id),
                'as_of': utc_iso(now),
            }
