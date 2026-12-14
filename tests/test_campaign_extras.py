"""Mailbox signatures, holidays, copying a campaign and starting it later."""

from datetime import timedelta

from sqlalchemy import select

from app.models import ActivityLog, Campaign, CampaignRecipient, Mailbox, MailboxStatus
from app.services import campaign_start, follow_up_progress, sending
from tests.test_campaigns import TUESDAY_11AM_PKT, ready, smtp  # noqa: F401 (shared fixtures)


def _only_sara(client, ready):
    """Leave everyone but Sara out, so one send_next sends her email."""
    group_id = ready["import"]["group"]["id"]
    leads = client.get(f"/api/groups/{group_id}/leads").json()["items"]
    client.put(
        f"/api/campaigns/{ready['campaign']['id']}/exclusions",
        json={"lead_ids": [x["id"] for x in leads if x["email"] != "sara@acme.com"], "excluded": True},
    )


# --- Signature ----------------------------------------------------------------------------------------


def test_the_signature_goes_under_every_email_and_follow_up(client, db, smtp, ready):
    mailbox_id, campaign_id = ready["mailbox"]["id"], ready["campaign"]["id"]
    r = client.patch(f"/api/mailboxes/{mailbox_id}", json={"signature": "Ali Khan\r\nFastNexa  \n\n"})
    assert r.status_code == 200, r.text
    assert r.json()["signature"] == "Ali Khan\nFastNexa"
    _only_sara(client, ready)
    client.patch(
        f"/api/campaigns/{campaign_id}", json={"follow_ups": [{"delay_days": 3, "body": "Any news?"}]}
    )
    client.post(f"/api/campaigns/{campaign_id}/start")

    assert sending.send_next(db, mailbox_id, TUESDAY_11AM_PKT, smtp) == "sent"
    assert sending.send_next(db, mailbox_id, TUESDAY_11AM_PKT + timedelta(days=3), smtp) == "follow_up_sent"
    first, follow = (m.get_content() for m in smtp.sent)
    assert "Ali Khan\nFastNexa\n" in first
    assert follow.startswith("Any news?\n\nAli Khan\nFastNexa\n")

    log = db.scalar(select(ActivityLog).where(ActivityLog.action == "mailbox.updated"))
    assert log.after == {"signature": "Ali Khan\nFastNexa"}


def test_the_signature_is_escaped_in_html_emails(client, db, smtp, ready):
    mailbox_id, campaign_id = ready["mailbox"]["id"], ready["campaign"]["id"]
    client.patch(f"/api/mailboxes/{mailbox_id}", json={"signature": "Ali <CEO>\nfastnexa.com"})
    _only_sara(client, ready)
    client.patch(
        f"/api/campaigns/{campaign_id}", json={"body": "<p>Hi {{first_name}}</p>", "body_format": "HTML"}
    )
    client.post(f"/api/campaigns/{campaign_id}/start")
    assert sending.send_next(db, mailbox_id, TUESDAY_11AM_PKT, smtp) == "sent"
    html = smtp.sent[0].get_body(preferencelist=("html",)).get_content()
    assert "<p>Ali &lt;CEO&gt;<br>fastnexa.com</p>" in html


def test_preview_shows_the_chosen_mailboxs_signature(client, ready):
    client.patch(f"/api/mailboxes/{ready['mailbox']['id']}", json={"signature": "Ali"})
    r = client.post(
        "/api/campaigns/preview",
        json={"subject": "Hi", "body": "Hello", "mailbox_id": ready["mailbox"]["id"]},
    ).json()
    assert r["versions"][0]["body"].startswith("Hello\n\nAli\n")


# --- Holidays -----------------------------------------------------------------------------------------


def test_nothing_is_sent_on_a_company_holiday(client, db, smtp, ready):
    mailbox_id, campaign_id = ready["mailbox"]["id"], ready["campaign"]["id"]
    r = client.put("/api/settings/holidays", json={"days": ["2026-11-10", "2026-11-10", "2026-12-25"]})
    assert r.json() == {"days": ["2026-11-10", "2026-12-25"]}
    assert client.get("/api/settings/holidays").json() == {"days": ["2026-11-10", "2026-12-25"]}
    client.post(f"/api/campaigns/{campaign_id}/start")
    # Tuesday 10 November in Karachi is a holiday; Wednesday isn't.
    assert sending.send_next(db, mailbox_id, TUESDAY_11AM_PKT, smtp) == "idle"
    assert sending.send_next(db, mailbox_id, TUESDAY_11AM_PKT + timedelta(days=1), smtp) == "sent"


def test_a_campaign_can_add_its_own_days_off(client, db, smtp, ready):
    mailbox_id, campaign_id = ready["mailbox"]["id"], ready["campaign"]["id"]
    r = client.patch(f"/api/campaigns/{campaign_id}", json={"holidays": ["2026-11-10"]})
    assert r.status_code == 200, r.text
    assert r.json()["holidays"] == ["2026-11-10"]
    client.post(f"/api/campaigns/{campaign_id}/start")
    assert sending.send_next(db, mailbox_id, TUESDAY_11AM_PKT, smtp) == "idle"
    # Days off can change while paused, like the sending hours.
    client.post(f"/api/campaigns/{campaign_id}/pause")
    r = client.patch(f"/api/campaigns/{campaign_id}", json={"holidays": []})
    assert r.status_code == 200, r.text
    client.post(f"/api/campaigns/{campaign_id}/resume")
    assert sending.send_next(db, mailbox_id, TUESDAY_11AM_PKT, smtp) == "sent"


def test_follow_up_times_step_over_holidays(client, db, ready):
    campaign = db.get(Campaign, ready["campaign"]["id"])
    # Friday 13 and Saturday 14 November are off: a follow-up due Friday 11:00 can go Sunday at midnight.
    client.put("/api/settings/holidays", json={"days": ["2026-11-13", "2026-11-14"]})
    off = sending.days_off(db, campaign)
    due = TUESDAY_11AM_PKT + timedelta(days=3)
    sends = follow_up_progress.next_send_time(campaign, due, off)
    assert sends is not None and sends.astimezone(sending.ZoneInfo("Asia/Karachi")).isoformat() == (
        "2026-11-15T00:00:00+05:00"
    )


# --- Copy ---------------------------------------------------------------------------------------------


def test_copying_a_campaign_makes_a_new_draft_with_the_same_setup(client, db, smtp, ready):
    mailbox_id, campaign_id = ready["mailbox"]["id"], ready["campaign"]["id"]
    _only_sara(client, ready)
    client.patch(
        f"/api/campaigns/{campaign_id}",
        json={"follow_ups": [{"delay_days": 3, "body": "Any news?"}], "holidays": ["2026-12-25"]},
    )
    client.post(f"/api/campaigns/{campaign_id}/start")
    sending.send_next(db, mailbox_id, TUESDAY_11AM_PKT, smtp)
    source = client.get(f"/api/campaigns/{campaign_id}").json()

    r = client.post(f"/api/campaigns/{campaign_id}/copy")
    assert r.status_code == 201, r.text
    copy = r.json()
    assert copy["id"] != campaign_id and copy["name"] == "Copy of Intro" and copy["status"] == "DRAFT"
    for field in ("subject", "body", "body_format", "follow_ups", "send_days", "timezone", "holidays"):
        assert copy[field] == source[field], field
    assert [g["id"] for g in copy["groups"]] == [g["id"] for g in source["groups"]]
    assert [m["id"] for m in copy["mailboxes"]] == [mailbox_id]
    # The left-out leads come along; nobody has been emailed yet.
    assert copy["excluded_count"] == source["excluded_count"] > 0
    assert copy["counts"]["total"] == 0
    assert db.scalar(select(CampaignRecipient.id).where(CampaignRecipient.campaign_id == copy["id"])) is None
    log = db.scalar(select(ActivityLog).where(ActivityLog.entity_id == str(copy["id"])))
    assert log.action == "campaign.created" and log.after["copied_from"] == campaign_id


# --- Start later --------------------------------------------------------------------------------------


def test_a_scheduled_campaign_starts_by_itself(client, db, admin, ready):
    campaign_id = ready["campaign"]["id"]
    start_at = sending.now() + timedelta(hours=2)
    r = client.post(
        f"/api/campaigns/{campaign_id}/schedule",
        json={"start_at": start_at.isoformat(), "email_again": [], "email_again_all": False},
    )
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "DRAFT" and r.json()["scheduled_by"] == admin.email

    assert campaign_start.start_scheduled(db, start_at - timedelta(minutes=1)) == 0
    assert campaign_start.start_scheduled(db, start_at + timedelta(seconds=30)) == 1
    detail = client.get(f"/api/campaigns/{campaign_id}").json()
    assert detail["status"] == "RUNNING" and detail["scheduled_start_at"] is None
    log = db.scalar(select(ActivityLog).where(ActivityLog.action == "campaign.started"))
    assert log.actor_label == f"{admin.email} (scheduled)"
    assert log.after["scheduled_for"] == start_at.isoformat()


def test_scheduling_checks_the_time_and_can_be_cancelled(client, ready):
    campaign_id = ready["campaign"]["id"]
    for when, error in (
        (timedelta(seconds=30), "schedule_too_soon"),
        (timedelta(days=91), "schedule_too_far"),
    ):
        r = client.post(
            f"/api/campaigns/{campaign_id}/schedule", json={"start_at": (sending.now() + when).isoformat()}
        )
        assert (r.status_code, r.json()["detail"]) == (400, error)
    r = client.post(
        f"/api/campaigns/{campaign_id}/schedule", json={"start_at": "2027-01-01T09:00:00"}
    )  # no timezone
    assert r.status_code == 422
    start_at = sending.now() + timedelta(days=1)
    client.post(f"/api/campaigns/{campaign_id}/schedule", json={"start_at": start_at.isoformat()})
    r = client.delete(f"/api/campaigns/{campaign_id}/schedule")
    assert r.status_code == 200 and r.json()["scheduled_start_at"] is None


def test_a_scheduled_start_that_cant_go_ahead_stays_a_draft(client, db, ready):
    campaign_id = ready["campaign"]["id"]
    start_at = sending.now() + timedelta(hours=1)
    client.post(f"/api/campaigns/{campaign_id}/schedule", json={"start_at": start_at.isoformat()})
    # The mailbox got disconnected meanwhile.
    db.get(Mailbox, ready["mailbox"]["id"]).status = MailboxStatus.ERROR
    db.flush()
    assert campaign_start.start_scheduled(db, start_at) == 0
    detail = client.get(f"/api/campaigns/{campaign_id}").json()
    assert detail["status"] == "DRAFT" and detail["scheduled_start_at"] is None
    assert detail["scheduled_start_failed"] == "no_active_mailbox"
    log = db.scalar(select(ActivityLog).where(ActivityLog.action == "campaign.scheduled_start_failed"))
    assert log.after["reason"] == "no_active_mailbox"


def test_starting_now_clears_a_schedule(client, ready):
    campaign_id = ready["campaign"]["id"]
    client.post(
        f"/api/campaigns/{campaign_id}/schedule",
        json={"start_at": (sending.now() + timedelta(days=1)).isoformat()},
    )
    r = client.post(f"/api/campaigns/{campaign_id}/start")
    assert r.json()["status"] == "RUNNING" and r.json()["scheduled_start_at"] is None
