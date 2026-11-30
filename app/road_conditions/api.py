"""FastAPI router for the fourth person's v0.2 endpoints."""

import sqlite3
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute

from .integration import Actor
from .models import (
    AdminRoadReport,
    AdminRoadReportPage,
    EdgeId,
    ReportStatus,
    RoadError,
    RoadReport,
    RoadReportInput,
    RoadReviewInput,
    RoadSegments,
    RoadTraffic,
)


def problem_response(request, status, code, message):
    request_id = getattr(request.state, 'request_id', None)
    try:
        request_id = UUID(str(request_id))
    except ValueError:
        request_id = uuid4()
    return JSONResponse(
        {'code': code, 'message': message, 'request_id': str(request_id)},
        status_code=status,
        headers={'Cache-Control': 'no-store'},
    )


class RoadRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def route(request: Request):
            try:
                response = await handle(request)
            except RoadError as error:
                return problem_response(request, error.status, error.code, error.message)
            except RequestValidationError as error:
                for issue in error.errors():
                    if issue['type'] == 'json_invalid':
                        return problem_response(request, 400, 'BAD_REQUEST', 'JSON 格式錯誤')
                if any('gps_fix' in issue['loc'] for issue in error.errors()):
                    return problem_response(request, 422, 'GPS_FIX_INVALID', '定位資料格式錯誤')
                return problem_response(request, 422, 'VALIDATION_ERROR', '路況請求欄位格式錯誤')
            except sqlite3.OperationalError as error:
                code = getattr(error, 'sqlite_errorcode', 0) & 0xFF
                if code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise
                response = problem_response(request, 503, 'SERVICE_UNAVAILABLE', '路況資料庫忙碌')
                response.headers['Retry-After'] = '1'
                return response
            response.headers['Cache-Control'] = 'no-store'
            return response

        return route


def make_road_router(service, authenticate):
    """authenticate is a FastAPI dependency returning Actor from a real App session."""
    router = APIRouter(prefix='/api/v1', route_class=RoadRoute)
    identity = Depends(authenticate)

    @router.get('/road-segments/nearby', response_model=RoadSegments, tags=['路況'])
    def nearby(
        event_id: UUID,
        graph_version: EdgeId,
        lat: Annotated[float, Query(ge=-90, le=90)],
        lon: Annotated[float, Query(ge=-180, le=180)],
        limit: Annotated[int, Query(ge=1, le=10)] = 5,
        _actor: Actor = identity,
    ):
        return service.nearby(event_id, graph_version, lat, lon, limit)

    @router.post(
        '/road-reports',
        status_code=201,
        response_model=RoadReport,
        responses={200: {'model': RoadReport}},
        tags=['路況'],
    )
    def submit(
        body: RoadReportInput,
        response: Response,
        key: Annotated[UUID, Header(alias='Idempotency-Key')],
        actor: Actor = identity,
    ):
        status, report = service.submit(actor, key, body)
        response.status_code = status
        return report

    @router.get('/road-reports/{report_id}', response_model=RoadReport, tags=['路況'])
    def report(report_id: UUID, actor: Actor = identity):
        return service.report(actor, report_id)

    @router.get('/road-segments/{edge_id}/traffic', response_model=RoadTraffic, tags=['路況'])
    def traffic(edge_id: EdgeId, event_id: UUID, graph_version: EdgeId, _actor: Actor = identity):
        return service.traffic(event_id, graph_version, edge_id)

    @router.get('/admin/road-reports', response_model=AdminRoadReportPage, tags=['管理'])
    def queue(
        event_id: UUID,
        status: ReportStatus = 'pending',
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
        cursor: Annotated[str | None, Query(min_length=1, max_length=512)] = None,
        actor: Actor = identity,
    ):
        return service.review_queue(actor, event_id, status, limit, cursor)

    @router.patch('/admin/road-reports/{report_id}', response_model=AdminRoadReport, tags=['管理'])
    def review(report_id: UUID, body: RoadReviewInput, actor: Actor = identity):
        return service.review(actor, report_id, body)

    return router
