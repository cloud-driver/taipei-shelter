"""Tests for ANXING v0.2 Part 2: events, shelters, Taipei boundary, and unified routing."""

import gzip
import json
import uuid
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.v1.common import format_utc, utc_now
from app.v1.db import (
    DEFAULT_POLICY,
    bump_event_revision,
    seed_drill_event_from_catalog,
    set_road_status,
    update_shelter_crowd_state,
)
from app.v1.deps import create_v1_session, create_v1_user
from app.v1.geo import is_in_taipei


def _edge(eid, a, b, length, name='測試路', stairs=False, coords=None):
    return {
        'id': eid,
        'a': a,
        'b': b,
        'length': length,
        'stairs': stairs,
        'slope': None,
        'width': None,
        'surface_ok': None,
        'name': name,
        'geometry': coords,
    }


def _v1_public_fixture(directory):
    """Create a small Taipei OSM graph around Daan (25.033, 121.543) for deterministic tests."""
    # Grid nodes inside Taipei (Daan District):
    # n0 (25.0330, 121.5430) --100m North--> n1 (25.0339, 121.5430) --100m East--> n2 (25.0339, 121.5440)
    # n0 --120m East--> n3 (25.0330, 121.5442) --100m North--> n4 (25.0339, 121.5442)
    # n2 --20m East--> n4 (so n0->n1->n2->n4 = 220m, n0->n3->n4 = 220m, etc.)
    nodes = [
        {'id': 'n0', 'lat': 25.0330, 'lon': 121.5430},
        {'id': 'n1', 'lat': 25.0339, 'lon': 121.5430},
        {'id': 'n2', 'lat': 25.0339, 'lon': 121.5440},
        {'id': 'n3', 'lat': 25.0330, 'lon': 121.5442},
        {'id': 'n4', 'lat': 25.0339, 'lon': 121.5442},
    ]
    edges = [
        _edge('e-north', 'n0', 'n1', 100.0, name='復興南路一段', stairs=False),
        _edge('e-east-top', 'n1', 'n2', 100.0, name='信義路三段', stairs=True),
        _edge('e-east-bot', 'n0', 'n3', 140.0, name='和平東路二段', stairs=False),
        _edge('e-north-right', 'n3', 'n4', 120.0, name='建國南路二段', stairs=False),
        _edge('e-link', 'n2', 'n4', 30.0, name='信義路三段', stairs=False),
    ]
    graph = {
        'nodes': nodes,
        'edges': edges,
        'timestamp': '2026-07-15T15:22:01Z',
        'attribution': '© OpenStreetMap contributors',
    }
    directory.mkdir(parents=True, exist_ok=True)
    (directory / 'catalog.json').write_text('[]', encoding='utf-8')
    (directory / 'sources.json').write_text(
        json.dumps({'version': 'test-v1', 'snapshot_at': '2026-11-28', 'sources': {}}),
        encoding='utf-8',
    )
    (directory / 'shelters.csv').write_text('id,name\n', encoding='utf-8')
    with gzip.open(directory / 'walking-graph.json.gz', 'wt', encoding='utf-8') as f:
        json.dump(graph, f)


@pytest.fixture
def v1_client(tmp_path):
    pub_dir = tmp_path / 'public'
    _v1_public_fixture(pub_dir)
    app = create_app(
        tmp_path / 'v1.sqlite3', 'test-admin-token-at-least-32-chars', public_data_dir=pub_dir
    )
    with TestClient(app) as client:
        yield client


def _seed_auth(client, *, role='member', status='active'):
    db = client.app.state.db
    with db.transaction() as conn:
        uid = create_v1_user(conn, role=role, status=status)
        sess = create_v1_session(conn, uid)
    return uid, {'Authorization': f'Bearer {sess["access_token"]}'}


def _seed_event_and_shelters(client, *, starts_delta_min=-10, ends_delta_min=120):
    db = client.app.state.db
    now = utc_now()
    event_id = str(uuid.uuid4())
    starts = format_utc(now + timedelta(minutes=starts_delta_min))
    ends = format_utc(now + timedelta(minutes=ends_delta_min))
    now_str = format_utc(now)
    with db.transaction() as conn:
        conn.execute(
            'INSERT INTO v1_events VALUES (?,?,?,?,?,?,?,?,?,1)',
            (
                event_id,
                'drill',
                '臺北市測試演練',
                starts,
                ends,
                'osm-test-20261128',
                'catalog-test-20261128',
                1,
                json.dumps(DEFAULT_POLICY),
            ),
        )
        shelters = [
            ('s-near', '近處國小', '大安區', 25.0339, 121.5440, 'open', 'drill', 'unknown'),
            ('s-far', '遠處國中', '大安區', 25.0339, 121.5442, 'open', 'drill', 'unknown'),
            ('s-paused', '擁擠高中', '信義區', 25.0330, 121.5442, 'open', 'drill', 'paused'),
            ('s-closed', '關閉中心', '中正區', 25.0330, 121.5430, 'closed', 'drill', 'unknown'),
            ('s-unmapped', '缺座標中心', '文山區', None, None, 'open', 'catalog', 'unknown'),
        ]
        for sid, name, district, lat, lon, op_status, src, crowd in shelters:
            entrance = (
                json.dumps(
                    {
                        'location': {'lat': lat, 'lon': lon},
                        'stairs': 'unknown',
                        'verification': 'map_reference',
                        'source': '測試入口',
                        'verified_at': None,
                    },
                    ensure_ascii=False,
                )
                if lat is not None
                else None
            )
            conn.execute(
                'INSERT INTO v1_event_shelters VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (
                    event_id,
                    sid,
                    name,
                    district,
                    lat,
                    lon,
                    op_status,
                    src,
                    crowd,
                    'auto',
                    None,
                    'unknown',
                    entrance,
                    now_str,
                ),
            )
    return event_id


def test_taipei_boundary():
    assert is_in_taipei(25.0478, 121.5170) is True  # Taipei Main Station
    assert is_in_taipei(25.0330, 121.5430) is True  # Daan
    assert is_in_taipei(25.0120, 121.4620) is False  # Banqiao (New Taipei)
    assert is_in_taipei(25.0615, 121.4860) is False  # Sanchong (New Taipei)
    assert is_in_taipei(25.1276, 121.7392) is False  # Keelung


def test_v1_health_and_auth_guards(v1_client):
    h = v1_client.get('/api/v1/health')
    assert h.status_code == 200
    assert h.json() == {'status': 'ready', 'api_version': '0.2.0'}

    no_auth = v1_client.get('/api/v1/events/active')
    assert no_auth.status_code == 401
    assert no_auth.json()['code'] == 'AUTH_REQUIRED'

    _, disabled_headers = _seed_auth(v1_client, status='disabled')
    dis = v1_client.get('/api/v1/events/active', headers=disabled_headers)
    assert dis.status_code == 403
    assert dis.json()['code'] == 'ACCOUNT_DISABLED'


def test_events_active_and_shelters_pagination(v1_client):
    _, headers = _seed_auth(v1_client)
    assert (
        v1_client.get('/api/v1/events/active', headers=headers).json()['code'] == 'NO_ACTIVE_EVENT'
    )

    event_id = _seed_event_and_shelters(v1_client)
    ev = v1_client.get('/api/v1/events/active', headers=headers)
    assert ev.status_code == 200
    assert ev.json()['event_id'] == event_id
    assert ev.json()['starts_at'].endswith('Z')

    page1 = v1_client.get(f'/api/v1/shelters?event_id={event_id}&limit=2', headers=headers)
    assert page1.status_code == 200
    body1 = page1.json()
    assert len(body1['items']) == 2 and body1['next_cursor'] is not None

    page2 = v1_client.get(
        f'/api/v1/shelters?event_id={event_id}&limit=2&cursor={body1["next_cursor"]}',
        headers=headers,
    )
    assert page2.status_code == 200 and len(page2.json()['items']) == 2

    daan = v1_client.get(f'/api/v1/shelters?event_id={event_id}&district=大安區', headers=headers)
    assert daan.status_code == 200
    assert {s['shelter_id'] for s in daan.json()['items']} == {'s-near', 's-far'}

    bad_cursor = v1_client.get(
        f'/api/v1/shelters?event_id={event_id}&cursor=not-valid-base64', headers=headers
    )
    assert bad_cursor.status_code == 400 and bad_cursor.json()['code'] == 'BAD_REQUEST'


def test_create_route_unified_stairs_turns_and_idempotency(v1_client):
    _, headers = _seed_auth(v1_client)
    event_id = _seed_event_and_shelters(v1_client)
    idem = str(uuid.uuid4())
    req_body = {'event_id': event_id, 'origin': {'lat': 25.0330, 'lon': 121.5430}}

    r1 = v1_client.post(
        '/api/v1/routes',
        json=req_body,
        headers={**headers, 'Idempotency-Key': idem},
    )
    assert r1.status_code == 201, r1.text
    route = r1.json()
    # Unified mode picks nearest open shelter (s-near via e-north -> e-east-top, 200m, includes stairs)
    assert route['shelter_id'] == 's-near'
    assert route['distance_m'] == 200.0
    assert route['steps'][0]['maneuver'] == 'depart'
    assert route['steps'][1]['maneuver'] == 'turn_right'
    assert route['steps'][1]['has_stairs'] is True
    assert any('樓梯' in w for w in route['warnings'])

    # Idempotent replay with same key & body returns same route_id
    r2 = v1_client.post(
        '/api/v1/routes',
        json=req_body,
        headers={**headers, 'Idempotency-Key': idem},
    )
    assert r2.status_code == 201
    assert r2.json()['route_id'] == route['route_id']

    # Same key with different body returns 409 IDEMPOTENCY_KEY_REUSED
    r3 = v1_client.post(
        '/api/v1/routes',
        json={'event_id': event_id, 'origin': {'lat': 25.0339, 'lon': 121.5442}},
        headers={**headers, 'Idempotency-Key': idem},
    )
    assert r3.status_code == 409 and r3.json()['code'] == 'IDEMPOTENCY_KEY_REUSED'


def test_outside_taipei_and_unavailable_destination(v1_client):
    _, headers = _seed_auth(v1_client)
    event_id = _seed_event_and_shelters(v1_client)

    outside = v1_client.post(
        '/api/v1/routes',
        json={'event_id': event_id, 'origin': {'lat': 25.0120, 'lon': 121.4620}},
        headers={**headers, 'Idempotency-Key': str(uuid.uuid4())},
    )
    assert outside.status_code == 422 and outside.json()['code'] == 'OUTSIDE_TAIPEI'

    paused = v1_client.post(
        '/api/v1/routes',
        json={
            'event_id': event_id,
            'origin': {'lat': 25.0330, 'lon': 121.5430},
            'destination_shelter_id': 's-paused',
        },
        headers={**headers, 'Idempotency-Key': str(uuid.uuid4())},
    )
    assert paused.status_code == 409
    assert paused.json()['code'] == 'DESTINATION_UNAVAILABLE'
    assert paused.json()['details']['reason'] == 'crowd_paused'


def test_congestion_weights_closure_and_reroute_lifecycle(v1_client):
    _, headers = _seed_auth(v1_client)
    event_id = _seed_event_and_shelters(v1_client)
    db = v1_client.app.state.db

    # Congestion on e-north (2.5x): n0->n1->n2->n4 costs (100*2.5 + 100 + 30)/1.2 = 316.7s,
    # whereas n0->n3->n4 costs (140 + 120)/1.2 = 216.7s (actual distance 260m).
    # For s-near (n2): n0->n3->n4->n2 costs (140+120+30)/1.2 = 241.7s < 291.7s via e-north!
    with db.transaction() as conn:
        now_str = format_utc(utc_now())
        conn.execute(
            'INSERT INTO v1_road_status VALUES (?,?,?,?,?)',
            (event_id, 'e-north', 'congested', 2.5, now_str),
        )
        bump_event_revision(conn, event_id)

    r_detour = v1_client.post(
        '/api/v1/routes',
        json={
            'event_id': event_id,
            'origin': {'lat': 25.0330, 'lon': 121.5430},
            'destination_shelter_id': 's-near',
        },
        headers={**headers, 'Idempotency-Key': str(uuid.uuid4())},
    )
    assert r_detour.status_code == 201
    detour = r_detour.json()
    # Physical distance must NOT be multiplied by 2.5; actual path n0->n3->n4->n2 is 290m
    assert detour['distance_m'] == 290.0
    assert detour['duration_seconds'] == round(290.0 / 1.2)

    # Now close e-north-right -> route passes through e-north-right, so GET /routes/{id} flags reroute_required
    with db.transaction() as conn:
        conn.execute(
            'INSERT INTO v1_road_status VALUES (?,?,?,?,?)',
            (event_id, 'e-north-right', 'closed', None, format_utc(utc_now())),
        )
        bump_event_revision(conn, event_id)

    poll = v1_client.get(f'/api/v1/routes/{detour["route_id"]}', headers=headers)
    assert poll.status_code == 200
    assert poll.json()['status'] == 'reroute_required'
    assert poll.json()['reroute_reason'] == 'road_closed'
    assert poll.json()['geometry'] == detour['geometry']

    # Even if e-north-right is later cleared, status stays reroute_required until recalculated
    with db.transaction() as conn:
        conn.execute(
            "UPDATE v1_road_status SET status='clear', weight_multiplier=1.0 WHERE event_id=? AND edge_id='e-north-right'",
            (event_id,),
        )
        bump_event_revision(conn, event_id)

    poll_after_clear = v1_client.get(f'/api/v1/routes/{detour["route_id"]}', headers=headers)
    assert poll_after_clear.json()['status'] == 'reroute_required'

    # Recalculate using previous_route_id -> new route active, old route superseded
    r_new = v1_client.post(
        '/api/v1/routes',
        json={
            'event_id': event_id,
            'origin': {'lat': 25.0330, 'lon': 121.5430},
            'previous_route_id': detour['route_id'],
        },
        headers={**headers, 'Idempotency-Key': str(uuid.uuid4())},
    )
    assert r_new.status_code == 201
    old_checked = v1_client.get(f'/api/v1/routes/{detour["route_id"]}', headers=headers)
    assert old_checked.json()['status'] == 'superseded'

    # Attempting to recalculate an already superseded route returns 409 ROUTE_NOT_ACTIVE
    r_dup = v1_client.post(
        '/api/v1/routes',
        json={
            'event_id': event_id,
            'origin': {'lat': 25.0330, 'lon': 121.5430},
            'previous_route_id': detour['route_id'],
        },
        headers={**headers, 'Idempotency-Key': str(uuid.uuid4())},
    )
    assert r_dup.status_code == 409 and r_dup.json()['code'] == 'ROUTE_NOT_ACTIVE'


def test_seed_drill_event_and_shared_hooks(v1_client):
    _, headers = _seed_auth(v1_client)
    db = v1_client.app.state.db
    catalog = [
        {
            'id': 'SA001',
            'name': '大安國小',
            'district': '大安區',
            'lat': 25.0339,
            'lon': 121.5440,
            'earthquake': True,
            'status': 'unknown',
            'entrance_verified': False,
            'accessible_facility': None,
            'coordinate_method': 'nfa',
        },
        {
            'id': 'air-1',
            'name': '防空設施',
            'district': '大安區',
            'lat': 25.0330,
            'lon': 121.5430,
            'earthquake': False,
            'status': 'unknown',
        },
    ]
    with db.transaction() as conn:
        event_id = seed_drill_event_from_catalog(conn, catalog, 'osm-v1', 'cat-v1')
        rev1 = update_shelter_crowd_state(conn, event_id, 'SA001', crowd_status='paused')
        assert rev1 == 2
        rev2 = set_road_status(conn, event_id, 'e-north', status='congested', congestion_level=4)
        assert rev2 == 3

    shelters = v1_client.get(f'/api/v1/shelters?event_id={event_id}', headers=headers).json()
    assert len(shelters['items']) == 1
    assert shelters['items'][0]['shelter_id'] == 'SA001'
    assert shelters['items'][0]['navigation_enabled'] is False
    assert shelters['items'][0]['navigation_disabled_reason'] == 'crowd_paused'
