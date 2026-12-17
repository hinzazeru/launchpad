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


def add_match(db, job, score, status=None):
    m = MatchResult(job_id=job.id, resume_id=1, match_score=score, ai_match_score=score,
                    match_engine="gemini", generated_date=datetime.utcnow(), user_status=status)
    db.add(m)
    db.commit()
    return m


def test_list_and_detail_show_the_newest_score_not_the_highest(client, db_session):
    # Regression: the list kept each job's highest score across re-matches, so a
    # job the rubric gated at 18 still showed its old free-form 90.
    job = seed(db_session, with_rubric=False)  # old score 91
    add_match(db_session, job, 18.0)
    assert client.get("/api/jobs").json()["jobs"][0]["match_score"] == 18.0
    assert client.get(f"/api/jobs/{job.id}").json()["match_score"] == 18.0
    assert client.get("/api/jobs?min_score=80").json()["jobs"] == []


def test_a_heart_survives_a_rematch(client, db_session):
    job = seed(db_session, with_rubric=False)
    assert client.patch(f"/api/jobs/{job.id}/status", json={"user_status": "hearted"}).status_code == 200
    add_match(db_session, job, 70.0)  # a re-match adds a row with no status
    listing = client.get("/api/jobs?hearted_only=true").json()["jobs"]
    assert [j["match_score"] for j in listing] == [70.0] and listing[0]["user_status"] == "hearted"


def test_ignoring_hides_the_job_and_clearing_clears_every_row(client, db_session):
    job = seed(db_session, with_rubric=False)
    add_match(db_session, job, 70.0)
    client.patch(f"/api/jobs/{job.id}/status", json={"user_status": "ignored"})
    assert client.get("/api/jobs").json()["jobs"] == []
    client.patch(f"/api/jobs/{job.id}/status", json={"user_status": None})
    assert db_session.query(MatchResult).filter(MatchResult.user_status.isnot(None)).count() == 0
    assert len(client.get("/api/jobs").json()["jobs"]) == 1
