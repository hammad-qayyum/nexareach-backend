"""Google Workspace / Gmail mailboxes without passwords (see app/services/google_auth.py).

Admins set it up in Settings → Google; anyone who adds mailboxes uses it on the Mailboxes page.
"""

import json
from urllib.parse import quote, urlencode

from fastapi import APIRouter, HTTPException, status
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import select

from app.api.deps import DB, CurrentActor, CurrentUser, EditorUser
from app.api.mailboxes import AUDIT_FIELDS, _test_and_set_status, google_servers
from app.core.config import get_settings
from app.core.crypto import decrypt, encrypt
from app.models import AuthMethod, Mailbox, MailboxStatus
from app.services import google_auth
from app.services.audit import log_activity, snapshot
from app.services.sending import now

router = APIRouter(prefix="/google", tags=["google"])


class GoogleStatusOut(BaseModel):
    """What anyone adding a mailbox needs to know: which Google ways are ready."""

    oauth_ready: bool
    # Why "Connect with Google" can't be used yet (an error code), else None.
    oauth_problem: str | None
    admin_ready: bool


class GoogleSettingsOut(GoogleStatusOut):
    client_id: str
    # Secrets are never sent back; only whether and when they were set.
    client_secret_set: bool
    client_secret_set_at: str | None
    # Paste into the OAuth client's "Authorized redirect URIs" in Google Cloud.
    redirect_uri: str
    # The admin connection: what the Workspace admin enters under Domain-wide delegation.
    service_account_email: str | None
    service_account_client_id: str | None
    service_account_set_at: str | None
    scope: str


class GoogleSettingsIn(BaseModel):
    client_id: str | None = Field(default=None, max_length=300)
    # None or blank keeps the saved secret.
    client_secret: str | None = Field(default=None, max_length=300)
    # The JSON key file of the service account (the whole file).
    service_account_json: str | None = Field(default=None, max_length=20_000)
    remove_service_account: bool = False


class AdminTestIn(BaseModel):
    email: EmailStr


class TestOut(BaseModel):
    ok: bool
    detail: str


class ConnectIn(BaseModel):
    # Reconnect this mailbox; leave out to add a new one.
    mailbox_id: int | None = None


class ConnectOut(BaseModel):
    url: str


def _status(google: google_auth.GoogleSettings) -> GoogleStatusOut:
    problem = google_auth.oauth_problem(google)
    return GoogleStatusOut(
        oauth_ready=problem is None, oauth_problem=problem, admin_ready=google.admin_configured
    )


def _settings_out(db: DB) -> GoogleSettingsOut:
    google = google_auth.settings(db)
    account = google.service_account or {}
    return GoogleSettingsOut(
        **_status(google).model_dump(),
        client_id=google.client_id,
        client_secret_set=bool(google.client_secret),
        client_secret_set_at=google.client_secret_set_at,
        redirect_uri=google_auth.redirect_uri(),
        service_account_email=account.get("client_email"),
        service_account_client_id=account.get("client_id"),
        service_account_set_at=google.service_account_set_at,
        scope=google_auth.MAIL_SCOPE,
    )


@router.get("/status", response_model=GoogleStatusOut)
def google_status(db: DB, _: CurrentUser) -> GoogleStatusOut:
    return _status(google_auth.settings(db))


@router.get("/settings", response_model=GoogleSettingsOut)
def get_google_settings(db: DB, _: EditorUser) -> GoogleSettingsOut:
    return _settings_out(db)


@router.put("/settings", response_model=GoogleSettingsOut)
def update_google_settings(
    body: GoogleSettingsIn, db: DB, admin: EditorUser, actor: CurrentActor
) -> GoogleSettingsOut:
    account = None
    if body.service_account_json and body.service_account_json.strip():
        try:
            account = google_auth.parse_service_account(body.service_account_json)
        except ValueError as e:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, f"google_key_invalid: {e}") from e
    google_auth.save_settings(
        db,
        admin.id,
        now().isoformat(),
        client_id=body.client_id,
        client_secret=body.client_secret,
        service_account=account,
        remove_service_account=body.remove_service_account,
    )
    changed = {
        "client_id": body.client_id,
        "client_secret_changed": bool(body.client_secret),
        "service_account": account["client_email"] if account else None,
        "service_account_removed": body.remove_service_account,
    }
    log_activity(
        db,
        actor,
        "settings.google_updated",
        entity_type="settings",
        after={k: v for k, v in changed.items() if v},
    )
    db.commit()
    return _settings_out(db)


@router.post("/settings/test", response_model=TestOut)
def test_admin_connection(body: AdminTestIn, db: DB, _: EditorUser) -> TestOut:
    """Ask Google for a token as this mailbox: proves the admin allowed NexaReach for it."""
    google = google_auth.settings(db)
    if not google.service_account:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "google_admin_not_set_up")
    try:
        google_auth.service_token(google.service_account, str(body.email).lower())
    except google_auth.GoogleAuthError as e:
        return TestOut(ok=False, detail=str(e))
    return TestOut(
        ok=True, detail=f"Google lets NexaReach sign in as {body.email}. You can add it as a mailbox."
    )


@router.post("/connect", response_model=ConnectOut)
def connect(body: ConnectIn, db: DB, user: EditorUser) -> ConnectOut:
    """Where to send the person to sign in at Google (then Google sends them back to /callback)."""
    google = google_auth.settings(db)
    problem = google_auth.oauth_problem(google)
    if problem:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, problem)
    hint = None
    if body.mailbox_id is not None:
        mailbox = db.get(Mailbox, body.mailbox_id)
        if mailbox is None or mailbox.archived_at is not None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "mailbox_not_found")
        hint = mailbox.email
    state = google_auth.make_state(user.id, body.mailbox_id)
    return ConnectOut(url=google_auth.authorize_url(google, state, hint))


RESULT_COOKIE = "nexareach_google_result"
# Free text (an error from Google, the account names) never goes in the address: anyone could make a link
# with their own words in it and the page would show them as if NexaReach said so. It goes in a short-lived
# cookie only this server can set; the address only carries fixed codes.
_FREE_TEXT = ("detail", "expected", "got")


def _back(**params: str | int) -> RedirectResponse:
    """Back to the Mailboxes page, which reads these and says what happened."""
    s = get_settings()
    base = s.app_base_url.rstrip("/")
    codes = {k: v for k, v in params.items() if k not in _FREE_TEXT}
    text = {k: str(v)[:500] for k, v in params.items() if k in _FREE_TEXT}
    response = RedirectResponse(f"{base}/mailboxes?{urlencode(codes)}", status_code=status.HTTP_303_SEE_OTHER)
    if text:
        response.set_cookie(
            RESULT_COOKIE,
            quote(json.dumps(text)),
            max_age=120,
            path="/",
            secure=s.cookie_secure,
            httponly=False,  # the page reads it once, then deletes it
            samesite="lax",
        )
    return response


@router.get("/callback")
def callback(
    db: DB,
    user: EditorUser,
    actor: CurrentActor,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
) -> RedirectResponse:
    """Google sends the person back here after they allowed (or refused) access."""
    if error or not code or not state:
        return _back(google_error="google_access_denied" if error == "access_denied" else "google_failed")
    try:
        mailbox_id = google_auth.read_state(state, user.id)
    except google_auth.GoogleAuthError as e:
        return _back(google_error="google_failed", detail=str(e))
    google = google_auth.settings(db)
    problem = google_auth.oauth_problem(google)
    if problem:
        return _back(google_error=problem)
    try:
        got = google_auth.exchange_code(google, code)
    except google_auth.GoogleAuthError as e:
        return _back(google_error="google_failed", detail=str(e))
    if google_auth.MAIL_SCOPE not in got.scopes:
        # The mail box on Google's consent screen was left unticked: nothing could be sent or read.
        return _back(google_error="google_mail_not_allowed")

    if mailbox_id is not None:
        mailbox = db.get(Mailbox, mailbox_id)
        if mailbox is None or mailbox.archived_at is not None:
            return _back(google_error="mailbox_not_found")
        if mailbox.email != got.email:
            return _back(google_error="google_wrong_account", expected=mailbox.email, got=got.email)
    else:
        mailbox = db.scalars(select(Mailbox).where(Mailbox.email == got.email)).one_or_none()
        if mailbox is not None and mailbox.archived_at is not None:
            return _back(google_error="mailbox_archived")

    refresh = got.refresh_token
    if not refresh and mailbox is not None and mailbox.oauth_refresh_token_encrypted:
        refresh = decrypt(mailbox.oauth_refresh_token_encrypted)
    if not refresh:
        return _back(google_error="google_no_refresh_token")

    created = mailbox is None
    if mailbox is None:
        today = now().date()
        mailbox = Mailbox(
            email=got.email,
            display_name=(got.name or got.email.split("@")[0])[:200],
            daily_cap=40,
            ramp_up_enabled=True,
            ramp_start_date=today,
            status=MailboxStatus.ERROR,
            last_error="Connection not tested yet.",
            created_by_id=user.id,
        )
        db.add(mailbox)
    for field, value in google_servers(got.email).items():
        setattr(mailbox, field, value)
    mailbox.auth_method = AuthMethod.GOOGLE_OAUTH
    mailbox.oauth_refresh_token_encrypted = encrypt(refresh)
    mailbox.oauth_account = got.email
    db.flush()
    log_activity(
        db,
        actor,
        "mailbox.created" if created else "mailbox.google_connected",
        entity_type="mailbox",
        entity_id=mailbox.id,
        after=snapshot(mailbox, AUDIT_FIELDS),
    )
    db.commit()
    google_auth.remember(got.email, AuthMethod.GOOGLE_OAUTH, got.access_token, got.expires_in)
    result = _test_and_set_status(db, mailbox, actor)
    return _back(
        google="connected",
        mailbox=mailbox.id,
        ok=int(result.ok),
        **({} if result.ok else {"detail": result.detail}),
    )
