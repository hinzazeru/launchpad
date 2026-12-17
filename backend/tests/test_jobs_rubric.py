"""The jobs API returns a match's rubric breakdown (tasks/tasks-matching-rubric.md, Task C.3)."""

from datetime import datetime

from src.database.models import JobPosting, MatchResult, MatchRubricScore, Resume


def seed(db, with_rubric=True):
    db.add(Resume(id=1, skills=["SQL"], experience_years=15.0))
    job = JobPosting(title="Senior Product Manager", company="MSCI", description="x",
                     posting_date=datetime.utcnow())
    db.add(job)
    db.flush()
    match = MatchResult(job_id=job.id, resume_id=1, match_score=91.0, ai_match_score=91.0,
                        match_engine="gemini", generated_date=datetime.utcnow())
    db.add(match)
    db.flush()
    if with_rubric:
        db.add(MatchRubricScore(match_result_id=match.id, prompt_version="rubric-2", total=91.0,
                                role_score=90.0, grade="strong_apply",
                                anchors={"domain": "core"}, points={"domain": 25},
                                evidence={"domain": "Index data"}, gates=[]))
    db.commit()
    return job


def test_job_detail_and_list_carry_the_breakdown(client, db_session):
    job = seed(db_session)
    detail = client.get(f"/api/jobs/{job.id}").json()
    assert detail["rubric"]["grade"] == "strong_apply"
    assert detail["rubric"]["evidence"] == {"domain": "Index data"}
    assert detail["rubric"]["max_points"]["domain"] == 25
    listing = client.get("/api/jobs").json()
    assert listing["jobs"][0]["rubric"]["total"] == 91.0
    assert listing["high_match_threshold"] in (80.0, 85.0)


def test_jobs_without_a_rubric_have_none(client, db_session):
    job = seed(db_session, with_rubric=False)
    assert client.get(f"/api/jobs/{job.id}").json()["rubric"] is None
