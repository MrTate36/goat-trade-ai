"""FastAPI auth dependencies.

Sessions are carried in an HttpOnly, SameSite=Strict cookie. State-changing
requests must also send `X-Requested-With: goat` (CSRF defence in depth: a
cross-site form post cannot set custom headers).
"""
from __future__ import annotations

from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session

from ..db import get_db
from ..models import User
from .core import decode_session

COOKIE = "goat_session"
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def _token_from(request: Request) -> str | None:
    tok = request.cookies.get(COOKIE)
    if tok:
        return tok
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:]
    return None


def current_user(request: Request, db: Session = Depends(get_db)) -> User:
    tok = _token_from(request)
    claims = decode_session(tok) if tok else None
    if not claims:
        raise HTTPException(status_code=401, detail="Not authenticated")
    if request.method not in SAFE_METHODS and request.cookies.get(COOKIE):
        if request.headers.get("x-requested-with") != "goat":
            raise HTTPException(status_code=403, detail="Missing CSRF header")
    user = db.get(User, claims["sub"])
    if not user:
        raise HTTPException(status_code=401, detail="Not authenticated")
    if user.totp_enabled and not claims.get("mfa"):
        raise HTTPException(status_code=401, detail="Two-factor authentication required")
    request.state.user_id = user.id
    return user
