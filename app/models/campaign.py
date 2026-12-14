import enum
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Table,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin, str_enum
from app.models.lead import LeadGroup
from app.models.mailbox import Mailbox

campaign_groups = Table(
    "campaign_groups",
    Base.metadata,
    Column("campaign_id", ForeignKey("campaigns.id", ondelete="CASCADE"), primary_key=True),
    Column("group_id", ForeignKey("lead_groups.id"), primary_key=True),
)

campaign_mailboxes = Table(
    "campaign_mailboxes",
    Base.metadata,
    Column("campaign_id", ForeignKey("campaigns.id", ondelete="CASCADE"), primary_key=True),
    Column("mailbox_id", ForeignKey("mailboxes.id"), primary_key=True, index=True),
)


campaign_exclusions = Table(
    "campaign_exclusions",
    Base.metadata,
    Column("campaign_id", ForeignKey("campaigns.id", ondelete="CASCADE"), primary_key=True),
    Column("lead_id", ForeignKey("leads.id", ondelete="CASCADE"), primary_key=True),
)


class BodyFormat(enum.StrEnum):
    TEXT = "TEXT"
    # Sanitised HTML from the rich text editor; a plain-text copy is generated for the email.
    HTML = "HTML"


class CampaignStatus(enum.StrEnum):
    DRAFT = "DRAFT"
    RUNNING = "RUNNING"
    PAUSED = "PAUSED"
    COMPLETED = "COMPLETED"
    CANCELLED = "CANCELLED"


class Campaign(TimestampMixin, Base):
    __tablename__ = "campaigns"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    status: Mapped[CampaignStatus] = mapped_column(str_enum(CampaignStatus, "campaign_status"))
    # Plain text with {{variables}} and {spin|tax}.
    subject: Mapped[str] = mapped_column(String(998), default="", server_default="")
    body: Mapped[str] = mapped_column(Text, default="", server_default="")
    body_format: Mapped[BodyFormat] = mapped_column(
        str_enum(BodyFormat, "body_format"), default=BodyFormat.TEXT, server_default=BodyFormat.TEXT.value
    )

    # Pause between two emails from the same mailbox, picked at random in this range.
    gap_min_seconds: Mapped[int] = mapped_column(Integer, default=300, server_default="300")
    gap_max_seconds: Mapped[int] = mapped_column(Integer, default=600, server_default="600")
    # Sending window, in the campaign's timezone. Days are 0 = Monday … 6 = Sunday; end_hour is exclusive.
    timezone: Mapped[str] = mapped_column(String(64))
    send_days: Mapped[list[int]] = mapped_column(JSONB)
    start_hour: Mapped[int] = mapped_column(Integer)
    end_hour: Mapped[int] = mapped_column(Integer)
    # Apply the days/hours window in each lead's own timezone (falls back to `timezone` when unknown).
    use_lead_timezone: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # Follow-up emails, in order: [{"delay_days": 3, "body": "plain text"}]. Each goes out delay_days after
    # the previous email to that person, from the same mailbox, as a reply in the same thread, and they
    # stop as soon as the person replies, bounces or opts out (see app.services.sending and replies).
    follow_ups: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list, server_default="[]")
    # Follow-ups are optional: switched off, the steps above are kept but nothing is sent.
    follow_ups_enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    # Extra days off for this campaign (ISO dates, "2026-12-25"), on top of the company-wide holidays in
    # Settings. Nothing is sent on a day off, in the timezone the sending hours are counted in.
    holidays: Mapped[list[str]] = mapped_column(JSONB, default=list, server_default="[]")
    # Start later: a draft starts by itself at this time (the worker checks every minute).
    scheduled_start_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # {"email_again": [lead ids], "email_again_all": bool, "by_user_id": id, "by": email} while scheduled;
    # {"failed": code, "failed_at": iso} when the scheduled start couldn't go ahead.
    scheduled_start: Mapped[dict[str, Any] | None] = mapped_column(JSONB)

    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Running campaigns that share a mailbox take turns: the one that sent least recently goes next.
    last_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Deals' service for this campaign's leads (a key from Deals' /services, e.g. "vapt"), sent at handover.
    deals_service_key: Mapped[str | None] = mapped_column(String(50))
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))

    groups: Mapped[list[LeadGroup]] = relationship(secondary=campaign_groups)
    mailboxes: Mapped[list[Mailbox]] = relationship(secondary=campaign_mailboxes)


class RecipientStatus(enum.StrEnum):
    WAITING = "WAITING"
    # Committed just before the email is handed to the mail server, so a crash mid-send can't lose
    # track of it (and it is never sent twice; see sending.recover_interrupted).
    SENDING = "SENDING"
    SENT = "SENT"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"
    CANCELLED = "CANCELLED"
    # On Deals' do-not-email list (a lead, client, Lost, Meta ad lead or opt-out there): never emailed.
    # skip_reason holds Deals' reason. Someone already emailed keeps SENT; only their follow-ups stop.
    BLOCKED_BY_DEALS = "BLOCKED_BY_DEALS"
    # Replied with interest and handed to Deals as a lead (step 4): the opening email was sent; Deals' sales
    # team takes it from here and NexaReach stops every follow-up.
    HANDED_TO_DEALS = "HANDED_TO_DEALS"


# Statuses of someone whose opening email went out: daily limits, the 30-day rule, the company limit,
# reports and reply checking all count both.
EMAILED = (RecipientStatus.SENT, RecipientStatus.HANDED_TO_DEALS)


class CampaignRecipient(Base):
    """One lead in a started campaign. The list is fixed when the campaign starts."""

    __tablename__ = "campaign_recipients"
    __table_args__ = (
        Index("ix_campaign_recipients_campaign_status", "campaign_id", "status"),
        Index("ix_campaign_recipients_email_sent_at", "email", "sent_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    campaign_id: Mapped[int] = mapped_column(ForeignKey("campaigns.id", ondelete="CASCADE"))
    # None once the person was forgotten (GDPR); the row stays, without their address or the text.
    lead_id: Mapped[int | None] = mapped_column(ForeignKey("leads.id"))
    email: Mapped[str] = mapped_column(String(320))
    status: Mapped[RecipientStatus] = mapped_column(str_enum(RecipientStatus, "recipient_status"))
    skip_reason: Mapped[str | None] = mapped_column(String(50))
    mailbox_id: Mapped[int | None] = mapped_column(ForeignKey("mailboxes.id"))
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # Set after a temporary failure: not retried before this time.
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    send_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    message_id: Mapped[str | None] = mapped_column(String(300))
    smtp_response: Mapped[str | None] = mapped_column(String(1000))
    error: Mapped[str | None] = mapped_column(String(1000))
    # The exact text that went out.
    subject_sent: Mapped[str | None] = mapped_column(String(998))
    # The subject as written after spintax, before names were filled in: the "email version" in reports.
    subject_version: Mapped[str | None] = mapped_column(String(998))
    body_sent: Mapped[str | None] = mapped_column(Text)
    html_sent: Mapped[str | None] = mapped_column(Text)
    # Copy in the mailbox's Sent folder: None = not attempted (no IMAP set up), True/False = result.
    sent_copy_saved: Mapped[bool | None] = mapped_column(Boolean)
    # Why the Sent copy couldn't be saved, in plain words.
    sent_copy_error: Mapped[str | None] = mapped_column(String(1000))
    # Follow-ups: how many went out, and when the next one is due (None = none planned).
    follow_ups_sent: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    next_follow_up_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    # When the person answered (found in the mailbox's inbox, or marked by hand).
    replied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Why follow-ups stopped early: replied, opted_out, bounced, do_not_contact, failed, cancelled, forgotten.
    follow_up_stop: Mapped[str | None] = mapped_column(String(50))
    # What happened after it left (app.services.delivery): None until something is known beyond "sent".
    delivery_status: Mapped[str | None] = mapped_column(String(20))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class FollowUpStatus(enum.StrEnum):
    # Committed before the mail server is contacted, like RecipientStatus.SENDING.
    SENDING = "SENDING"
    # A temporary error: tried again after recipient.next_follow_up_at.
    WAITING = "WAITING"
    SENT = "SENT"
    FAILED = "FAILED"


class FollowUpEmail(Base):
    """One follow-up email to one recipient (step 1 is the first follow-up after the opening email)."""

    __tablename__ = "follow_up_emails"
    __table_args__ = (
        UniqueConstraint("recipient_id", "step", name="uq_follow_up_emails_recipient_step"),
        Index("ix_follow_up_emails_mailbox_sent_at", "mailbox_id", "sent_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    recipient_id: Mapped[int] = mapped_column(ForeignKey("campaign_recipients.id", ondelete="CASCADE"))
    campaign_id: Mapped[int] = mapped_column(ForeignKey("campaigns.id", ondelete="CASCADE"), index=True)
    step: Mapped[int] = mapped_column(Integer)
    status: Mapped[FollowUpStatus] = mapped_column(str_enum(FollowUpStatus, "follow_up_status"))
    mailbox_id: Mapped[int | None] = mapped_column(ForeignKey("mailboxes.id"))
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    send_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    message_id: Mapped[str | None] = mapped_column(String(300))
    smtp_response: Mapped[str | None] = mapped_column(String(1000))
    error: Mapped[str | None] = mapped_column(String(1000))
    subject_sent: Mapped[str | None] = mapped_column(String(998))
    body_sent: Mapped[str | None] = mapped_column(Text)
    sent_copy_saved: Mapped[bool | None] = mapped_column(Boolean)
    sent_copy_error: Mapped[str | None] = mapped_column(String(1000))
    delivery_status: Mapped[str | None] = mapped_column(String(20))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
