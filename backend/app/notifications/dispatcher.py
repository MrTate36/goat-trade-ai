"""Multi-channel notifications.

External channels (Telegram, Discord, email, SMS, push) carry the analysis
summary and a link to the authenticated app. They never contain an approval
action: approving requires logging into the secure interface (plus 2FA for
live trades). Channel credentials are stored encrypted.
"""
from __future__ import annotations

import json
import logging
import smtplib
import threading
from email.message import EmailMessage

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import settings
from ..db import SessionLocal
from ..models import Notification, NotificationChannel
from ..security.core import decrypt_json
from ..services import events

log = logging.getLogger(__name__)

KINDS = {"opportunity", "approval_request", "order_executed", "profit_target", "risk_violation", "system"}

CHANNEL_FIELDS = {
    "telegram": ["bot_token", "chat_id"],
    "discord": ["webhook_url"],
    "email": ["smtp_host", "smtp_port", "smtp_user", "smtp_password", "from_addr", "to_addr"],
    "sms": ["twilio_account_sid", "twilio_auth_token", "from_number", "to_number"],
    "push": ["ntfy_topic_url"],  # ntfy.sh / self-hosted ntfy topic -> native mobile push
}


def _send_telegram(cfg: dict, text: str) -> None:
    httpx.post(f"https://api.telegram.org/bot{cfg['bot_token']}/sendMessage",
               json={"chat_id": cfg["chat_id"], "text": text, "disable_web_page_preview": True}, timeout=10).raise_for_status()


def _send_discord(cfg: dict, text: str) -> None:
    httpx.post(cfg["webhook_url"], json={"content": text[:1900]}, timeout=10).raise_for_status()


def _send_email(cfg: dict, subject: str, text: str) -> None:
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, cfg["from_addr"], cfg["to_addr"]
    msg.set_content(text)
    with smtplib.SMTP(cfg["smtp_host"], int(cfg.get("smtp_port", 587)), timeout=15) as s:
        s.starttls()
        s.login(cfg["smtp_user"], cfg["smtp_password"])
        s.send_message(msg)


def _send_sms(cfg: dict, text: str) -> None:
    sid = cfg["twilio_account_sid"]
    httpx.post(f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json",
               data={"From": cfg["from_number"], "To": cfg["to_number"], "Body": text[:1500]},
               auth=(sid, cfg["twilio_auth_token"]), timeout=10).raise_for_status()


def _send_push(cfg: dict, title: str, text: str, link: str | None) -> None:
    headers = {"Title": title.encode("ascii", "ignore").decode(), "Priority": "high"}
    if link:
        headers["Click"] = link
    httpx.post(cfg["ntfy_topic_url"], content=text.encode(), headers=headers, timeout=10).raise_for_status()


def deliver_external(channel: str, cfg: dict, title: str, body: str, link: str | None) -> None:
    text = f"{title}\n\n{body}" + (f"\n\nReview securely in GOAT Trade AI: {link}" if link else "")
    if channel == "telegram":
        _send_telegram(cfg, text)
    elif channel == "discord":
        _send_discord(cfg, text)
    elif channel == "email":
        _send_email(cfg, f"[GOAT Trade AI] {title}", text)
    elif channel == "sms":
        _send_sms(cfg, text)
    elif channel == "push":
        _send_push(cfg, title, body, link)


def _fanout(user_id: str, title: str, body: str, link: str | None) -> None:
    db = SessionLocal()
    try:
        chans = db.execute(select(NotificationChannel).where(NotificationChannel.user_id == user_id,
                                                             NotificationChannel.enabled.is_(True))).scalars().all()
        for c in chans:
            try:
                deliver_external(c.channel, decrypt_json(c.config_enc), title, body, link)
            except Exception as e:  # never let a notification failure break trading logic
                log.warning("notification via %s failed: %s", c.channel, e)
    finally:
        db.close()


def notify(db: Session, user_id: str, kind: str, title: str, body: str, *, link_path: str | None = None,
           external: bool = True) -> Notification:
    link = f"{settings.public_app_url}{link_path}" if link_path else None
    n = Notification(user_id=user_id, kind=kind, title=title, body=body, link=link_path)
    db.add(n)
    db.commit()
    events.publish(user_id, "notification", {"id": n.id, "kind": kind, "title": title, "body": body, "link": link_path,
                                             "created_at": n.created_at.isoformat()})
    if external:
        threading.Thread(target=_fanout, args=(user_id, title, body, link), daemon=True).start()
    return n


def proposal_message(plan: dict, mode: str) -> tuple[str, str]:
    title = f"{'[PAPER] ' if mode == 'paper' else '[LIVE] '}{plan['direction'].upper()} setup: {plan['symbol']} ({plan['timeframe']})"
    tps = " / ".join(f"{x:.5g}" for x in plan["take_profits"])
    body = (f"{plan['side'].upper()} {plan['quantity']:g} {plan['symbol']} @ ~{plan['entry']:.5g} ({plan['order_type']})\n"
            f"Stop: {plan['stop_loss']:.5g} | Targets: {tps}\n"
            f"Est. loss if stopped: {plan['est_loss']:.2f} | Est. profit at all TPs: {plan['est_profit']:.2f} | "
            f"R:R {plan['risk_reward'][0]}\n"
            f"Strategies: {', '.join(plan['strategy_titles'])}\n"
            f"Setup quality: {plan['quality_score']}/100 (not a win probability)\n"
            + ("SIMULATED DATA - for testing only.\n" if plan.get("simulated") else "")
            + "Approval required in the app. No action will be taken without your explicit approval.")
    return title, body


__all__ = ["notify", "proposal_message", "CHANNEL_FIELDS", "KINDS", "json"]
