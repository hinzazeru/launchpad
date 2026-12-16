"""Single-user authentication for the web app.

One password (APP_PASSWORD) unlocks a 30-day session cookie signed with
SESSION_SECRET. Scripts may instead send `Authorization: Bearer <ADMIN_TOKEN>`.

Before this existed the API was fully public: resumes, matches and paid search
triggers were reachable by anyone holding the Railway URL, and *.up.railway.app
hostnames are published in certificate-transparency logs.

The functions here are pure (no FastAPI) so the security-relevant logic is
testable on its own; the middleware and routes live in backend/main.py and
backend/routers/auth.py.
"""

import hashlib
import hmac
import os
import re
from typing import Optional

SESSION_COOKIE = "launchpad_session"
SESSION_TTL_DAYS = 30
TOKEN_VERSION = "v1"

# Gated: every API route plus the generated API docs, which map the whole API.
GATED_PREFIXES = ("/api/", "/docs", "/redoc", "/openapi.json")
# Open: Railway's deploy healthcheck and the auth routes themselves.
OPEN_PATHS = frozenset({
    "/api/health",
    "/api/auth/login",
    "/api/auth/session",
    "/api/auth/logout",
})

ENFORCED = "enforced"
DISABLED = "disabled"
MISCONFIGURED = "misconfigured"


def _secret(config_key: str, env_var: str) -> str:
    """Read a secret as a raw string.

    Deliberately bypasses Config.get(): with no default it infers types from
    content, so a password of "12345" would arrive as an int and "true" as a bool.
    """
    value = os.environ.get(env_var)
    if value is None:
        from src.config import get_config
        value = get_config().get(config_key)
    return "" if value is None else str(value)


def app_password() -> str:
    return _secret("auth.password", "APP_PASSWORD")


def session_secret() -> str:
    return _secret("auth.session_secret", "SESSION_SECRET")


def admin_token() -> str:
    return _secret("admin.token", "ADMIN_TOKEN")


def is_production() -> bool:
    return os.getenv("PRODUCTION", "false").lower() == "true"


def auth_mode(password: str, secret: str, production: bool) -> str:
    """Decide whether auth is enforced, off, or broken.

    Both secrets set -> enforced. Neither set -> off in dev (local work and the
    test suite stay unchanged) but misconfigured in production, which fails
    closed. Exactly one set is always misconfigured: a half-done setup is a
    mistake, not a request to turn auth off.
    """
    if password and secret:
        return ENFORCED
    if not password and not secret and not production:
        return DISABLED
    return MISCONFIGURED


def make_session_token(secret: str, now: int, ttl_days: int = SESSION_TTL_DAYS) -> str:
    """Return `v1.<expiry>.<hmac>`; `now` is a Unix timestamp."""
    expiry = now + ttl_days * 86400
    payload = f"{TOKEN_VERSION}.{expiry}"
    sig = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def verify_session_token(token: Optional[str], secret: str, now: int) -> bool:
    """True only for an unexpired token signed with `secret`. Never raises."""
    if not token or not secret:
        return False
    parts = token.split(".")
    if len(parts) != 3 or parts[0] != TOKEN_VERSION or not parts[1].isdigit():
        return False
    payload = f"{parts[0]}.{parts[1]}"
    expected = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, parts[2]):
        return False
    return int(parts[1]) > now


def secrets_match(given: Optional[str], expected: str) -> bool:
    """Constant-time comparison; empty never matches.

    Hashing first gives both sides equal length, so compare_digest doesn't leak
    the expected value's length either.
    """
    if not given or not expected:
        return False
    return hmac.compare_digest(
        hashlib.sha256(given.encode()).digest(),
        hashlib.sha256(expected.encode()).digest(),
    )


def bearer_token(authorization: Optional[str]) -> Optional[str]:
    if not authorization:
        return None
    scheme, _, value = authorization.partition(" ")
    return value.strip() if scheme.lower() == "bearer" and value.strip() else None


def is_gated(path: str) -> bool:
    """Whether a request path requires authentication.

    Normalises repeated slashes and case first, so `//api/resumes` or
    `/API/resumes` can't slip past a prefix check. Anything ambiguous is gated.
    """
    normalised = re.sub(r"/+", "/", path).lower()
    if normalised in OPEN_PATHS:
        return False
    return normalised.startswith(GATED_PREFIXES) or normalised == "/api"
