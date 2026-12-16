"""End-to-end tests for the auth middleware and /api/auth routes.

Runs the real app through TestClient. Each test pins APP_PASSWORD,
SESSION_SECRET, ADMIN_TOKEN and PRODUCTION in the environment, so nothing
depends on whatever a developer's local config.yaml holds.
"""

import pytest

from backend import auth
from backend.limiter import limiter

PASSWORD = "correct horse battery staple"
ADMIN = "a" * 64


@pytest.fixture(autouse=True)
def _reset_rate_limits():
    # slowapi's in-memory counters outlive a test; without this the 5/minute
    # login limit leaks between tests.
    limiter.reset()
    yield
    limiter.reset()


@pytest.fixture
def enforced(monkeypatch):
    monkeypatch.setenv("APP_PASSWORD", PASSWORD)
    monkeypatch.setenv("SESSION_SECRET", "s" * 64)
    monkeypatch.setenv("ADMIN_TOKEN", ADMIN)
    monkeypatch.setenv("PRODUCTION", "false")  # TestClient is http://, so no Secure cookie


def _login(client, password=PASSWORD):
    return client.post("/api/auth/login", json={"password": password})


def test_gated_routes_reject_anonymous(client, enforced):
    for path in ("/api/resumes", "/api/jobs", "/openapi.json", "/docs"):
        r = client.get(path)
        assert r.status_code == 401, path
        assert r.json() == {"detail": "Not authenticated"}


def test_health_stays_open(client, enforced):
    # Railway's deploy healthcheck hits this; gating it would block deploys.
    assert client.get("/api/health").status_code in (200, 503)
    assert client.get("/api/health").status_code != 401


def test_wrong_password_sets_no_cookie(client, enforced):
    r = _login(client, "wrong")
    assert r.status_code == 401
    assert auth.SESSION_COOKIE not in r.cookies
    assert client.get("/api/resumes").status_code == 401


def test_login_cookie_flags(client, enforced):
    r = _login(client)
    assert r.status_code == 204
    set_cookie = r.headers["set-cookie"].lower()
    assert "httponly" in set_cookie
    assert "samesite=strict" in set_cookie
    assert "path=/" in set_cookie


def test_session_grants_access(client, enforced):
    _login(client)
    assert client.get("/api/resumes").status_code == 200
    assert client.get("/api/auth/session").json() == {"authenticated": True, "auth_enabled": True}


def test_tampered_cookie_rejected(client, enforced):
    _login(client)
    token = client.cookies.get(auth.SESSION_COOKIE)
    # Clear first: set() alongside the real cookie would send both, and the
    # genuine one would still let the request through.
    client.cookies.clear()
    client.cookies.set(auth.SESSION_COOKIE, token[:-1] + ("0" if token[-1] != "0" else "1"))
    assert client.get("/api/resumes").status_code == 401


def test_admin_bearer_grants_non_admin_routes(client, enforced):
    r = client.get("/api/resumes", headers={"Authorization": f"Bearer {ADMIN}"})
    assert r.status_code == 200


def test_wrong_bearer_rejected(client, enforced):
    r = client.get("/api/resumes", headers={"Authorization": "Bearer nope"})
    assert r.status_code == 401


def test_session_alone_does_not_unlock_admin(client, enforced):
    # Admin routes keep their own bearer check on top of the gate.
    _login(client)
    assert client.post("/api/admin/rematch-stale").status_code == 401


def test_logout_ends_session(client, enforced):
    _login(client)
    assert client.post("/api/auth/logout").status_code == 204
    assert client.get("/api/resumes").status_code == 401
    assert client.get("/api/auth/session").json()["authenticated"] is False


def test_login_rate_limited(client, enforced):
    codes = [_login(client, "wrong").status_code for _ in range(6)]
    assert codes[:5] == [401] * 5
    assert codes[5] == 429


def test_login_limit_is_shared_across_client_addresses(enforced):
    # Regression: per-IP keying never limited anything behind Railway's proxy.
    # Attempts from different addresses must draw from the same bucket.
    from fastapi.testclient import TestClient
    from backend.main import app

    codes = []
    for i in range(6):
        with TestClient(app, client=(f"10.0.0.{i}", 50000)) as c:
            codes.append(_login(c, "wrong").status_code)
    assert codes[:5] == [401] * 5
    assert codes[5] == 429


def test_production_without_secrets_fails_closed(client, monkeypatch):
    monkeypatch.setenv("PRODUCTION", "true")
    monkeypatch.setenv("APP_PASSWORD", "")
    monkeypatch.setenv("SESSION_SECRET", "")
    r = client.get("/api/resumes")
    assert r.status_code == 503
    # Health is never gated, so a misconfigured deploy still passes Railway's healthcheck
    # (its own 503 means "database down", which this test's DB is not).
    assert client.get("/api/health").status_code == 200
    assert _login(client, "anything").status_code == 503


def test_half_configured_fails_closed_even_in_dev(client, monkeypatch):
    monkeypatch.setenv("PRODUCTION", "false")
    monkeypatch.setenv("APP_PASSWORD", PASSWORD)
    monkeypatch.setenv("SESSION_SECRET", "")
    assert client.get("/api/resumes").status_code == 503


def test_dev_without_secrets_is_open(client, monkeypatch):
    monkeypatch.setenv("PRODUCTION", "false")
    monkeypatch.setenv("APP_PASSWORD", "")
    monkeypatch.setenv("SESSION_SECRET", "")
    assert client.get("/api/resumes").status_code == 200
    assert client.get("/api/auth/session").json() == {"authenticated": True, "auth_enabled": False}
