"""Login, session status and logout. See backend/auth.py for the design."""

import logging
import time

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

from backend import auth
from backend.limiter import limiter

logger = logging.getLogger(__name__)

router = APIRouter()


class LoginRequest(BaseModel):
    password: str = Field(..., min_length=1, max_length=1024)


def _mode() -> str:
    return auth.auth_mode(auth.app_password(), auth.session_secret(), auth.is_production())


def _login_bucket(request: Request) -> str:
    # One shared bucket, not per-IP. Behind Railway's proxy the per-IP key
    # (get_remote_address) never limited anything in production: 13 wrong
    # logins in a minute all came back 401. With a single user, every login
    # attempt is either that user or an attacker, so counting them together is
    # both correct and proxy-proof. Cost: an attacker can lock the real user out
    # a minute at a time, accepted for a single-user app.
    return "login"


@router.post("/login", status_code=204)
@limiter.limit("5/minute", key_func=_login_bucket)
def login(request: Request, body: LoginRequest, response: Response):
    mode = _mode()
    if mode == auth.MISCONFIGURED:
        raise HTTPException(status_code=503, detail="Authentication is not configured")
    if mode == auth.DISABLED:
        return None

    if not auth.secrets_match(body.password, auth.app_password()):
        logger.warning("Failed login attempt")
        raise HTTPException(status_code=401, detail="Incorrect password")

    token = auth.make_session_token(auth.session_secret(), int(time.time()))
    response.set_cookie(
        auth.SESSION_COOKIE,
        token,
        max_age=auth.SESSION_TTL_DAYS * 86400,
        httponly=True,
        secure=auth.is_production(),
        samesite="strict",
        path="/",
    )
    # Returning None lets FastAPI build the 204 and carry the cookie header over.
    return None


@router.get("/session")
@limiter.limit("60/minute")
def session(request: Request):
    mode = _mode()
    authenticated = mode == auth.DISABLED or (
        mode == auth.ENFORCED
        and auth.verify_session_token(
            request.cookies.get(auth.SESSION_COOKIE), auth.session_secret(), int(time.time())
        )
    )
    return {"authenticated": authenticated, "auth_enabled": mode != auth.DISABLED}


@router.post("/logout", status_code=204)
@limiter.limit("30/minute")
def logout(request: Request, response: Response):
    # Sessions are stateless, so this only clears the browser's copy. Rotating
    # SESSION_SECRET is what invalidates every outstanding session.
    response.delete_cookie(
        auth.SESSION_COOKIE, path="/", httponly=True,
        secure=auth.is_production(), samesite="strict",
    )
    return None
