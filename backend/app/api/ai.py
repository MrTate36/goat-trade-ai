"""AI chatbot (read-only analyst) and WebSocket stream."""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..ai import llm
from ..db import SessionLocal, get_db
from ..models import TradeProposal, User
from ..risk.engine import account_gates
from ..security.core import decode_session
from ..security.deps import COOKIE, current_user
from ..security.ratelimit import limiter
from ..services import events
from ..services.account import get_risk_config, get_settings, snapshot
from ..signals.scanner import feed_for

router = APIRouter(tags=["ai"])


class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=4000)
    history: list[dict] = []


@router.post("/api/ai/chat", dependencies=[Depends(limiter("chat", 20, 60))])
def chat(body: ChatIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    s = get_settings(db, user.id)
    snap = snapshot(db, user.id, s.mode)
    cfg = get_risk_config(s)
    pending = db.execute(select(TradeProposal).where(TradeProposal.user_id == user.id, TradeProposal.status == "pending_approval")
                         .order_by(TradeProposal.created_at.desc()).limit(5)).scalars().all()
    ctx = {
        "account": {**snap.to_dict(), "positions": [p.__dict__ for p in snap.positions]},
        "risk_config": cfg.model_dump(),
        "risk_gates": [g.message for g in account_gates(snap, cfg)],
        "pending_proposals": [{"id": p.id, **{k: p.analysis.get(k) for k in (
            "symbol", "timeframe", "side", "entry", "stop_loss", "take_profits", "quantity", "quality_score",
            "strategy_titles", "failure_reasons", "evidence", "simulated")}} for p in pending],
        "recent_scanner_observations": [{k: v for k, v in o.items() if k != "votes"} for o in feed_for(user.id, 15)],
    }
    return {"reply": llm.chat(body.message, ctx, body.history), "ai_available": llm.available()}


@router.websocket("/ws")
async def ws(websocket: WebSocket):
    token = websocket.cookies.get(COOKIE)
    claims = decode_session(token) if token else None
    if not claims:
        await websocket.close(code=4401)
        return
    db = SessionLocal()
    try:
        user = db.get(User, claims["sub"])
        if not user or (user.totp_enabled and not claims.get("mfa")):
            await websocket.close(code=4401)
            return
        uid = user.id
    finally:
        db.close()
    await websocket.accept()
    q = events.subscribe(uid)
    try:
        while True:
            try:
                msg = await asyncio.wait_for(q.get(), timeout=25)
                await websocket.send_text(msg)
            except asyncio.TimeoutError:
                await websocket.send_text('{"event":"ping","data":{}}')
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        events.unsubscribe(uid, q)
