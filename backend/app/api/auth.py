from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import audit
from ..config import settings
from ..db import get_db
from ..models import User, as_utc
from ..security.core import (decrypt, encrypt, hash_password, issue_session, new_totp_secret, totp_uri, verify_password,
                             verify_totp)
from ..security.deps import COOKIE, current_user
from ..security.ratelimit import limiter
from ..services.account import ensure_paper_account, get_settings

router = APIRouter(prefix="/api/auth", tags=["auth"])


class Credentials(BaseModel):
    email: EmailStr
    password: str = Field(min_length=12, max_length=256)
    totp_code: str | None = None


def _set_cookie(resp: Response, token: str) -> None:
    resp.set_cookie(COOKIE, token, httponly=True, secure=settings.cookie_secure, samesite="strict",
                    max_age=settings.jwt_ttl_minutes * 60, path="/")


@router.post("/register", dependencies=[Depends(limiter("register", 5, 3600))])
def register(body: Credentials, response: Response, db: Session = Depends(get_db)):
    # Single-owner platform: registration closes once an account exists.
    if not settings.allow_registration or db.execute(select(func.count(User.id))).scalar_one() > 0:
        raise HTTPException(403, "Registration is closed")
    try:
        u = User(email=body.email.lower(), password_hash=hash_password(body.password))
    except ValueError as e:
        raise HTTPException(400, str(e))
    db.add(u)
    db.commit()
    get_settings(db, u.id)
    ensure_paper_account(db, u.id)
    audit.record(db, "auth.register", actor="user", user_id=u.id)
    _set_cookie(response, issue_session(u.id, mfa=False))
    return {"id": u.id, "email": u.email}


@router.post("/login", dependencies=[Depends(limiter("login", 10, 60))])
def login(body: Credentials, request: Request, response: Response, db: Session = Depends(get_db)):
    u = db.execute(select(User).where(User.email == body.email.lower())).scalar_one_or_none()
    now = datetime.now(timezone.utc)
    if u and u.locked_until and as_utc(u.locked_until) > now:
        raise HTTPException(423, "Account temporarily locked after failed attempts")
    if not u or not verify_password(body.password, u.password_hash):
        if u:
            u.failed_logins += 1
            if u.failed_logins >= 5:
                u.locked_until, u.failed_logins = now + timedelta(minutes=15), 0
            db.commit()
            audit.record(db, "auth.login_failed", actor="user", user_id=u.id, payload={"ip": request.client.host if request.client else None})
        raise HTTPException(401, "Invalid email or password")
    if u.totp_enabled:
        if not body.totp_code:
            raise HTTPException(401, detail="TOTP_REQUIRED")
        if not verify_totp(decrypt(u.totp_secret_enc), body.totp_code):
            audit.record(db, "auth.totp_failed", actor="user", user_id=u.id)
            raise HTTPException(401, "Invalid 2FA code")
    u.failed_logins = 0
    db.commit()
    audit.record(db, "auth.login", actor="user", user_id=u.id, payload={"ip": request.client.host if request.client else None})
    _set_cookie(response, issue_session(u.id, mfa=u.totp_enabled))
    return {"id": u.id, "email": u.email, "totp_enabled": u.totp_enabled}


@router.post("/logout")
def logout(response: Response):
    response.delete_cookie(COOKIE, path="/")
    return {"ok": True}


@router.get("/me")
def me(user: User = Depends(current_user), db: Session = Depends(get_db)):
    s = get_settings(db, user.id)
    return {"id": user.id, "email": user.email, "totp_enabled": user.totp_enabled, "mode": s.mode,
            "live_enabled": bool(s.live_enabled_at)}


@router.get("/status")
def status(db: Session = Depends(get_db)):
    return {"registration_open": settings.allow_registration and db.execute(select(func.count(User.id))).scalar_one() == 0}


@router.post("/2fa/setup")
def totp_setup(user: User = Depends(current_user), db: Session = Depends(get_db)):
    if user.totp_enabled:
        raise HTTPException(400, "2FA already enabled")
    secret = new_totp_secret()
    user.totp_secret_enc = encrypt(secret)
    db.commit()
    return {"otpauth_uri": totp_uri(secret, user.email), "secret": secret}


class Code(BaseModel):
    code: str


@router.post("/2fa/enable")
def totp_enable(body: Code, response: Response, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if not user.totp_secret_enc or not verify_totp(decrypt(user.totp_secret_enc), body.code):
        raise HTTPException(400, "Invalid code")
    user.totp_enabled = True
    db.commit()
    audit.record(db, "auth.2fa_enabled", actor="user", user_id=user.id)
    _set_cookie(response, issue_session(user.id, mfa=True))
    return {"ok": True}
