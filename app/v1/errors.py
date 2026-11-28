"""Error envelope and exception handlers for the `/api/v1` API."""

import uuid

from fastapi.responses import JSONResponse


class ApiV1Error(Exception):
    """Structured error matching the OpenAPI v0.2 ``Error`` schema."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        details: dict | None = None,
        headers: dict[str, str] | None = None,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details
        self.headers = headers or {}

    def to_response(self, request_id: str | None = None) -> JSONResponse:
        body: dict = {
            'code': self.code,
            'message': self.message,
            'request_id': request_id or str(uuid.uuid4()),
        }
        if self.details is not None:
            body['details'] = self.details
        headers = {'Cache-Control': 'no-store', **self.headers}
        return JSONResponse(body, status_code=self.status_code, headers=headers)


def v1_error_response(
    status_code: int,
    code: str,
    message: str,
    details: dict | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    return ApiV1Error(status_code, code, message, details, headers).to_response()
