"""Claude-powered explanations and chat.

The language model is used ONLY to explain and discuss data that deterministic
engines already produced. It has no tools, cannot place/approve orders, cannot
change risk settings, and its output is never parsed into prices or sizes.
If the API is not configured the platform keeps working with template text.
"""
from __future__ import annotations

import json
import logging
import os

import anthropic

from ..config import settings

log = logging.getLogger(__name__)

SYSTEM = """You are the analyst assistant inside GOAT Trade AI, a trading platform where a human must approve every trade.
Hard rules:
- Use ONLY the data provided in the context JSON. Never invent prices, news, events, statistics or signals. If something is not in the context, say it is not available.
- You cannot place, approve, modify or cancel trades and cannot change risk settings. If asked, explain how the user can do it themselves in the app.
- Never promise or imply guaranteed profits. The quality score is a heuristic, not a probability of winning.
- If data is marked simulated, say clearly that it is synthetic test data.
- Prioritise capital protection: highlight risks and reasons a trade could fail.
- Be concise and plain-spoken. This is analysis, not personalised financial advice."""

_client: anthropic.Anthropic | None = None


def available() -> bool:
    if not settings.ai_enabled:
        return False
    return bool(os.getenv("ANTHROPIC_API_KEY") or os.getenv("ANTHROPIC_AUTH_TOKEN") or os.getenv("ANTHROPIC_PROFILE"))


def _get_client() -> anthropic.Anthropic:
    global _client
    if _client is None:
        _client = anthropic.Anthropic(max_retries=2, timeout=60.0)
    return _client


def _ask(messages: list[dict], max_tokens: int = 4000, effort: str = "low") -> str | None:
    if not available():
        return None
    try:
        resp = _get_client().beta.messages.create(
            model=settings.anthropic_model,
            max_tokens=max_tokens,
            system=SYSTEM,
            messages=messages,
            output_config={"effort": effort},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
    except anthropic.RateLimitError:
        log.warning("Claude rate limited")
        return None
    except anthropic.APIStatusError as e:
        log.warning("Claude API error %s: %s", e.status_code, e.message)
        return None
    except anthropic.APIConnectionError as e:
        log.warning("Claude connection error: %s", e)
        return None
    if resp.stop_reason == "refusal":
        return None
    text = "".join(b.text for b in resp.content if b.type == "text").strip()
    return text or None


def explain_proposal(analysis: dict) -> str | None:
    slim = {k: v for k, v in analysis.items() if k not in ("sizing",)}
    prompt = ("Explain this trade setup for the account owner in 120-180 words: what the strategies saw, why the stop and "
              "targets sit where they do, and the most important ways it could fail. Do not restate every number.\n\n"
              f"<context>{json.dumps(slim, default=str)}</context>")
    return _ask([{"role": "user", "content": prompt}], max_tokens=2000)


def chat(question: str, context: dict, history: list[dict] | None = None) -> str:
    msgs = []
    for h in (history or [])[-10:]:
        if h.get("role") in ("user", "assistant") and isinstance(h.get("content"), str):
            msgs.append({"role": h["role"], "content": h["content"][:4000]})
    msgs.append({"role": "user", "content": f"<context>{json.dumps(context, default=str)}</context>\n\n{question[:4000]}"})
    # Conversation must start with a user turn and alternate.
    while msgs and msgs[0]["role"] != "user":
        msgs.pop(0)
    answer = _ask(msgs, max_tokens=4000, effort="medium")
    if answer:
        return answer
    return fallback_chat(question, context)


def fallback_chat(question: str, ctx: dict) -> str:
    acct = ctx.get("account", {})
    lines = ["AI language model not configured (set ANTHROPIC_API_KEY on the server). Here is the deterministic summary:",
             f"- Mode: {acct.get('mode')} | Equity: {acct.get('equity', 0):,.2f} | Daily P&L: {acct.get('daily_pnl', 0):+,.2f}",
             f"- Open positions: {len(acct.get('positions', []))} | Pending approvals: {len(ctx.get('pending_proposals', []))}"]
    gates = ctx.get("risk_gates") or []
    lines.append("- Risk gates: " + ("; ".join(gates) if gates else "none active"))
    return "\n".join(lines)


def strategy_change_rationale(strategy: str, evidence: dict) -> str:
    text = _ask([{"role": "user", "content":
                  "In under 100 words, summarise this walk-forward evidence for a proposed strategy parameter change, "
                  "including the risk that it is overfit.\n" f"<context>{json.dumps(evidence, default=str)}</context>"}],
                max_tokens=1500)
    return text or (f"Walk-forward optimisation of {strategy} selected these parameters most often in-sample and they "
                    "improved out-of-sample expectancy. Out-of-sample gains on limited trades can still be noise.")


def headline_sentiment(headlines: list[str]) -> dict | None:
    """Classify REAL headlines only. Returns None when no LLM or no headlines."""
    if not headlines or not available():
        return None
    text = _ask([{"role": "user", "content":
                  "Classify the overall market sentiment of these real headlines as bullish, bearish, or neutral and give a "
                  "one-sentence reason. Reply as JSON {\"sentiment\":..., \"reason\":...}.\n" + "\n".join(f"- {h}" for h in headlines[:30])}],
                max_tokens=1000)
    if not text:
        return None
    try:
        start, end = text.find("{"), text.rfind("}")
        d = json.loads(text[start:end + 1])
        if d.get("sentiment") in ("bullish", "bearish", "neutral"):
            return {"sentiment": d["sentiment"], "reason": str(d.get("reason", ""))[:300], "source": "llm-on-real-headlines"}
    except (ValueError, json.JSONDecodeError):
        pass
    return None
