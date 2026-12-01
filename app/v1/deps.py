"""Authentication dependencies and session helpers shared across `/api/v1`."""

import secrets
import time
import uuid
from contextlib import closing
from datetime import timedelta

from fastapi import Header, Request

from ..security import digest
from .common import format_utc, parse_utc, utc_now
from .errors import ApiV1Error


def create_v1_user(
    conn, *, google_sub: str | None = None, role: str = 'member', status: str = 'active'
) -> str:
    """Create a v1 user row and return its UUID ``user_id``."""
    user_id = str(uuid.uuid4())
    now_str = format_utc(utc_now())
    conn.execute(
        'INSERT INTO v1_users VALUES (?,?,?,?,1,?,?)',
        (user_id, google_sub or f'sub-{user_id}', role, status, now_str, now_str),
    )
    return user_id


def create_v1_session(
    conn,
    user_id: str,
    *,
    device_id: str | None = None,
    access_ttl_seconds: int = 900,
    refresh_ttl_days: int = 30,
) -> dict:
    """Issue a v1 access/refresh session for ``user_id`` and return token payload."""
    now = utc_now()
    session_id = str(uuid.uuid4())
    dev_id = device_id or str(uuid.uuid4())
    access_token = secrets.token_urlsafe(32)
    refresh_token = secrets.token_urlsafe(32)
    access_exp = format_utc(now + timedelta(seconds=access_ttl_seconds))
    refresh_exp = format_utc(now + timedelta(days=refresh_ttl_days))
    conn.execute(
        'INSERT INTO v1_sessions VALUES (?,?,?,?,?,?,?,NULL)',
        (
            session_id,
            user_id,
            dev_id,
            digest(access_token),
            digest(refresh_token),
            access_exp,
            refresh_exp,
        ),
    )
    return {
        'session_id': session_id,
        'device_id': dev_id,
        'access_token': access_token,
        'access_expires_at': access_exp,
        'refresh_token': refresh_token,
        'refresh_expires_at': refresh_exp,
    }


def get_current_user(request: Request, authorization: str | None = Header(None)) -> dict:
    """Authenticate ``Authorization: Bearer <access_token>`` against P1 ``app_sessions`` (or fallback ``v1_sessions``)."""
    if not authorization or not authorization.startswith('Bearer '):
        raise ApiV1Error(401, 'AUTH_REQUIRED', '請先登入或更新登入狀態。')
    token = authorization[7:].strip()
    if not token:
        raise ApiV1Error(401, 'AUTH_REQUIRED', '請先登入或更新登入狀態。')
    token_hash = digest(token)
    db = request.app.state.db
    with closing(db.connect()) as conn:
        app_row = conn.execute(
            """
            SELECT s.id AS session_id, s.user_id, s.device_id, s.access_expires_at, s.revoked_at,
                   u.role, u.status AS user_status
            FROM app_sessions s
            JOIN app_users u ON u.id = s.user_id
            WHERE s.access_hash = ?
            """,
            (token_hash,),
        ).fetchone()
        if app_row:
            if (
                app_row['revoked_at'] is not None
                or float(app_row['access_expires_at']) <= time.time()
            ):
                raise ApiV1Error(401, 'SESSION_EXPIRED', '請先登入或更新登入狀態。')
            if app_row['user_status'] != 'active':
                raise ApiV1Error(403, 'ACCOUNT_DISABLED', '此帳號已被停用。')
            now_sync = format_utc(utc_now())
            with db.transaction() as wconn:
                wconn.execute(
                    'INSERT OR IGNORE INTO v1_users VALUES (?,?,?,?,1,?,?)',
                    (
                        app_row['user_id'],
                        f'app-{app_row["user_id"]}',
                        app_row['role'],
                        app_row['user_status'],
                        now_sync,
                        now_sync,
                    ),
                )
            return {
                'user_id': app_row['user_id'],
                'role': app_row['role'],
                'session_id': app_row['session_id'],
                'device_id': app_row['device_id'],
            }

        row = conn.execute(
            """
            SELECT s.session_id, s.device_id, s.access_expires_at, s.revoked_at,
                   u.user_id, u.role, u.status AS user_status
            FROM v1_sessions s
            JOIN v1_users u ON u.user_id = s.user_id
            WHERE s.access_token_hash = ?
            """,
            (token_hash,),
        ).fetchone()
    if not row or row['revoked_at'] is not None:
        raise ApiV1Error(401, 'SESSION_EXPIRED', '請先登入或更新登入狀態。')
    if parse_utc(row['access_expires_at']) <= utc_now():
        raise ApiV1Error(401, 'SESSION_EXPIRED', '請先登入或更新登入狀態。')
    if row['user_status'] != 'active':
        raise ApiV1Error(403, 'ACCOUNT_DISABLED', '此帳號已被停用。')
    return {
        'user_id': row['user_id'],
        'role': row['role'],
        'session_id': row['session_id'],
        'device_id': row['device_id'],
    }
