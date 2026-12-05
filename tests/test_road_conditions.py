import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI, Header
from fastapi.testclient import TestClient

from app.db import Database
from app.osm_graph import WalkingGraph
from app.road_conditions.api import make_road_router
from app.road_conditions.integration import ActiveRoute, Actor, RoadEvent
from app.road_conditions.matching import SegmentIndex
from app.road_conditions.models import RoadError, utc_iso
from app.road_conditions.service import RoadService


class FakePorts:
    def __init__(self, db, event):
        self.current = event
        self.fail_enqueue = False
        with closing(db.connect()) as conn:
            conn.executescript("""
                CREATE TABLE test_revision (value INTEGER);
                INSERT INTO test_revision VALUES (0);
                CREATE TABLE test_route (
                    route_id TEXT, owner_id TEXT, edges TEXT, state TEXT, reason TEXT
                );
                CREATE TABLE test_outbox (owner_id TEXT, data TEXT);
                CREATE TABLE test_traffic (edge_id TEXT PRIMARY KEY, status TEXT, weight REAL);
            """)

    def event(self, conn, event_id):
        return self.current if self.current.event_id == event_id else None

    def inside_taipei(self, lat, lon):
        return 25.02 <= lat <= 25.08 and 121.52 <= lon <= 121.57

    def revision(self, conn, event_id):
        return conn.execute('SELECT value FROM test_revision').fetchone()[0]

    def set_traffic(self, conn, event_id, edge_id, status, multiplier):
        conn.execute(
            'INSERT OR REPLACE INTO test_traffic VALUES (?,?,?)', (edge_id, status, multiplier)
        )
        return conn.execute('UPDATE test_revision SET value=value+1 RETURNING value').fetchone()[0]

    def active_routes(self, conn, event_id, edge_id, *, include_connectors):
        for route in conn.execute(
            "SELECT * FROM test_route WHERE state IN ('active','reroute_required')"
        ).fetchall():
            yield ActiveRoute(
                UUID(route['route_id']), UUID(route['owner_id']), json.loads(route['edges'])
            )

    def mark_reroute(self, conn, route_id, reason, revision):
        return bool(
            conn.execute(
                """UPDATE test_route SET state='reroute_required', reason=?
                   WHERE route_id=? AND (state='active' OR (reason='road_congested' AND ?='road_closed'))""",
                (reason, str(route_id), reason),
            ).rowcount
        )

    def enqueue(self, conn, user_id, data):
        if self.fail_enqueue:
            raise RuntimeError('outbox unavailable')
        conn.execute('INSERT INTO test_outbox VALUES (?,?)', (str(user_id), json.dumps(data)))


class Harness:
    def __init__(self, db, now, graph):
        self.db, self.now, self.graph = db, now, graph
        event = RoadEvent(
            uuid4(),
            'osm-test',
            now - timedelta(minutes=2),
            now + timedelta(hours=2),
            SegmentIndex(graph),
        )
        self.ports = FakePorts(db, event)
        self.service = RoadService(db, self.ports, self.ports, clock=lambda: self.now.timestamp())
        self.accounts = {
            name: Actor(uuid4(), name == 'admin') for name in ('one', 'two', 'three', 'admin')
        }
        self.query = {'event_id': str(event.event_id), 'graph_version': event.graph_version}

        def authenticate(authorization: str | None = Header(None)):
            token = (authorization or '').removeprefix('Bearer ')
            if (
                not authorization
                or not authorization.startswith('Bearer ')
                or token not in self.accounts
            ):
                raise RoadError(401, 'AUTH_REQUIRED', '請先登入')
            return self.accounts[token]

        app = FastAPI()
        app.include_router(make_road_router(self.service, authenticate))
        self.client = TestClient(app)

    @staticmethod
    def headers(user='one', key=None):
        return {'Authorization': f'Bearer {user}', 'Idempotency-Key': str(key or uuid4())}

    def submit(self, user='one', edge='osm-w1-0', key=None, **changes):
        body = {
            **self.query,
            'edge_id': edge,
            'kind': 'closure',
            'observed_at': utc_iso(self.now.timestamp()),
            **changes,
        }
        return self.client.post('/api/v1/road-reports', json=body, headers=self.headers(user, key))

    def review(self, report_id, status='confirmed', version=1, user='admin'):
        return self.client.patch(
            f'/api/v1/admin/road-reports/{report_id}',
            json={'status': status, 'expected_version': version, 'reason': '演練查核'},
            headers=self.headers(user),
        )

    def traffic(self, edge='osm-w1-0'):
        result = self.client.get(
            f'/api/v1/road-segments/{edge}/traffic', params=self.query, headers=self.headers()
        )
        assert result.status_code == 200, result.text
        return result.json()

    def confirmed(self, user='one', edge='osm-w1-0', **changes):
        result = self.submit(user, edge, **changes)
        assert result.status_code == 201, result.text
        report_id = result.json()['report_id']
        result = self.review(report_id)
        assert result.status_code == 200, result.text
        return report_id

    def add_route(self, edges, *, user='one', state='active'):
        route_id = str(uuid4())
        with self.db.transaction() as conn:
            conn.execute(
                'INSERT INTO test_route VALUES (?,?,?,?,NULL)',
                (route_id, str(self.accounts[user].user_id), json.dumps(edges), state),
            )
        return route_id

    def route_state(self, route_id):
        with closing(self.db.connect()) as conn:
            return conn.execute(
                'SELECT state FROM test_route WHERE route_id=?', (route_id,)
            ).fetchone()[0]

    def notifications(self):
        with closing(self.db.connect()) as conn:
            return [
                (row['owner_id'], json.loads(row['data']))
                for row in conn.execute('SELECT * FROM test_outbox')
            ]

    def snapshot(self):
        with closing(self.db.connect()) as conn:
            rows = conn.execute('SELECT * FROM test_traffic').fetchall()
        return SimpleNamespace(
            blocked_edges={r['edge_id'] for r in rows if r['status'] == 'closed'},
            edge_weights={r['edge_id']: r['weight'] for r in rows if r['status'] == 'congested'},
        )


@pytest.fixture
def roads(tmp_path):
    nodes = [
        {'id': 'a', 'lat': 25.04, 'lon': 121.53},
        {'id': 'b', 'lat': 25.04, 'lon': 121.531},
        {'id': 'c', 'lat': 25.04, 'lon': 121.532},
        {'id': 'd', 'lat': 25.041, 'lon': 121.531},
    ]
    edges = [
        {
            'id': edge,
            'a': start,
            'b': end,
            'length': length,
            'stairs': False,
            'name': edge,
        }
        for edge, start, end, length in (
            ('osm-w1-0', 'a', 'b', 100),
            ('osm-w1-1', 'b', 'c', 100),
            ('osm-w2-0', 'a', 'd', 140),
            ('osm-w2-1', 'd', 'c', 140),
        )
    ]
    edges[0]['geometry'] = [[121.53, 25.04], [121.5305, 25.0398], [121.531, 25.04]]
    graph = WalkingGraph({'nodes': nodes, 'edges': edges})
    return Harness(
        Database(tmp_path / 'roads.sqlite3'), datetime(2027, 1, 11, 2, 4, tzinfo=UTC), graph
    )


def test_gps_matches_polyline_and_checks_selected_edge(roads):
    params = {**roads.query, 'lat': 25.0398, 'lon': 121.5305, 'limit': 3}
    endpoint = '/api/v1/road-segments/nearby'
    result = roads.client.get(endpoint, params=params, headers=roads.headers())
    assert result.status_code == 200, result.text
    match = result.json()['items'][0]
    assert match['edge_id'] == 'osm-w1-0' and match['distance_m'] == 0
    assert match['matched_location'] == {'lat': 25.0398, 'lon': 121.5305}
    assert len(match['geometry']['coordinates']) == 3
    fix = {
        'location': match['matched_location'],
        'accuracy_m': 12,
        'observed_at': utc_iso(roads.now.timestamp()),
    }
    assert roads.submit(gps_fix=fix).status_code == 201
    assert roads.submit(edge='osm-w2-1', gps_fix=fix).json()['code'] == 'GPS_EDGE_MISMATCH'
    assert roads.submit(gps_fix={**fix, 'accuracy_m': 31}).json()['code'] == 'GPS_FIX_INVALID'
    assert (
        roads.submit(gps_fix={**fix, 'observed_at': utc_iso(roads.now.timestamp() - 61)}).json()[
            'code'
        ]
        == 'GPS_FIX_INVALID'
    )
    assert (
        roads.client.get(endpoint, params={**params, 'lat': 25.01}, headers=roads.headers()).json()[
            'code'
        ]
        == 'OUTSIDE_TAIPEI'
    )
    assert roads.client.get(endpoint, params=params).json()['code'] == 'AUTH_REQUIRED'


def test_report_and_close_edge_from_real_osm_snapshot(tmp_path):
    snapshot = Path(__file__).resolve().parents[1] / 'data/public/walking-graph.json.gz'
    graph = WalkingGraph.load(snapshot)
    roads = Harness(
        Database(tmp_path / 'real-osm.sqlite3'), datetime(2027, 1, 11, 2, 4, tzinfo=UTC), graph
    )
    origin = {'lat': 25.0422, 'lon': 121.5354}
    response = roads.client.get(
        '/api/v1/road-segments/nearby', params={**roads.query, **origin}, headers=roads.headers()
    )
    assert response.status_code == 200, response.text
    results = response.json()['items']
    assert results and all(item['edge_id'].startswith('osm-w') for item in results)
    assert all(item['distance_m'] <= 60 for item in results)
    assert [item['distance_m'] for item in results] == sorted(
        item['distance_m'] for item in results
    )
    edge_id = results[0]['edge_id']
    report_id = roads.confirmed(
        edge=edge_id,
        gps_fix={
            'location': origin,
            'accuracy_m': 15,
            'observed_at': utc_iso(roads.now.timestamp()),
        },
    )
    assert roads.snapshot().blocked_edges == {edge_id}
    assert roads.traffic(edge_id)['status'] == 'closed'
    assert roads.review(report_id, 'resolved', 2).status_code == 200
    assert not roads.snapshot().blocked_edges


def test_idempotency_and_ownership(roads):
    key = uuid4()
    first = roads.submit(key=key, note='測試用')
    assert first.status_code == 201, first.text
    report_id = first.json()['report_id']
    assert first.json()['status'] == 'pending' and 'note' not in first.json()
    assert roads.traffic()['status'] == 'clear'
    duplicate = roads.submit()
    assert duplicate.status_code == 200 and duplicate.json() == first.json()
    assert roads.review(report_id, user='one').status_code == 403
    assert roads.review(report_id).status_code == 200
    replay = roads.submit(key=key, note='測試用')
    assert replay.status_code == 201 and replay.json() == first.json()
    assert roads.submit(key=key, note='不同內容').json()['code'] == 'IDEMPOTENCY_KEY_REUSED'
    endpoint = f'/api/v1/road-reports/{report_id}'
    assert roads.client.get(endpoint, headers=roads.headers('two')).status_code == 404
    assert roads.client.get(endpoint, headers=roads.headers()).json()['status'] == 'confirmed'


def test_concurrent_replay_and_review_cannot_double_apply(roads, monkeypatch):
    entered = Event()
    release = Event()
    event_lookup = roads.ports.event

    def wait_for_retry(conn, event_id):
        entered.set()
        assert release.wait(5)
        return event_lookup(conn, event_id)

    with monkeypatch.context() as patch:
        patch.setattr(roads.ports, 'event', wait_for_retry)
        key = uuid4()
        with ThreadPoolExecutor(max_workers=2) as pool:
            original = pool.submit(roads.submit, key=key)
            try:
                assert entered.wait(5)
                duplicate = pool.submit(roads.submit, key=key).result(5)
                assert duplicate.json()['code'] == 'REQUEST_IN_PROGRESS'
            finally:
                release.set()
            first = original.result(5)
    assert first.status_code == 201
    assert roads.submit(key=key).json() == first.json()

    with ThreadPoolExecutor(max_workers=2) as pool:
        reviews = list(pool.map(roads.review, [first.json()['report_id']] * 2))
    assert sorted(review.status_code for review in reviews) == [200, 409]
    assert roads.traffic()['routing_revision'] == 1


def test_validation_and_review_queue(roads):
    assert roads.submit(graph_version='old').json()['code'] == 'GRAPH_VERSION_MISMATCH'
    assert roads.submit(kind='congestion').status_code == 422
    assert roads.submit(congestion_level=None).status_code == 422
    assert roads.submit(kind='congestion', congestion_level=True).status_code == 422
    assert roads.submit(kind='congestion', congestion_level=6).status_code == 422
    assert roads.submit(observed_at=utc_iso(roads.now.timestamp() + 61)).status_code == 422
    assert roads.submit(edge='not-on-graph').status_code == 404
    first = roads.submit(note='私人備註').json()['report_id']
    second = roads.submit('two').json()['report_id']
    endpoint = '/api/v1/admin/road-reports'
    params = {'event_id': roads.query['event_id'], 'limit': 1}
    assert roads.client.get(endpoint, params=params, headers=roads.headers()).status_code == 403
    page = roads.client.get(endpoint, params=params, headers=roads.headers('admin')).json()
    assert page['next_cursor']
    params['cursor'] = page['next_cursor']
    following = roads.client.get(endpoint, params=params, headers=roads.headers('admin')).json()
    assert {page['items'][0]['report_id'], following['items'][0]['report_id']} == {first, second}
    assert following['next_cursor'] is None
    invalid = roads.client.get(
        endpoint, params={**params, 'cursor': 'invalid'}, headers=roads.headers('admin')
    )
    assert invalid.status_code == 400
    assert roads.review(first, 'resolved').json()['code'] == 'INVALID_TRANSITION'
    rejected = roads.review(first, 'rejected').json()
    assert rejected['status'] == 'rejected' and rejected['note'] == '私人備註'
    assert roads.review(first).json()['code'] == 'VERSION_CONFLICT'
    assert roads.traffic()['routing_revision'] == 0


def test_confirmed_closure_is_hard_and_all_reports_must_be_resolved(roads):
    affected = roads.add_route(['osm-w1-0', 'osm-w1-1'])
    unaffected = roads.add_route(['osm-w2-0', 'osm-w2-1'], user='two')
    completed = roads.add_route(['osm-w1-0'], state='completed')
    first = roads.confirmed()
    second = roads.confirmed('two')
    state = roads.traffic()
    assert state['confirmed_closure_count'] == 2 and state['weight_multiplier'] is None
    assert state['routing_revision'] == 1
    assert roads.route_state(affected) == 'reroute_required'
    assert roads.route_state(unaffected) == 'active' and roads.route_state(completed) == 'completed'
    [(owner, notification)] = roads.notifications()
    assert owner == str(roads.accounts['one'].user_id)
    assert notification['route_id'] == affected and notification['reason'] == 'road_closed'
    assert notification['type'] == 'route_changed' and notification['routing_revision'] == '1'
    assert all(isinstance(value, str) for value in notification.values())
    assert roads.snapshot().blocked_edges == {'osm-w1-0'}
    assert roads.review(first, 'resolved', 2).status_code == 200
    assert roads.traffic()['confirmed_closure_count'] == 1
    assert roads.review(second, 'resolved', 2).status_code == 200
    assert roads.traffic()['routing_revision'] == 2 and not roads.snapshot().blocked_edges
    assert roads.route_state(affected) == 'reroute_required' and len(roads.notifications()) == 1


def test_congestion_counts_distinct_accounts_and_uses_latest_valid_vote(roads):
    roads.confirmed(kind='congestion', congestion_level=4)
    roads.now += timedelta(minutes=6)
    roads.confirmed(kind='congestion', congestion_level=5)
    route_id = roads.add_route(['osm-w1-0'])
    assert roads.traffic()['congestion_counts']['level_5'] == 1
    assert roads.traffic()['congestion_counts']['level_4'] == 0
    assert roads.traffic()['weight_multiplier'] == 1
    roads.confirmed('two', kind='congestion', congestion_level=4)
    assert roads.snapshot().edge_weights == {'osm-w1-0': 2.5}
    for level in (1, 2, 3):
        roads.now += timedelta(minutes=6)
        roads.confirmed('three', kind='congestion', congestion_level=level)
        assert roads.traffic()['congestion_counts'][f'level_{level}'] == 1
    assert roads.route_state(route_id) == 'reroute_required'
    assert [item['reason'] for _, item in roads.notifications()] == ['road_congested']
    closure = roads.confirmed()
    assert roads.snapshot().blocked_edges == {'osm-w1-0'}
    assert not roads.snapshot().edge_weights
    assert roads.review(closure, 'resolved', 2).status_code == 200
    assert roads.snapshot().edge_weights == {'osm-w1-0': 2.5}


def test_level_four_weight_and_expiry_restore_original_cost(roads):
    first = roads.confirmed(kind='congestion', congestion_level=4)
    roads.now += timedelta(minutes=5)
    roads.confirmed('two', kind='congestion', congestion_level=4)
    assert roads.snapshot().edge_weights == {'osm-w1-0': 2.0}
    roads.now += timedelta(minutes=25)
    assert roads.review(first, 'resolved', 2).json()['code'] == 'VERSION_CONFLICT'
    assert roads.traffic()['weight_multiplier'] == 1
    assert roads.traffic()['routing_revision'] == 2
    with closing(roads.db.connect()) as conn:
        row = conn.execute(
            "SELECT version, reviewer_id FROM road_report_audit WHERE report_id=? AND to_status='expired'",
            (first,),
        ).fetchone()
        assert tuple(row) == (3, None)


def test_weighted_route_and_no_route_preserve_existing_state(roads):
    def solve():
        snapshot = roads.snapshot()
        costs, distances, previous = roads.graph.weighted_dijkstra(
            'a',
            blocked=snapshot.blocked_edges,
            edge_weights=snapshot.edge_weights,
            targets={'c'},
            base_speed_mps=1,
        )
        return (
            (roads.graph.path('a', 'c', previous)[1], distances['c'], costs['c'])
            if 'c' in costs
            else None
        )

    assert solve() == (['osm-w1-0', 'osm-w1-1'], 200, 200)
    active_route = roads.add_route(solve()[0])
    for user in ('one', 'two'):
        roads.confirmed(user, kind='congestion', congestion_level=4)
    assert solve() == (['osm-w2-0', 'osm-w2-1'], 280, 280)
    roads.confirmed(edge='osm-w2-0')
    assert solve() == (['osm-w1-0', 'osm-w1-1'], 200, 300)
    roads.confirmed(edge='osm-w1-0')
    assert solve() is None
    assert roads.route_state(active_route) == 'reroute_required'


def test_confirmation_rolls_back_route_change_and_revision_if_enqueue_fails(roads):
    route = roads.add_route(['osm-w1-0'])
    report = roads.submit().json()['report_id']
    roads.ports.fail_enqueue = True
    with pytest.raises(RuntimeError, match='outbox unavailable'):
        roads.review(report)
    assert roads.traffic()['routing_revision'] == 0 and roads.route_state(route) == 'active'
    assert roads.notifications() == []
    roads.ports.fail_enqueue = False
    assert roads.review(report).status_code == 200
    assert (
        roads.traffic()['routing_revision'] == 1 and roads.route_state(route) == 'reroute_required'
    )


def test_event_end_caps_congestion_ttl_and_rejects_new_activity(roads):
    roads.ports.current = replace(roads.ports.current, ends_at=roads.now + timedelta(seconds=10))
    report = roads.confirmed(kind='congestion', congestion_level=4)
    endpoint = f'/api/v1/road-reports/{report}'
    response = roads.client.get(endpoint, headers=roads.headers())
    assert response.json()['expires_at'] == utc_iso(roads.now.timestamp() + 10)
    roads.now += timedelta(seconds=10)
    assert roads.submit().json()['code'] == 'EVENT_NOT_ACTIVE'
    assert roads.client.get(endpoint, headers=roads.headers()).json()['status'] == 'expired'
