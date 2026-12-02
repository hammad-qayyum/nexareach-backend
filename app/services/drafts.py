"""Auto-drafts: what someone is writing (a new campaign, changes to one, an answer to a reply), saved while
they type and when they leave, so nothing half-written is lost. The browser keeps a copy too (the frontend's
use-auto-draft); this is the copy that follows the person to any computer.

A draft is only the form as typed: it never sends anything and never changes a campaign. It goes away when
its email is saved or sent (the endpoints doing that delete it), or when the person discards it.
"""

import json
import re
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.models import Campaign, Draft, LeadGroup, Reply

KINDS = ("campaign", "campaign_edit", "reply")
KEY = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
MAX_BYTES = 300_000  # a long HTML email with follow-ups fits easily
TITLE_LENGTH = 80
# The team's clock, for "Untitled draft, 2 Dec 14:05".
LOCAL_TIME = ZoneInfo("Asia/Karachi")

_SPINTAX = re.compile(r"\{([^{}|]*)\|[^{}]*\}")  # {Quick|Short} → Quick
_VARIABLE = re.compile(r"\{\{\s*([\w.]+)\s*(?:\|([^}]*))?\}\}")  # {{company|your team}} → your team
_TAG = re.compile(r"<[^>]+>")
_LINE_BREAK = re.compile(r"<\s*(?:br|/p|/div|/li|/h[1-6])\b[^>]*>", re.IGNORECASE)  # where HTML starts a line


def readable(text: str) -> str:
    """A template as a person would read it: the first spintax option, a variable's fallback (else its name),
    no HTML tags, one line."""
    text = _VARIABLE.sub(lambda m: (m.group(2) or m.group(1).replace("_", " ")).strip(), text or "")
    text = _SPINTAX.sub(lambda m: m.group(1), text)
    text = _TAG.sub(" ", text)
    return " ".join(text.split())


def _short(text: str) -> str:
    return text if len(text) <= TITLE_LENGTH else text[: TITLE_LENGTH - 1].rstrip() + "…"


def title_for(
    db: Session,
    kind: str,
    data: dict[str, Any],
    *,
    reply: Reply | None = None,
    campaign: Campaign | None = None,
    at: datetime,
) -> str:
    """A temporary name from what's written so far. Plain rules, nothing guessed: the campaign name, else the
    subject, else the lead groups, else the message's first line, else the date."""
    if kind == "reply" and reply is not None:
        return _short(f"Answer to {reply.from_name or reply.from_email}")
    if kind == "campaign_edit" and campaign is not None:
        return _short(f"{campaign.name} (unsaved changes)")
    name = " ".join(str(data.get("name") or "").split())
    if name:
        return _short(name)
    subject = readable(str(data.get("subject") or ""))
    if subject:
        return _short(subject)
    group_ids = [g for g in data.get("group_ids") or [] if isinstance(g, int)]
    if group_ids:
        names = db.scalars(
            select(LeadGroup.name).where(LeadGroup.id.in_(group_ids)).order_by(LeadGroup.name)
        ).all()
        if names:
            return _short(f"Campaign to {', '.join(names)}")
    for line in readable_lines(str(data.get("body") or "")):
        return _short(line)
    local = at.astimezone(LOCAL_TIME)
    return f"Untitled draft, {local.day} {local:%b %H:%M}"


def readable_lines(body: str) -> list[str]:
    """The message's lines with words in them, skipping a greeting like "Hi {{first_name}},"."""
    lines = [readable(line) for line in _LINE_BREAK.sub("\n", body).split("\n")]
    words = [line for line in lines if line]
    if words and len(words[0].split()) <= 3 and words[0].endswith(","):
        words = words[1:]  # "Hi there," says nothing about the campaign
    return words


def size_ok(data: dict[str, Any]) -> bool:
    return len(json.dumps(data, ensure_ascii=False).encode()) <= MAX_BYTES


def save(
    db: Session,
    user_id: int,
    kind: str,
    key: str,
    data: dict[str, Any],
    title: str,
    at: datetime,
    *,
    campaign_id: int | None = None,
    reply_id: int | None = None,
) -> Draft:
    """Create or replace this person's draft. The caller commits."""
    values = {
        "title": title[:200],
        "data": data,
        "updated_at": at,
        "campaign_id": campaign_id,
        "reply_id": reply_id,
    }
    db.execute(
        insert(Draft)
        .values(user_id=user_id, kind=kind, key=key, created_at=at, **values)
        .on_conflict_do_update(constraint="uq_drafts_user_id_kind_key", set_=values)
    )
    return db.scalars(
        select(Draft).where(Draft.user_id == user_id, Draft.kind == kind, Draft.key == key)
    ).one()


def remove(db: Session, user_id: int, kind: str, key: str | int | None) -> None:
    """The email was saved, sent or discarded: its draft goes. The caller commits."""
    if key is None or str(key) == "":
        return
    db.execute(delete(Draft).where(Draft.user_id == user_id, Draft.kind == kind, Draft.key == str(key)))
