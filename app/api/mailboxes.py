import time
from collections.abc import Callable
from datetime import date, datetime
from typing import Any, Literal, Self

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, EmailStr, Field, model_validator
from sqlalchemy import delete, exists, select

from app.api.deps import DB, CurrentActor, CurrentUser, EditorUser
from app.core.crypto import encrypt
from app.models import (
    AuthMethod,
    Campaign,
    CampaignRecipient,
    CampaignStatus,
    Mailbox,
    MailboxStatus,
    Role,
    SmtpSecurity,
    User,
    campaign_mailboxes,
)
from app.services import alerts, google_auth, mailer, warmup
from app.services.audit import changes, log_activity, snapshot
from app.services.auth import normalize_email
from app.services.sending import now, sent_today

router = APIRouter(prefix="/mailboxes", tags=["mailboxes"])

# Between the two tries of a connection test (a server slow to answer often isn't the next time).
RETRY_PAUSE_SECONDS = 3

# Never include the password.
AUDIT_FIELDS = [
    "email",
    "display_name",
    "signature",
    "smtp_host",
    "smtp_port",
    "smtp_security",
    "smtp_username",
    "imap_host",
    "imap_port",
    "daily_cap",
    "status",
    "ramp_up_enabled",
    "ramp_start_limit",
    "warmup_enabled",
    "auth_method",
    "oauth_account",
]


# A few lines: name, title, phone, website. Longer signatures look like newsletters to spam filters.
SIGNATURE_MAX = 1000


def _clean_signature(value: str) -> str:
    """Trailing spaces and blank lines at the ends off; Windows line endings made plain."""
    lines = [line.rstrip() for line in value.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    return "\n".join(lines).strip("\n")


class CheckOut(BaseModel):
    ok: bool
    detail: str


class MailboxOut(BaseModel):
    id: int
    email: str
    display_name: str
    # Added under every campaign email and follow-up from this mailbox.
    signature: str
    smtp_host: str
    smtp_port: int
    smtp_security: SmtpSecurity
    smtp_username: str
    # PASSWORD (webmail, or a Google App Password), GOOGLE_OAUTH ("Connect with Google") or GOOGLE_ADMIN.
    auth_method: AuthMethod
    # The Google account that allowed access (GOOGLE_OAUTH).
    oauth_account: str | None = None
    imap_host: str | None
    imap_port: int
    sent_folder: str | None
    # Why the last Sent copy couldn't be saved, in plain words, and when (None while copies are saved).
    sent_copy_error: str | None = None
    sent_copy_error_at: datetime | None = None
    # Reply checking (every 5 minutes, needs IMAP): when the inbox was last read, and what went wrong.
    inbox_checked_at: datetime | None
    inbox_error: str | None
    daily_cap: int
    # Ramp-up: today's limit (campaigns and warm-up together), and which ramp-up day it is (None = done/off).
    daily_limit_today: int
    ramp_up_enabled: bool
    ramp_start_date: date | None
    ramp_start_limit: int
    ramp_day: int | None
    warmup_enabled: bool
    # Campaign emails from this mailbox are paused (warm-up carries on), and why: an alert kind
    # (app.services.alerts.KINDS: "warmup_low", "hard_bounces", "blacklisted", "dns_broken").
    campaigns_paused_at: datetime | None
    campaigns_paused_reason: str | None
    status: MailboxStatus
    last_error: str | None
    next_send_at: datetime | None
    sent_today: int
    created_at: datetime
    archived_at: datetime | None
    # False once it has sent (or tried to send) an email, or while a running/paused campaign uses it.
    # Such a mailbox can be archived instead, which keeps its history.
    can_delete: bool
    # Result of the connection test run by this request (adding, editing settings, reactivating).
    connection: CheckOut | None = None


class MailboxIn(BaseModel):
    email: EmailStr
    display_name: str = Field(min_length=1, max_length=200)
    signature: str = Field(default="", max_length=SIGNATURE_MAX)
    # PASSWORD: the servers below with a password (webmail / cPanel, or Gmail with an App Password).
    # GOOGLE_ADMIN: a Google Workspace mailbox through the admin connection (Settings → Google): no servers
    # or password needed. ("Connect with Google" mailboxes are added through /api/google/connect instead.)
    auth_method: Literal[AuthMethod.PASSWORD, AuthMethod.GOOGLE_ADMIN] = AuthMethod.PASSWORD
    smtp_host: str | None = Field(default=None, min_length=1, max_length=255)
    smtp_port: int | None = Field(default=None, ge=1, le=65535)
    smtp_security: SmtpSecurity | None = None
    smtp_username: str | None = Field(default=None, min_length=1, max_length=320)
    smtp_password: str | None = Field(default=None, min_length=1, max_length=500)
    # Incoming mail server for the Sent copy (cPanel: same host as SMTP, port 993). Blank = no copy.
    imap_host: str | None = Field(default=None, max_length=255)
    imap_port: int = Field(default=993, ge=1, le=65535)
    daily_cap: int = Field(default=40, ge=1, le=500)
    # A new mailbox starts slowly; turn off for one that has been sending for a while.
    ramp_up_enabled: bool = True
    ramp_start_limit: int = Field(default=5, ge=1, le=500)
    warmup_enabled: bool = False

    @model_validator(mode="after")
    def servers_for_a_password(self) -> Self:
        if self.auth_method == AuthMethod.PASSWORD:
            missing = [
                name
                for name in ("smtp_host", "smtp_port", "smtp_security", "smtp_password")
                if getattr(self, name) is None
            ]
            if missing:
                raise ValueError(f"needed with a password: {', '.join(missing)}")
        return self


class MailboxUpdateIn(BaseModel):
    display_name: str | None = Field(default=None, min_length=1, max_length=200)
    # "" removes it.
    signature: str | None = Field(default=None, max_length=SIGNATURE_MAX)
    smtp_host: str | None = Field(default=None, min_length=1, max_length=255)
    smtp_port: int | None = Field(default=None, ge=1, le=65535)
    smtp_security: SmtpSecurity | None = None
    smtp_username: str | None = Field(default=None, min_length=1, max_length=320)
    # Leave out to keep the current password.
    smtp_password: str | None = Field(default=None, min_length=1, max_length=500)
    imap_host: str | None = Field(default=None, max_length=255)
    imap_port: int | None = Field(default=None, ge=1, le=65535)
    daily_cap: int | None = Field(default=None, ge=1, le=500)
    status: MailboxStatus | None = None
    # Turning ramp-up on (again) starts it from today.
    ramp_up_enabled: bool | None = None
    ramp_start_limit: int | None = Field(default=None, ge=1, le=500)
    warmup_enabled: bool | None = None
    # Switch to the Google Workspace admin connection (no password). "Connect with Google" switches through
    # /api/google/connect with this mailbox's id; typing a password switches back to PASSWORD.
    auth_method: Literal[AuthMethod.GOOGLE_ADMIN] | None = None


def _out(db: DB, m: Mailbox, connection: CheckOut | None = None) -> MailboxOut:
    return MailboxOut(
        id=m.id,
        email=m.email,
        display_name=m.display_name,
        signature=m.signature,
        smtp_host=m.smtp_host,
        smtp_port=m.smtp_port,
        smtp_security=m.smtp_security,
        smtp_username=m.smtp_username,
        auth_method=m.auth_method,
        oauth_account=m.oauth_account,
        imap_host=m.imap_host,
        imap_port=m.imap_port,
        inbox_checked_at=m.inbox_checked_at,
        inbox_error=m.inbox_error,
        sent_folder=m.sent_folder,
        sent_copy_error=m.sent_copy_error,
        sent_copy_error_at=m.sent_copy_error_at,
        daily_cap=m.daily_cap,
        daily_limit_today=warmup.daily_limit(m, now().date()),
        ramp_up_enabled=m.ramp_up_enabled,
        ramp_start_date=m.ramp_start_date,
        ramp_start_limit=m.ramp_start_limit,
        ramp_day=warmup.ramp_day(m, now().date()),
        warmup_enabled=m.warmup_enabled,
        campaigns_paused_at=m.campaigns_paused_at,
        campaigns_paused_reason=m.campaigns_paused_reason,
        status=m.status,
        last_error=m.last_error,
        next_send_at=m.next_send_at,
        sent_today=sent_today(db, m.id, now()),
        created_at=m.created_at,
        archived_at=m.archived_at,
        can_delete=_delete_blocker(db, m) is None,
        connection=connection,
    )


def _delete_blocker(db: DB, m: Mailbox) -> str | None:
    """Why this mailbox can't be deleted, or None. Its sending history must survive."""
    if db.scalar(select(exists().where(CampaignRecipient.mailbox_id == m.id))):
        return "mailbox_has_sent"
    in_live_campaign = db.scalar(
        select(
            exists()
            .where(campaign_mailboxes.c.mailbox_id == m.id)
            .where(campaign_mailboxes.c.campaign_id == Campaign.id)
            .where(Campaign.status.in_([CampaignStatus.RUNNING, CampaignStatus.PAUSED]))
        )
    )
    return "mailbox_in_active_campaign" if in_live_campaign else None


def google_servers(email: str) -> dict:
    """Gmail's servers, signed in with a token (no password)."""
    return {
        "smtp_host": google_auth.SMTP_HOST,
        "smtp_port": google_auth.SMTP_PORT,
        "smtp_security": SmtpSecurity.SSL,
        "smtp_username": email,
        "smtp_password_encrypted": None,
        "imap_host": google_auth.IMAP_HOST,
        "imap_port": google_auth.IMAP_PORT,
    }


def _same_servers_or_new_password(current: Any, body: Any, imap_clearable: bool = True) -> None:
    """The saved password (or Google token) only ever goes to the servers it was given for.

    Otherwise anyone who can edit mailboxes could point one at their own server and receive it.
    """

    def wanted(field: str) -> Any:
        if field == "imap_host" and imap_clearable:
            if "imap_host" not in body.model_fields_set:
                return current.imap_host
            return (body.imap_host or "").strip() or None
        value = getattr(body, field)
        if value is None:
            return getattr(current, field)
        return value.strip() if isinstance(value, str) else value

    fields = ["smtp_host", "smtp_port", "smtp_username"]
    if wanted("imap_host") is not None:  # removing the inbox server sends the password nowhere new
        fields += ["imap_host", "imap_port"]
    if any(wanted(f) != getattr(current, f) for f in fields):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "password_needed_for_new_server")


def _admin_only_for_google_admin(user: User) -> None:
    """The admin connection can sign in as ANY address in the company's Google Workspace (the CEO's too), so
    only admins choose which addresses NexaReach sends from and reads that way."""
    if user.role != Role.ADMIN:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "google_admin_admins_only")


def _get(db: DB, mailbox_id: int) -> Mailbox:
    mailbox = db.get(Mailbox, mailbox_id)
    if mailbox is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "mailbox_not_found")
    return mailbox


def _check_servers(security: SmtpSecurity | None, *hosts: str | None) -> None:
    smtp_host = hosts[0] if hosts else None
    if security == SmtpSecurity.NONE and not mailer.plain_allowed(smtp_host):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "plain_smtp_not_allowed")
    if any(host and mailer.is_internal_host(host) for host in hosts):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "mail_server_internal")


@router.get("", response_model=list[MailboxOut])
def list_mailboxes(db: DB, _: CurrentUser, include_archived: bool = False) -> list[MailboxOut]:
    query = select(Mailbox).order_by(Mailbox.email)
    if not include_archived:
        query = query.where(Mailbox.archived_at.is_(None))
    return [_out(db, m) for m in db.scalars(query)]


@router.post("", response_model=MailboxOut, status_code=status.HTTP_201_CREATED)
def create_mailbox(body: MailboxIn, db: DB, user: EditorUser, actor: CurrentActor) -> MailboxOut:
    if body.auth_method != AuthMethod.GOOGLE_ADMIN:
        _check_servers(body.smtp_security, body.smtp_host, body.imap_host)
    email = normalize_email(body.email)
    if db.scalar(select(Mailbox.id).where(Mailbox.email == email)) is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "mailbox_exists")
    if body.auth_method == AuthMethod.GOOGLE_ADMIN:
        _admin_only_for_google_admin(user)
        if not google_auth.settings(db).admin_configured:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "google_admin_not_set_up")
        servers = google_servers(email)
    else:
        servers = {
            "smtp_host": (body.smtp_host or "").strip(),
            "smtp_port": body.smtp_port,
            "smtp_security": body.smtp_security,
            "smtp_username": (body.smtp_username or email).strip(),
            "smtp_password_encrypted": encrypt(body.smtp_password or ""),
            "imap_host": (body.imap_host or "").strip() or None,
            "imap_port": body.imap_port,
        }
    mailbox = Mailbox(
        email=email,
        display_name=body.display_name.strip(),
        signature=_clean_signature(body.signature),
        auth_method=body.auth_method,
        **servers,
        daily_cap=body.daily_cap,
        ramp_up_enabled=body.ramp_up_enabled,
        ramp_start_date=now().date() if body.ramp_up_enabled else None,
        ramp_start_limit=body.ramp_start_limit,
        warmup_enabled=body.warmup_enabled,
        # Never active before its login has been tested (just below).
        status=MailboxStatus.ERROR,
        last_error="Connection not tested yet.",
        created_by_id=user.id,
    )
    db.add(mailbox)
    db.flush()
    log_activity(
        db,
        actor,
        "mailbox.created",
        entity_type="mailbox",
        entity_id=mailbox.id,
        after=snapshot(mailbox, AUDIT_FIELDS),
    )
    db.commit()
    result = _test_and_set_status(db, mailbox, actor)
    return _out(db, mailbox, result)


@router.patch("/{mailbox_id}", response_model=MailboxOut)
def update_mailbox(
    mailbox_id: int, body: MailboxUpdateIn, db: DB, user: EditorUser, actor: CurrentActor
) -> MailboxOut:
    mailbox = _get(db, mailbox_id)
    if body.smtp_security is not None or body.smtp_host is not None or body.imap_host:
        _check_servers(
            body.smtp_security or mailbox.smtp_security, body.smtp_host or mailbox.smtp_host, body.imap_host
        )
    if body.status == MailboxStatus.ACTIVE and mailbox.archived_at is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "mailbox_archived")
    if body.smtp_password is None and body.auth_method != AuthMethod.GOOGLE_ADMIN:
        _same_servers_or_new_password(mailbox, body)
    before = snapshot(mailbox, AUDIT_FIELDS)
    for field in ["display_name", "smtp_host", "smtp_username"]:
        value = getattr(body, field)
        if value is not None:
            setattr(mailbox, field, value.strip())
    if body.signature is not None:
        mailbox.signature = _clean_signature(body.signature)
    if "imap_host" in body.model_fields_set:
        new_host = (body.imap_host or "").strip() or None
        if new_host != mailbox.imap_host:
            # Another server: find its Sent folder again, and read its inbox from the start.
            mailbox.sent_folder = None
            mailbox.inbox_uidvalidity = mailbox.inbox_last_uid = None
            mailbox.inbox_error = None
        mailbox.imap_host = new_host
    for field in ["smtp_port", "smtp_security", "imap_port", "daily_cap", "status", "ramp_start_limit"]:
        value = getattr(body, field)
        if value is not None:
            setattr(mailbox, field, value)
    if body.ramp_up_enabled is not None and body.ramp_up_enabled != mailbox.ramp_up_enabled:
        mailbox.ramp_up_enabled = body.ramp_up_enabled
        mailbox.ramp_start_date = now().date() if body.ramp_up_enabled else None
    if body.warmup_enabled is not None:
        mailbox.warmup_enabled = body.warmup_enabled
    switched_to_admin = (
        body.auth_method == AuthMethod.GOOGLE_ADMIN and mailbox.auth_method != AuthMethod.GOOGLE_ADMIN
    )
    if switched_to_admin:
        _admin_only_for_google_admin(user)
        if not google_auth.settings(db).admin_configured:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "google_admin_not_set_up")
        for field, value in google_servers(mailbox.email).items():
            setattr(mailbox, field, value)
        mailbox.auth_method = AuthMethod.GOOGLE_ADMIN
        mailbox.oauth_refresh_token_encrypted = mailbox.oauth_account = None
    password_changed = body.smtp_password is not None
    if password_changed:
        mailbox.smtp_password_encrypted = encrypt(body.smtp_password)
        # A password (e.g. a Google App Password) replaces a Google sign-in.
        mailbox.auth_method = AuthMethod.PASSWORD
        mailbox.oauth_refresh_token_encrypted = mailbox.oauth_account = None
    if body.status == MailboxStatus.ACTIVE:
        # Reactivating only sticks if the connection test below passes.
        mailbox.status = before["status"] if before["status"] != MailboxStatus.PAUSED else MailboxStatus.ERROR
    after = snapshot(mailbox, AUDIT_FIELDS)
    if before != after or password_changed:
        old, new = changes(before, after)
        if password_changed:
            new["password_changed"] = True
        log_activity(
            db, actor, "mailbox.updated", entity_type="mailbox", entity_id=mailbox.id, before=old, after=new
        )
        db.commit()
    connection_changed = (
        password_changed
        or switched_to_admin
        or any(
            before[f] != after[f]
            for f in ("smtp_host", "smtp_port", "smtp_security", "smtp_username", "imap_host", "imap_port")
        )
    )
    result = None
    if connection_changed or body.status == MailboxStatus.ACTIVE:
        result = _test_and_set_status(db, mailbox, actor)
    return _out(db, mailbox, result)


@router.delete("/{mailbox_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_mailbox(mailbox_id: int, db: DB, _: EditorUser, actor: CurrentActor) -> None:
    """Only for a mailbox that never sent an email and no running or paused campaign uses."""
    mailbox = _get(db, mailbox_id)
    blocker = _delete_blocker(db, mailbox)
    if blocker:
        raise HTTPException(status.HTTP_409_CONFLICT, blocker)
    # Drafts and finished campaigns that listed it simply lose it.
    db.execute(delete(campaign_mailboxes).where(campaign_mailboxes.c.mailbox_id == mailbox.id))
    log_activity(
        db,
        actor,
        "mailbox.deleted",
        entity_type="mailbox",
        entity_id=mailbox.id,
        before=snapshot(mailbox, AUDIT_FIELDS),
    )
    db.delete(mailbox)
    db.commit()


@router.post("/{mailbox_id}/archive", response_model=MailboxOut)
def archive_mailbox(mailbox_id: int, db: DB, _: EditorUser, actor: CurrentActor) -> MailboxOut:
    """Hide a mailbox and stop it sending, keeping its history. Draft campaigns stop using it."""
    mailbox = _get(db, mailbox_id)
    if mailbox.archived_at is None:
        before = mailbox.status
        mailbox.archived_at = now()
        mailbox.status = MailboxStatus.PAUSED
        drafts = select(Campaign.id).where(Campaign.status == CampaignStatus.DRAFT)
        db.execute(
            delete(campaign_mailboxes).where(
                campaign_mailboxes.c.mailbox_id == mailbox.id, campaign_mailboxes.c.campaign_id.in_(drafts)
            )
        )
        log_activity(
            db,
            actor,
            "mailbox.archived",
            entity_type="mailbox",
            entity_id=mailbox.id,
            before={"status": before},
            after={"status": MailboxStatus.PAUSED, "archived": True},
        )
        db.commit()
    return _out(db, mailbox)


@router.post("/{mailbox_id}/restore", response_model=MailboxOut)
def restore_mailbox(mailbox_id: int, db: DB, _: EditorUser, actor: CurrentActor) -> MailboxOut:
    """Bring an archived mailbox back, paused. "Test and activate" makes it send again."""
    mailbox = _get(db, mailbox_id)
    if mailbox.archived_at is not None:
        mailbox.archived_at = None
        mailbox.status = MailboxStatus.PAUSED
        log_activity(
            db,
            actor,
            "mailbox.restored",
            entity_type="mailbox",
            entity_id=mailbox.id,
            after={"status": "PAUSED"},
        )
        db.commit()
    return _out(db, mailbox)


@router.post("/{mailbox_id}/check", response_model=CheckOut)
def check_mailbox(mailbox_id: int, db: DB, _: EditorUser, actor: CurrentActor) -> CheckOut:
    """Log in to the SMTP (and IMAP) server without sending anything. Passing makes the mailbox
    active again; failing stops it from sending. A paused mailbox stays paused."""
    return _test_and_set_status(db, _get(db, mailbox_id), actor)


def _once_more_if_temporary[T](check: Callable[[Mailbox], T], mailbox: Mailbox) -> tuple[T, bool]:
    """Run a connection check; if it fails for a passing reason (timeout, dropped connection, "try later"),
    wait a moment and run it once more. Returns (result, whether it took the second try). A rejected password
    is never retried: each extra failed login brings cPanel's brute-force block (cPHulk) closer."""
    try:
        return check(mailbox), False
    except (mailer.SendFailed, mailer.SentCopyFailed) as e:
        if not e.temporary:
            raise
    time.sleep(RETRY_PAUSE_SECONDS)
    return check(mailbox), True


def _test_and_set_status(db: DB, mailbox: Mailbox, actor: CurrentActor) -> CheckOut:
    """Test the connection and set the status from the result: a mailbox is only ACTIVE while its login
    works. A slow or dropped connection gets one more try first. Commits."""
    try:
        _, retried = _once_more_if_temporary(mailer.check_login, mailbox)
        tries = " on the second try." if retried else "."
        result = CheckOut(ok=True, detail=f"Signed in to the SMTP server{tries}")
    except mailer.AuthFailed as e:
        result = CheckOut(ok=False, detail=f"The server rejected the username or password ({e}).")
    except mailer.SendFailed as e:
        result = CheckOut(ok=False, detail=str(e))
    if result.ok and mailbox.imap_host:
        try:
            mailbox.sent_folder, _ = _once_more_if_temporary(mailer.check_imap, mailbox)
            mailbox.sent_copy_error = mailbox.sent_copy_error_at = None
            result.detail += f' Sent copies go to the "{mailbox.sent_folder}" folder.'
        except mailer.SentCopyFailed as e:
            # Sending works, so the mailbox is usable; only the Sent copy (and reading replies) is affected.
            reason = mailer.sent_copy_reason(e)
            mailbox.sent_copy_error, mailbox.sent_copy_error_at = reason[:1000], now()
            result.detail += f" But the Sent copy won't work: {reason}"

    before = mailbox.status
    # Paused and archived mailboxes keep their status; only active/not-connected ones follow the test.
    if before != MailboxStatus.PAUSED and mailbox.archived_at is None:
        mailbox.status = MailboxStatus.ACTIVE if result.ok else MailboxStatus.ERROR
    mailbox.last_error = None if result.ok else result.detail
    log_activity(
        db,
        actor,
        "mailbox.checked",
        entity_type="mailbox",
        entity_id=mailbox.id,
        before={"status": before},
        after={"status": mailbox.status, "ok": result.ok, "detail": result.detail},
    )
    db.commit()
    return result


@router.post("/{mailbox_id}/resume-campaigns", response_model=MailboxOut)
def resume_campaigns(mailbox_id: int, db: DB, _: EditorUser, actor: CurrentActor) -> MailboxOut:
    """Let campaign emails go out from this mailbox again after they were paused (an alert: low inbox rate,
    hard bounces, a blacklist...). Acknowledges the alerts that paused it."""
    mailbox = _get(db, mailbox_id)
    if alerts.resume_mailbox(db, mailbox, actor, now()):
        db.commit()
    return _out(db, mailbox)
