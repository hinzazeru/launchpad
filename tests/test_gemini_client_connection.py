"""Tests for GeminiClient.test_connection().

What this guards: test_connection() backs /api/search/health/gemini, the only
check that makes a real call. On gemini-3-* models max_output_tokens covers
thinking as well as output, and a cap of 10 was used up by thinking alone, so a
working key came back as `available: False (finish_reason: MAX_TOKENS)`. A
health check that always says "down" gets ignored, which is exactly when a
provider silently revoking the key would go unnoticed.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

from src.integrations.gemini_client import GeminiClient


def _client(generate_content):
    """A GeminiClient with a mocked SDK client, skipping config and network."""
    c = GeminiClient.__new__(GeminiClient)
    c.enabled = True
    c.model_name = "gemini-3-flash-preview"
    c.client = MagicMock()
    c.client.models.generate_content = generate_content
    c._rate_limiter = SimpleNamespace(call_with_retry=lambda fn, **kw: fn(**kw))
    return c


def _response(parts, finish_reason="STOP"):
    candidate = SimpleNamespace(
        content=SimpleNamespace(parts=parts), finish_reason=finish_reason
    )
    return SimpleNamespace(candidates=[candidate])


def test_working_key_reports_available():
    gen = MagicMock(return_value=_response([SimpleNamespace(text="OK")]))
    result = _client(gen).test_connection()
    assert result["available"] is True
    assert result["model"] == "gemini-3-flash-preview"


def test_token_cap_leaves_room_for_thinking():
    gen = MagicMock(return_value=_response([SimpleNamespace(text="OK")]))
    _client(gen).test_connection()
    cap = gen.call_args.kwargs["config"].max_output_tokens
    # Thinking alone has been observed using well over 10 tokens on this prompt.
    assert cap >= 512


def test_truncated_response_is_still_reported_down():
    # A genuinely empty reply must not be masked as healthy.
    gen = MagicMock(return_value=_response(None, finish_reason="MAX_TOKENS"))
    result = _client(gen).test_connection()
    assert result["available"] is False
    assert "MAX_TOKENS" in result["error"]


def test_revoked_key_reports_down_with_error():
    gen = MagicMock(side_effect=Exception("400 API_KEY_INVALID"))
    result = _client(gen).test_connection()
    assert result["available"] is False
    assert "API_KEY_INVALID" in result["error"]
