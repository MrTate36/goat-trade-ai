"""Passwords (bcrypt), session tokens (JWT), TOTP 2FA and the credential vault."""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
from datetime import datetime, timedelta, timezone

import bcrypt
import jwt
import pyotp
from cryptography.fernet import Fernet, InvalidToken

from ..config import settings

# ---------------------------------------------------------------- passwords


def hash_password(pw: str) -> str:
    if len(pw) < 12:
        raise ValueError("Password must be at least 12 characters")
    # bcrypt truncates at 72 bytes; pre-hash so long passphrases keep full entropy.
    pre = base64.b64encode(hashlib.sha256(pw.encode()).digest())
    return bcrypt.hashpw(pre, bcrypt.gensalt(rounds=12)).decode()


def verify_password(pw: str, hashed: str) -> bool:
    pre = base64.b64encode(hashlib.sha256(pw.encode()).digest())
    try:
        return bcrypt.checkpw(pre, hashed.encode())
    except ValueError:
        return False


# ---------------------------------------------------------------- sessions

JWT_ALG = "HS256"


def issue_session(user_id: str, *, mfa: bool) -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "sub": user_id,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=settings.jwt_ttl_minutes)).timestamp()),
        "mfa": mfa,
        "jti": secrets.token_hex(8),
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm=JWT_ALG)


def decode_session(token: str) -> dict | None:
    try:
        return jwt.decode(token, settings.jwt_secret, algorithms=[JWT_ALG])
    except jwt.PyJWTError:
        return None


# ---------------------------------------------------------------- vault


def _fernet() -> Fernet:
    return Fernet(settings.vault_key.encode() if isinstance(settings.vault_key, str) else settings.vault_key)


def encrypt(value: str | dict) -> str:
    raw = json.dumps(value) if isinstance(value, dict) else value
    return _fernet().encrypt(raw.encode()).decode()


def decrypt(token: str) -> str:
    try:
        return _fernet().decrypt(token.encode()).decode()
    except InvalidToken as e:  # wrong VAULT_KEY or tampered
        raise RuntimeError("Unable to decrypt stored secret (VAULT_KEY changed?)") from e


def decrypt_json(token: str) -> dict:
    return json.loads(decrypt(token))


# ---------------------------------------------------------------- TOTP


def new_totp_secret() -> str:
    return pyotp.random_base32()


def totp_uri(secret: str, email: str) -> str:
    return pyotp.TOTP(secret).provisioning_uri(name=email, issuer_name="GOAT Trade AI")


def verify_totp(secret: str, code: str | None) -> bool:
    if not code or not code.isdigit():
        return False
    return pyotp.TOTP(secret).verify(code, valid_window=1)


# ---------------------------------------------------------------- misc


def sha256_hex(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def random_token() -> str:
    return secrets.token_urlsafe(32)
