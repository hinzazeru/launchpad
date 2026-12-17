"""Admin rematches save the job's newest row on the live-search profile, and the
analytics summary counts only each job's newest score against the alert bar."""

from datetime import datetime
from unittest.mock import MagicMock

from backend.routers import admin, analytics
from src.database.models import JobPosting, MatchResult, Resume, ScheduledSearch


def seed_job(db, *scores):
    if not db.get(Resume, 1):
        db.add(Resume(id=1, skills=["SQL"], experience_years=15.0))
    n = db.query(JobPosting).count()
    job = JobPosting(title=f"Senior Product Manager {n}", company="MSCI", description="x",
                     posting_date=datetime.utcnow())
    db.add(job)
    db.flush()
    for score in scores:
        db.add(MatchResult(job_id=job.id, resume_id=1, match_score=score, ai_match_score=score,
                           match_engine="gemini", generated_date=datetime.utcnow()))
        db.flush()
    db.commit()
    return job


def test_summary_counts_each_jobs_newest_score_against_the_alert_bar(client, db_session, monkeypatch):
    monkeypatch.setattr(analytics, "get_high_match_threshold", lambda: 0.75)
    analytics.clear_cache()
    seed_job(db_session, 90.0, 18.0)  # old free-form 90, re-matched and gated to 18
    seed_job(db_session, 76.0)        # clears 75; the old hardcoded >70 also counted 71s
    seed_job(db_session, 72.0)
    summary = client.get("/api/analytics/summary").json()
    assert summary["high_matches"] == 1
    assert summary["avg_score"] == round((18.0 + 76.0 + 72.0) / 3, 1)
    analytics.clear_cache()


def test_clear_cache_drops_the_cached_summary(client, db_session):
    analytics.clear_cache()
    seed_job(db_session, 50.0)
    assert client.get("/api/analytics/summary").json()["total_jobs"] == 1
    seed_job(db_session, 50.0)
    assert client.get("/api/analytics/summary").json()["total_jobs"] == 1  # cached
    analytics.clear_cache()
    assert client.get("/api/analytics/summary").json()["total_jobs"] == 2


def test_rematch_saves_a_new_row_scored_on_the_given_profile(db_session):
    job = seed_job(db_session, 90.0)
    resume = db_session.get(Resume, 1)
    seen = {}
    matcher = MagicMock()

    def match_job(r, j):
        seen["profile"] = getattr(r, "rubric_profile", None)
        return {"overall_score": 0.18}

    matcher.match_job.side_effect = match_job
    admin._rematch_and_save(db_session, matcher, resume, job, {"summary": "PM, 15 years"})

    assert seen["profile"] == {"summary": "PM, 15 years"}
    (_, kwargs), = matcher.save_match_results.call_args_list
    assert kwargs["resume_id"] == 1
    assert kwargs["match_results"] == [{"overall_score": 0.18, "job_id": job.id}]


def test_scheduled_profile_reads_the_most_recently_run_schedules_resume(db_session, tmp_path, monkeypatch):
    monkeypatch.setattr(admin, "RESUME_LIBRARY_DIR", tmp_path)
    (tmp_path / "current.md").write_text("# Pat Doe\n\n## Summary\nProduct leader.\n", encoding="utf-8")
    db_session.add_all([
        ScheduledSearch(name="old", keyword="pm", resume_filename="missing.md", enabled=True,
                        last_run_at=datetime(2026, 1, 1)),
        ScheduledSearch(name="new", keyword="pm", resume_filename="current.md", enabled=True,
                        last_run_at=datetime(2026, 12, 1)),
    ])
    db_session.commit()
    profile = admin._scheduled_rubric_profile(db_session)
    assert profile is not None and set(profile) >= {"summary", "recent_roles", "resume_skills"}


def test_scheduled_profile_refuses_paths_outside_the_library(db_session, tmp_path, monkeypatch):
    library = tmp_path / "resumes"
    library.mkdir()
    (tmp_path / "secret.md").write_text("x", encoding="utf-8")
    monkeypatch.setattr(admin, "RESUME_LIBRARY_DIR", library)
    db_session.add(ScheduledSearch(name="s", keyword="pm", resume_filename="../secret.md", enabled=True))
    db_session.commit()
    assert admin._scheduled_rubric_profile(db_session) is None
