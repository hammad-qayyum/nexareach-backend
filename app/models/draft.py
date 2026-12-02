from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, DateTime, ForeignKey, Index, String, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class Draft(Base):
    """An email someone started writing and hasn't saved or sent yet, saved while they type (auto-draft).

    Kinds: "campaign" (a new campaign's form; `key` is made by the browser), "campaign_edit" (unsaved
    changes to a draft or paused campaign; `key` is its id) and "reply" (an answer on the Replies page; `key`
    is the reply id). `data` is the form exactly as typed, valid or not. Each person has their own drafts.
    """

    __tablename__ = "drafts"
    __table_args__ = (
        UniqueConstraint("user_id", "kind", "key", name="uq_drafts_user_id_kind_key"),
        Index("ix_drafts_reply_id", "reply_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(20))
    key: Mapped[str] = mapped_column(String(64))
    # Set for edits and answers, so deleting the campaign or forgetting the person deletes the draft too.
    campaign_id: Mapped[int | None] = mapped_column(ForeignKey("campaigns.id", ondelete="CASCADE"))
    reply_id: Mapped[int | None] = mapped_column(ForeignKey("replies.id", ondelete="CASCADE"))
    # A name from what's written so far (the campaign name, else its subject, groups or first line).
    title: Mapped[str] = mapped_column(String(200))
    data: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
