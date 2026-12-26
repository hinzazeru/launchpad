"""/api/health must not build a Gemini client per call.

The Docker HEALTHCHECK hits it every 30 s; building a GeminiBulletRewriter
(and its genai.Client) each time logged "Gemini bullet rewriter initialized"
2,880 times a day in production.
"""

import asyncio
import json
from unittest.mock import MagicMock, patch

from backend import main
from backend.routers import analysis
from src.integrations import gemini_client


def test_health_builds_one_gemini_client():
    fake = MagicMock()
    fake.is_available.return_value = True
    with patch.object(analysis, "_rewriter", None), \
         patch.object(gemini_client, "GeminiBulletRewriter", return_value=fake) as built, \
         patch("src.database.db.SessionLocal", return_value=MagicMock()):
        for _ in range(3):
            response = asyncio.run(main.health_check())

    assert built.call_count == 1
    body = json.loads(response.body)
    assert body["status"] == "ok"
    assert body["services"]["gemini"] == "available"
