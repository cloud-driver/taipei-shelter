"""P3 API and durable FCM delivery through the real navigation and login endpoints."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from test_v1_navigation import _seed_auth, _seed_event_and_shelters, _v1_public_fixture

from app.main import create_app
from app.v1.common import format_utc, utc_now
from app.v1.crowd_worker import process_pending

API = '/api/v1'


def test_admin_override_and_recovery(v1_client, monkeypatch):
    c = v1_client
    event = _seed_event_and_shelters(c)
    uid, admin = _seed_auth(c, role='admin')
    _, member = _seed_auth(c)
    rid = route(c, event, member)['route_id']
    ep = API + '/admin/shelters/s-near/crowd-override'
    now = utc_now()
    until = format_utc(now + timedelta(seconds=60))
    body = dict(event_id=event, action='force_pause', expires_at=until, reason='演練查核')
    assert c.patch(ep, json=body, headers=member).status_code == 403
    for bad in [
        dict(expires_at=None),
        dict(action='auto'),
        dict(expires_at=format_utc(now)),
        dict(expires_at=format_utc(now + timedelta(days=3))),
        dict(reason='   '),
    ]:
        assert c.patch(ep, json={**body, **bad}, headers=admin).status_code == 422
    result = c.patch(ep, json=body, headers=admin)
    assert result.status_code == 200, result.text
    assert result.json()['shelter']['navigation_disabled_reason'] == 'crowd_paused'
    assert (
        c.get(API + '/routes/' + rid, headers=member).json()['reroute_reason'] == 'shelter_crowded'
    )
    assert route(c, event, member, None, rid)['shelter_id'] != 's-near'
    with c.app.state.db.transaction() as conn:
        audit = conn.execute('SELECT * FROM v1_crowd_override_log').fetchall()
        assert (
            len(audit) == 1 and audit[0]['actor_id'] == uid and audit[0]['reason'] == body['reason']
        )
    monkeypatch.setattr('app.v1.presence_api.utc_now', lambda: now + timedelta(seconds=61))
    stats = c.get(
        API + '/shelters/s-near/occupancy', params={'event_id': event}, headers=member
    ).json()
    assert (
        stats['navigation_enabled']
        and stats['routing_revision'] > result.json()['routing_revision']
    )
    allowed = c.patch(
        ep.replace('s-near', 's-closed'),
        headers=admin,
        json={
            **body,
            'action': 'force_allow',
            'expires_at': format_utc(now + timedelta(minutes=5)),
        },
    )
    assert allowed.json()['shelter']['navigation_disabled_reason'] == 'closed'
    assert (
        c.patch(ep, json={**body, 'action': 'auto', 'expires_at': None}, headers=admin).json()[
            'action'
        ]
        == 'auto'
    )


def test_refresh_and_device_account_change(v1_client, monkeypatch):
    import time

    c = v1_client
    monkeypatch.setattr('app.v1_api.verify_google_token', lambda token: {'sub': token})
    device = str(uuid4())

    def login():
        r = c.post(API + '/auth/google', json={'device_id': device, 'id_token': str(uuid4()) * 4})
        r.raise_for_status()
        return r.json()

    first = login()
    h = {'Authorization': 'Bearer ' + first['access_token']}
    c.put(
        API + '/devices/' + device,
        headers=h,
        json={'platform': 'ios', 'push_token': 'x' * 40, 'earthquake_notifications': False},
    ).raise_for_status()
    with c.app.state.db.transaction() as conn:
        conn.execute(
            'UPDATE app_sessions SET refresh_expires_at=?,access_expires_at=?',
            (time.time() + 120, time.time() - 1),
        )
        deadline = conn.execute('SELECT refresh_expires_at FROM app_sessions').fetchone()[0]
    assert c.get(API + '/me', headers=h).status_code == 401

    def refresh(token):
        return c.post(API + '/auth/refresh', json={'refresh_token': token})

    second = refresh(first['refresh_token']).json()
    assert second['refresh_expires_at'] == format_utc(deadline)
    assert second['access_expires_at'] == format_utc(deadline)
    assert refresh(first['refresh_token']).status_code == 401
    h = {'Authorization': 'Bearer ' + second['access_token']}
    assert c.get(API + '/me', headers=h).status_code == 200
    assert login()['user']['user_id'] != first['user']['user_id']
    assert c.get(API + '/me', headers=h).status_code == 401
    assert refresh(second['refresh_token']).status_code == 401
    with c.app.state.db.transaction() as conn:
        assert not conn.execute(
            'SELECT 1 FROM push_devices WHERE device_id=?', (device,)
        ).fetchone()


def route(client, event, headers, sid='s-near', previous=None):
    payload = {'origin': {'lat': 25.033, 'lon': 121.543}, 'event_id': event}
    if sid:
        payload['destination_shelter_id'] = sid
    if previous:
        payload['previous_route_id'] = previous
    r = client.post(
        API + '/routes', json=payload, headers={**headers, 'Idempotency-Key': str(uuid4())}
    )
    assert r.status_code == 201, r.text
    return r.json()


def arrive(client, h, rid, key=None, **movement):
    return client.post(
        API + '/check-ins',
        headers={**h, 'Idempotency-Key': key or str(uuid4())},
        json={'route_id': rid, **(movement or {'method': 'manual'})},
    )


def fixes(lat=25.0339, lon=121.544, ages=(7, 1), accuracy=10):
    now = utc_now()
    return {
        'method': 'gps',
        'fixes': [
            {
                'location': {'lat': lat, 'lon': lon},
                'accuracy_m': accuracy,
                'observed_at': format_utc(now - timedelta(seconds=t)),
            }
            for t in ages
        ],
    }


def test_presence_concurrency_and_history(v1_client):
    c = v1_client
    event = _seed_event_and_shelters(c)
    _, h = _seed_auth(c)
    rid = route(c, event, h)['route_id']
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: arrive(c, h, rid), range(6)))
    assert sorted(r.status_code for r in results) == [200] * 5 + [201]
    assert len({r.json()['check_in_id'] for r in results}) == 1
    cid = results[0].json()['check_in_id']
    assert arrive(c, h, route(c, event, h)['route_id']).json()['check_in_id'] == cid
    assert (
        arrive(c, h, route(c, event, h, 's-far')['route_id']).json()['code']
        == 'ACTIVE_PRESENCE_EXISTS'
    )
    visit = API + '/check-ins/' + cid
    assert c.get(visit, headers=_seed_auth(c)[1]).status_code == 404
    key = str(uuid4())
    old = arrive(c, h, rid, key)
    assert (
        c.put(visit + '/departure', headers=h, json={'method': 'manual'}).json()['status']
        == 'departed'
    )
    replay = arrive(c, h, rid, key)
    assert (old.status_code, old.json()) == (replay.status_code, replay.json())
    assert arrive(c, h, rid, key, **fixes()).json()['code'] == 'IDEMPOTENCY_KEY_REUSED'
    assert (
        c.get(API + '/me/presence', params={'event_id': event}, headers=h).json()['check_in']
        is None
    )
    for level in [True, 0, 6, '5']:
        assert c.put(visit + '/crowd-rating', headers=h, json={'level': level}).status_code == 422


def test_gps_and_event_end(v1_client):
    c = v1_client
    event = _seed_event_and_shelters(c)
    _, h = _seed_auth(c)
    rid = route(c, event, h)['route_id']
    for args, code in [
        ({'ages': (2, 1)}, 'GPS_FIX_INVALID'),
        ({'ages': (70, 65)}, 'GPS_FIX_INVALID'),
        ({'ages': (-15, -21)}, 'GPS_FIX_INVALID'),
        ({'accuracy': 40}, 'GPS_FIX_INVALID'),
        ({'lat': 25.0345, 'accuracy': 20}, 'GPS_OUTSIDE_ARRIVAL_ZONE'),
    ]:
        assert arrive(c, h, rid, **fixes(**args)).json()['code'] == code
    visit = arrive(c, h, rid, **fixes())
    assert visit.status_code == 201
    url = API + '/check-ins/' + visit.json()['check_in_id'] + '/departure'
    outside = c.put(url, headers=h, json=fixes(lat=22.6273, lon=120.3014))
    assert (outside.status_code, outside.json()['code']) == (422, 'GPS_FIX_INVALID')
    assert c.put(url, headers=h, json=fixes()).json()['code'] == 'GPS_INSIDE_DEPARTURE_ZONE'
    assert c.put(url, headers=h, json=fixes(lat=25.036)).json()['departure_method'] == 'gps'
    new = arrive(c, h, route(c, event, h)['route_id']).json()
    assert new['check_in_id'] != visit.json()['check_in_id']
    with c.app.state.db.transaction() as conn:
        conn.execute('UPDATE v1_events SET is_active=0 WHERE event_id=?', (event,))
    assert (
        c.get(API + '/check-ins/' + new['check_in_id'], headers=h).json()['departure_method']
        == 'event_ended'
    )


def test_presence_contract_errors(v1_client):
    c = v1_client
    _, h = _seed_auth(c)
    missing = c.get(API + '/me/presence', headers=h, params={'event_id': str(uuid4())})
    assert (missing.status_code, missing.json()['code']) == (404, 'NOT_FOUND')
    invalid = c.post(
        API + '/check-ins',
        headers={**h, 'Content-Type': 'application/json', 'Idempotency-Key': str(uuid4())},
        content=b'{',
    )
    assert (invalid.status_code, invalid.json()['code']) == (400, 'BAD_REQUEST')
    body = fixes()
    body['fixes'][0]['accuracy_m'] = '10'
    assert arrive(c, h, str(uuid4()), **body).status_code == 422


def test_concurrent_replay_then_simultaneous_ratings(v1_client):
    c = v1_client
    event = _seed_event_and_shelters(c)
    users = [_seed_auth(c)[1] for _ in range(4)]
    routes = [route(c, event, h)['route_id'] for h in users]
    key = str(uuid4())
    with ThreadPoolExecutor(max_workers=6) as pool:
        replays = list(pool.map(lambda _: arrive(c, users[0], routes[0], key), range(12)))
        assert all(r.status_code == 201 and r.json() == replays[0].json() for r in replays)
        visits = [replays[0].json()['check_in_id']] + [
            arrive(c, users[i], routes[i]).json()['check_in_id'] for i in (1, 2)
        ]

        def vote(i):
            return c.put(
                API + '/check-ins/' + visits[i] + '/crowd-rating',
                headers=users[i],
                json={'level': 5},
            )

        assert all(r.status_code == 200 for r in pool.map(vote, [0, 1, 2, 0, 1, 2]))
    params = {'event_id': event}
    stats = c.get(API + '/shelters/s-near/occupancy', params=params, headers=users[0]).json()
    assert stats['active_app_users'] == stats['rating_counts']['level_5'] == 3
    assert not stats['navigation_enabled']
    assert (
        c.get(API + '/routes/' + routes[3], headers=users[3]).json()['reroute_reason']
        == 'shelter_crowded'
    )
    _, admin = _seed_auth(c, role='admin')
    body = dict(
        event_id=event,
        action='force_allow',
        expires_at=format_utc(utc_now() + timedelta(minutes=3)),
        reason='演練確認可通行',
    )
    result = c.patch(API + '/admin/shelters/s-near/crowd-override', headers=admin, json=body)
    assert result.json()['shelter']['navigation_enabled']
    temporary_route = route(c, event, users[3])['route_id']
    with c.app.state.db.transaction() as conn:
        conn.execute(
            "UPDATE v1_event_shelters SET crowd_override_expires_at=? WHERE event_id=? AND shelter_id='s-near'",
            (format_utc(utc_now()), event),
        )
    assert (
        c.get(API + '/routes/' + temporary_route, headers=users[3]).json()['status']
        == 'reroute_required'
    )


def test_rating_window_and_repeat_vote(v1_client):
    c = v1_client
    event = _seed_event_and_shelters(c)
    _, h = _seed_auth(c)
    for level in range(1, 6):
        cid = arrive(c, h, route(c, event, h)['route_id']).json()['check_in_id']
        url = API + '/check-ins/' + cid
        assert c.put(url + '/crowd-rating', headers=h, json={'level': level}).status_code == 200
        assert c.put(url + '/crowd-rating', headers=h, json={'level': level}).status_code == 200
        assert (
            c.put(url + '/crowd-rating', headers=h, json={'level': level % 5 + 1}).json()['code']
            == 'RATING_ALREADY_SUBMITTED'
        )
        counts = c.get(
            API + '/shelters/s-near/occupancy', params={'event_id': event}, headers=h
        ).json()['rating_counts']
        assert counts[f'level_{level}'] == sum(counts.values()) == 1
        c.put(url + '/departure', headers=h, json={'method': 'manual'}).raise_for_status()
    cid = arrive(c, h, route(c, event, h)['route_id']).json()['check_in_id']
    with c.app.state.db.transaction() as conn:
        conn.execute(
            'UPDATE v1_check_ins SET rating_deadline=? WHERE check_in_id=?',
            (format_utc(utc_now()), cid),
        )
    assert (
        c.put(API + '/check-ins/' + cid + '/crowd-rating', headers=h, json={'level': 4}).json()[
            'code'
        ]
        == 'RATING_WINDOW_CLOSED'
    )


@pytest.mark.parametrize('replace_before_delivery', [False, True])
def test_multi_user_rerouting_and_push(v1_client, monkeypatch, replace_before_delivery):
    c = v1_client
    event = _seed_event_and_shelters(c)
    monkeypatch.setattr('app.v1_api.verify_google_token', lambda token: {'sub': token})
    users = []
    for i in range(4):
        dev = str(uuid4())
        auth = c.post(API + '/auth/google', json={'id_token': str(uuid4()) * 4, 'device_id': dev})
        h = {'Authorization': 'Bearer ' + auth.json()['access_token']}
        registered = c.put(
            API + '/devices/' + dev,
            headers=h,
            json={
                'platform': 'ios',
                'push_token': f'push-token-{i}-' + 'x' * 40,
                'earthquake_notifications': False,
            },
        )
        assert registered.status_code == 200, registered.text
        users.append((h, route(c, event, h)['route_id']))
    for h, rid in users[:3]:
        cid = arrive(c, h, rid).json()['check_in_id']
        c.put(
            API + '/check-ins/' + cid + '/crowd-rating', headers=h, json={'level': 5}
        ).raise_for_status()
    h, rid = users[-1]

    def stats():
        return c.get(
            API + '/shelters/s-near/occupancy', params={'event_id': event}, headers=h
        ).json()

    assert stats()['active_app_users'] == 3
    assert stats()['crowd_status'] == 'paused'
    assert not stats()['navigation_enabled']
    assert c.get(API + '/routes/' + rid, headers=h).json()['reroute_reason'] == 'shelter_crowded'
    if replace_before_delivery:
        assert route(c, event, h, None, rid)['shelter_id'] == 's-far'
    delivered = []

    def send(project, token, title, body, data):
        delivered.append((token, data))

    db = c.app.state.db

    def offline(*args):
        raise OSError('test transport unavailable')

    process_pending(db, 'test', offline)
    with db.transaction() as conn:
        assert conn.execute('SELECT count(*) FROM v1_crowd_push WHERE attempts=1').fetchone()[
            0
        ] == (3 if replace_before_delivery else 4)
        if replace_before_delivery:
            assert not conn.execute(
                "SELECT 1 FROM v1_crowd_push WHERE json_extract(payload,'$.route_id')=?", (rid,)
            ).fetchone()
        conn.execute('UPDATE v1_crowd_push SET next_attempt=0')
    process_pending(db, 'test', send)
    process_pending(db, 'test', send)
    assert len(delivered) == (3 if replace_before_delivery else 4)
    assert sum(d['type'] == 'crowd_rating_requested' for _, d in delivered) == 3
    reminders = [(t, d['route_id']) for t, d in delivered if d['type'] == 'route_changed']
    assert reminders == ([] if replace_before_delivery else [('push-token-3-' + 'x' * 40, rid)])
    if not replace_before_delivery:
        assert route(c, event, h, None, rid)['shelter_id'] == 's-far'
    with db.transaction() as conn:
        past = format_utc(utc_now() - timedelta(minutes=16))
        conn.execute('UPDATE v1_check_ins SET rated_at=?', (past,))
        conn.execute('UPDATE v1_crowd_expiries SET due=?', (past,))
    assert route(c, event, h)['shelter_id'] == 's-near'
    assert stats()['crowd_status'] == 'unknown'
    assert stats()['rating_counts']['level_5'] == 0


def test_old_route_edges_upgrade(tmp_path):
    public = tmp_path / 'public'
    _v1_public_fixture(public)
    db = tmp_path / 'legacy.sqlite3'

    def start():
        return TestClient(create_app(db, 'temporary-migration-test-token', public_data_dir=public))

    with start() as c:
        event = _seed_event_and_shelters(c)
        _, h = _seed_auth(c)
        old = route(c, event, h)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute('ALTER TABLE v1_route_edges DROP COLUMN baseline_status')
        conn.execute('ALTER TABLE v1_route_edges DROP COLUMN baseline_weight')
        edges = conn.execute(
            'SELECT route_id,seq,edge_id FROM v1_route_edges ORDER BY seq'
        ).fetchall()
        assert edges and edges[0][0] == old['route_id']
    for _ in range(2):
        with start() as c:
            assert c.get(API + '/routes/' + old['route_id'], headers=h).json() == old
            with c.app.state.db.transaction() as conn:
                rows = conn.execute(
                    'SELECT route_id,seq,edge_id,baseline_status,baseline_weight FROM v1_route_edges ORDER BY seq'
                ).fetchall()
                assert [tuple(r) for r in rows] == [(*edge, 'clear', 1.0) for edge in edges]
    with start() as c:
        new = route(c, event, h)
        assert arrive(c, h, old['route_id']).status_code == 201
        assert arrive(c, h, new['route_id']).status_code == 200
        assert c.get(API + '/routes/' + new['route_id'], headers=h).json()['status'] == 'completed'


def test_token_rotation_preserves_earthquake_preference(v1_client, monkeypatch):
    c = v1_client
    monkeypatch.setattr('app.v1_api.verify_google_token', lambda token: {'sub': token})
    dev = str(uuid4())
    login = c.post(API + '/auth/google', json={'device_id': dev, 'id_token': str(uuid4()) * 4})
    headers = {'Authorization': 'Bearer ' + login.json()['access_token']}
    for token, options, expected in [
        ('a', {}, False),
        ('b', {'earthquake_notifications': True}, True),
        ('c', {}, True),
        ('d', {'earthquake_notifications': False}, False),
        ('e', {}, False),
    ]:
        r = c.put(
            API + '/devices/' + dev,
            json={'platform': 'ios', 'push_token': token * 40, **options},
            headers=headers,
        )
        assert r.status_code == 200 and r.json()['earthquake_notifications'] is expected
        with c.app.state.db.transaction() as conn:
            row = conn.execute(
                'SELECT push_token,earthquake_notifications FROM push_devices WHERE device_id=?',
                (dev,),
            ).fetchone()
            assert tuple(row) == (token * 40, int(expected))
