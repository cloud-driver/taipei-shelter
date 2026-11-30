import json
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Lock

import httpx
from fastapi.testclient import TestClient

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


def recent_record(report_no, occurred_at, county=None, intensity='0'):
    value = record()
    info = value['EarthquakeInfo']
    info['EarthquakeNo'] = report_no
    info['OriginTime'] = occurred_at
    info['ReportTime'] = occurred_at
    if county:
        value['Intensity']['ShakingArea'] = [
            {'AreaDesc': f'{county}地區', 'CountyName': county, 'Intensity': intensity}
        ]
    else:
        value['Intensity']['ShakingArea'] = [
            {'AreaDesc': '花蓮縣地區', 'CountyName': '花蓮縣', 'Intensity': '2'}
        ]
    return value


def add_push_device(db, *, status='active'):
    with db.transaction() as conn:
        conn.execute(
            'INSERT INTO app_users VALUES (?,?,?,?,?,?,?,?)',
            ('u1', 'sub1', 'u@example.test', 'member', status, 1, 1, 1),
        )
        conn.execute(
            'INSERT INTO push_devices VALUES (?,?,?,?,?,?)',
            ('d1', 'u1', 'android', 'token1', 1, 1),
        )


def test_sync_reconciles_missing_outbox_after_earthquake_was_saved(tmp_path):
    from app.db import Database

    db = Database(tmp_path / 'outbox-recovery.sqlite3')
    recent = recent_record('recovery-1', datetime.now(UTC).isoformat())

    def fetch(dataset):
        return [normalize(dataset, recent)]

    # Simulate the earthquake transaction succeeding before a device/outbox row exists.
    first = sync_earthquakes(db, fetcher=fetch, sender=lambda *_args, **_kwargs: {})
    add_push_device(db)
    sent_payloads = []
    second = sync_earthquakes(
        db,
        fetcher=fetch,
        sender=lambda *args: sent_payloads.append(args[-1]),
    )

    assert first['inserted'] == 2
    assert second['inserted'] == 0
    assert second['notifications_sent'] == 2
    assert len(sent_payloads) == 2
    for payload in sent_payloads:
        assert payload['type'] == 'earthquake_report'
        assert payload['earthquake_id']
        assert uuid.UUID(payload['notification_id'])


def test_disabled_account_does_not_get_new_earthquake_notifications(tmp_path):
    from app.db import Database

    db = Database(tmp_path / 'disabled-push.sqlite3')
    add_push_device(db, status='disabled')
    recent = recent_record('disabled-1', datetime.now(UTC).isoformat())

    def reject_send(*_args, **_kwargs):
        raise AssertionError('disabled user received a push')

    result = sync_earthquakes(
        db,
        fetcher=lambda dataset: [normalize(dataset, recent)],
        sender=reject_send,
    )

    assert result['notifications_sent'] == 0
    with db.connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM push_deliveries').fetchone()[0] == 0


def test_parallel_syncs_claim_each_delivery_only_once(tmp_path):
    from app.db import Database

    db = Database(tmp_path / 'parallel-sync.sqlite3')
    add_push_device(db)
    recent = recent_record('parallel-1', datetime.now(UTC).isoformat())
    lock = Lock()
    delivered = []

    def sender(*args):
        time.sleep(0.05)
        with lock:
            delivered.append(args[-1])

    def run_sync():
        return sync_earthquakes(
            db,
            fetcher=lambda dataset: [normalize(dataset, recent)],
            sender=sender,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _n: run_sync(), range(2)))

    assert sum(result['notifications_sent'] for result in results) == 2
    assert len(delivered) == 2
    with db.connect() as conn:
        assert (
            conn.execute("SELECT COUNT(*) FROM push_deliveries WHERE status='sent'").fetchone()[0]
            == 2
        )


def test_taipei_filter_is_applied_before_pagination(tmp_path, monkeypatch):
    import app.v1_api as api

    app = create_app(tmp_path / 'taipei-pagination.sqlite3', 'admin-token-for-test-123456789')
    monkeypatch.setattr(
        api,
        'verify_google_token',
        lambda _token: {
            'sub': 'pagination-user',
            'email': 'page@example.com',
            'email_verified': True,
        },
    )
    with TestClient(app) as client:
        session = client.post(
            '/api/v1/auth/google',
            json={'id_token': 'stub', 'device_id': str(uuid.uuid4())},
        ).json()
        headers = {'Authorization': 'Bearer ' + session['access_token']}
        newest = datetime.now(UTC).isoformat()
        older = (datetime.now(UTC).replace(microsecond=0)).isoformat()
        data = {
            'E-A0015-001': [recent_record('not-taipei', newest, '臺北市', '0')],
            'E-A0016-001': [recent_record('taipei-hit', older, '臺北市', '3')],
        }
        sync_earthquakes(
            app.state.db,
            fetcher=lambda dataset: [normalize(dataset, item) for item in data[dataset]],
            sender=lambda *_args, **_kwargs: {},
        )
        response = client.get('/api/v1/earthquakes?limit=1&taipei_only=true', headers=headers)
        assert response.status_code == 200, response.text
        page = response.json()
        assert len(page['items']) == 1
        assert page['items'][0]['source_report_no'] == 'taipei-hit'


def test_legacy_database_schema_can_be_upgraded_and_started(tmp_path):
    import sqlite3

    path = tmp_path / 'legacy.sqlite3'
    with sqlite3.connect(path) as conn:
        conn.execute('CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
        conn.execute("INSERT INTO meta VALUES ('dataset', '{}')")
        conn.execute("INSERT INTO meta VALUES ('revision', '1')")

    app = create_app(path, 'admin-token-for-test-123456789')
    with TestClient(app) as client:
        assert client.get('/api/v1/health').json()['status'] == 'ready'


def test_cwa_normalizes_current_intensity_level_and_keeps_only_report_url():
    current = {
        'EarthquakeInfo': {
            'EarthquakeNo': '202608100001',
            'OriginTime': '2026-11-30T00:00:00+08:00',
            'ReportTime': '2026-11-30T00:02:00+08:00',
            'Epicenter': {
                'Location': '臺東縣近海',
                'EpicenterLatitude': 22.0,
                'EpicenterLongitude': 121.0,
            },
            'FocalDepth': 18.0,
            'EarthquakeMagnitude': {'MagnitudeType': '芮氏規模', 'MagnitudeValue': 5.5},
        },
        'Intensity': {
            'ShakingArea': [
                {
                    'AreaDesc': '臺東縣地區',
                    'CountyName': '臺東縣',
                    'AreaIntensity': '4級',
                    'EqStation': [
                        {
                            'StationName': '蘭嶼',
                            'StationID': 'LAY',
                            'WaveImageURI': (
                                'https://scweb.cwa.gov.tw/webdata/drawTrace/'
                                'outcome/2026/2026081/4-LAY.gif'
                            ),
                        }
                    ],
                }
            ]
        },
    }

    result = normalize('E-A0015-001', current)

    assert result['intensities'] == [{'area': '臺東縣地區', 'county': '臺東縣', 'intensity': '4'}]
    assert result['report_url'] is None


def test_cwa_reads_root_report_fields_around_nested_earthquake_info():
    raw = {
        'IssueTime': '2026-11-25T16:52:14+08:00',
        'EarthquakeNo': 115081,
        'ReportImageURI': 'https://scweb.cwa.gov.tw/webdata/OLDEQ/sample.png',
        'Web': 'https://scweb.cwa.gov.tw/zh-tw/earthquake/details/2026081',
        'EarthquakeInfo': {
            'OriginTime': '2026-11-25T16:47:17+08:00',
            'Source': '中央氣象署',
            'FocalDepth': 16.7,
            'Epicenter': {
                'Location': '臺東縣政府南南東方',
                'EpicenterLatitude': 21.88,
                'EpicenterLongitude': 121.46,
            },
            'EarthquakeMagnitude': {'MagnitudeType': '芮氏規模', 'MagnitudeValue': 5.5},
        },
        'Intensity': {
            'ShakingArea': [
                {
                    'AreaDesc': '臺東縣地區',
                    'CountyName': '臺東縣',
                    'AreaIntensity': '4級',
                }
            ]
        },
    }

    result = normalize('E-A0015-001', raw)

    assert result['report_no'] == '115081'
    assert result['report_url'] == raw['Web']
    assert result['occurred_at'] == '2026-11-25T08:47:17Z'
    assert result['issued_at'] == '2026-11-25T08:52:14Z'
    assert result['latitude'] == 21.88
    assert result['longitude'] == 121.46
    assert result['magnitude'] == 5.5
    assert result['depth_km'] == 16.7
    assert result['intensities'][0] == {
        'area': '臺東縣地區',
        'county': '臺東縣',
        'intensity': '4',
    }
