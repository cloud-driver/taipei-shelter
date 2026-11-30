"""Google ID-token verification for ANXING mobile sign-in."""

import os

from google.auth.transport.requests import Request
from google.oauth2 import id_token


class GoogleTokenError(ValueError):
    pass


def verify_google_token(token: str) -> dict:
    audiences = [
        x.strip() for x in os.environ.get('ANXING_GOOGLE_CLIENT_IDS', '').split(',') if x.strip()
    ]
    if not audiences:
        raise RuntimeError('ANXING_GOOGLE_CLIENT_IDS is not configured')
    last_error = None
    for audience in audiences:
        try:
            claims = id_token.verify_oauth2_token(token, Request(), audience=audience)
            if claims.get('iss') not in ('accounts.google.com', 'https://accounts.google.com'):
                raise GoogleTokenError('invalid issuer')
            if not claims.get('sub') or claims.get('email_verified') is not True:
                raise GoogleTokenError('Google account email is not verified')
            return claims
        except GoogleTokenError:
            raise
        except Exception as exc:  # token validation errors vary by google-auth version
            last_error = exc
    raise GoogleTokenError('invalid Google ID token') from last_error


def is_bootstrap_admin(claims: dict) -> bool:
    subs = {
        x.strip() for x in os.environ.get('ANXING_ADMIN_GOOGLE_SUBS', '').split(',') if x.strip()
    }
    emails = {
        x.strip().lower()
        for x in os.environ.get('ANXING_ADMIN_GOOGLE_EMAILS', '').split(',')
        if x.strip()
    }
    return claims.get('sub') in subs or claims.get('email', '').lower() in emails
