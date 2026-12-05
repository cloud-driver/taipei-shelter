"""End-to-end road reports through the merged v0.2 app, navigation and FCM outbox."""

import json
from contextlib import closing
from datetime import timedelta
from uuid import uuid4

import pytest
from test_v1_navigation import _seed_auth, _seed_event_and_shelters

from app.osm_graph import WalkingGraph
from app.v1.common import format_utc, utc_now
from app.v1.crowd_worker import process_pending
from app.v1.geo import TaipeiBoundary
from app.v1.routing_service import persist_planned_route

API = '/api/v1'
VERSION = 'osm-test-20261128'
ORIGIN = {'lat': 25.033, 'lon': 121.543}


def submit(client, actor, event, edge, **changes):
    return client.post(
        f'{API}/road-reports',
        headers={**actor, 'Idempotency-Key': str(uuid4())},
        json={
            'event_id': event,
            'graph_version': VERSION,
            'edge_id': edge,
            'kind': 'closure',
            'observed_at': format_utc(utc_now()),
            **changes,
        },
    )


def review(client, admin, report, *, status='confirmed', version=1):
    return client.patch(
        f'{API}/admin/road-reports/{report}',
        headers=admin,
        json={'status': status, 'expected_version': version, 'reason': '現場查核'},
    )


def confirm(client, actor, admin, event, edge, **changes):
    report = submit(client, actor, event, edge, **changes)
    assert report.status_code == 201, report.text
    report_id = report.json()['report_id']
    response = review(client, admin, report_id)
    assert response.status_code == 200, response.text
    return report_id


def route(client, actor, event, previous=None, *, origin=None):
    body = {'event_id': event, 'origin': origin or ORIGIN, 'destination_shelter_id': 's-near'}
    if previous is not None:
        body['previous_route_id'] = previous
    return client.post(
        f'{API}/routes', headers={**actor, 'Idempotency-Key': str(uuid4())}, json=body
    )


def route_edges(payload):
    return {edge for step in payload['steps'] for edge in step['edge_ids']}


def set_test_graph(client, event, nodes, links, shelter, *, directions=None):
    directions = directions or {}
    client.app.state.public_repository._graph = WalkingGraph(
        {
            'nodes': [{'id': node, 'lat': lat, 'lon': lon} for node, (lat, lon) in nodes.items()],
            'edges': [
                {
                    'id': eid,
                    'a': a,
                    'b': b,
                    'length': length,
                    'stairs': False,
                    'name': eid,
                    'foot_direction': directions.get(eid, 'no'),
                }
                for eid, a, b, length in links
            ],
        }
    )
    with client.app.state.db.transaction() as conn:
        conn.execute(
            """UPDATE v1_event_shelters SET lat=?,lon=?,entrance_json=NULL
               WHERE shelter_id='s-near' AND event_id=?""",
            (*nodes[shelter], event),
        )


def register_device(client, monkeypatch):
    monkeypatch.setattr('app.v1_api.verify_google_token', lambda _token: {'sub': 'p4-device-test'})
    monkeypatch.delenv('ANXING_FCM_PROJECT_ID', raising=False)
    device = str(uuid4())
    login = client.post(f'{API}/auth/google', json={'device_id': device, 'id_token': 'x' * 100})
    assert login.status_code == 200, login.text
    actor = {'Authorization': f'Bearer {login.json()["access_token"]}'}
    device_registration = client.put(
        f'{API}/devices/{device}',
        headers=actor,
        json={'platform': 'ios', 'push_token': 'x' * 48, 'earthquake_notifications': False},
    )
    assert device_registration.status_code == 200, device_registration.text
    return actor


def test_review_closure_updates_navigation_and_real_outbox(v1_client, monkeypatch):
    client = v1_client
    member = register_device(client, monkeypatch)
    event = _seed_event_and_shelters(client)
    _, admin = _seed_auth(client, role='admin')
    db = client.app.state.db
    result = client.get(
        f'{API}/road-segments/nearby',
        params={'event_id': event, 'graph_version': VERSION, 'lat': 25.0334, 'lon': 121.543},
        headers=member,
    )
    assert result.status_code == 200, result.text
    assert result.json()['items'][0]['edge_id'] == 'e-north'
    assert (
        client.get(
            f'{API}/road-segments/nearby',
            params={'event_id': event, 'graph_version': VERSION, 'lat': 25.012, 'lon': 121.462},
            headers=member,
        ).json()['code']
        == 'OUTSIDE_TAIPEI'
    )
    original = route(client, member, event).json()
    old_id = original['route_id']
    assert 'e-north' in route_edges(original)
    report = submit(
        client,
        member,
        event,
        'e-north',
        gps_fix={
            'location': {'lat': 25.0334, 'lon': 121.543},
            'accuracy_m': 8,
            'observed_at': format_utc(utc_now()),
        },
    )
    assert report.status_code == 201, report.text
    report_id = report.json()['report_id']
    assert review(client, member, report_id).status_code == 403
    assert review(client, admin, report_id).status_code == 200
    with closing(db.connect()) as conn:
        record = conn.execute(
            'SELECT status,reroute_reason,routing_revision FROM v1_routes WHERE route_id=?',
            (old_id,),
        ).fetchone()
        assert tuple(record) == (
            'reroute_required',
            'road_closed',
            original['routing_revision'] + 1,
        )
        jobs = conn.execute('SELECT payload FROM v1_crowd_push').fetchall()
        assert len(jobs) == 1 and json.loads(jobs[0]['payload'])['route_id'] == old_id
    delivered = []

    def send(project, token, title, body, data):
        delivered.append((token, body, data))

    process_pending(db, 'test', send, roads=client.app.state.road_conditions)
    process_pending(db, 'test', send, roads=client.app.state.road_conditions)
    assert len(delivered) == 1
    assert delivered[0][2]['reason'] == 'road_closed' and '道路封閉' in delivered[0][1]
    assert delivered[0][2]['route_id'] == old_id
    replacement = route(client, member, event, previous=old_id)
    assert replacement.status_code == 201, replacement.text
    assert 'e-north' not in route_edges(replacement.json())
    assert client.get(f'{API}/routes/{old_id}', headers=member).json()['status'] == 'superseded'
    assert review(client, admin, report_id, status='resolved', version=2).status_code == 200
    assert 'e-north' in route_edges(route(client, member, event).json())


def test_two_closed_exits_do_not_escape_by_using_distant_snap(v1_client):
    client = v1_client
    event = _seed_event_and_shelters(client)
    _, member = _seed_auth(client)
    _, admin = _seed_auth(client, role='admin')
    original = route(client, member, event).json()['route_id']
    confirm(client, member, admin, event, 'e-north')
    confirm(client, member, admin, event, 'e-east-bot')
    replacement = route(client, member, event, previous=original)
    assert replacement.status_code == 409
    assert replacement.json()['code'] == 'NO_ROUTE'
    assert '找不到可通行的替代路線' in replacement.json()['message']
    unchanged = client.get(f'{API}/routes/{original}', headers=member).json()
    assert unchanged['status'] == 'reroute_required'
    assert unchanged['reroute_reason'] == 'road_closed'


@pytest.mark.parametrize('closed_road', ['overlap', 'crossing'])
def test_closed_road_invalidates_existing_connector_and_blocks_replanning(v1_client, closed_road):
    client = v1_client
    event = _seed_event_and_shelters(client)
    _, member = _seed_auth(client)
    _, admin = _seed_auth(client, role='admin')
    if closed_road == 'overlap':
        nodes = {'a': (25.033, 121.543), 'b': (25.033, 121.544)}
        links = [('closed', 'a', 'b', 100)]
        origin = {'lat': 25.033, 'lon': 121.5436}
    else:
        nodes = {
            'a': (25.033, 121.5436),
            'b': (25.033, 121.544),
            'end': (25.033, 121.545),
            'north': (25.034, 121.5438),
            'south': (25.032, 121.5438),
        }
        # The closest match is a disconnected real node. Its only fallback would
        # cross the interior of a separate, newly closed footpath.
        links = [('closed', 'north', 'south', 222), ('open', 'b', 'end', 100)]
        origin = {'lat': 25.033, 'lon': 121.5436}
    set_test_graph(client, event, nodes, links, 'b' if closed_road == 'overlap' else 'end')
    before = route(client, member, event, origin=origin)
    assert before.status_code == 201, before.text
    original = before.json()
    assert 'closed' not in route_edges(original)
    confirm(client, member, admin, event, 'closed')
    with closing(client.app.state.db.connect()) as conn:
        row = conn.execute(
            'SELECT status,reroute_reason FROM v1_routes WHERE route_id=?',
            (original['route_id'],),
        ).fetchone()
        assert tuple(row) == ('reroute_required', 'road_closed')
    response = route(client, member, event, previous=original['route_id'], origin=origin)
    assert response.status_code == 409, response.text
    assert response.json()['code'] == 'NO_ROUTE'


def test_unrelated_closure_keeps_safe_alternative_access_node(v1_client):
    client = v1_client
    event = _seed_event_and_shelters(client)
    _, member = _seed_auth(client)
    _, admin = _seed_auth(client, role='admin')
    set_test_graph(
        client,
        event,
        {
            'a': (25.033, 121.543),
            'a2': (25.0328, 121.543),
            'b': (25.033, 121.5436),
            'c': (25.033, 121.5455),
            'd': (25.039, 121.547),
            'e': (25.040, 121.547),
        },
        [('island', 'a', 'a2', 22), ('open-way', 'b', 'c', 175), ('remote', 'd', 'e', 111)],
        'c',
    )
    initial = route(client, member, event)
    assert initial.status_code == 201, initial.text
    initial = initial.json()
    assert route_edges(initial) == {'open-way'}
    confirm(client, member, admin, event, 'remote')
    assert (
        client.get(f'{API}/routes/{initial["route_id"]}', headers=member).json()['status']
        == 'active'
    )
    replacement = route(client, member, event)
    assert replacement.status_code == 201, replacement.text
    assert replacement.json()['geometry'] == initial['geometry']
    assert route_edges(replacement.json()) == {'open-way'}


@pytest.mark.parametrize('other_bridge', [False, True])
def test_closed_bridge_cannot_be_bypassed_by_connectors(v1_client, other_bridge):
    client = v1_client
    event = _seed_event_and_shelters(client)
    _, member = _seed_auth(client)
    _, admin = _seed_auth(client, role='admin')
    nodes = {
        'west-bank': (25.033, 121.543),
        'west-bridge': (25.034, 121.543),
        'east-bridge': (25.034, 121.5439),
        'east-bank': (25.033, 121.5439),
        'shelter': (25.033, 121.5464),
        'unrelated': (25.0329, 121.5434),
    }
    links = [
        ('west', 'west-bank', 'west-bridge', 111),
        ('bridge', 'west-bridge', 'east-bridge', 90),
        ('east', 'east-bridge', 'east-bank', 111),
        ('eastpath', 'east-bank', 'shelter', 252),
    ]
    if other_bridge:
        links.append(('alternate-bridge', 'west-bank', 'east-bank', 400))
    set_test_graph(client, event, nodes, links, 'shelter')
    before = route(client, member, event)
    assert before.status_code == 201, before.text
    assert 'bridge' in route_edges(before.json())
    old_route = before.json()['route_id']
    confirm(client, member, admin, event, 'bridge')
    after = route(client, member, event, previous=old_route)
    if other_bridge:
        assert after.status_code == 201, after.text
        assert route_edges(after.json()) == {'alternate-bridge', 'eastpath'}
    else:
        assert after.status_code == 409, after.text
        assert after.json()['code'] == 'NO_ROUTE'
        assert (
            client.get(f'{API}/routes/{old_route}', headers=member).json()['status']
            == 'reroute_required'
        )


def test_city_route_is_selected_before_shorter_out_of_city_route(v1_client):
    client = v1_client
    event = _seed_event_and_shelters(client)
    _, member = _seed_auth(client)
    _, admin = _seed_auth(client, role='admin')
    set_test_graph(
        client,
        event,
        {
            'start': (25.033, 121.543),
            'outside': (25.012, 121.462),
            'inside': (25.039, 121.547),
            'shelter': (25.0478, 121.517),
        },
        [
            ('outside-out', 'start', 'outside', 9000),
            ('outside-back', 'outside', 'shelter', 7000),
            ('inside-out', 'start', 'inside', 3500),
            ('inside-back', 'inside', 'shelter', 13500),
        ],
        'shelter',
    )
    inside_only = route(client, member, event)
    assert inside_only.status_code == 201, inside_only.text
    assert route_edges(inside_only.json()) == {'inside-out', 'inside-back'}
    out_of_scope = submit(client, member, event, 'outside-out')
    assert out_of_scope.status_code == 404, out_of_scope.text
    assert out_of_scope.json()['code'] == 'NOT_FOUND'
    confirm(client, member, admin, event, 'inside-out')
    no_route = route(client, member, event, previous=inside_only.json()['route_id'])
    assert no_route.status_code == 409, no_route.text
    assert no_route.json()['code'] == 'NO_ROUTE'


def test_line_can_leave_city_with_both_endpoints_inside(tmp_path):
    geojson = {
        'type': 'Polygon',
        'coordinates': [[(0, 0), (3, 0), (3, 3), (2, 3), (2, 1), (1, 1), (1, 3), (0, 3), (0, 0)]],
    }
    path = tmp_path / 'concave-city.json'
    path.write_text(json.dumps(geojson), encoding='utf-8')
    boundary = TaipeiBoundary(path)
    assert boundary.contains(2, 0.5) and boundary.contains(2, 2.5)
    assert not boundary.covers_segment((0.5, 2), (2.5, 2))
    assert boundary.covers_segment((0.5, 0.5), (2.5, 0.5))
    assert boundary.covers_segment((1, 1), (2, 1))


@pytest.mark.parametrize('direction', ['yes', '-1'])
def test_route_access_cannot_bypass_a_one_way_footpath(v1_client, direction):
    client = v1_client
    event = _seed_event_and_shelters(client)
    _, member = _seed_auth(client)
    nodes = {
        'west-bank': (25.033, 121.543),
        'west-bridge': (25.034, 121.543),
        'east-bridge': (25.034, 121.5439),
        'east-bank': (25.033, 121.5439),
        'shelter': (25.033, 121.5464),
    }
    links = [
        ('west', 'west-bank', 'west-bridge', 111),
        ('bridge', 'west-bridge', 'east-bridge', 90),
        ('east', 'east-bridge', 'east-bank', 111),
        ('eastpath', 'east-bank', 'shelter', 252),
    ]
    set_test_graph(client, event, nodes, links, 'shelter', directions={'bridge': direction})
    response = route(client, member, event)
    if direction == 'yes':
        assert response.status_code == 201, response.text
        assert 'bridge' in route_edges(response.json())
    else:
        assert response.status_code == 409, response.text
        assert response.json()['code'] == 'NO_ROUTE'


def test_two_inferred_connectors_alone_do_not_make_a_walking_route(v1_client):
    client = v1_client
    event = _seed_event_and_shelters(client)
    uid, member = _seed_auth(client)
    with client.app.state.db.transaction() as conn:
        conn.execute(
            """UPDATE v1_event_shelters SET lat=25.033,lon=121.544,entrance_json=NULL
               WHERE event_id=? AND shelter_id='s-near'""",
            (event,),
        )
    client.app.state.public_repository._graph = WalkingGraph(
        {'nodes': [{'id': 'isolated', 'lat': 25.033, 'lon': 121.5435}], 'edges': []}
    )
    response = route(client, member, event)
    assert response.status_code == 409, response.text
    assert response.json()['code'] == 'NO_ROUTE'
    already_at_shelter = route(client, member, event, origin={'lat': 25.033, 'lon': 121.544})
    assert already_at_shelter.status_code == 201, already_at_shelter.text
    assert already_at_shelter.json()['distance_m'] == 0

    now = utc_now()
    route_id = str(uuid4())
    legacy_route = {
        'route_id': route_id,
        'event_id': event,
        'shelter_id': 's-near',
        'shelter_name': '近處國小',
        'graph_version': VERSION,
        'routing_revision': 1,
        'status': 'active',
        'reroute_reason': None,
        'check_in_id': None,
        'previous_route_id': None,
        'distance_m': 100,
        'duration_seconds': 83,
        'geometry': {
            'type': 'LineString',
            'coordinates': [
                [121.543, 25.033],
                [121.5435, 25.033],
                [121.5435, 25.033],
                [121.544, 25.033],
            ],
        },
        'steps': [],
        'edge_ids': [],
        'warnings': [],
        'attribution': 'test',
        'created_at': format_utc(now),
        'valid_until': format_utc(now + timedelta(minutes=5)),
    }
    with client.app.state.db.transaction() as conn:
        persist_planned_route(conn, legacy_route, uid)
    saved = client.get(f'{API}/routes/{route_id}', headers=member)
    assert saved.status_code == 200, saved.text
    assert saved.json()['status'] == 'expired'


def test_congestion_affects_shared_cost_and_expires_through_worker(v1_client, monkeypatch):
    client = v1_client
    event = _seed_event_and_shelters(client)
    member = register_device(client, monkeypatch)
    _, second = _seed_auth(client)
    _, admin = _seed_auth(client, role='admin')
    service = client.app.state.road_conditions
    now = utc_now().timestamp()
    monkeypatch.setattr(service, 'clock', lambda: now)
    original = route(client, member, event).json()
    confirm(client, member, admin, event, 'e-north', kind='congestion', congestion_level=4)
    confirm(client, second, admin, event, 'e-north', kind='congestion', congestion_level=5)
    traffic_url = f'{API}/road-segments/e-north/traffic'
    params = {'event_id': event, 'graph_version': VERSION}
    traffic = client.get(traffic_url, params=params, headers=member).json()
    assert traffic['weight_multiplier'] == 2.5
    assert traffic['congestion_counts']['level_4'] == traffic['congestion_counts']['level_5'] == 1
    assert (
        client.get(f'{API}/routes/{original["route_id"]}', headers=member).json()['reroute_reason']
        == 'road_congested'
    )
    assert 'e-north' not in route_edges(route(client, member, event).json())
    delivered = []
    db = client.app.state.db
    process_pending(db, 'test', lambda *args: delivered.append(args), roads=service)
    assert len(delivered) == 1 and delivered[0][-1]['reason'] == 'road_congested'
    now = (utc_now() + timedelta(minutes=31)).timestamp()
    process_pending(db, None, roads=service)
    with closing(db.connect()) as conn:
        assert (
            conn.execute("SELECT status FROM v1_road_status WHERE edge_id='e-north'").fetchone()[
                'status'
            ]
            == 'clear'
        )
        assert (
            conn.execute("SELECT COUNT(*) FROM road_reports WHERE status='expired'").fetchone()[0]
            == 2
        )
    assert 'e-north' in route_edges(route(client, member, event).json())


def test_event_and_loaded_snapshot_must_agree(v1_client):
    client = v1_client
    event = _seed_event_and_shelters(client)
    _, member = _seed_auth(client)
    stale_version = '2026-07-14T15:22:01Z'
    with client.app.state.db.transaction() as conn:
        conn.execute(
            'UPDATE v1_events SET graph_version=? WHERE event_id=?', (stale_version, event)
        )
    params = {'event_id': event, 'graph_version': stale_version, **ORIGIN}
    nearby = client.get(f'{API}/road-segments/nearby', params=params, headers=member)
    assert nearby.status_code == 409 and nearby.json()['code'] == 'GRAPH_VERSION_MISMATCH'
    response = route(client, member, event)
    assert response.status_code == 409 and response.json()['code'] == 'GRAPH_VERSION_MISMATCH'
    with client.app.state.db.transaction() as conn:
        conn.execute('UPDATE v1_events SET is_active=0 WHERE event_id=?', (event,))
    assert (
        client.get(f'{API}/road-segments/nearby', params=params, headers=member).json()['code']
        == 'EVENT_NOT_ACTIVE'
    )
