"""Signing in to Google Workspace / Gmail mailboxes without a password (XOAUTH2 for SMTP and IMAP).

Two ways, both set up once by an admin in Settings → Google:

- "Connect with Google" (AuthMethod.GOOGLE_OAUTH): the person signs in at Google and allows NexaReach; we keep
  the refresh token (encrypted). Needs an OAuth client (made "Internal" in the company's Google Cloud project,
  so Google doesn't review it) and an https web address for Google to send the person back to.
- Admin connection (AuthMethod.GOOGLE_ADMIN): the Workspace admin lets a service account act for the
  company's mailboxes (domain-wide delegation, scope https://mail.google.com/). Adding a mailbox is then just
  its address. The key reaches every mailbox of the domain, so it's stored encrypted and never shown again.

Access tokens last an hour; each process keeps them in memory until 5 minutes before they expire. Tests swap
`transport` for a fake Google.
"""

import base64
import hashlib
import hmac
import json
import secrets
import time
from dataclasses import dataclass
from ipaddress import ip_address
from typing import Any
from urllib.parse import urlencode, urlparse

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.crypto import _key, decrypt, encrypt
from app.core.db import SessionLocal
from app.services.app_settings import get_json, set_json

SETTINGS_KEY = "google.settings"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"  # noqa: S105 (an address, not a secret)
MAIL_SCOPE = "https://mail.google.com/"
SCOPES = f"{MAIL_SCOPE} openid email profile"
SMTP_HOST, SMTP_PORT = "smtp.gmail.com", 465
IMAP_HOST, IMAP_PORT = "imap.gmail.com", 993
CALLBACK_PATH = "/api/google/callback"
STATE_MINUTES = 15
TIMEOUT = httpx.Timeout(10.0, read=20.0)
# Swapped in tests for a fake Google (no network in tests).
transport: httpx.BaseTransport | None = None


class GoogleAuthError(Exception):
    def __init__(self, message: str, *, permanent: bool):
        super().__init__(message)
        # Permanent: access was removed or the setup is wrong (sign in again / fix the settings). Otherwise a
        # passing problem (Google slow or down) that a later try may not have.
        self.permanent = permanent


# --- Settings -------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class GoogleSettings:
    client_id: str
    client_secret: str | None
    client_secret_set_at: str | None
    service_account: dict[str, Any] | None
    service_account_set_at: str | None

    @property
    def oauth_configured(self) -> bool:
        return bool(self.client_id and self.client_secret)

    @property
    def admin_configured(self) -> bool:
        return self.service_account is not None


def settings(db: Session) -> GoogleSettings:
    raw = get_json(db, SETTINGS_KEY)

    def readable(field: str) -> str | None:
        try:
            return decrypt(raw[field]) if raw.get(field) else None
        except ValueError:
            return None  # saved with another ENCRYPTION_KEY: as if not set

    account = readable("service_account_encrypted")
    return GoogleSettings(
        client_id=str(raw.get("client_id") or ""),
        client_secret=readable("client_secret_encrypted"),
        client_secret_set_at=raw.get("client_secret_set_at"),
        service_account=json.loads(account) if account else None,
        service_account_set_at=raw.get("service_account_set_at"),
    )


def save_settings(
    db: Session,
    user_id: int,
    at: str,
    *,
    client_id: str | None = None,
    client_secret: str | None = None,
    service_account: dict[str, Any] | None = None,
    remove_service_account: bool = False,
) -> None:
    """None keeps what's saved. The caller commits."""
    raw = dict(get_json(db, SETTINGS_KEY))
    if client_id is not None:
        raw["client_id"] = client_id.strip()
    if client_secret:
        raw["client_secret_encrypted"] = encrypt(client_secret.strip())
        raw["client_secret_set_at"] = at
    if service_account is not None:
        raw["service_account_encrypted"] = encrypt(json.dumps(service_account))
        raw["service_account_set_at"] = at
    if remove_service_account:
        raw.pop("service_account_encrypted", None)
        raw.pop("service_account_set_at", None)
    set_json(db, SETTINGS_KEY, raw, user_id, secret=True)
    _tokens.clear()


def parse_service_account(text: str) -> dict[str, Any]:
    """The JSON key file Google Cloud gives for a service account. Raises ValueError (in plain words)."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise ValueError("That isn't a JSON key file. Paste the whole file Google Cloud downloaded.") from e
    if not isinstance(data, dict) or data.get("type") != "service_account":
        raise ValueError('That JSON isn\'t a service account key (it should say "type": "service_account").')
    missing = [k for k in ("client_email", "private_key", "client_id") if not data.get(k)]
    if missing:
        raise ValueError(f"The key file is missing {', '.join(missing)}.")
    try:
        key = serialization.load_pem_private_key(str(data["private_key"]).encode(), password=None)
    except (ValueError, TypeError) as e:
        raise ValueError("The key file's private key can't be read.") from e
    if not isinstance(key, rsa.RSAPrivateKey):
        raise ValueError("The key file's private key isn't an RSA key.")
    return {k: data[k] for k in ("client_email", "private_key", "client_id", "project_id") if k in data}


def redirect_uri() -> str:
    return get_settings().app_base_url.rstrip("/") + CALLBACK_PATH


def oauth_problem(google: GoogleSettings) -> str | None:
    """Why "Connect with Google" can't be used yet (an error code), or None."""
    if not google.oauth_configured:
        return "google_oauth_not_set_up"
    host = urlparse(redirect_uri()).hostname or ""
    if host in ("localhost", "127.0.0.1", "::1"):
        # Google allows http://localhost, which is right for a test copy on a laptop. On the real server it
        # would send people back to their own computer, so APP_BASE_URL must be the address they use.
        return None if get_settings().is_test_copy else "google_oauth_localhost"
    try:
        ip_address(host)
        return "google_oauth_needs_domain"  # Google refuses to send people back to a bare IP address
    except ValueError:
        pass
    if urlparse(redirect_uri()).scheme != "https":
        return "google_oauth_needs_https"
    return None


# --- "Connect with Google" ------------------------------------------------------------------------------


def _sign(payload: bytes) -> str:
    return hmac.new(_key(), b"google-oauth-state\0" + payload, hashlib.sha256).hexdigest()


def make_state(user_id: int, mailbox_id: int | None, now: float | None = None) -> str:
    """Signed and short-lived, tied to the person who started it (checked again on the way back)."""
    payload = json.dumps(
        {
            "u": user_id,
            "m": mailbox_id,
            "e": int((time.time() if now is None else now) + STATE_MINUTES * 60),
            "n": secrets.token_hex(8),
        },
        separators=(",", ":"),
    ).encode()
    return base64.urlsafe_b64encode(payload).decode().rstrip("=") + "." + _sign(payload)


def read_state(state: str, user_id: int, now: float | None = None) -> int | None:
    """The mailbox to reconnect (None for a new one). Raises GoogleAuthError if it's forged, too old or
    someone else's."""
    try:
        encoded, signature = state.split(".", 1)
        payload = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
        data = json.loads(payload)
    except (ValueError, json.JSONDecodeError) as e:
        raise GoogleAuthError("The answer from Google wasn't ours.", permanent=True) from e
    if not hmac.compare_digest(signature, _sign(payload)) or data.get("u") != user_id:
        raise GoogleAuthError("The answer from Google wasn't ours.", permanent=True)
    if data.get("e", 0) < (time.time() if now is None else now):
        raise GoogleAuthError("That took too long. Press Connect with Google again.", permanent=True)
    return data.get("m")


def authorize_url(google: GoogleSettings, state: str, login_hint: str | None = None) -> str:
    params = {
        "client_id": google.client_id,
        "redirect_uri": redirect_uri(),
        "response_type": "code",
        "scope": SCOPES,
        "access_type": "offline",  # a refresh token, to keep sending without the person
        "prompt": "consent",  # always a new refresh token, even when allowed before
        "include_granted_scopes": "true",
        "state": state,
    }
    if login_hint:
        params["login_hint"] = login_hint
    return f"{AUTH_URL}?{urlencode(params)}"


def _post(data: dict[str, str]) -> dict[str, Any]:
    try:
        with httpx.Client(timeout=TIMEOUT, transport=transport) as http:
            response = http.post(TOKEN_URL, data=data)
    except httpx.HTTPError as e:
        raise GoogleAuthError(f"Couldn't reach Google ({type(e).__name__}).", permanent=False) from e
    try:
        body = response.json()
    except ValueError:
        body = {}
    if response.status_code == 200 and isinstance(body, dict) and body.get("access_token"):
        return body
    if not isinstance(body, dict):
        body = {}
    error = str(body.get("error") or response.status_code)
    detail = str(body.get("error_description") or "")
    if error in ("invalid_grant", "unauthorized_client", "invalid_client", "access_denied", "invalid_scope"):
        raise GoogleAuthError(_explain(error, detail), permanent=True)
    raise GoogleAuthError(f"Google answered {error} {detail}".strip(), permanent=response.status_code < 500)


def _explain(error: str, detail: str) -> str:
    if error == "invalid_grant":
        return "Google access was removed or has expired. Reconnect the mailbox with Google."
    if error == "unauthorized_client":
        return (
            "The Workspace admin hasn't allowed NexaReach for this mailbox yet (domain-wide delegation with "
            f"the scope {MAIL_SCOPE}), or the mailbox isn't in that Google Workspace."
        )
    if error == "invalid_client":
        return "The Google client ID or secret in Settings → Google is wrong."
    return f"Google refused: {error} {detail}".strip()


@dataclass(frozen=True)
class Connected:
    # The permissions Google actually gave (people can untick the mail one on Google's consent screen).
    scopes: frozenset[str]
    email: str
    name: str | None
    refresh_token: str | None
    access_token: str
    expires_in: int


def exchange_code(google: GoogleSettings, code: str) -> Connected:
    """The code Google sent back → tokens and the account's address."""
    body = _post(
        {
            "code": code,
            "client_id": google.client_id,
            "client_secret": google.client_secret or "",
            "redirect_uri": redirect_uri(),
            "grant_type": "authorization_code",
        }
    )
    claims = _id_token_claims(str(body.get("id_token") or ""))
    email = str(claims.get("email") or "").strip().lower()
    if not email or claims.get("email_verified") is False:
        raise GoogleAuthError("Google didn't say which address was connected.", permanent=True)
    return Connected(
        scopes=frozenset(str(body.get("scope") or "").split()),
        email=email,
        name=str(claims.get("name") or "").strip() or None,
        refresh_token=body.get("refresh_token"),
        access_token=str(body["access_token"]),
        expires_in=int(body.get("expires_in") or 3600),
    )


def _id_token_claims(id_token: str) -> dict[str, Any]:
    """The ID token came straight from Google's token endpoint over TLS, so its claims can be read as
    they are (OpenID Connect Core 3.1.3.7)."""
    try:
        part = id_token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    except (IndexError, ValueError, json.JSONDecodeError):
        return {}


# --- Admin connection (service account) -------------------------------------------------------------------


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def service_assertion(account: dict[str, Any], email: str, now: int | None = None) -> str:
    """A signed JWT asking Google for a token that acts as `email`."""
    issued = int(time.time() if now is None else now)
    header = _b64(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
    claims = _b64(
        json.dumps(
            {
                "iss": account["client_email"],
                "sub": email,
                "scope": MAIL_SCOPE,
                "aud": TOKEN_URL,
                "iat": issued,
                "exp": issued + 3600,
            }
        ).encode()
    )
    key = serialization.load_pem_private_key(str(account["private_key"]).encode(), password=None)
    assert isinstance(key, rsa.RSAPrivateKey)
    signature = key.sign(f"{header}.{claims}".encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{header}.{claims}.{_b64(signature)}"


def service_token(account: dict[str, Any], email: str) -> tuple[str, int]:
    body = _post(
        {
            "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
            "assertion": service_assertion(account, email),
        }
    )
    return str(body["access_token"]), int(body.get("expires_in") or 3600)


# --- Access tokens for signing in ---------------------------------------------------------------------------

# (mailbox email, method) → (token, unix time it stops being used)
_tokens: dict[tuple[str, str], tuple[str, float]] = {}
MARGIN_SECONDS = 300


def remember(email: str, method: str, token: str, expires_in: int) -> None:
    _tokens[(email.lower(), method)] = (token, time.time() + expires_in - MARGIN_SECONDS)


def forget(email: str) -> None:
    for key in [k for k in _tokens if k[0] == email.lower()]:
        _tokens.pop(key, None)


def _load_settings() -> GoogleSettings:
    with SessionLocal() as db:
        return settings(db)


def access_token(mailbox: Any) -> str:
    """A current access token for a Google mailbox (Mailbox with auth_method GOOGLE_OAUTH or GOOGLE_ADMIN)."""
    method = str(mailbox.auth_method)
    email = mailbox.email.lower()
    cached = _tokens.get((email, method))
    if cached and cached[1] > time.time():
        return cached[0]
    google = _load_settings()
    if method == "GOOGLE_ADMIN":
        if not google.service_account:
            raise GoogleAuthError(
                "The Google admin connection isn't set up (Settings → Google).", permanent=True
            )
        token, expires_in = service_token(google.service_account, email)
    else:
        if not google.oauth_configured:
            raise GoogleAuthError("Connect with Google isn't set up (Settings → Google).", permanent=True)
        if not mailbox.oauth_refresh_token_encrypted:
            raise GoogleAuthError(
                "This mailbox has no Google access. Reconnect it with Google.", permanent=True
            )
        body = _post(
            {
                "client_id": google.client_id,
                "client_secret": google.client_secret or "",
                "refresh_token": decrypt(mailbox.oauth_refresh_token_encrypted),
                "grant_type": "refresh_token",
            }
        )
        token, expires_in = str(body["access_token"]), int(body.get("expires_in") or 3600)
    remember(email, method, token, expires_in)
    return token


def xoauth2(email: str, token: str) -> str:
    """The XOAUTH2 sign-in string (before base64) for SMTP AUTH and IMAP AUTHENTICATE."""
    return f"user={email}\x01auth=Bearer {token}\x01\x01"
