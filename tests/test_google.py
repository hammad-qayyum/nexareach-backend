"""Google Workspace / Gmail mailboxes without a password: Connect with Google (OAuth) and the admin connection
(service account), against a fake Google. Also: no doubled Sent copies on Gmail, and DKIM selectors."""

import base64
import json
from urllib.parse import parse_qs, unquote, urlparse

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from sqlalchemy import func, select

from app.api.google import RESULT_COOKIE
from app.core.config import get_settings
from app.models import AuthMethod, Mailbox, Role, SmtpSecurity
from app.services import domain_health, google_auth, mailer, sending
from tests.test_campaigns import MAILBOX

PRIVATE_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
KEY_FILE = {
    "type": "service_account",
    "project_id": "nexareach",
    "client_email": "nexareach@nexareach.iam.gserviceaccount.com",
    "client_id": "1122334455",
    "private_key": PRIVATE_KEY.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode(),
}


def _id_token(email: str, name: str = "Sarah Malik") -> str:
    def part(data: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")

    return f"{part({'alg': 'RS256'})}.{part({'email': email, 'email_verified': True, 'name': name})}.sig"


class FakeGoogle:
    """Google's token endpoint: records what it was asked, answers what the test set."""

    def __init__(self):
        self.requests: list[dict[str, list[str]]] = []
        self.answer: tuple[int, dict] = (200, {"access_token": "ya29.token", "expires_in": 3600})

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(parse_qs(request.content.decode()))
        code, body = self.answer
        return httpx.Response(code, json=body)


@pytest.fixture
def google(monkeypatch):
    fake = FakeGoogle()
    monkeypatch.setattr(google_auth, "transport", httpx.MockTransport(fake))
    google_auth._tokens.clear()
    yield fake
    google_auth._tokens.clear()


@pytest.fixture(autouse=True)
def https_address(monkeypatch):
    """Connect with Google needs a proper https address (tests otherwise run as http://testserver)."""
    monkeypatch.setattr(get_settings(), "app_base_url", "https://outreach.fastnexa.com")


@pytest.fixture
def oauth_set_up(client, admin):
    r = client.put(
        "/api/google/settings", json={"client_id": "cid.apps.googleusercontent.com", "client_secret": "s3"}
    )
    assert r.status_code == 200, r.text
    return r.json()


def test_settings_keep_secrets_hidden_and_check_the_key_file(client, admin, db):
    r = client.put(
        "/api/google/settings",
        json={
            "client_id": "cid",
            "client_secret": "top-secret",
            "service_account_json": json.dumps(KEY_FILE),
        },
    ).json()
    assert r["client_secret_set"] is True and r["admin_ready"] is True and r["oauth_ready"] is True
    assert r["service_account_client_id"] == "1122334455" and r["scope"] == "https://mail.google.com/"
    assert r["redirect_uri"].endswith("/api/google/callback")
    everything = client.get("/api/google/settings").text + json.dumps(google_auth.settings(db).client_id)
    assert "top-secret" not in everything and "PRIVATE KEY" not in client.get("/api/google/settings").text
    bad = client.put("/api/google/settings", json={"service_account_json": '{"type": "authorized_user"}'})
    assert bad.status_code == 400 and bad.json()["detail"].startswith("google_key_invalid")
    removed = client.put("/api/google/settings", json={"remove_service_account": True}).json()
    assert removed["admin_ready"] is False and removed["client_secret_set"] is True


@pytest.mark.parametrize(
    ("base", "problem"),
    [
        ("https://localhost:3000", "google_oauth_localhost"),
        ("https://outreach.fastnexa.com", None),
        ("http://203.0.113.7:9443", "google_oauth_needs_domain"),
        ("http://outreach.fastnexa.com", "google_oauth_needs_https"),
        # On the real server, localhost would send people back to their own computer.
        ("http://localhost:9443", "google_oauth_localhost"),
    ],
)
def test_connect_with_google_needs_a_proper_web_address(client, oauth_set_up, monkeypatch, base, problem):
    monkeypatch.setattr(get_settings(), "app_base_url", base)
    monkeypatch.setattr(get_settings(), "app_env", "production")
    assert client.get("/api/google/status").json()["oauth_problem"] == problem
    r = client.post("/api/google/connect", json={})
    assert (r.status_code == 200) if problem is None else (r.json()["detail"] == problem)


def test_status_says_when_nothing_is_set_up(client, admin):
    assert client.get("/api/google/status").json() == {
        "oauth_ready": False,
        "oauth_problem": "google_oauth_not_set_up",
        "admin_ready": False,
    }
    assert client.post("/api/google/connect", json={}).json()["detail"] == "google_oauth_not_set_up"


MAIL_AND_PROFILE = "https://mail.google.com/ openid https://www.googleapis.com/auth/userinfo.email"


def _connect(
    client, google, email="sarah@fastnexa.us", mailbox_id=None, refresh="1//refresh", scope=MAIL_AND_PROFILE
):
    url = client.post("/api/google/connect", json={"mailbox_id": mailbox_id}).json()["url"]
    query = parse_qs(urlparse(url).query)
    google.answer = (
        200,
        {"access_token": "ya29.a", "expires_in": 3599, "id_token": _id_token(email), "scope": scope}
        | ({"refresh_token": refresh} if refresh else {}),
    )
    r = client.get(
        "/api/google/callback", params={"code": "4/code", "state": query["state"][0]}, follow_redirects=False
    )
    assert r.status_code == 303
    return query, parse_qs(urlparse(r.headers["location"]).query)


def test_connect_with_google_adds_an_active_mailbox(client, db, google, oauth_set_up):
    query, back = _connect(client, google)
    assert query["scope"] == ["https://mail.google.com/ openid email profile"]
    assert query["access_type"] == ["offline"] and query["prompt"] == ["consent"]
    assert back["google"] == ["connected"] and back["ok"] == ["1"]
    asked = google.requests[0]
    assert asked["grant_type"] == ["authorization_code"] and asked["code"] == ["4/code"]
    mailbox = db.get(Mailbox, int(back["mailbox"][0]))
    assert (mailbox.email, mailbox.display_name, mailbox.auth_method) == (
        "sarah@fastnexa.us",
        "Sarah Malik",
        AuthMethod.GOOGLE_OAUTH,
    )
    assert (mailbox.smtp_host, mailbox.smtp_port, mailbox.imap_host) == (
        "smtp.gmail.com",
        465,
        "imap.gmail.com",
    )
    assert mailbox.status == "ACTIVE" and mailbox.smtp_password_encrypted is None
    assert mailbox.oauth_refresh_token_encrypted and "1//refresh" not in mailbox.oauth_refresh_token_encrypted
    listed = client.get("/api/mailboxes").json()[0]
    assert listed["auth_method"] == "GOOGLE_OAUTH" and listed["oauth_account"] == "sarah@fastnexa.us"


def test_reconnecting_needs_the_same_account(client, db, google, oauth_set_up):
    _, back = _connect(client, google)
    mailbox_id = int(back["mailbox"][0])
    _, back = _connect(client, google, email="someone@fastnexa.us", mailbox_id=mailbox_id)
    assert back["google_error"] == ["google_wrong_account"] and "got" not in back
    # Free text goes in a short-lived cookie, never the address (a crafted link can't show made-up text).
    assert json.loads(unquote(client.cookies[RESULT_COOKIE]))["got"] == "someone@fastnexa.us"
    # The same account again, even without a new refresh token, keeps working.
    _, back = _connect(client, google, mailbox_id=mailbox_id, refresh=None)
    assert back["google"] == ["connected"]


def test_an_app_password_mailbox_can_switch_to_google_and_back(client, db, google, oauth_set_up):
    app_password = {
        **MAILBOX,
        "email": "sarah@fastnexa.us",
        "smtp_host": "smtp.gmail.com",
        "smtp_username": "sarah@fastnexa.us",
    }
    mailbox_id = client.post("/api/mailboxes", json=app_password).json()["id"]
    _, back = _connect(client, google, mailbox_id=mailbox_id)
    assert back["mailbox"] == [str(mailbox_id)]
    mailbox = db.get(Mailbox, mailbox_id)
    assert mailbox.auth_method == AuthMethod.GOOGLE_OAUTH and mailbox.smtp_password_encrypted is None
    # A new password means: back to the password.
    client.patch(f"/api/mailboxes/{mailbox_id}", json={"smtp_password": "abcdefghijklmnop"})
    db.refresh(mailbox)
    assert mailbox.auth_method == AuthMethod.PASSWORD and mailbox.oauth_refresh_token_encrypted is None


def test_the_answer_from_google_must_be_ours(client, google, oauth_set_up):
    r = client.get(
        "/api/google/callback", params={"code": "x", "state": "forged.abc"}, follow_redirects=False
    )
    assert parse_qs(urlparse(r.headers["location"]).query)["google_error"] == ["google_failed"]
    r = client.get("/api/google/callback", params={"error": "access_denied"}, follow_redirects=False)
    assert parse_qs(urlparse(r.headers["location"]).query)["google_error"] == ["google_access_denied"]
    # Someone else's state (another user) is refused too.
    state = google_auth.make_state(user_id=999, mailbox_id=None)
    with pytest.raises(google_auth.GoogleAuthError):
        google_auth.read_state(state, user_id=1)
    # And an old one.
    with pytest.raises(google_auth.GoogleAuthError):
        google_auth.read_state(google_auth.make_state(1, None, now=0), user_id=1)


def test_access_tokens_are_refreshed_and_kept_for_an_hour(db, google, monkeypatch, oauth_set_up):
    monkeypatch.setattr(google_auth, "_load_settings", lambda: google_auth.settings(db))
    mailbox = Mailbox(
        email="sarah@fastnexa.us",
        auth_method=AuthMethod.GOOGLE_OAUTH,
        oauth_refresh_token_encrypted=google_auth.encrypt("1//refresh"),
    )
    assert google_auth.access_token(mailbox) == "ya29.token"
    assert google_auth.access_token(mailbox) == "ya29.token"
    assert len(google.requests) == 1 and google.requests[0]["grant_type"] == ["refresh_token"]
    # Access removed at Google: the mailbox can't sign in (and is marked for reconnecting).
    google_auth._tokens.clear()
    google.answer = (
        400,
        {"error": "invalid_grant", "error_description": "Token has been expired or revoked."},
    )
    with pytest.raises(mailer.AuthFailed, match="Reconnect"):
        mailer._google_token(mailbox)
    # Google down: a passing problem, tried again later.
    google.answer = (503, {"error": "backendError"})
    with pytest.raises(mailer.SendFailed) as failed:
        mailer._google_token(mailbox)
    assert failed.value.temporary is True


def test_admin_connection_adds_a_mailbox_by_its_address(client, db, google, admin):
    body = {"email": "sarah@fastnexa.us", "display_name": "Sarah", "auth_method": "GOOGLE_ADMIN"}
    assert client.post("/api/mailboxes", json=body).json()["detail"] == "google_admin_not_set_up"
    client.put("/api/google/settings", json={"service_account_json": json.dumps(KEY_FILE)})
    r = client.post("/api/mailboxes", json=body)
    assert r.status_code == 201, r.text
    mailbox = db.get(Mailbox, r.json()["id"])
    assert mailbox.auth_method == AuthMethod.GOOGLE_ADMIN and mailbox.smtp_password_encrypted is None
    assert (mailbox.smtp_host, mailbox.smtp_security, mailbox.imap_host) == (
        "smtp.gmail.com",
        SmtpSecurity.SSL,
        "imap.gmail.com",
    )
    # A password mailbox still needs its servers and password.
    bad = client.post("/api/mailboxes", json={"email": "x@fastnexa.com", "display_name": "X"})
    assert bad.status_code == 422


def test_the_admin_token_request_is_signed_by_the_service_account(client, google, admin):
    client.put("/api/google/settings", json={"service_account_json": json.dumps(KEY_FILE)})
    ok = client.post("/api/google/settings/test", json={"email": "sarah@fastnexa.us"}).json()
    assert ok["ok"] is True
    asked = google.requests[0]
    assert asked["grant_type"] == ["urn:ietf:params:oauth:grant-type:jwt-bearer"]
    header, claims, signature = asked["assertion"][0].split(".")
    decoded = json.loads(base64.urlsafe_b64decode(claims + "=" * (-len(claims) % 4)))
    assert decoded["sub"] == "sarah@fastnexa.us" and decoded["scope"] == "https://mail.google.com/"
    assert decoded["iss"] == KEY_FILE["client_email"] and decoded["aud"] == google_auth.TOKEN_URL
    PRIVATE_KEY.public_key().verify(
        base64.urlsafe_b64decode(signature + "=" * (-len(signature) % 4)),
        f"{header}.{claims}".encode(),
        padding.PKCS1v15(),
        hashes.SHA256(),
    )
    # Not allowed in the Workspace admin console yet: said in plain words.
    google.answer = (401, {"error": "unauthorized_client", "error_description": "Client is unauthorized"})
    failed = client.post("/api/google/settings/test", json={"email": "sarah@fastnexa.us"}).json()
    assert failed["ok"] is False and "domain-wide delegation" in failed["detail"]


class FakeSmtpConn:
    def __init__(self):
        self.calls = []

    def auth(self, mechanism, authobject, initial_response_ok=True):
        self.calls.append((mechanism, authobject(), authobject(b"challenge")))


class FakeImapConn:
    def __init__(self):
        self.calls = []

    def authenticate(self, mechanism, authobject):
        self.calls.append((mechanism, authobject(b"")))


def test_google_mailboxes_sign_in_with_xoauth2(monkeypatch):
    monkeypatch.setattr(google_auth, "access_token", lambda mailbox: "ya29.token")
    mailbox = Mailbox(
        email="sarah@fastnexa.us",
        auth_method=AuthMethod.GOOGLE_ADMIN,
        imap_host="imap.gmail.com",
        imap_port=993,
    )
    smtp = FakeSmtpConn()
    mailer._smtp_xoauth2(smtp, mailbox)
    assert smtp.calls == [("XOAUTH2", "user=sarah@fastnexa.us\x01auth=Bearer ya29.token\x01\x01", "")]
    imap = FakeImapConn()
    monkeypatch.setattr(mailer, "_imap_connection", lambda host, port: imap)
    assert mailer._imap(mailbox) is imap
    assert imap.calls == [("XOAUTH2", b"user=sarah@fastnexa.us\x01auth=Bearer ya29.token\x01\x01")]
    # Warm-up helpers have no sign-in method: always the password.
    assert mailer.uses_google_token(object()) is False


def test_gmail_keeps_its_own_sent_copy(db, monkeypatch):
    def must_not_be_called(*args):
        raise AssertionError("Gmail files the email in Sent Mail itself")

    monkeypatch.setattr(mailer, "save_sent_copy", must_not_be_called)
    app_password = Mailbox(
        email="sarah@fastnexa.us", smtp_host="smtp.gmail.com", auth_method=AuthMethod.PASSWORD
    )
    webmail = Mailbox(
        email="ali@fastnexa.com", smtp_host="mail.fastnexa.com", auth_method=AuthMethod.PASSWORD
    )
    assert mailer.saves_sent_itself(app_password) is True
    assert mailer.saves_sent_itself(webmail) is False
    assert mailer.saves_sent_itself(
        Mailbox(email="s@fastnexa.us", smtp_host="smtp.gmail.com", auth_method=AuthMethod.GOOGLE_OAUTH)
    )

    class Record:
        sent_copy_saved = None

    record = Record()
    sending._save_sent_copy(db, app_password, record, None)
    assert record.sent_copy_saved is True


def test_dkim_is_found_under_the_common_selectors():
    def lookup(records):
        return lambda name, kind: records.get(name, [])

    google_key = {"google._domainkey.fastnexa.us": ["v=DKIM1; k=rsa; p=MIIBIjAN"]}
    result = domain_health.check_dkim_any("fastnexa.us", ["default"], lookup(google_key))
    assert result.status == "OK" and result.data == {"selector": "google"}
    microsoft = {"selector2._domainkey.acme.com": ["v=DKIM1; p=MIGf"]}
    assert domain_health.check_dkim_any("acme.com", ["default"], lookup(microsoft)).status == "OK"
    # A selector set in Settings is looked at first.
    custom = {"mail2026._domainkey.acme.com": ["v=DKIM1; p=MIGf"]}
    assert domain_health.check_dkim_any("acme.com", ["mail2026"], lookup(custom)).data == {
        "selector": "mail2026"
    }
    missing = domain_health.check_dkim_any("acme.com", ["default"], lookup({}))
    assert missing.status == "FAIL" and "default, google, selector1, selector2" in missing.detail
    revoked = domain_health.check_dkim_any(
        "acme.com", ["default"], lookup({"default._domainkey.acme.com": ["v=DKIM1; p="]})
    )
    assert revoked.status == "FAIL" and "revoked" in revoked.detail


def test_an_app_password_mailbox_can_switch_to_the_admin_connection(client, db, google, admin):
    app_password = {**MAILBOX, "email": "sarah@fastnexa.us", "smtp_host": "smtp.gmail.com"}
    mailbox_id = client.post("/api/mailboxes", json=app_password).json()["id"]
    refused = client.patch(f"/api/mailboxes/{mailbox_id}", json={"auth_method": "GOOGLE_ADMIN"})
    assert refused.json()["detail"] == "google_admin_not_set_up"
    client.put("/api/google/settings", json={"service_account_json": json.dumps(KEY_FILE)})
    r = client.patch(f"/api/mailboxes/{mailbox_id}", json={"auth_method": "GOOGLE_ADMIN"}).json()
    assert r["auth_method"] == "GOOGLE_ADMIN" and r["connection"]["ok"] is True  # tested straight away
    mailbox = db.get(Mailbox, mailbox_id)
    assert mailbox.smtp_password_encrypted is None and mailbox.imap_host == "imap.gmail.com"


def test_members_set_up_google_and_viewers_cannot(client, admin, make_user, login):
    make_user("member@fastnexa.com", role=Role.MEMBER)
    make_user("viewer@fastnexa.com", role=Role.VIEWER)
    client.post("/api/auth/logout")
    login("member@fastnexa.com")
    assert (
        client.put("/api/google/settings", json={"client_id": "cid", "client_secret": "s"}).status_code == 200
    )
    assert client.get("/api/google/settings").json()["client_secret_set"] is True
    client.post("/api/auth/logout")
    login("viewer@fastnexa.com")
    assert client.get("/api/google/settings").status_code == 403
    assert client.put("/api/google/settings", json={"client_id": "x"}).status_code == 403
    assert client.get("/api/google/status").status_code == 200  # everyone may see what's ready


def test_a_test_copy_on_a_laptop_may_use_localhost(client, oauth_set_up, monkeypatch):
    monkeypatch.setattr(get_settings(), "app_base_url", "http://localhost:3000")
    monkeypatch.setattr(get_settings(), "app_env", "development")
    assert client.get("/api/google/status").json()["oauth_problem"] is None


def test_mail_access_left_unticked_is_refused_clearly(client, db, google, oauth_set_up):
    """Google's consent screen lets people untick the mail permission: then nothing could be sent."""
    _, back = _connect(client, google, scope="openid https://www.googleapis.com/auth/userinfo.email")
    assert back["google_error"] == ["google_mail_not_allowed"]
    assert db.scalar(select(func.count()).select_from(Mailbox)) == 0


def test_a_dns_name_not_answering_doesnt_hide_the_key_elsewhere():
    def lookup(name, kind):
        if name.startswith("default."):
            raise domain_health.LookupFailed("SERVFAIL")
        return ["v=DKIM1; p=MIIB"] if name.startswith("google.") else []

    assert domain_health.check_dkim_any("fastnexa.us", ["default"], lookup).status == "OK"

    def nothing_answers(name, kind):
        raise domain_health.LookupFailed("timeout")

    with pytest.raises(domain_health.LookupFailed):  # unknown, so an existing alert isn't changed
        domain_health.check_dkim_any("fastnexa.us", ["default"], nothing_answers)
