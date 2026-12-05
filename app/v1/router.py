"""FastAPI `/api/v1` router for health, active events, shelters, and navigation routes."""

import json
from contextlib import closing
from datetime import timedelta
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import JSONResponse

from .common import (
    IDEMPOTENCY_TTL_SECONDS,
    format_utc,
    parse_utc,
    request_fingerprint,
    utc_now,
    validate_uuid,
)
from .crowd import maintain
from .db import get_active_event_row, serialize_event
from .deps import get_current_user
from .errors import ApiV1Error
from .geo import _default_boundary
from .models import Event, Health, Route, RouteInput, ShelterPage, TaipeiDistrict
from .routing_service import (
    list_event_shelters,
    persist_planned_route,
    plan_route_candidate,
    refresh_and_get_route,
)

v1_router = APIRouter(prefix='/api/v1', tags=['v1 演練導航'])


def _require_graph(request: Request):
    try:
        return request.app.state.public_repository.graph
    except Exception as exc:
        raise ApiV1Error(
            503,
            'SERVICE_UNAVAILABLE',
            'OSM 路網快照尚未就緒，暫時無法提供導航服務。',
            headers={'Retry-After': '10'},
        ) from exc


@v1_router.get('/health', response_model=Health)
def get_health(request: Request):
    """Readiness probe for Linux deployment: verifies SQLite, OSM graph, and boundary."""
    try:
        with closing(request.app.state.db.connect()) as conn:
            conn.execute('SELECT 1').fetchone()
        _ = request.app.state.public_repository.graph
        _default_boundary._load()
    except Exception as exc:
        raise ApiV1Error(
            503,
            'SERVICE_UNAVAILABLE',
            '服務尚未就緒，請檢查資料庫與路網快照。',
            headers={'Retry-After': '5'},
        ) from exc
    return {'status': 'ready', 'api_version': '0.2.0'}


@v1_router.get('/events/active', response_model=Event)
def get_active_event(request: Request, user: dict = Depends(get_current_user)):
    """Return the unique currently active drill event."""
    with closing(request.app.state.db.connect()) as conn:
        row = get_active_event_row(conn)
        return JSONResponse(serialize_event(row), headers={'Cache-Control': 'no-store'})


@v1_router.get('/shelters', response_model=ShelterPage)
def list_shelters(
    request: Request,
    event_id: UUID = Query(...),
    district: TaipeiDistrict | None = Query(None),
    limit: int = Query(50, ge=1, le=100),
    cursor: str | None = Query(None, min_length=1, max_length=512),
    user: dict = Depends(get_current_user),
):
    """List shelters for the active drill event with optional district filter and cursor."""
    with request.app.state.db.transaction() as conn:
        maintain(conn)
        payload = list_event_shelters(
            conn,
            str(event_id),
            district=district,
            limit=limit,
            cursor=cursor,
        )
    return JSONResponse(payload, headers={'Cache-Control': 'no-store'})


@v1_router.post('/routes', status_code=201, response_model=Route)
def create_route(
    request: Request,
    body: RouteInput,
    idempotency_key: str | None = Header(None, alias='Idempotency-Key'),
    user: dict = Depends(get_current_user),
):
    """Create or recalculate an in-app walking route using unified pedestrian rules."""
    if not idempotency_key:
        raise ApiV1Error(
            422,
            'VALIDATION_ERROR',
            '缺少必要的 Idempotency-Key 標頭。',
            details={'field': 'header.Idempotency-Key'},
        )
    key = validate_uuid(idempotency_key, 'header.Idempotency-Key')
    db = request.app.state.db
    user_id = user['user_id']
    method = 'POST'
    path = '/api/v1/routes'
    fingerprint = request_fingerprint(body.model_dump(mode='json'))
    now = utc_now()
    now_str = format_utc(now)
    expires_str = format_utc(now + timedelta(seconds=IDEMPOTENCY_TTL_SECONDS))

    with db.transaction() as conn:
        maintain(conn)
        request.app.state.road_conditions.maintain(conn)
        existing = conn.execute(
            """
            SELECT * FROM v1_idempotency_keys
            WHERE user_id = ? AND method = ? AND path = ? AND idempotency_key = ?
            """,
            (user_id, method, path, key),
        ).fetchone()
        if existing and parse_utc(existing['expires_at']) > now:
            if existing['status'] == 'in_progress':
                raise ApiV1Error(409, 'REQUEST_IN_PROGRESS', '相同請求仍在處理中，請稍後重試。')
            if existing['request_hash'] != fingerprint:
                raise ApiV1Error(
                    409, 'IDEMPOTENCY_KEY_REUSED', '相同的 Idempotency-Key 不可用於不同請求內容。'
                )
            return JSONResponse(
                json.loads(existing['response_json']),
                status_code=int(existing['status_code']),
                headers={'Cache-Control': 'no-store'},
            )
        conn.execute(
            'INSERT OR REPLACE INTO v1_idempotency_keys VALUES (?,?,?,?,?,?,?,?,?,?)',
            (
                user_id,
                method,
                path,
                key,
                fingerprint,
                'in_progress',
                None,
                None,
                now_str,
                expires_str,
            ),
        )

    try:
        graph = _require_graph(request)
        with closing(db.connect()) as conn:
            planned = plan_route_candidate(conn, graph, body, user_id)

        with db.transaction() as conn:
            maintain(conn)
            request.app.state.road_conditions.maintain(conn)
            route_payload = persist_planned_route(conn, planned, user_id)
            conn.execute(
                """
                UPDATE v1_idempotency_keys
                SET status = 'completed', status_code = 201, response_json = ?
                WHERE user_id = ? AND method = ? AND path = ? AND idempotency_key = ?
                """,
                (
                    json.dumps(route_payload, ensure_ascii=False),
                    user_id,
                    method,
                    path,
                    key,
                ),
            )
        return JSONResponse(route_payload, status_code=201, headers={'Cache-Control': 'no-store'})
    except Exception:
        with db.transaction() as conn:
            conn.execute(
                """
                DELETE FROM v1_idempotency_keys
                WHERE user_id = ? AND method = ? AND path = ? AND idempotency_key = ? AND status = 'in_progress'
                """,
                (user_id, method, path, key),
            )
        raise


@v1_router.get('/routes/{route_id}', response_model=Route)
def get_route(
    request: Request,
    route_id: UUID,
    user: dict = Depends(get_current_user),
):
    """Fetch user's route and re-evaluate its status against current routing revision."""
    with request.app.state.db.transaction() as conn:
        maintain(conn)
        request.app.state.road_conditions.maintain(conn)
        payload = refresh_and_get_route(conn, str(route_id), user['user_id'])
    return JSONResponse(payload, headers={'Cache-Control': 'no-store'})
