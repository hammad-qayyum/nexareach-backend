"""Auto-drafts (see app/services/drafts.py): each person's half-written campaigns and answers."""

from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel
from sqlalchemy import select

from app.api.deps import DB, CurrentUser, EditorUser
from app.models import Campaign, CampaignStatus, Draft, Reply
from app.services import drafts
from app.services.sending import now

router = APIRouter(prefix="/drafts", tags=["drafts"])

DraftKind = Literal["campaign", "campaign_edit", "reply"]


class DraftIn(BaseModel):
    data: dict[str, Any]


class DraftOut(BaseModel):
    kind: str
    key: str
    title: str
    campaign_id: int | None
    reply_id: int | None
    created_at: datetime
    updated_at: datetime


class DraftDetail(DraftOut):
    data: dict[str, Any]


def _out(d: Draft) -> DraftOut:
    return DraftOut(
        kind=d.kind,
        key=d.key,
        title=d.title,
        campaign_id=d.campaign_id,
        reply_id=d.reply_id,
        created_at=d.created_at,
        updated_at=d.updated_at,
    )


def _check_key(key: str) -> None:
    if not drafts.KEY.match(key):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "draft_key_invalid")


def _number(key: str) -> int:
    if not key.isdigit():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "draft_key_invalid")
    return int(key)


@router.get("", response_model=list[DraftOut])
def list_drafts(db: DB, user: CurrentUser, kind: DraftKind | None = None) -> list[DraftOut]:
    """Your own drafts, newest first (e.g. kind=campaign for the Campaigns page)."""
    query = select(Draft).where(Draft.user_id == user.id).order_by(Draft.updated_at.desc())
    if kind:
        query = query.where(Draft.kind == kind)
    return [_out(d) for d in db.scalars(query)]


@router.get("/{kind}/{key}", response_model=DraftDetail)
def get_draft(kind: DraftKind, key: str, db: DB, user: CurrentUser) -> DraftDetail:
    _check_key(key)
    draft = db.scalars(
        select(Draft).where(Draft.user_id == user.id, Draft.kind == kind, Draft.key == key)
    ).one_or_none()
    if draft is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "draft_not_found")
    return DraftDetail(**_out(draft).model_dump(), data=draft.data)


@router.put("/{kind}/{key}", response_model=DraftOut)
def save_draft(kind: DraftKind, key: str, body: DraftIn, db: DB, user: EditorUser) -> DraftOut:
    """Save what's written so far (called a moment after typing stops, and when leaving the page)."""
    _check_key(key)
    if not drafts.size_ok(body.data):
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "draft_too_large")
    at = now()
    campaign = reply = None
    if kind == "campaign_edit":
        campaign = db.get(Campaign, _number(key))
        if campaign is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "campaign_not_found")
        if campaign.status not in (CampaignStatus.DRAFT, CampaignStatus.PAUSED):
            raise HTTPException(status.HTTP_409_CONFLICT, "campaign_not_editable")
    elif kind == "reply":
        reply = db.get(Reply, _number(key))
        if reply is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "reply_not_found")
    title = drafts.title_for(db, kind, body.data, reply=reply, campaign=campaign, at=at)
    draft = drafts.save(
        db,
        user.id,
        kind,
        key,
        body.data,
        title,
        at,
        campaign_id=campaign.id if campaign else None,
        reply_id=reply.id if reply else None,
    )
    db.commit()
    return _out(draft)


@router.delete("/{kind}/{key}", status_code=status.HTTP_204_NO_CONTENT)
def delete_draft(kind: DraftKind, key: str, db: DB, user: CurrentUser) -> None:
    """Discard a draft (nothing happens if there isn't one)."""
    _check_key(key)
    drafts.remove(db, user.id, kind, key)
    db.commit()
