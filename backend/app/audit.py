"""Hash-chained append-only audit log.

Every security- or money-relevant event (login, approval, order submit, fill,
risk breach, kill switch, settings change) is recorded. Each row commits to the
previous row's hash so silent edits/deletions are detectable via `verify_chain`.
"""
from __future__ import annotations

import hashlib
import json
import threading
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import AuditLog, utcnow

_lock = threading.Lock()
GENESIS = "0" * 64


def _digest(prev_hash: str, ts: str, user_id: str | None, actor: str, action: str, entity: str | None, payload: dict) -> str:
    body = json.dumps(
        {"prev": prev_hash, "ts": ts, "user": user_id, "actor": actor, "action": action, "entity": entity, "payload": payload},
        sort_keys=True,
        default=str,
        separators=(",", ":"),
    )
    return hashlib.sha256(body.encode()).hexdigest()


def record(db: Session, action: str, *, actor: str = "system", user_id: str | None = None,
           entity: str | None = None, payload: dict[str, Any] | None = None, commit: bool = True) -> AuditLog:
    payload = json.loads(json.dumps(payload or {}, default=str))
    with _lock:
        last = db.execute(select(AuditLog).order_by(AuditLog.id.desc()).limit(1)).scalar_one_or_none()
        prev = last.hash if last else GENESIS
        ts = utcnow()
        h = _digest(prev, ts.isoformat(), user_id, actor, action, entity, payload)
        row = AuditLog(ts=ts, user_id=user_id, actor=actor, action=action, entity=entity,
                       payload=payload, prev_hash=prev, hash=h)
        db.add(row)
        if commit:
            db.commit()
        else:
            db.flush()
    return row


def verify_chain(db: Session) -> tuple[bool, int | None]:
    prev = GENESIS
    for row in db.execute(select(AuditLog).order_by(AuditLog.id)).scalars():
        ts = row.ts if row.ts.tzinfo else row.ts.replace(tzinfo=__import__("datetime").timezone.utc)
        expect = _digest(prev, ts.isoformat(), row.user_id, row.actor, row.action, row.entity, row.payload)
        if row.prev_hash != prev or row.hash != expect:
            return False, row.id
        prev = row.hash
    return True, None
