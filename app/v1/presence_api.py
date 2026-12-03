import json
from datetime import timedelta
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import JSONResponse
from pydantic import AwareDatetime, Field, field_validator, model_validator

from .common import (
    IDEMPOTENCY_TTL_SECONDS,
    format_utc,
    parse_utc,
    request_fingerprint,
    utc_now,
    validate_uuid,
)
from .crowd import (
    check_gps,
    enqueue,
    invalidate_crowded_routes,
    maintain,
    owned,
    public_visit,
    rating_counts,
    reconcile,
    shelter_row,
    votes_since,
)
from .db import (
    navigation_state,
    require_event_active,
    serialize_shelter,
    update_shelter_crowd_state,
)
from .deps import get_current_user
from .errors import ApiV1Error
from .models import Coordinates, Shelter, StrictModel
from .routing_service import refresh_and_get_route

router = APIRouter(prefix='/api/v1', tags=['演練報到與分流'])


class Fix(StrictModel):
    location: Coordinates
    accuracy_m: float = Field(strict=True, gt=0)
    observed_at: AwareDatetime

    @field_validator('observed_at', mode='before')
    @classmethod
    def utc_timestamp(cls, value):
        if not isinstance(value, str) or not value.endswith('Z'):
            raise ValueError('請提供 UTC 定位時間。')
        return value


class Movement(StrictModel):
    method: Literal['manual', 'gps']
    fixes: tuple[Fix, Fix] | None = None

    @model_validator(mode='after')
    def check_method(self):
        if self.method == 'gps' and self.fixes is None:
            raise ValueError('GPS 需要兩筆定位。')
        if self.method == 'manual' and 'fixes' in self.model_fields_set:
            raise ValueError('手動操作請省略定位。')
        return self


class Arrival(Movement):
    route_id: UUID


class Rating(StrictModel):
    level: int = Field(strict=True, ge=1, le=5)


OverrideAction = Literal['auto', 'force_pause', 'force_allow']


class OverrideInput(StrictModel):
    event_id: UUID
    action: OverrideAction
    reason: str = Field(min_length=1, max_length=200)
    expires_at: AwareDatetime | None

    @field_validator('expires_at', mode='before')
    @classmethod
    def utc_expiry(cls, value):
        if value is not None and (not isinstance(value, str) or not value.endswith('Z')):
            raise ValueError('期限必須是 UTC 時間。')
        return value


class OverrideResult(StrictModel):
    action: OverrideAction
    expires_at: AwareDatetime | None
    shelter: Shelter
    routing_revision: int


@router.patch(
    '/admin/shelters/{shelter_id}/crowd-override',
    response_model=OverrideResult,
    operation_id='overrideShelterCrowdState',
)
def override_crowd(
    request: Request, shelter_id: str, body: OverrideInput, user=Depends(get_current_user)
):
    if user['role'] != 'admin':
        raise ApiV1Error(403, 'FORBIDDEN', '需要管理員權限。')
    eid = str(body.event_id)
    with request.app.state.db.transaction() as conn:
        now = utc_now()
        maintain(conn, now)
        event = require_event_active(conn, eid, now)
        shelter_row(conn, eid, shelter_id)
        expires = body.expires_at
        if (body.action == 'auto') != (expires is None) or (
            expires is not None and not now < expires <= parse_utc(event['ends_at'])
        ):
            raise ApiV1Error(
                422, 'VALIDATION_ERROR', '自動模式需清空期限；人工覆寫期限須位於本次事件內。'
            )
        stamp = expires.isoformat().replace('+00:00', 'Z') if expires else None
        revision = update_shelter_crowd_state(
            conn,
            eid,
            shelter_id,
            crowd_override_action=body.action,
            crowd_override_expires_at=stamp,
        )
        conn.execute(
            'INSERT INTO v1_crowd_override_log(event_id,shelter_id,actor_id,action,reason,changed_at,expires_at) '
            'VALUES (?,?,?,?,?,?,?)',
            (eid, shelter_id, user['user_id'], body.action, body.reason, format_utc(now), stamp),
        )
        shelter = shelter_row(conn, eid, shelter_id)
        invalidate_crowded_routes(conn, shelter, revision, now)
        return dict(
            shelter=serialize_shelter(shelter, now),
            action=body.action,
            expires_at=expires,
            routing_revision=revision,
        )


class CheckIn(StrictModel):
    check_in_id: UUID
    event_id: UUID
    route_id: UUID
    shelter_id: str
    shelter_name: str
    checked_in_at: AwareDatetime
    arrival_method: Literal['manual', 'gps']
    status: Literal['present', 'departed']
    departed_at: AwareDatetime | None
    departure_method: Literal['manual', 'gps', 'event_ended'] | None
    rating_deadline: AwareDatetime
    rating_level: int | None


class CurrentPresence(StrictModel):
    check_in: CheckIn | None


class Occupancy(StrictModel):
    event_id: UUID
    shelter_id: str
    active_app_users: int
    rating_counts: dict[str, int]
    rating_window_started_at: AwareDatetime
    crowd_status: Literal['unknown', 'reported', 'paused']
    navigation_enabled: bool
    routing_revision: int
    as_of: AwareDatetime


def arrive(conn, body, uid, now):
    route = refresh_and_get_route(conn, str(body.route_id), uid)
    if route['check_in_id']:
        return 200, public_visit(owned(conn, route['check_in_id'], uid))
    eid, sid = route['event_id'], route['shelter_id']
    event = require_event_active(conn, eid, now)
    if route['status'] != 'active':
        raise ApiV1Error(409, 'ROUTE_NOT_ACTIVE', '此路線已失效，請重新規劃。')
    visit = conn.execute(
        'SELECT * FROM v1_check_ins WHERE event_id=? AND user_id=? AND departed_at IS NULL',
        (eid, uid),
    ).fetchone()
    if visit and visit['shelter_id'] != sid:
        raise ApiV1Error(409, 'ACTIVE_PRESENCE_EXISTS', '請先從原場所離場。')
    if visit:
        cid = visit['check_in_id']
    else:
        policy = json.loads(event['policy_json'])
        check_gps(body, shelter_row(conn, eid, sid), policy, now)
        cid = str(uuid4())
        deadline = min(
            parse_utc(event['ends_at']), now + timedelta(seconds=policy['rating_window_seconds'])
        )
        conn.execute(
            """
            INSERT INTO v1_check_ins(check_in_id,route_id,user_id,event_id,shelter_id,shelter_name,
            checked_in_at,arrival_method,rating_deadline) VALUES (?,?,?,?,?,?,?,?,?)
        """,
            (
                cid,
                route['route_id'],
                uid,
                eid,
                sid,
                route['shelter_name'],
                format_utc(now),
                body.method,
                format_utc(deadline),
            ),
        )
        enqueue(conn, uid, eid, 'crowd_rating_requested', format_utc(deadline), check_in_id=cid)
    conn.execute(
        "UPDATE v1_routes SET status='completed',check_in_id=? WHERE route_id=?",
        (cid, route['route_id']),
    )
    return (200 if visit else 201), public_visit(owned(conn, cid, uid))


@router.post(
    '/check-ins', status_code=201, response_model=CheckIn, responses={200: {'model': CheckIn}}
)
def check_in(
    request: Request,
    body: Arrival,
    idempotency_key: str = Header(alias='Idempotency-Key'),
    user=Depends(get_current_user),
):
    key = validate_uuid(idempotency_key, 'header.Idempotency-Key')
    uid = user['user_id']
    path = '/api/v1/check-ins'
    fingerprint = request_fingerprint(body.model_dump(mode='json'))
    with request.app.state.db.transaction() as conn:
        now = utc_now()
        old = conn.execute(
            "SELECT * FROM v1_idempotency_keys WHERE user_id=? AND method='POST' AND path=? AND idempotency_key=?",
            (uid, path, key),
        ).fetchone()
        if old and parse_utc(old['expires_at']) > now:
            if old['request_hash'] != fingerprint:
                raise ApiV1Error(409, 'IDEMPOTENCY_KEY_REUSED', '相同識別碼已用於其他操作。')
            if old['status'] == 'in_progress':
                raise ApiV1Error(409, 'REQUEST_IN_PROGRESS', '相同報到請求仍在處理中。')
            return JSONResponse(json.loads(old['response_json']), status_code=old['status_code'])
        maintain(conn, now)
        code, payload = arrive(conn, body, uid, now)
        conn.execute(
            'INSERT OR REPLACE INTO v1_idempotency_keys VALUES (?,?,?,?,?,?,?,?,?,?)',
            (
                uid,
                'POST',
                path,
                key,
                fingerprint,
                'completed',
                code,
                json.dumps(payload),
                format_utc(now),
                format_utc(now + timedelta(seconds=IDEMPOTENCY_TTL_SECONDS)),
            ),
        )
        return JSONResponse(payload, status_code=code)


@router.get('/me/presence', response_model=CurrentPresence)
def presence(request: Request, event_id: UUID, user=Depends(get_current_user)):
    with request.app.state.db.transaction() as conn:
        if not conn.execute(
            'SELECT 1 FROM v1_events WHERE event_id=?', (str(event_id),)
        ).fetchone():
            raise ApiV1Error(404, 'NOT_FOUND', '查無指定演練事件。')
        maintain(conn)
        row = conn.execute(
            'SELECT * FROM v1_check_ins WHERE event_id=? AND user_id=? AND departed_at IS NULL',
            (str(event_id), user['user_id']),
        ).fetchone()
        return {'check_in': public_visit(row) if row else None}


@router.get('/check-ins/{check_in_id}', response_model=CheckIn)
def get_visit(request: Request, check_in_id: UUID, user=Depends(get_current_user)):
    with request.app.state.db.transaction() as conn:
        maintain(conn)
        return public_visit(owned(conn, str(check_in_id), user['user_id']))


@router.put('/check-ins/{check_in_id}/departure', response_model=CheckIn)
def depart(request: Request, check_in_id: UUID, body: Movement, user=Depends(get_current_user)):
    with request.app.state.db.transaction() as conn:
        now = utc_now()
        maintain(conn, now)
        cid, uid = str(check_in_id), user['user_id']
        visit = owned(conn, cid, uid)
        if not visit['departed_at']:
            event = require_event_active(conn, visit['event_id'], now)
            check_gps(
                body,
                shelter_row(conn, visit['event_id'], visit['shelter_id']),
                json.loads(event['policy_json']),
                now,
                departing=True,
            )
            conn.execute(
                'UPDATE v1_check_ins SET departed_at=?,departure_method=? WHERE check_in_id=?',
                (format_utc(now), body.method, cid),
            )
        return public_visit(owned(conn, cid, uid))


@router.put('/check-ins/{check_in_id}/crowd-rating', response_model=CheckIn)
def rate(request: Request, check_in_id: UUID, body: Rating, user=Depends(get_current_user)):
    with request.app.state.db.transaction() as conn:
        now = utc_now()
        cid, uid = str(check_in_id), user['user_id']
        visit = owned(conn, cid, uid)
        if visit['rating_level'] is not None:
            if visit['rating_level'] != body.level:
                raise ApiV1Error(409, 'RATING_ALREADY_SUBMITTED', '此筆報到已完成評分。')
            return public_visit(visit)
        if now >= parse_utc(visit['rating_deadline']):
            raise ApiV1Error(409, 'RATING_WINDOW_CLOSED', '評分期限已過。')
        event = require_event_active(conn, visit['event_id'], now)
        conn.execute(
            'UPDATE v1_check_ins SET rating_level=?,rated_at=?, '
            'rating_order=(SELECT coalesce(max(rating_order),0)+1 FROM v1_check_ins) WHERE check_in_id=?',
            (body.level, format_utc(now), cid),
        )
        reconcile(conn, event, visit['shelter_id'], now)
        return public_visit(owned(conn, cid, uid))


@router.get('/shelters/{shelter_id}/occupancy', response_model=Occupancy)
def occupancy(request: Request, shelter_id: str, event_id: UUID, user=Depends(get_current_user)):
    eid = str(event_id)
    with request.app.state.db.transaction() as conn:
        now = utc_now()
        maintain(conn, now)
        event = require_event_active(conn, eid, now)
        row = shelter_row(conn, eid, shelter_id)
        window = json.loads(event['policy_json'])['crowd_window_seconds']
        counts = rating_counts(
            votes_since(conn, eid, shelter_id, format_utc(now - timedelta(seconds=window)))
        )
        present = conn.execute(
            'SELECT count(*) FROM v1_check_ins WHERE event_id=? AND shelter_id=? AND departed_at IS NULL',
            (eid, shelter_id),
        ).fetchone()[0]
        enabled, _, crowd = navigation_state(row, now)
        return dict(
            event_id=eid,
            shelter_id=shelter_id,
            active_app_users=present,
            rating_counts=counts,
            rating_window_started_at=format_utc(now - timedelta(seconds=window)),
            crowd_status=crowd,
            navigation_enabled=enabled,
            routing_revision=event['routing_revision'],
            as_of=format_utc(now),
        )
