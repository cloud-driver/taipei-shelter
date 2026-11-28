"""Shared utilities for UTC RFC 3339 timestamps, cursor pagination, and idempotency."""

import base64
import hashlib
import json
import uuid
from datetime import UTC, datetime

from .errors import ApiV1Error

IDEMPOTENCY_TTL_SECONDS = 24 * 3600


def utc_now() -> datetime:
    """Return current UTC datetime truncated to whole seconds."""
    return datetime.now(UTC).replace(microsecond=0)


def format_utc(value: datetime | float | int) -> str:
    """Format a datetime or UNIX timestamp as UTC RFC 3339 ending with ``Z``."""
    if isinstance(value, (int, float)):
        dt = datetime.fromtimestamp(value, UTC).replace(microsecond=0)
    else:
        dt = value.astimezone(UTC).replace(microsecond=0)
    return dt.isoformat().replace('+00:00', 'Z')


def parse_utc(value: str) -> datetime:
    """Parse an ISO-8601 / RFC 3339 UTC timestamp string into an aware datetime."""
    if value.endswith('Z'):
        value = value[:-1] + '+00:00'
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def encode_cursor(offset: int) -> str:
    payload = json.dumps({'offset': offset}, separators=(',', ':')).encode('utf-8')
    return base64.urlsafe_b64encode(payload).decode('ascii').rstrip('=')


def decode_cursor(cursor: str | None) -> int:
    if cursor is None:
        return 0
    try:
        padded = cursor + '=' * (-len(cursor) % 4)
        raw = base64.urlsafe_b64decode(padded.encode('ascii'))
        data = json.loads(raw.decode('utf-8'))
        offset = data.get('offset')
        if not isinstance(offset, int) or offset < 0:
            raise ValueError('invalid offset')
        return offset
    except Exception as exc:
        raise ApiV1Error(400, 'BAD_REQUEST', '無法讀取 JSON 或查詢游標。') from exc


def validate_uuid(value: str, field_name: str = 'id') -> str:
    try:
        return str(uuid.UUID(value))
    except (ValueError, TypeError, AttributeError) as exc:
        raise ApiV1Error(
            422,
            'VALIDATION_ERROR',
            '欄位格式或範圍不符。',
            details={'field': field_name},
        ) from exc


def request_fingerprint(payload: dict) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()
