import json
import uuid
from datetime import UTC, datetime

import httpx

from app.cwa import normalize
from app.fcm import send_message
from app.main import create_app
from app.v1_api import sync_earthquakes


def record():
    return {
        'EarthquakeInfo': {
            'EarthquakeNo': '202601010001',
            'OriginTime': '2026-01-01T00:00:00+08:00',
            'ReportTime': '2026-01-01T00:02:00+08:00',
            'Epicenter': {
                'Location': '臺灣東部海域',
                'EpicenterLatitude': 23.5,
                'EpicenterLongitude': 121.2,
            },
            'FocalDepth': 12.3,
            'EarthquakeMagnitude': {'MagnitudeType': '芮氏規模', 'MagnitudeValue': 5.1},
        },
        'Intensity': {
            'ShakingArea': [{'AreaDesc': '花蓮縣', 'CountyName': '花蓮縣', 'Intensity': '4'}]
        },
    }


def test_cwa_normalization_and_content_dedup_hash():
    first = normalize('E-A0015-001', record())
    same = normalize('E-A0015-001', record())
    assert first == same
    assert first['occurred_at'] == '2025-12-31T16:00:00Z'
    assert first['latitude'] == 23.5
    assert first['magnitude'] == 5.1
    assert first['intensities'][0]['county'] == '花蓮縣'


def test_cwa_normalizes_flat_2026_format():
    flat = {
        'EarthquakeNo': '202611300001',
        'OriginTime': '2026-11-30T01:00:00+08:00',
        'IssueTime': '2026-11-30T01:02:00+08:00',
        'EpicenterLatitude': 24.1,
        'EpicenterLongitude': 121.5,
        'Location': '花蓮縣近海',
        'FocalDepth': 10,
        'MagnitudeValue': 4.8,
        'MagnitudeType': 'ML',
        'AreaDesc': '臺北市地區',
        'CountyName': '臺北市',
        'AreaIntensity': '2',
        'Web': 'https://example.test/report',
    }
    result = normalize('E-A0015-001', flat)
    assert result['magnitude'] == 4.8
    assert result['location'] == '花蓮縣近海'
    assert result['intensities'][0]['intensity'] == '2'


def test_fcm_http_v1_payload_and_validate_only():
    seen = {}

    def handler(request):
        seen['json'] = request.read().decode()
        seen['auth'] = request.headers['authorization']
        return httpx.Response(200, json={'name': 'projects/demo/messages/id'})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    result = send_message(
        'demo',
        'device-token',
        '測試',
        '內容',
        {'id': 'e1'},
        dry_run=True,
        client=client,
        bearer='test-bearer',
    )
    client.close()
    assert result['name'].endswith('/id')
    assert seen['auth'] == 'Bearer test-bearer'
    payload = json.loads(seen['json'])
    assert payload['validate_only'] is True
    assert payload['message']['token'] == 'device-token'


def test_sync_is_idempotent(tmp_path):
    db_path = tmp_path / 'sync.sqlite3'
    from app.db import Database

    db = Database(db_path)
    fetch_calls = []

    def fetch(dataset):
        fetch_calls.append(dataset)
        return [normalize(dataset, record())]

    first = sync_earthquakes(db, fetcher=fetch, sender=lambda *args, **kwargs: {})
    second = sync_earthquakes(db, fetcher=fetch, sender=lambda *args, **kwargs: {})
    assert first['inserted'] == 2
    assert second['inserted'] == 0
    assert second['updated'] == 0
    assert fetch_calls == ['E-A0015-001', 'E-A0016-001'] * 2


def test_failed_fcm_delivery_is_retried(tmp_path):
    from app.db import Database

    db = Database(tmp_path / 'retry.sqlite3')
    with db.transaction() as conn:
        conn.execute(
            'INSERT INTO app_users VALUES (?,?,?,?,?,?,?,?)',
            ('u1', 'sub1', 'u@example.test', 'member', 'active', 1, 1, 1),
        )
        conn.execute(
            'INSERT INTO push_devices VALUES (?,?,?,?,?,?)',
            ('d1', 'u1', 'android', 'token1', 1, 1),
        )
    recent = record()
    recent['EarthquakeInfo']['OriginTime'] = datetime.now(UTC).isoformat()
    recent['EarthquakeInfo']['ReportTime'] = datetime.now(UTC).isoformat()

    def fetch(dataset):
        return [normalize(dataset, recent)]

    def fail_send(*_args, **_kwargs):
        raise RuntimeError('temporary FCM error')

    failed = sync_earthquakes(db, fetcher=fetch, sender=fail_send)
    assert failed['notifications_failed'] == 2
    retried = sync_earthquakes(db, fetcher=fetch, sender=lambda *_args, **_kwargs: {})
    assert retried['notifications_sent'] == 2
    with db.connect() as conn:
        assert (
            conn.execute("SELECT COUNT(*) FROM push_deliveries WHERE status='sent'").fetchone()[0]
            == 2
        )


def test_google_login_and_refresh_token_rotation(tmp_path, monkeypatch):
    import app.v1_api as api

    monkeypatch.setattr(
        api,
        'verify_google_token',
        lambda token: {
            'sub': 'google-sub-1',
            'email': 'member@example.com',
            'email_verified': True,
        },
    )
    app = create_app(tmp_path / 'api.sqlite3', 'admin-token-for-test-123456789')
    from fastapi.testclient import TestClient

    with TestClient(app) as client:
        response = client.post(
            '/api/v1/auth/google', json={'id_token': 'stub', 'device_id': str(uuid.uuid4())}
        )
        assert response.status_code == 200, response.text
        session = response.json()
        assert session['user']['role'] == 'member'
        headers = {'Authorization': 'Bearer ' + session['access_token']}
        assert (
            client.get('/api/v1/me', headers=headers).json()['user_id']
            == session['user']['user_id']
        )
        malformed_id = client.get('/api/v1/earthquakes/not-a-uuid', headers=headers)
        assert malformed_id.status_code == 422
        assert malformed_id.json()['code'] == 'VALIDATION_ERROR'
        missing_route = client.get('/api/v1/not-in-contract', headers=headers)
        assert missing_route.status_code == 404
        assert missing_route.json()['code'] == 'HTTP_ERROR'
        assert 'request_id' in missing_route.json()
        rotated = client.post(
            '/api/v1/auth/refresh', json={'refresh_token': session['refresh_token']}
        )
        assert rotated.status_code == 200, rotated.text
        assert rotated.json()['refresh_token'] != session['refresh_token']
        assert (
            client.post(
                '/api/v1/auth/refresh', json={'refresh_token': session['refresh_token']}
            ).status_code
            == 401
        )
        assert client.post('/api/guest').status_code == 404
