from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
from datetime import datetime, timedelta, timezone

SESSION_TTL = timedelta(hours=12)
LOGIN_TTL = timedelta(minutes=10)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def new_token() -> str:
    return secrets.token_urlsafe(32)


def sign_session(payload: dict, secret: str) -> str:
    body = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8")).decode("ascii")
    signature = hmac.new(secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{body}.{signature}"


def read_session(value: str | None, secret: str, now: datetime | None = None) -> dict | None:
    if not value or "." not in value:
        return None
    body, signature = value.rsplit(".", 1)
    expected = hmac.new(secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected):
        return None
    try:
        payload = json.loads(base64.urlsafe_b64decode(body.encode("ascii")))
    except (ValueError, json.JSONDecodeError):
        return None
    moment = now or datetime.now(timezone.utc)
    expires = datetime.fromtimestamp(int(payload["exp"]), timezone.utc)
    if expires <= moment:
        return None
    return payload


def session_payload(user_id: int, secret: str, now: datetime | None = None) -> tuple[str, str]:
    moment = now or datetime.now(timezone.utc)
    csrf = secrets.token_urlsafe(24)
    payload = {"uid": user_id, "exp": int((moment + SESSION_TTL).timestamp()), "csrf": csrf}
    return sign_session(payload, secret), csrf


def csrf_ok(form_token: str | None, session_token: str | None) -> bool:
    if not form_token or not session_token:
        return False
    return hmac.compare_digest(form_token, session_token)
