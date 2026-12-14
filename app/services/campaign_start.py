"""Starting a campaign: the checks before it starts, the start itself, and "start later" (a draft that starts
by itself at a chosen time; the worker calls start_scheduled every minute).

Starting now and a scheduled start go through the same checks and the same sending.start.
"""

import logging
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import BodyFormat, Campaign, CampaignStatus, MailboxStatus, User
from app.services import deals, mailer, sending
from app.services.app_settings import email_footer
from app.services.audit import SYSTEM, Actor, log_activity
from app.services.deals_client import DealsError
from app.services.email_html import to_text

log = logging.getLogger(__name__)


def has_content(c: Campaign) -> bool:
    body = to_text(c.body) if c.body_format == BodyFormat.HTML else c.body
    return bool(c.subject.strip() and body.strip())


def problem(db: Session, campaign: Campaign) -> str | None:
    """Why this draft can't start (an error code the app explains), or None when it can."""
    if campaign.status != CampaignStatus.DRAFT:
        return "campaign_not_draft"
    if not has_content(campaign):
        return "content_missing"
    if campaign.follow_ups_enabled and any(
        not str(f.get("body", "")).strip() for f in campaign.follow_ups or []
    ):
        return "follow_up_empty"
    if not campaign.groups:
        return "no_groups"
    if not any(m.status == MailboxStatus.ACTIVE for m in campaign.mailboxes):
        return "no_active_mailbox"
    if any(mailer.development_block(m) for m in campaign.mailboxes):
        return "dev_real_mailbox"
    footer = email_footer(db)
    if footer is not None and not footer.postal_address:
        # Every email carries the postal address once the opt-out footer is on (CAN-SPAM).
        return "postal_address_required"
    return None


def run(
    db: Session,
    campaign: Campaign,
    actor: Actor,
    at: datetime,
    *,
    email_again: set[int] | None,
    email_again_all: bool,
    extra_log: dict[str, Any] | None = None,
) -> None:
    """Start it now (call problem() first). Raises DealsError, before anything is saved, when the Deals
    check is on and Deals can't be asked."""
    check = None
    if deals.blocklist_enabled(db):
        # Check 2: Deals itself is asked about every recipient. If it can't be asked, nobody is emailed.
        def check(hashes: list[str]) -> dict[str, tuple[str, datetime | None]]:
            return deals.check_for_start(db, hashes, at)

    campaign.scheduled_start_at = None
    campaign.scheduled_start = None
    sending.start(
        db,
        campaign,
        actor,
        at,
        deals_check=check,
        email_again=email_again,
        email_again_all=email_again_all,
        extra_log=extra_log,
    )


def start_scheduled(db: Session, at: datetime) -> int:
    """Start every draft whose start time has come. Returns how many started.

    One that can't start (a mailbox got disconnected, Deals can't be asked…) stays a draft: its schedule
    is cleared, the reason is kept on the campaign for the app to show, and the activity log says why.
    """
    due = db.scalars(
        select(Campaign.id)
        .where(Campaign.scheduled_start_at.is_not(None), Campaign.scheduled_start_at <= at)
        .order_by(Campaign.scheduled_start_at, Campaign.id)
    ).all()
    started = 0
    for campaign_id in due:
        campaign = db.scalar(
            select(Campaign).where(Campaign.id == campaign_id).with_for_update(skip_locked=True)
        )
        if campaign is None or campaign.scheduled_start_at is None or campaign.scheduled_start_at > at:
            db.rollback()
            continue  # another worker has it, or it was cancelled meanwhile
        choice = campaign.scheduled_start or {}
        user = db.get(User, choice["by_user_id"]) if choice.get("by_user_id") else None
        # The log shows who scheduled it; the start itself happens without them being signed in.
        actor = Actor(user_id=user.id, label=f"{user.email} (scheduled)") if user else SYSTEM
        reason = problem(db, campaign)
        if reason is None:
            try:
                run(
                    db,
                    campaign,
                    actor,
                    at,
                    email_again={int(i) for i in choice.get("email_again", [])},
                    email_again_all=bool(choice.get("email_again_all")),
                    extra_log={"scheduled_for": campaign.scheduled_start_at.isoformat()},
                )
                db.commit()
                started += 1
                continue
            except DealsError as e:
                db.rollback()
                log.warning("campaign %s: scheduled start, Deals check failed: %s", campaign_id, e)
                reason = "deals_check_failed"
                campaign = db.get(Campaign, campaign_id)
                if campaign is None:
                    continue
        _failed(db, campaign, actor, at, reason)
        db.commit()
    return started


def _failed(db: Session, campaign: Campaign, actor: Actor, at: datetime, reason: str) -> None:
    planned = campaign.scheduled_start_at
    campaign.scheduled_start_at = None
    campaign.scheduled_start = {"failed": reason, "failed_at": at.isoformat()}
    log_activity(
        db,
        actor,
        "campaign.scheduled_start_failed",
        entity_type="campaign",
        entity_id=campaign.id,
        after={"reason": reason, "scheduled_for": planned.isoformat() if planned else None},
    )
