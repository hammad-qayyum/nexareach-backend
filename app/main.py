import logging

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.api import (
    auth,
    campaigns,
    deals,
    deliverability,
    dnc,
    drafts,
    duplicates,
    google,
    groups,
    health,
    leads,
    logs,
    mailboxes,
    people,
    quick_replies,
    replies,
    reports,
    scoring,
    settings,
    users,
    warmup,
)
from app.core import crypto
from app.core.config import get_settings
from app.core.errors import init_error_tracking

SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
CSRF_HEADER = "x-requested-with"

init_error_tracking("api")
log = logging.getLogger(__name__)


def _warn_about_unsafe_settings() -> None:
    """Loud warnings in the API log when the live site runs with settings that weaken security."""
    s = get_settings()
    if s.is_test_copy:
        return
    try:
        crypto.check_key()
    except RuntimeError as e:
        log.error("SECURITY: %s. Saved passwords and tokens can't be read or saved.", e)
    if not s.app_base_url.startswith("https://"):
        log.error("SECURITY: APP_BASE_URL is not https: passwords and the login cookie travel in clear.")
    if not s.cookie_secure:
        log.error("SECURITY: COOKIE_SECURE is off: the login cookie may be sent over plain http.")
    if s.smtp_allow_plain:
        log.error("SECURITY: SMTP_ALLOW_PLAIN is on in production; it is ignored here (test copies only).")


_warn_about_unsafe_settings()

# Interactive API docs only on test copies, never on the live site (even if API_DOCS is left on there).
_docs = get_settings().api_docs and get_settings().is_test_copy
app = FastAPI(
    title="FastNexa Outreach API",
    docs_url="/api/docs" if _docs else None,
    redoc_url=None,
    openapi_url="/api/openapi.json" if _docs else None,
)


@app.middleware("http")
async def csrf_guard(request: Request, call_next):
    """Browsers can't add a custom header to a cross-site request without CORS, which we never allow.
    Requiring it on every state-changing request blocks cross-site request forgery."""
    if request.method not in SAFE_METHODS and not request.headers.get(CSRF_HEADER):
        return JSONResponse({"detail": "csrf_header_missing"}, status_code=403)
    return await call_next(request)


for router in (
    auth.router,
    users.router,
    logs.router,
    health.router,
    mailboxes.router,
    settings.router,
    groups.router,
    duplicates.router,
    leads.router,
    dnc.router,
    campaigns.router,
    reports.router,
    people.router,
    replies.router,
    quick_replies.router,
    warmup.router,
    deliverability.router,
    deals.settings_router,
    deals.router,
    scoring.router,
    drafts.router,
    google.router,
):
    app.include_router(router, prefix="/api")
