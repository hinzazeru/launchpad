"""Tests for the pure auth primitives in backend/auth.py.

These carry the security weight: a token that verifies when it shouldn't, or a
path check that a stray slash defeats, reopens the API that this module exists
to close.
"""

from backend import auth

SECRET = "s" * 64
NOW = 1_800_000_000


class TestSessionToken:
    def test_round_trip(self):
        assert auth.verify_session_token(auth.make_session_token(SECRET, NOW), SECRET, NOW)

    def test_valid_until_expiry(self):
        token = auth.make_session_token(SECRET, NOW, ttl_days=30)
        assert auth.verify_session_token(token, SECRET, NOW + 30 * 86400 - 1)
        assert not auth.verify_session_token(token, SECRET, NOW + 30 * 86400)

    def test_tampered_signature_fails(self):
        token = auth.make_session_token(SECRET, NOW)
        flipped = token[:-1] + ("0" if token[-1] != "0" else "1")
        assert not auth.verify_session_token(flipped, SECRET, NOW)

    def test_extended_expiry_fails(self):
        # Pushing the expiry out without re-signing must not extend the session.
        version, expiry, sig = auth.make_session_token(SECRET, NOW).split(".")
        forged = f"{version}.{int(expiry) + 10**6}.{sig}"
        assert not auth.verify_session_token(forged, SECRET, NOW)

    def test_other_secret_fails(self):
        token = auth.make_session_token("other" * 10, NOW)
        assert not auth.verify_session_token(token, SECRET, NOW)

    def test_garbage_never_raises(self):
        for bad in (None, "", "v1", "v1.x.y", "v2.1.abc", "....", "v1.-5.abc", "v1.99999999999.%%"):
            assert not auth.verify_session_token(bad, SECRET, NOW)

    def test_empty_secret_rejects_everything(self):
        token = auth.make_session_token("", NOW)
        assert not auth.verify_session_token(token, "", NOW)


class TestSecretsMatch:
    def test_match(self):
        assert auth.secrets_match("hunter2", "hunter2")

    def test_mismatch(self):
        assert not auth.secrets_match("hunter3", "hunter2")

    def test_empty_never_matches(self):
        assert not auth.secrets_match("", "")
        assert not auth.secrets_match(None, "x")
        assert not auth.secrets_match("x", "")


class TestBearer:
    def test_parses(self):
        assert auth.bearer_token("Bearer abc") == "abc"
        assert auth.bearer_token("bearer abc") == "abc"

    def test_rejects_other_schemes_and_blanks(self):
        for header in (None, "", "Basic abc", "Bearer", "Bearer   "):
            assert auth.bearer_token(header) is None


class TestAuthMode:
    def test_both_set_is_enforced_anywhere(self):
        assert auth.auth_mode("p", "s", production=True) == auth.ENFORCED
        assert auth.auth_mode("p", "s", production=False) == auth.ENFORCED

    def test_neither_set_is_disabled_only_in_dev(self):
        assert auth.auth_mode("", "", production=False) == auth.DISABLED
        assert auth.auth_mode("", "", production=True) == auth.MISCONFIGURED

    def test_half_configured_is_misconfigured_anywhere(self):
        for production in (True, False):
            assert auth.auth_mode("p", "", production) == auth.MISCONFIGURED
            assert auth.auth_mode("", "s", production) == auth.MISCONFIGURED


class TestIsGated:
    def test_api_and_docs_are_gated(self):
        for path in ("/api/resumes", "/api/admin/rematch-stale", "/docs",
                     "/docs/oauth2-redirect", "/redoc", "/openapi.json", "/api"):
            assert auth.is_gated(path), path

    def test_open_paths(self):
        for path in ("/api/health", "/api/auth/login", "/api/auth/session", "/api/auth/logout"):
            assert not auth.is_gated(path), path

    def test_frontend_is_open(self):
        for path in ("/", "/matches", "/assets/index-abc.js", "/favicon.ico"):
            assert not auth.is_gated(path), path

    def test_slash_and_case_tricks_stay_gated(self):
        for path in ("//api/resumes", "/api//resumes", "/API/resumes", "/Docs", "///openapi.json"):
            assert auth.is_gated(path), path

    def test_open_path_lookalikes_are_gated(self):
        for path in ("/api/health/../resumes", "/api/healthz", "/api/auth/login2"):
            assert auth.is_gated(path), path
