"""Acceptance tests for P0, P1 (#2, #3, #4), and TODO checklist items."""

import gzip
import hashlib
import json
import time
import uuid
from datetime import UTC, datetime

from fastapi.testclient import TestClient

from app.main import create_app
from app.v1.db import seed_drill_event_from_catalog


def _seed_public_fixture(pub_dir):
    pub_dir.mkdir(parents=True, exist_ok=True)
    nodes = [
        {'id': 'n_isolated', 'lat': 25.04002, 'lon': 121.56000},
        {'id': 'n1', 'lat': 25.04010, 'lon': 121.56000},
        {'id': 'n2', 'lat': 25.04050, 'lon': 121.56000},
        {'id': 'n3', 'lat': 25.04100, 'lon': 121.56000},
        {'id': 'n4', 'lat': 25.04050, 'lon': 121.56120},
    ]
    edges = [
        {
            'id': 'e1',
            'a': 'n1',
            'b': 'n2',
            'length': 45.0,
            'stairs': False,
            'slope': None,
            'width': None,
            'surface_ok': None,
            'name': 'Xinyi Rd Sec 1',
            'geometry': [[121.56, 25.0401], [121.56, 25.0405]],
        },
        {
            'id': 'e2',
            'a': 'n2',
            'b': 'n3',
            'length': 55.0,
            'stairs': False,
            'slope': None,
            'width': None,
            'surface_ok': None,
            'name': 'Xinyi Rd Sec 2',
            'geometry': [[121.56, 25.0405], [121.56, 25.0410]],
        },
        {
            'id': 'e3',
            'a': 'n1',
            'b': 'n4',
            'length': 130.0,
            'stairs': False,
            'slope': None,
            'width': None,
            'surface_ok': None,
            'name': 'Songren Rd',
            'geometry': [[121.56, 25.0401], [121.5612, 25.0405]],
        },
        {
            'id': 'e4',
            'a': 'n4',
            'b': 'n3',
            'length': 130.0,
            'stairs': False,
            'slope': None,
            'width': None,
            'surface_ok': None,
            'name': 'Songzhi Rd',
            'geometry': [[121.5612, 25.0405], [121.56, 25.0410]],
        },
    ]
    graph = {
        'nodes': nodes,
        'edges': edges,
        'timestamp': '2026-12-01T00:00:00Z',
        'attribution': 'OpenStreetMap contributors',
    }
    (pub_dir / 'catalog.json').write_text('[]', encoding='utf-8')
    (pub_dir / 'sources.json').write_text(
        json.dumps({'version': 'test-v1', 'snapshot_at': '2026-12-01', 'sources': {}}),
        encoding='utf-8',
    )
    (pub_dir / 'shelters.csv').write_text('id,name\n', encoding='utf-8')
    with gzip.open(pub_dir / 'walking-graph.json.gz', 'wt', encoding='utf-8') as f:
        json.dump(graph, f)


def test_health_returns_503_without_routing_graph(tmp_path):
    empty_pub = tmp_path / 'empty_pub'
    empty_pub.mkdir()
    app = create_app(
        tmp_path / 'no_graph.sqlite3',
        'test-admin-token-at-least-32-chars',
        public_data_dir=empty_pub,
    )
    with TestClient(app) as client:
        res = client.get('/api/v1/health')
        assert res.status_code == 503
        assert res.json()['code'] == 'SERVICE_UNAVAILABLE'


def test_app_session_user_sync_and_routing_acceptance(tmp_path):
    pub_dir = tmp_path / 'pub'
    _seed_public_fixture(pub_dir)
    app = create_app(
        tmp_path / 'acc.sqlite3',
        'test-admin-token-at-least-32-chars',
        public_data_dir=pub_dir,
    )

    with app.state.db.transaction() as conn:
        event_id = seed_drill_event_from_catalog(
            conn,
            [
                {
                    'id': 'S-ACC-1',
                    'name': 'Xinyi Elementary Shelter',
                    'district': '\u4fe1\u7fa9\u5340',
                    'lat': 25.04180,
                    'lon': 121.56000,
                    'earthquake': True,
                    'status': 'open',
                    'accessible_facility': True,
                }
            ],
            graph_version='test-v1',
            catalog_version='cat-v1',
        )

    # P1 #3: accessible_facility=True -> entrance_step_free stays unknown
    with app.state.db.connect() as conn:
        row = conn.execute(
            "SELECT entrance_step_free FROM v1_event_shelters WHERE shelter_id='S-ACC-1'"
        ).fetchone()
        assert row is not None
        assert row['entrance_step_free'] == 'unknown'

    # P0: user authenticated via app_users / app_sessions can create and query routes
    token = 'test-app-access-token-xyz'
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    now_ts = time.time()
    with app.state.db.transaction() as conn:
        conn.execute(
            'INSERT INTO app_users VALUES (?,?,?,?,?,?,?,?)',
            ('app-u1', 'sub-app-u1', 'u1@example.com', 'member', 'active', 1, now_ts, now_ts),
        )
        conn.execute(
            'INSERT INTO app_sessions VALUES (?,?,?,?,?,?,?,?,?)',
            (
                'sess-1',
                'app-u1',
                'dev-1',
                token_hash,
                'ref-hash',
                now_ts + 900,
                now_ts + 86400,
                None,
                now_ts,
            ),
        )

    auth_headers = {'Authorization': f'Bearer {token}'}
    with TestClient(app) as client:
        assert client.get('/api/v1/health').status_code == 200

        # P1 #2: connector distances (~50m origin + 100m network + ~89m dest = ~239m) & warning
        r = client.post(
            '/api/v1/routes',
            headers={**auth_headers, 'Idempotency-Key': str(uuid.uuid4())},
            json={'event_id': event_id, 'origin': {'lat': 25.03965, 'lon': 121.56000}},
        )
        assert r.status_code == 201, r.text
        data = r.json()
        assert 230.0 <= data['distance_m'] <= 245.0
        assert data['duration_seconds'] >= round(data['distance_m'] / 1.2)
        assert any('\u63a5\u99c1' in w for w in data['warnings'])

        get_r = client.get(f'/api/v1/routes/{data["route_id"]}', headers=auth_headers)
        assert get_r.status_code == 200
        assert get_r.json()['status'] == 'active'

        # Outside Taipei returns 422 OUTSIDE_TAIPEI
        out_res = client.post(
            '/api/v1/routes',
            headers={**auth_headers, 'Idempotency-Key': str(uuid.uuid4())},
            json={'event_id': event_id, 'origin': {'lat': 24.9500, 'lon': 121.5000}},
        )
        assert out_res.status_code == 422
        assert out_res.json()['code'] == 'OUTSIDE_TAIPEI'

        # P1 #4: route planned under existing congestion stays active on immediate poll
        with app.state.db.transaction() as conn:
            conn.execute(
                'INSERT INTO v1_road_status VALUES (?,?,?,?,?)',
                (event_id, 'e1', 'congested', 2.0, datetime.now(UTC).isoformat()),
            )
            conn.execute(
                'INSERT INTO v1_road_status VALUES (?,?,?,?,?)',
                (event_id, 'e3', 'congested', 2.5, datetime.now(UTC).isoformat()),
            )

        cong_r = client.post(
            '/api/v1/routes',
            headers={**auth_headers, 'Idempotency-Key': str(uuid.uuid4())},
            json={'event_id': event_id, 'origin': {'lat': 25.03965, 'lon': 121.56000}},
        )
        assert cong_r.status_code == 201
        cong_id = cong_r.json()['route_id']

        immediate_poll = client.get(f'/api/v1/routes/{cong_id}', headers=auth_headers)
        assert immediate_poll.status_code == 200
        assert immediate_poll.json()['status'] == 'active'
        assert immediate_poll.json()['reroute_reason'] is None

        # Worsened congestion after creation triggers reroute_required
        with app.state.db.transaction() as conn:
            conn.execute(
                "UPDATE v1_road_status SET weight_multiplier=2.5 WHERE event_id=? AND edge_id='e1'",
                (event_id,),
            )
            conn.execute(
                'INSERT OR REPLACE INTO v1_road_status VALUES (?,?,?,?,?)',
                (event_id, 'e2', 'congested', 2.5, datetime.now(UTC).isoformat()),
            )

        worsened_poll = client.get(f'/api/v1/routes/{cong_id}', headers=auth_headers)
        assert worsened_poll.status_code == 200
        assert worsened_poll.json()['status'] == 'reroute_required'
        assert worsened_poll.json()['reroute_reason'] == 'road_congested'
