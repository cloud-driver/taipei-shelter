"""Firebase Cloud Messaging HTTP v1 sender using Google service credentials."""

import json
import os

import httpx
from google.auth.transport.requests import Request
from google.oauth2 import service_account

FCM_SCOPE = 'https://www.googleapis.com/auth/firebase.messaging'


def access_token():
    raw = os.environ.get('ANXING_FCM_CREDENTIALS_JSON')
    if raw:
        credentials = service_account.Credentials.from_service_account_info(
            json.loads(raw), scopes=[FCM_SCOPE]
        )
    else:
        path = os.environ.get('ANXING_FCM_CREDENTIALS_FILE')
        if not path:
            raise RuntimeError('FCM service account credentials are not configured')
        credentials = service_account.Credentials.from_service_account_file(
            path, scopes=[FCM_SCOPE]
        )
    credentials.refresh(Request())
    return credentials.token


def send_message(
    project_id, token, title, body, data=None, *, dry_run=False, client=None, bearer=None
):
    if not project_id:
        raise RuntimeError('ANXING_FCM_PROJECT_ID is not configured')
    bearer = bearer or access_token()
    payload = {
        'message': {
            'token': token,
            'notification': {'title': title, 'body': body},
            'data': {str(k): str(v) for k, v in (data or {}).items()},
        }
    }
    if dry_run:
        payload['validate_only'] = True
    own = client is None
    client = client or httpx.Client(timeout=20)
    try:
        response = client.post(
            f'https://fcm.googleapis.com/v1/projects/{project_id}/messages:send',
            headers={'Authorization': f'Bearer {bearer}', 'Content-Type': 'application/json'},
            json=payload,
        )
        response.raise_for_status()
        return response.json()
    finally:
        if own:
            client.close()
