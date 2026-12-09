"""Fixes from the security review (2026-12-07)."""

import time

import pytest

from app.core.config import get_settings
from app.models import LoginAttempt, Role
from app.services import email_html, mailer, replies, scoring
from tests.conftest import PASSWORD
from tests.test_campaigns import MAILBOX, ready, smtp  # noqa: F401 (shared fixtures)
from tests.test_deals import SECRET, URL
from tests.test_warmup import HELPER

SCRIPT = '<img src=x onerror="alert(1)">'


# --- Campaign HTML is always cleaned -------------------------------------------------------------------


def test_switching_a_plain_text_body_to_html_cleans_it(client, ready):  # noqa: F811
    r = client.post(
        "/api/campaigns",
        json={
            "name": "Plain",
            "subject": "Hello",
            "body": SCRIPT,
            "body_format": "TEXT",
            "group_ids": [ready["import"]["group"]["id"]],
            "mailbox_ids": [ready["mailbox"]["id"]],
        },
    )
    assert r.status_code == 201, r.text
    campaign = r.json()
    assert campaign["body"] == SCRIPT  # plain text: shown as text, harmless

    switched = client.patch(f"/api/campaigns/{campaign['id']}", json={"body_format": "HTML"}).json()
    assert "onerror" not in switched["body"]
    assert "onerror" not in client.get(f"/api/campaigns/{campaign['id']}").json()["body"]


# --- A saved password only goes to the server it was given for -------------------------------------------


def test_changing_the_server_needs_the_password_again(client, ready):  # noqa: F811
    mailbox_id = ready["mailbox"]["id"]
    for change in (
        {"smtp_host": "smtp.attacker.example"},
        {"smtp_port": 587},
        {"imap_host": "imap.attacker.example"},
    ):
        r = client.patch(f"/api/mailboxes/{mailbox_id}", json=change)
        assert r.status_code == 400 and r.json()["detail"] == "password_needed_for_new_server", change

    # Same values, other fields, or removing the inbox server: no password needed.
    same = {"smtp_host": "mail.fastnexa.com", "smtp_port": 465, "display_name": "Ali K", "imap_host": ""}
    assert client.patch(f"/api/mailboxes/{mailbox_id}", json=same).status_code == 200
    # With the password typed again it's allowed.
    r = client.patch(
        f"/api/mailboxes/{mailbox_id}",
        json={"smtp_host": "mail2.fastnexa.com", "smtp_password": "new-password"},
    )
    assert r.status_code == 200 and r.json()["smtp_host"] == "mail2.fastnexa.com"


def test_changing_a_helpers_server_needs_the_password_again(client, admin, monkeypatch):
    from app.api import warmup as warmup_api

    monkeypatch.setattr(warmup_api, "check_helper", lambda h: warmup_api.CheckOut(ok=True, detail="ok"))
    helper = client.post("/api/warmup/helpers", json=HELPER).json()
    r = client.patch(
        f"/api/warmup/helpers/{helper['id']}", json={"smtp_username": "someone@attacker.example"}
    )
    assert r.status_code == 400 and r.json()["detail"] == "password_needed_for_new_server"
    assert (
        client.patch(f"/api/warmup/helpers/{helper['id']}", json={"display_name": "Hamza"}).status_code == 200
    )


def test_changing_the_deals_address_needs_the_secret_again(client, admin):
    assert client.put("/api/settings/deals", json={"url": URL, "secret": SECRET}).status_code == 200
    r = client.put("/api/settings/deals", json={"url": "https://attacker.example"})
    assert r.status_code == 400 and r.json()["detail"] == "deals_secret_needed_for_new_url"
    assert client.put("/api/settings/deals", json={"url": URL, "stale_minutes": 20}).status_code == 200
    r = client.put("/api/settings/deals", json={"url": "https://deals2.example", "secret": "another-secret"})
    assert r.status_code == 200


# --- Wrong passwords from elsewhere don't lock a person out ------------------------------------------------


def test_failures_from_another_ip_dont_lock_you_out(client, make_user, db):
    make_user("member@fastnexa.com")
    for _ in range(10):
        db.add(LoginAttempt(email="member@fastnexa.com", ip="203.0.113.9", kind="PASSWORD", success=False))
    db.flush()
    r = client.post("/api/auth/login", json={"email": "member@fastnexa.com", "password": PASSWORD})
    assert r.status_code == 200, r.text


# --- Hostile replies stay fast ----------------------------------------------------------------------------


def test_huge_hostile_replies_are_handled_quickly():
    sent = ["Hi there, I wanted to reach out about our hiring services for your team. Best, Sarah"]
    hostile = [
        "On Mon, Bob wrote:\n" + " \n" * 100_000 + "x",
        ("From: a\n" + " \n" * 50_000 + "Sent: x\n") * 2,
        "Thanks\n" * 50_000,
    ]
    start = time.monotonic()
    for text in hostile:
        replies._strip_quote(text, sent)
        scoring.extract_new_text(text, sent)
    email_html.to_text("<i> " * 75_000)
    assert time.monotonic() - start < 5  # was minutes per message


def test_signature_removal_still_works():
    text = "Yes, let's talk Tuesday.\n\nBest regards,\nSara Ahmed\nHead of HR\n+92 300 0000000"
    assert scoring.extract_new_text(text) == "Yes, let's talk Tuesday."
    long_tail = "Thanks\n" + "\n".join(f"line {i}" for i in range(10))
    assert scoring.extract_new_text(long_tail).startswith("Thanks")


# --- The live site never connects inside its own network, nor sends passwords unencrypted ------------------


@pytest.fixture
def live_site(monkeypatch):
    monkeypatch.setattr(get_settings(), "app_env", "production")


def test_internal_addresses_are_refused_on_the_live_site(live_site):
    for host in ("127.0.0.1", "localhost", "169.254.169.254", "10.0.0.5", "192.168.1.1", "[::1]"):
        assert mailer.is_internal_host(host), host
    assert not mailer.is_internal_host("8.8.8.8")
    assert not mailer.is_internal_host("mail.fastnexa.com")  # can't be looked up here: left to the connection


def test_internal_addresses_are_fine_on_a_test_copy(monkeypatch):
    monkeypatch.setattr(get_settings(), "app_env", "staging")
    assert not mailer.is_internal_host("127.0.0.1")


def test_saving_a_mailbox_with_an_internal_address_is_refused(client, admin, live_site):
    r = client.post("/api/mailboxes", json={**MAILBOX, "smtp_host": "169.254.169.254"})
    assert r.status_code == 400 and r.json()["detail"] == "mail_server_internal"
    r = client.post("/api/mailboxes", json={**MAILBOX, "imap_host": "10.0.0.5", "imap_port": 993})
    assert r.json()["detail"] == "mail_server_internal"


def test_plain_smtp_is_never_allowed_on_the_live_site(live_site, monkeypatch):
    monkeypatch.setattr(get_settings(), "smtp_allow_plain", True)
    assert not mailer.plain_allowed("localhost")


# --- Admin-only: the Google admin connection and the Deals address --------------------------------------


def test_members_cant_use_the_google_admin_connection(client, make_user, login):
    make_user("member@fastnexa.com", role=Role.MEMBER)
    login("member@fastnexa.com")
    r = client.post(
        "/api/mailboxes",
        json={"email": "ceo@fastnexa.com", "display_name": "CEO", "auth_method": "GOOGLE_ADMIN"},
    )
    assert r.status_code == 403 and r.json()["detail"] == "google_admin_admins_only"


def test_members_cant_change_the_deals_address(client, make_user, login):
    make_user("member@fastnexa.com", role=Role.MEMBER)
    login("member@fastnexa.com")
    r = client.put("/api/settings/deals", json={"url": "https://attacker.example", "secret": "theirs"})
    assert r.status_code == 403 and r.json()["detail"] == "deals_url_admins_only"
    # The rest of the Deals settings stay theirs to manage.
    assert client.put("/api/settings/deals", json={"secret": SECRET, "stale_minutes": 20}).status_code == 200
