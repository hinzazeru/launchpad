"""Integration tests for fallback and error resilience paths.

Tests that the pipeline handles failures and orders matches:
- Matches rank by their Gemini score alone
- A job provider failure marks the search failed
"""

from unittest.mock import MagicMock, AsyncMock

from src.database.models import SearchJob
from tests.integration.conftest import make_search_client, stop_patches, start_search


# ── Tests ─────────────────────────────────────────────────────────────────────

class TestMatchOrdering:

    def test_matches_rank_by_their_gemini_score(self):
        """Matches sort by overall_score alone; there is no blending."""
        from backend.routers.search import match_score

        matches = [{"overall_score": 0.70}, {"overall_score": 0.95, "gemini_score": 10.0}, {}]
        matches.sort(key=match_score, reverse=True)
        assert [match_score(m) for m in matches] == [0.95, 0.70, 0]


class TestFetchFailure:

    def test_provider_exception_sets_failed(
        self, Session, db, fake_resume_dir, mock_job_matcher, mock_config
    ):
        """If the job provider raises, the SearchJob should be marked failed."""
        failing_provider = MagicMock()
        failing_provider.search_jobs_async = AsyncMock(
            side_effect=RuntimeError("Job provider API down")
        )

        client, ctx = make_search_client(
            Session, fake_resume_dir, failing_provider, mock_job_matcher, mock_config
        )
        try:
            resp = start_search(client)
            search_id = resp.json()["search_id"]

            job = db.query(SearchJob).filter(SearchJob.search_id == search_id).first()
            assert job.status == "failed"
            assert "Job provider API down" in (job.error or "")
        finally:
            stop_patches(ctx)
