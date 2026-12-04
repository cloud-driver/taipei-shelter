"""First-baton API routes defined by anxing-openapi-v0.2.yaml."""

import base64
import json
import os
import secrets
import time
import uuid
from contextlib import closing
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response

from . import cwa, fcm
from .db import Database
from .google_auth import GoogleTokenError, is_bootstrap_admin, verify_google_token
from .security import digest
from .v1_models import AccessInput, DeviceInput, GoogleLogin, RefreshRequest

ACCESS_TTL = 15 * 60
REFRESH_TTL = 30 * 86400


def _iso(ts):
    return datetime.fromtimestamp(ts, UTC).isoformat(timespec='seconds').replace('+00:00', 'Z')


def _error(status, code, message):
    raise HTTPException(status_code=status, detail={'code': code, 'message': message})


def make_v1_router(db: Database):
    router = APIRouter(prefix='/api/v1')

    def enforce_rate_limit(key, maximum, window=60):
        now = time.time()
        blocked = False
        with db.transaction() as conn:
            row = conn.execute('SELECT * FROM rate_limits WHERE key=?', (key,)).fetchone()
            if row and now - row['starts_at'] < window:
                if row['count'] >= maximum:
                    blocked = True
                else:
                    conn.execute('UPDATE rate_limits SET count=count+1 WHERE key=?', (key,))
            else:
                conn.execute('INSERT OR REPLACE INTO rate_limits VALUES (?,?,?)', (key, 1, now))
        if blocked:
            _error(429, 'RATE_LIMITED', '操作過於頻繁，請稍後再試')

    def issue(conn, user, device_id, refresh_deadline=None):
        now = time.time()
        refresh_deadline = now + REFRESH_TTL if refresh_deadline is None else refresh_deadline
        access_deadline = min(now + ACCESS_TTL, refresh_deadline)
        access, refresh = secrets.token_urlsafe(48), secrets.token_urlsafe(48)
        conn.execute(
            'INSERT INTO app_sessions VALUES (?,?,?,?,?,?,?,?,?)',
            (
                uuid.uuid4().hex,
                user['id'],
                device_id,
                digest(access),
                digest(refresh),
                access_deadline,
                refresh_deadline,
                None,
                now,
            ),
        )
        return {
            'token_type': 'Bearer',
            'access_token': access,
            'access_expires_at': _iso(access_deadline),
            'refresh_token': refresh,
            'refresh_expires_at': _iso(refresh_deadline),
            'user': {'user_id': user['id'], 'role': user['role']},
        }

    def current(authorization: str | None = Header(None)):
        if not authorization or not authorization.startswith('Bearer '):
            _error(401, 'AUTH_REQUIRED', '請先登入')
        with closing(db.connect()) as conn:
            row = conn.execute(
                'SELECT s.*,u.role,u.status FROM app_sessions s JOIN app_users u ON u.id=s.user_id '
                'WHERE s.access_hash=? AND s.access_expires_at>? AND s.revoked_at IS NULL',
                (digest(authorization[7:]), time.time()),
            ).fetchone()
        if not row:
            _error(401, 'SESSION_EXPIRED', '登入已過期，請重新登入')
        if row['status'] != 'active':
            _error(403, 'ACCOUNT_DISABLED', '帳號已停用')
        return dict(row)

    def administrator(user=Depends(current)):
        if user['role'] != 'admin':
            _error(403, 'ADMIN_REQUIRED', '需要管理員權限')
        return user

    @router.post('/auth/google')
    def google_login(body: GoogleLogin, request: Request):
        enforce_rate_limit(
            'v1:google:' + (request.client.host if request.client else 'unknown'), 20
        )
        try:
            claims = verify_google_token(body.id_token)
        except RuntimeError as exc:
            _error(503, 'GOOGLE_AUTH_UNAVAILABLE', str(exc))
        except GoogleTokenError:
            _error(401, 'GOOGLE_TOKEN_INVALID', 'Google 憑證無效或已過期')
        now = time.time()
        with db.transaction() as conn:
            user = conn.execute(
                'SELECT * FROM app_users WHERE google_sub=?', (claims['sub'],)
            ).fetchone()
            if user and user['status'] != 'active':
                _error(403, 'ACCOUNT_DISABLED', '帳號已停用')
            if not user:
                user_id = str(uuid.uuid4())
                role = 'admin' if is_bootstrap_admin(claims) else 'member'
                conn.execute(
                    'INSERT INTO app_users VALUES (?,?,?,?,?,?,?,?)',
                    (user_id, claims['sub'], claims.get('email', ''), role, 'active', 1, now, now),
                )
                user = conn.execute('SELECT * FROM app_users WHERE id=?', (user_id,)).fetchone()
            device = str(body.device_id)
            conn.execute(
                'UPDATE app_sessions SET revoked_at=? WHERE device_id=? AND revoked_at IS NULL',
                (now, device),
            )
            conn.execute(
                'DELETE FROM push_devices WHERE device_id=? AND user_id<>?', (device, user['id'])
            )
            return issue(conn, user, device)

    @router.post('/auth/refresh')
    def refresh(body: RefreshRequest, request: Request):
        enforce_rate_limit(
            'v1:refresh:' + (request.client.host if request.client else 'unknown'), 60
        )
        now = time.time()
        with db.transaction() as conn:
            row = conn.execute(
                'SELECT s.*,u.role,u.status FROM app_sessions s JOIN app_users u ON u.id=s.user_id '
                'WHERE s.refresh_hash=? AND s.refresh_expires_at>? AND s.revoked_at IS NULL',
                (digest(body.refresh_token), now),
            ).fetchone()
            if not row or row['status'] != 'active':
                _error(401, 'REFRESH_INVALID', '更新憑證無效或已過期')
            conn.execute('UPDATE app_sessions SET revoked_at=? WHERE id=?', (now, row['id']))
            user = conn.execute('SELECT * FROM app_users WHERE id=?', (row['user_id'],)).fetchone()
            return issue(conn, user, row['device_id'], row['refresh_expires_at'])

    @router.post('/auth/logout', status_code=204)
    def logout(user=Depends(current)):
        with db.transaction() as conn:
            conn.execute(
                'UPDATE app_sessions SET revoked_at=? WHERE id=?', (time.time(), user['id'])
            )
            conn.execute(
                'DELETE FROM push_devices WHERE device_id=? AND user_id=?',
                (user['device_id'], user['user_id']),
            )
        return Response(status_code=204)

    @router.get('/me')
    def me(user=Depends(current)):
        return {'user_id': user['user_id'], 'role': user['role']}

    @router.put('/devices/{device_id}')
    def register_device(device_id: uuid.UUID, body: DeviceInput, user=Depends(current)):
        device_id = str(device_id)
        if device_id != user['device_id']:
            _error(403, 'DEVICE_MISMATCH', '裝置 ID 與登入工作階段不符')
        now = _iso(time.time())
        with db.transaction() as conn:
            device = conn.execute(
                'INSERT INTO push_devices VALUES (?,?,?,?,?,?) ON CONFLICT(device_id) DO UPDATE SET '
                'user_id=excluded.user_id,platform=excluded.platform,push_token=excluded.push_token,'
                'earthquake_notifications=CASE WHEN ? OR push_devices.user_id<>excluded.user_id '
                'THEN excluded.earthquake_notifications ELSE push_devices.earthquake_notifications END,'
                'registered_at=excluded.registered_at RETURNING earthquake_notifications',
                (
                    device_id,
                    user['user_id'],
                    body.platform,
                    body.push_token,
                    int(body.earthquake_notifications),
                    time.time(),
                    'earthquake_notifications' in body.model_fields_set,
                ),
            ).fetchone()
        return {
            'device_id': device_id,
            'platform': body.platform,
            'registered_at': now,
            'earthquake_notifications': bool(device['earthquake_notifications']),
        }

    @router.delete('/devices/{device_id}', status_code=204)
    def remove_device(device_id: uuid.UUID, user=Depends(current)):
        device_id = str(device_id)
        if device_id != user['device_id']:
            _error(403, 'DEVICE_MISMATCH', '裝置 ID 與登入工作階段不符')
        with db.transaction() as conn:
            conn.execute(
                'DELETE FROM push_devices WHERE device_id=? AND user_id=?',
                (device_id, user['user_id']),
            )
        return Response(status_code=204)

    @router.get('/earthquakes')
    def earthquakes(
        cursor: str | None = Query(None, min_length=1, max_length=512),
        limit: int = Query(50, ge=1, le=100),
        taipei_only: bool = False,
        user=Depends(current),
    ):
        del user
        query = 'SELECT * FROM earthquakes'
        args = []
        if cursor:
            try:
                decoded = json.loads(base64.urlsafe_b64decode(cursor + '=' * (-len(cursor) % 4)))
                cursor_time, cursor_id = decoded
            except (ValueError, TypeError, json.JSONDecodeError):
                _error(400, 'BAD_REQUEST', '地震查詢游標無效')
            query += ' WHERE (occurred_at,id) < (?,?)'
            args.extend([cursor_time, cursor_id])
        query += ' ORDER BY occurred_at DESC, id DESC'
        with closing(db.connect()) as conn:
            if taipei_only:
                # Filter before applying the page size so non-Taipei reports cannot
                # consume a page or hide matching rows behind an empty first page.
                rows = conn.execute(query, args)
                page = []
                while len(page) <= limit:
                    batch = rows.fetchmany(256)
                    if not batch:
                        break
                    for row in batch:
                        item = _earthquake(row)
                        if any(
                            area['county'] == '臺北市' and area['intensity'] not in (None, '0')
                            for area in item['intensities']
                        ):
                            page.append(row)
                            if len(page) > limit:
                                break
                has_more = len(page) > limit
                rows = page[:limit]
                items = [_earthquake(row) for row in rows]
            else:
                rows = conn.execute(query + ' LIMIT ?', [*args, limit + 1]).fetchall()
                has_more = len(rows) > limit
                rows = rows[:limit]
                items = [_earthquake(row) for row in rows]
        with closing(db.connect()) as conn:
            meta = conn.execute(
                "SELECT value FROM app_meta WHERE key='cwa_last_complete_sync'"
            ).fetchone()
        sync_time = meta[0] if meta else '1970-01-01T00:00:00Z'
        try:
            stale_after = max(60, int(os.environ.get('ANXING_CWA_STALE_AFTER_SECONDS', '3600')))
            fresh = (
                time.time() - datetime.fromisoformat(sync_time.replace('Z', '+00:00')).timestamp()
                <= stale_after
            )
        except ValueError:
            fresh = False
        next_cursor = None
        if has_more and rows:
            raw = json.dumps(
                [rows[-1]['occurred_at'], rows[-1]['id']], separators=(',', ':')
            ).encode()
            next_cursor = base64.urlsafe_b64encode(raw).decode().rstrip('=')
        return {
            'items': items,
            'next_cursor': next_cursor,
            'last_complete_sync_at': sync_time,
            'sync_status': 'fresh' if fresh else 'stale',
        }

    @router.get('/earthquakes/{earthquake_id}')
    def earthquake(earthquake_id: uuid.UUID, user=Depends(current)):
        del user
        earthquake_id = str(earthquake_id)
        with closing(db.connect()) as conn:
            row = conn.execute('SELECT * FROM earthquakes WHERE id=?', (earthquake_id,)).fetchone()
        if not row:
            _error(404, 'EARTHQUAKE_NOT_FOUND', '找不到地震資料')
        return _earthquake(row)

    @router.get('/admin/users')
    def users(
        cursor: str | None = Query(None, min_length=1, max_length=512),
        limit: int = Query(50, ge=1, le=100),
        user_id: uuid.UUID | None = None,
        role: str | None = Query(None, pattern='^(member|admin)$'),
        status: str | None = Query(None, pattern='^(active|disabled)$'),
        user=Depends(administrator),
    ):
        del user
        sql = 'SELECT * FROM app_users'
        args = []
        conditions = []
        if cursor:
            conditions.append('id > ?')
            args.append(cursor)
        if user_id:
            conditions.append('id = ?')
            args.append(str(user_id))
        if role:
            conditions.append('role = ?')
            args.append(role)
        if status:
            conditions.append('status = ?')
            args.append(status)
        if conditions:
            sql += ' WHERE ' + ' AND '.join(conditions)
        sql += ' ORDER BY id LIMIT ?'
        args.append(limit + 1)
        with closing(db.connect()) as conn:
            rows = conn.execute(sql, args).fetchall()
        has_more = len(rows) > limit
        rows = rows[:limit]
        return {
            'items': [
                {
                    'user_id': r['id'],
                    'role': r['role'],
                    'status': r['status'],
                    'version': r['version'],
                }
                for r in rows
            ],
            'next_cursor': rows[-1]['id'] if has_more and rows else None,
        }

    @router.patch('/admin/users/{user_id}/access')
    def change_access(user_id: uuid.UUID, body: AccessInput, actor=Depends(administrator)):
        user_id = str(user_id)
        with db.transaction() as conn:
            row = conn.execute('SELECT * FROM app_users WHERE id=?', (user_id,)).fetchone()
            if not row:
                _error(404, 'USER_NOT_FOUND', '找不到使用者')
            if row['version'] != body.expected_version:
                _error(409, 'VERSION_CONFLICT', '帳號資料已更新，請重新讀取')
            if (
                row['role'] == 'admin'
                and row['status'] == 'active'
                and (body.role != 'admin' or body.status != 'active')
            ):
                count = conn.execute(
                    "SELECT COUNT(*) FROM app_users WHERE role='admin' AND status='active'"
                ).fetchone()[0]
                if count <= 1:
                    _error(409, 'LAST_ACTIVE_ADMIN', '不可停用或降權最後一位管理員')
            conn.execute(
                'UPDATE app_users SET role=?,status=?,version=version+1,updated_at=? WHERE id=?',
                (body.role, body.status, time.time(), user_id),
            )
            conn.execute(
                'INSERT INTO user_access_audit(actor_id,target_id,old_role,old_status,new_role,new_status,reason,created_at) VALUES (?,?,?,?,?,?,?,?)',
                (
                    actor['user_id'],
                    user_id,
                    row['role'],
                    row['status'],
                    body.role,
                    body.status,
                    body.reason,
                    time.time(),
                ),
            )
            conn.execute(
                'UPDATE app_sessions SET revoked_at=? WHERE user_id=? AND revoked_at IS NULL',
                (time.time(), user_id),
            )
            updated = conn.execute('SELECT * FROM app_users WHERE id=?', (user_id,)).fetchone()
        return {
            'user_id': updated['id'],
            'role': updated['role'],
            'status': updated['status'],
            'version': updated['version'],
        }

    return router


def _earthquake(row):
    return {
        'earthquake_id': row['id'],
        'source': row['source'],
        'source_dataset': row['dataset'],
        'source_report_no': row['report_no'],
        'source_url': row['report_url'],
        'occurred_at': row['occurred_at'],
        'issued_at': row['issued_at'],
        'synced_at': row['synced_at'],
        'epicenter': {'lat': row['latitude'], 'lon': row['longitude']},
        'location_text': row['location'],
        'magnitude': row['magnitude'],
        'magnitude_type': row['magnitude_type'],
        'depth_km': row['depth_km'],
        'intensities': json.loads(row['intensities']),
        'version': row['version'],
    }


def sync_earthquakes(db: Database, *, fetcher=None, sender=None):
    """Fetch both CWA datasets, reconcile the outbox, and send claimed notifications."""
    fetcher = fetcher or cwa.fetch_dataset
    sender = sender or fcm.send_message
    data = [record for dataset in cwa.DATASETS for record in fetcher(dataset)]
    now = time.time()
    stamp = _iso(now)
    inserted = updated = 0
    cutoff = _iso(now - 3600)

    with db.transaction() as conn:
        for item in data:
            old = conn.execute(
                'SELECT * FROM earthquakes WHERE source=? AND dataset=? AND report_no=?',
                ('CWA', item['dataset'], item['report_no']),
            ).fetchone()
            if old and old['content_hash'] == item['content_hash']:
                continue
            eid = old['id'] if old else str(uuid.uuid4())
            version = old['version'] + 1 if old else 1
            values = (
                eid,
                'CWA',
                item['dataset'],
                item['report_no'],
                item['occurred_at'],
                item['issued_at'],
                stamp,
                item['latitude'],
                item['longitude'],
                item['location'],
                item['magnitude'],
                item['magnitude_type'],
                item['depth_km'],
                json.dumps(item['intensities'], ensure_ascii=False),
                item['report_url'],
                version,
                item['content_hash'],
            )
            conn.execute(
                'INSERT OR REPLACE INTO earthquakes VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                values,
            )
            if old:
                updated += 1
            else:
                inserted += 1

        # Reconcile on every sync, not only when the CWA payload changed. This repairs
        # the crash window between persisting an earthquake and creating its outbox rows.
        conn.execute(
            'INSERT OR IGNORE INTO push_deliveries '
            '(earthquake_id,device_id,version,status,attempted_at) '
            "SELECT e.id,p.device_id,e.version,'pending',? "
            'FROM earthquakes e CROSS JOIN push_devices p '
            'JOIN app_users u ON u.id=p.user_id '
            "WHERE e.occurred_at>=? AND p.earthquake_notifications=1 AND u.status='active'",
            (now, cutoff),
        )
        conn.execute(
            'INSERT OR REPLACE INTO app_meta VALUES (?,?)', ('cwa_last_complete_sync', stamp)
        )

        # A stale sending lease is safe to retry after a process crash; FCM requests
        # have a 20 second timeout, so the 5 minute lease avoids overlapping live sends.
        conn.execute(
            "UPDATE push_deliveries SET status='pending' WHERE status='sending' AND attempted_at<?",
            (now - 300,),
        )
        pending = conn.execute(
            'SELECT d.earthquake_id,d.device_id,d.version,e.magnitude,e.location AS location_text,'
            'p.push_token FROM push_deliveries d '
            'JOIN earthquakes e ON e.id=d.earthquake_id '
            'JOIN push_devices p ON p.device_id=d.device_id '
            'JOIN app_users u ON u.id=p.user_id '
            "WHERE d.status IN ('pending','failed') AND d.version=e.version "
            "AND p.earthquake_notifications=1 AND u.status='active' AND e.occurred_at>=?",
            (cutoff,),
        ).fetchall()
        for delivery in pending:
            conn.execute(
                "UPDATE push_deliveries SET status='sending',attempted_at=? "
                'WHERE earthquake_id=? AND device_id=? AND version=? '
                "AND status IN ('pending','failed')",
                (
                    now,
                    delivery['earthquake_id'],
                    delivery['device_id'],
                    delivery['version'],
                ),
            )

    project = os.environ.get('ANXING_FCM_PROJECT_ID')
    sent = failed = 0
    for delivery in pending:
        notification_id = str(
            uuid.uuid5(
                uuid.NAMESPACE_URL,
                'anxing:earthquake:'
                f'{delivery["earthquake_id"]}:{delivery["device_id"]}:{delivery["version"]}',
            )
        )
        try:
            sender(
                project,
                delivery['push_token'],
                f'地震資訊 M{delivery["magnitude"]}',
                delivery['location_text'],
                {
                    'notification_id': notification_id,
                    'type': 'earthquake_report',
                    'earthquake_id': delivery['earthquake_id'],
                },
            )
            status = 'sent'
            sent += 1
        except Exception:
            status = 'failed'
            failed += 1
        with db.transaction() as conn:
            conn.execute(
                'UPDATE push_deliveries SET status=?,attempted_at=? '
                "WHERE earthquake_id=? AND device_id=? AND version=? AND status='sending'",
                (
                    status,
                    time.time(),
                    delivery['earthquake_id'],
                    delivery['device_id'],
                    delivery['version'],
                ),
            )
    return {
        'inserted': inserted,
        'updated': updated,
        'notifications_sent': sent,
        'notifications_failed': failed,
    }
