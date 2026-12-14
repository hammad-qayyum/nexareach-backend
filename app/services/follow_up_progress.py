"""Where a campaign's follow-ups stand: what each step sent, who is due when, and why some stopped.

Read-only: built from campaign_recipients (each person's next follow-up) and follow_up_emails (each one
tried).
A person's next follow-up is step follow_ups_sent + 1, due at next_follow_up_at; it goes out at the first
moment after that inside the sending hours (and the daily limits), so "due" is the earliest it can go.
"""

from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import Date, cast, func, select
from sqlalchemy.orm import Session

from app.models import Campaign, CampaignRecipient, FollowUpEmail, FollowUpStatus, RecipientStatus
from app.services.sending import days_off, in_window_at

# How far ahead to look for the next open sending hour.
_WINDOW_SEARCH_HOURS = 60 * 24  # long enough to step over a few weeks of holidays


@dataclass
class StepProgress:
    step: int
    # None when the step was removed after some of it went out.
    delay_days: int | None
    sent: int = 0
    failed: int = 0
    # Being handed to the mail server right now.
    sending: int = 0
    # A temporary error: tried again shortly (they are also counted in due_now or scheduled).
    retrying: int = 0
    # Next in line for this step and already due: they go out during sending hours.
    due_now: int = 0
    # Next in line for this step, due later.
    scheduled: int = 0
    # When the first and the last of them are due.
    first_due_at: datetime | None = None
    last_due_at: datetime | None = None
    # When the first of them can actually go: first_due_at moved into the sending hours.
    sends_from: datetime | None = None
    first_sent_at: datetime | None = None
    last_sent_at: datetime | None = None
    # Still on an earlier step (or waiting for the opening email): they reach this step later.
    coming_later: int = 0


@dataclass
class DayPlan:
    # The day in the campaign's timezone.
    day: date
    step: int
    count: int


@dataclass
class Progress:
    enabled: bool
    timezone: str
    steps: list[StepProgress]
    # The lowest step someone is waiting for (None when nobody is).
    current_step: int | None
    # The earliest moment a follow-up can go out (None when nothing is planned).
    next_at: datetime | None
    # People with a follow-up still to come, and how many follow-up emails are left in all.
    people_in_progress: int
    emails_left: int
    # Opening emails not sent yet: these people start the follow-ups later.
    waiting_for_first_email: int
    # Got every follow-up.
    finished: int
    # Why follow-ups stopped early, e.g. {"replied": 3, "opted_out": 1}.
    stopped: dict[str, int] = field(default_factory=dict)
    # Due follow-ups per day and step, earliest first; overdue ones are on today.
    by_day: list[DayPlan] = field(default_factory=list)


def next_send_time(campaign: Campaign, at: datetime, off: Collection[date] = ()) -> datetime | None:
    """The first moment at or after `at` inside the campaign's sending hours and not on a day off
    (campaign timezone)."""
    zone = campaign.timezone
    if in_window_at(campaign, zone, at, off):
        return at
    hour = at.astimezone(ZoneInfo(zone)).replace(minute=0, second=0, microsecond=0)
    for k in range(1, _WINDOW_SEARCH_HOURS + 1):
        candidate = hour + timedelta(hours=k)
        if in_window_at(campaign, zone, candidate, off):
            return candidate
    return None


def progress(db: Session, campaign: Campaign, at: datetime) -> Progress:
    configured = campaign.follow_ups or []
    enabled = campaign.follow_ups_enabled and bool(configured)
    total_steps = len(configured) if campaign.follow_ups_enabled else 0
    mine = CampaignRecipient.campaign_id == campaign.id
    off = days_off(db, campaign)

    # What went out (or was tried), per step.
    tried: dict[int, StepProgress] = {}

    def step_of(n: int) -> StepProgress:
        if n not in tried:
            delay = int(configured[n - 1]["delay_days"]) if n <= len(configured) else None
            tried[n] = StepProgress(step=n, delay_days=delay)
        return tried[n]

    for n in range(1, len(configured) + 1):
        step_of(n)
    for n, st, count, first, last in db.execute(
        select(
            FollowUpEmail.step,
            FollowUpEmail.status,
            func.count(),
            func.min(FollowUpEmail.sent_at),
            func.max(FollowUpEmail.sent_at),
        )
        .where(FollowUpEmail.campaign_id == campaign.id)
        .group_by(FollowUpEmail.step, FollowUpEmail.status)
    ):
        s = step_of(n)
        if st == FollowUpStatus.SENT:
            s.sent, s.first_sent_at, s.last_sent_at = count, first, last
        elif st == FollowUpStatus.FAILED:
            s.failed = count
        elif st == FollowUpStatus.SENDING:
            s.sending = count
        elif st == FollowUpStatus.WAITING:
            s.retrying = count

    # Who is next in line for which step, and when.
    next_step = CampaignRecipient.follow_ups_sent + 1
    planned = CampaignRecipient.next_follow_up_at.is_not(None)
    for n, due, later, first, last in db.execute(
        select(
            next_step,
            func.count().filter(CampaignRecipient.next_follow_up_at <= at),
            func.count().filter(CampaignRecipient.next_follow_up_at > at),
            func.min(CampaignRecipient.next_follow_up_at),
            func.max(CampaignRecipient.next_follow_up_at),
        )
        .where(mine, planned)
        .group_by(next_step)
    ):
        s = step_of(n)
        s.due_now, s.scheduled, s.first_due_at, s.last_due_at = due, later, first, last
        s.sends_from = next_send_time(campaign, max(first, at), off)

    waiting_first = (
        db.scalar(
            select(func.count()).where(
                mine, CampaignRecipient.status.in_([RecipientStatus.WAITING, RecipientStatus.SENDING])
            )
        )
        or 0
    )
    steps = [tried[n] for n in sorted(tried)]
    ahead = waiting_first if enabled else 0
    for s in steps:
        if s.step <= total_steps:
            s.coming_later = ahead
        ahead += s.due_now + s.scheduled

    in_progress = [s for s in steps if s.due_now + s.scheduled]
    people = sum(s.due_now + s.scheduled for s in in_progress)
    # Each person in progress still gets their next step and every step after it.
    emails_left = sum((s.due_now + s.scheduled) * max(0, total_steps - s.step + 1) for s in in_progress)
    emails_left += waiting_first * total_steps if enabled else 0

    finished = (
        db.scalar(
            select(func.count()).where(
                mine,
                CampaignRecipient.status == RecipientStatus.SENT,
                CampaignRecipient.next_follow_up_at.is_(None),
                CampaignRecipient.follow_up_stop.is_(None),
                CampaignRecipient.follow_ups_sent >= max(total_steps, 1),
            )
        )
        or 0
    )
    stopped = dict(
        db.execute(
            select(CampaignRecipient.follow_up_stop, func.count())
            .where(mine, CampaignRecipient.follow_up_stop.is_not(None))
            .group_by(CampaignRecipient.follow_up_stop)
        ).all()
    )

    # Per day in the campaign's timezone; anything already due counts on today.
    local_due = func.timezone(campaign.timezone, func.greatest(CampaignRecipient.next_follow_up_at, at))
    day = cast(local_due, Date)
    by_day = [
        DayPlan(day=d, step=n, count=count)
        for d, n, count in db.execute(
            select(day, next_step, func.count())
            .where(mine, planned)
            .group_by(day, next_step)
            .order_by(day, next_step)
        )
    ]

    nexts = [s.sends_from for s in in_progress if s.sends_from is not None]
    return Progress(
        enabled=enabled,
        timezone=campaign.timezone,
        steps=steps,
        current_step=in_progress[0].step if in_progress else None,
        next_at=min(nexts) if nexts else None,
        people_in_progress=people,
        emails_left=emails_left,
        waiting_for_first_email=waiting_first,
        finished=finished,
        stopped=stopped,
        by_day=by_day,
    )
