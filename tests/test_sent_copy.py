"""The Sent copy: a missing Sent folder is created, and when saving fails the reason is kept in plain words on
the email and the mailbox (cleared once a copy is saved or the connection test passes)."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.models import CampaignRecipient, Mailbox, RecipientStatus
from app.services import mailer, sending
from tests.test_campaigns import FakeSmtp
from tests.test_import_campaign_upgrades import _campaign, setup  # noqa: F401 (shared fixture)


class FolderServer:
    """Just enough IMAP to list and create folders. `refuse`: names CREATE says NO to."""

    def __init__(self, folders, refuse=()):
        self.folders = list(folders)
        self.refuse = set(refuse)
        self.created, self.subscribed = [], []

    def list(self):
        return "OK", [f'(\\HasNoChildren) "{sep}" "{name}"'.encode() for sep, name in self.folders]

    def create(self, quoted):
        name = quoted.strip('"')
        if name in self.refuse:
            return "NO", [b"[CANNOT] Invalid mailbox name"]
        self.created.append(name)
        return "OK", [b"CREATE completed"]

    def subscribe(self, quoted):
        self.subscribed.append(quoted.strip('"'))
        return "OK", []


@pytest.mark.parametrize(
    ("folders", "refuse", "made"),
    [
        ([(".", "INBOX"), (".", "INBOX.Drafts"), (".", "INBOX.Trash")], (), "INBOX.Sent"),  # cPanel style
        ([("/", "INBOX"), ("/", "Drafts")], (), "Sent"),  # most other servers
        ([(".", "INBOX")], ("Sent",), "INBOX.Sent"),  # a brand-new cPanel mailbox: only INBOX.* is allowed
    ],
)
def test_a_missing_sent_folder_is_created(folders, refuse, made):
    server = FolderServer(folders, refuse)
    assert mailer._find_sent_folder(server) == made
    assert server.created == [made] and server.subscribed == [made]


def test_an_existing_sent_folder_is_used_not_created():
    server = FolderServer([(".", "INBOX"), (".", "INBOX.Sent")])
    assert mailer._find_sent_folder(server) == "INBOX.Sent" and server.created == []


def test_when_no_folder_can_be_made_the_reason_says_what_to_do():
    server = FolderServer([(".", "INBOX")], refuse=("Sent", "INBOX.Sent"))
    with pytest.raises(mailer.SentCopyFailed) as failed:
        mailer._find_sent_folder(server)
    assert "creating one failed" in str(failed.value)
    assert "Create a folder called Sent" in mailer.sent_copy_reason(failed.value)


def test_reasons_in_plain_words():
    full = mailer.sent_copy_reason(
        "Saving the copy failed (APPEND [OVERQUOTA] Quota exceeded (mailbox for user is full))."
    )
    assert full.startswith("The mailbox is full") and "raise Storage" in full
    assert "cPHulk" in mailer.sent_copy_reason("Couldn't connect to the IMAP server (timed out).")
    assert "Edit" in mailer.sent_copy_reason("The IMAP server rejected the username or password (x).")
    assert mailer.sent_copy_reason("Something else") == "Something else"


def test_the_reason_is_kept_on_the_email_and_the_mailbox(client, setup, db, monkeypatch):
    mailbox_id = setup["mailbox_id"]
    client.patch(
        f"/api/mailboxes/{mailbox_id}",
        json={"imap_host": "mail.fastnexa.com", "smtp_password": "app-password"},
    )
    campaign = _campaign(client, setup)
    client.post(f"/api/campaigns/{campaign['id']}/start")

    def full(mailbox, msg):
        raise mailer.SentCopyFailed("The IMAP server refused the copy ([b'[OVERQUOTA] Quota exceeded']).")

    monkeypatch.setattr(mailer, "save_sent_copy", full)
    smtp, at = FakeSmtp(), datetime.now(UTC)
    assert sending.send_next(db, mailbox_id, at, smtp) == "sent"
    sent = db.scalar(select(CampaignRecipient).where(CampaignRecipient.status == RecipientStatus.SENT))
    items = client.get(f"/api/campaigns/{campaign['id']}/recipients").json()["items"]
    detail = next(r for r in items if r["id"] == sent.id)
    assert detail["sent_copy_saved"] is False and detail["sent_copy_error"].startswith("The mailbox is full")
    listed = next(m for m in client.get("/api/mailboxes").json() if m["id"] == mailbox_id)
    assert listed["sent_copy_error"].startswith("The mailbox is full") and listed["sent_copy_error_at"]

    # Fixed (space freed): the next copy is saved and the mailbox's warning goes.
    monkeypatch.setattr(mailer, "save_sent_copy", lambda mailbox, msg: "INBOX.Sent")
    assert sending.send_next(db, mailbox_id, at + timedelta(minutes=11), smtp) == "sent"
    assert db.get(Mailbox, mailbox_id).sent_copy_error is None


def test_the_connection_test_records_and_clears_the_reason(client, setup, db, monkeypatch):
    mailbox_id = setup["mailbox_id"]

    def timed_out(mailbox):
        raise mailer.SentCopyFailed("Couldn't connect to the IMAP server (timed out).")

    monkeypatch.setattr(mailer, "check_imap", timed_out)
    client.patch(
        f"/api/mailboxes/{mailbox_id}",
        json={"imap_host": "mail.fastnexa.com", "smtp_password": "app-password"},
    )
    result = client.post(f"/api/mailboxes/{mailbox_id}/check").json()
    assert result["ok"] is True and "cPHulk" in result["detail"]
    assert "timed out" in db.get(Mailbox, mailbox_id).sent_copy_error
    monkeypatch.setattr(mailer, "check_imap", lambda mailbox: "INBOX.Sent")
    client.post(f"/api/mailboxes/{mailbox_id}/check")
    db.refresh(db.get(Mailbox, mailbox_id))
    assert db.get(Mailbox, mailbox_id).sent_copy_error is None
