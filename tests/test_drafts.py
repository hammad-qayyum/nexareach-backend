"""Auto-drafts: half-written campaigns and answers are kept, per person, until saved, sent or discarded."""

from datetime import UTC, datetime

from sqlalchemy import func, select

from app.models import Draft, Role
from app.services import drafts, mailer, privacy
from app.services.audit import SYSTEM
from tests.test_campaigns import TUESDAY_11AM_PKT, ready, smtp  # noqa: F401 (shared fixtures)
from tests.test_follow_ups import campaign  # noqa: F401
from tests.test_replies import replied  # noqa: F401

NEW = "/api/drafts/campaign/k7f3a9"


def _count(db) -> int:
    return db.scalar(select(func.count()).select_from(Draft))


def test_a_new_campaign_is_kept_while_typing_and_gone_once_saved(client, db, ready):
    half = {
        "name": "",
        "subject": "{Quick|Short} idea for {{company|your website}}",
        "body": "Hi {{first_name}},",
    }
    r = client.put(NEW, json={"data": half})
    assert r.status_code == 200, r.text
    assert r.json()["title"] == "Quick idea for your website"  # a temporary name from the subject
    assert client.get(NEW).json()["data"] == half  # exactly as typed, valid or not
    assert [d["key"] for d in client.get("/api/drafts?kind=campaign").json()] == ["k7f3a9"]

    # Typing more replaces it (one draft per form), and a name wins once there is one.
    r = client.put(NEW, json={"data": {**half, "name": "December IT push"}})
    assert r.json()["title"] == "December IT push" and _count(db) == 1

    # Saving the campaign removes its draft.
    body = {
        "name": "December IT push",
        "subject": "Hi",
        "body": "Hello",
        "group_ids": [ready["import"]["group"]["id"]],
        "mailbox_ids": [ready["mailbox"]["id"]],
        "send_days": [0, 1, 2, 3, 4],
        "start_hour": 9,
        "end_hour": 17,
        "draft_key": "k7f3a9",
    }
    assert client.post("/api/campaigns", json=body).status_code == 201
    assert client.get(NEW).status_code == 404 and _count(db) == 0


def test_temporary_names_follow_what_is_written(db, ready):
    at = datetime(2026, 12, 2, 9, 5, tzinfo=UTC)  # 14:05 in Pakistan
    group = ready["import"]["group"]

    def title(data):
        return drafts.title_for(db, "campaign", data, at=at)

    assert title({"subject": "  ", "group_ids": [group["id"]]}) == f"Campaign to {group['name']}"
    assert title({"body": "Hi {{first_name|there}},\n\nWe build {{need|chatbots}} for IT teams."}) == (
        "We build chatbots for IT teams."
    )
    assert (
        title({"body": "<p>Hello,</p><p>A <b>new</b> website?</p>", "body_format": "HTML"})
        == "A new website?"
    )
    assert title({}) == "Untitled draft, 2 Dec 14:05"
    assert len(title({"name": "x" * 300})) == 80


def test_drafts_are_private_and_viewers_have_none(client, db, ready, make_user, login):
    client.put(NEW, json={"data": {"subject": "Mine"}})
    make_user("member@fastnexa.com", role=Role.MEMBER)
    make_user("viewer@fastnexa.com", role=Role.VIEWER)
    client.post("/api/auth/logout")
    login("member@fastnexa.com")
    assert client.get(NEW).status_code == 404
    assert client.get("/api/drafts").json() == []
    client.delete(NEW)  # deleting "yours" can't touch someone else's
    assert _count(db) == 1
    client.post("/api/auth/logout")
    login("viewer@fastnexa.com")
    assert client.put(NEW, json={"data": {"subject": "x"}}).status_code == 403


def test_bad_keys_and_huge_drafts_are_refused(client, ready):
    assert client.put("/api/drafts/campaign/not a key!", json={"data": {}}).status_code == 400
    assert client.put("/api/drafts/other/abc", json={"data": {}}).status_code == 422
    huge = {"body": "x" * (drafts.MAX_BYTES + 1)}
    assert client.put(NEW, json={"data": huge}).status_code == 413


def test_unsaved_changes_to_a_campaign(client, db, ready):
    cid = ready["campaign"]["id"]
    url = f"/api/drafts/campaign_edit/{cid}"
    r = client.put(url, json={"data": {"subject": "New subject, not saved yet"}})
    assert r.json()["title"] == "Intro (unsaved changes)" and r.json()["campaign_id"] == cid
    # Saving from the Edit form removes them; a rename elsewhere doesn't.
    client.patch(f"/api/campaigns/{cid}", json={"name": "Intro 2"})
    assert client.get(url).status_code == 200
    client.patch(f"/api/campaigns/{cid}", json={"subject": "New subject"})
    assert client.get(url).status_code == 404
    # Only a draft or paused campaign can be edited, so only those keep unsaved changes.
    client.post(f"/api/campaigns/{cid}/start")
    assert client.put(url, json={"data": {"subject": "x"}}).status_code == 409
    assert client.put("/api/drafts/campaign_edit/99999", json={"data": {}}).status_code == 404
    # Paused, it can be edited again, so it may keep unsaved changes again.
    client.post(f"/api/campaigns/{cid}/pause")
    assert client.put(url, json={"data": {"subject": "x"}}).status_code == 200


def test_a_half_written_answer_is_kept_and_shown_to_teammates(
    client, db, replied, make_user, login, monkeypatch
):
    rid = replied["reply"].id
    url = f"/api/drafts/reply/{rid}"
    r = client.put(url, json={"data": {"text": "Thanks Sara, our prices start at"}})
    assert r.json()["title"] == "Answer to Sara Ahmed" and r.json()["reply_id"] == rid
    detail = client.get(f"/api/replies/{rid}").json()
    assert [w["name"] for w in detail["writing"]] == ["admin"]

    # A teammate sees who is writing, so they don't answer too.
    make_user("member@fastnexa.com", role=Role.MEMBER)
    client.post("/api/auth/logout")
    login("member@fastnexa.com")
    assert [w["name"] for w in client.get(f"/api/replies/{rid}").json()["writing"]] == ["admin"]
    assert client.get(url).status_code == 404  # but not what they wrote

    # Sending removes the sender's draft; a failed send keeps it (nothing is lost).
    client.put(url, json={"data": {"text": "Hi Sara"}})
    monkeypatch.setattr(
        mailer, "send", lambda m, msg: (_ for _ in ()).throw(mailer.SendFailed("down", temporary=True))
    )
    assert client.post(f"/api/replies/{rid}/answer", json={"body": "Hi Sara"}).json()["ok"] is False
    assert client.get(url).status_code == 200
    monkeypatch.setattr(
        mailer, "send", lambda m, msg: mailer.Sent(message_id=msg["Message-ID"], response="250")
    )
    assert client.post(f"/api/replies/{rid}/answer", json={"body": "Hi Sara"}).json()["ok"] is True
    assert client.get(url).status_code == 404
    assert _count(db) == 1  # the admin's own draft stays theirs

    # Forgetting the person deletes the replies, and every draft answer to them.
    privacy.forget_person(db, "sara@acme.com", SYSTEM, datetime.now(UTC))
    db.commit()
    assert _count(db) == 0
