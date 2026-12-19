"""Target companies API: list, add, detect, update, delete, postings, and closed jobs in Matches."""

from datetime import datetime
from unittest.mock import patch

from src.database.models import JobPosting, MatchResult, Resume, TargetPosting
from src.targets.boards import BoardFetchError, BoardPosting


def add(client, **overrides):
    body = {"name": "Relay Financial", "source": "ashby", "board": "relayfi",
            "careers_url": "https://relayfi.com/careers/"}
    body.update(overrides)
    return client.post("/api/targets", json=body)


def test_requires_auth(client, monkeypatch):
    monkeypatch.setenv("APP_PASSWORD", "pw")
    monkeypatch.setenv("SESSION_SECRET", "s" * 64)
    monkeypatch.setenv("PRODUCTION", "false")
    assert client.get("/api/targets").status_code == 401
    assert client.post("/api/targets/detect", json={"url": "https://jobs.ashbyhq.com/x"}).status_code == 401
    assert client.post("/api/targets/check-now").status_code == 401


def test_add_list_update_delete(client, db_session):
    r = add(client, linkedin_name="Relay")
    assert r.status_code == 201
    target = r.json()
    assert (target["name"], target["linkedin_name"], target["enabled"]) == ("Relay Financial", "Relay", True)

    assert [t["name"] for t in client.get("/api/targets").json()] == ["Relay Financial"]

    r = client.patch(f"/api/targets/{target['id']}", json={"enabled": False, "name": "Relay"})
    assert (r.json()["enabled"], r.json()["name"]) == (False, "Relay")

    assert client.delete(f"/api/targets/{target['id']}").status_code == 204
    assert client.get("/api/targets").json() == []
    assert client.delete(f"/api/targets/{target['id']}").status_code == 404


def test_duplicate_board_is_409_and_unknown_source_422(client, db_session):
    assert add(client).status_code == 201
    assert add(client, name="Relay again").status_code == 409
    assert add(client, source="lever", board="x").status_code == 422


def test_delete_keeps_jobs_and_matches(client, db_session):
    target_id = add(client).json()["id"]
    db_session.add(Resume(id=1, skills=["SQL"], experience_years=15.0))
    job = JobPosting(title="Senior Product Manager", company="Relay Financial", posting_date=datetime(2026, 12, 19))
    db_session.add(job)
    db_session.flush()
    db_session.add_all([
        MatchResult(job_id=job.id, resume_id=1, match_score=70, match_engine="gemini"),
        TargetPosting(target_company_id=target_id, external_id="1", title=job.title, status="alerted",
                      job_posting_id=job.id),
    ])
    db_session.commit()
    assert client.delete(f"/api/targets/{target_id}").status_code == 204
    db_session.expire_all()
    assert db_session.query(TargetPosting).count() == 0
    assert db_session.query(JobPosting).count() == 1
    assert db_session.query(MatchResult).count() == 1


def test_open_product_role_count_and_postings(client, db_session):
    target_id = add(client).json()["id"]
    db_session.add_all([
        TargetPosting(target_company_id=target_id, external_id="1", title="Senior Product Manager", status="baseline"),
        TargetPosting(target_company_id=target_id, external_id="2", title="Senior Product Designer", status="baseline"),
        TargetPosting(target_company_id=target_id, external_id="3", title="Product Manager", status="alerted",
                      match_score=81.0),
        TargetPosting(target_company_id=target_id, external_id="4", title="Product Lead", status="matched",
                      closed_at=datetime(2026, 12, 20)),
        TargetPosting(target_company_id=target_id, external_id="5", title="Staff Product Analyst",
                      status="filtered", filter_reason="product analyst"),
    ])
    db_session.commit()
    (target,) = client.get("/api/targets").json()
    assert target["open_product_roles"] == 2
    titles = [p["title"] for p in client.get(f"/api/targets/{target_id}/postings").json()]
    assert sorted(titles) == ["Product Lead", "Product Manager", "Senior Product Manager"]
    open_only = client.get(f"/api/targets/{target_id}/postings", params={"include_closed": False}).json()
    assert sorted(p["title"] for p in open_only) == ["Product Manager", "Senior Product Manager"]


def test_detect_previews_the_board(client):
    postings = [
        BoardPosting("1", "Senior Product Manager", "Toronto, ON", "u"),
        BoardPosting("2", "Senior Product Manager", "New York, NY", "u"),
        BoardPosting("3", "Senior Product Designer", "Toronto, ON", "u"),
    ]
    with patch("backend.routers.targets.list_board", return_value=postings):
        r = client.post("/api/targets/detect", json={"url": "https://jobs.ashbyhq.com/relayfi?x=1"})
    body = r.json()
    assert (body["source"], body["board"], body["total_jobs"]) == ("ashby", "relayfi", 3)
    assert (body["product_roles"], body["wanted_roles"]) == (2, 1)
    assert [s["wanted"] for s in body["sample"]] == [True, False]


def test_detect_reports_an_unreadable_board(client):
    with patch("backend.routers.targets.list_board", side_effect=BoardFetchError("HTTP 404")):
        body = client.post("/api/targets/detect", json={"url": "https://jobs.ashbyhq.com/nope"}).json()
    assert body["board"] == "nope" and "HTTP 404" in body["error"]


def test_detect_refuses_private_addresses(client):
    r = client.post("/api/targets/detect", json={"url": "http://169.254.169.254/latest/meta-data/"})
    assert r.status_code == 400


def test_check_now_starts_a_run(client):
    with patch("backend.services.target_watch.run_target_watch") as run:
        r = client.post("/api/targets/check-now")
    assert r.json() == {"status": "started", "include_brightdata": False}
    run.assert_called_once_with(include_brightdata=False)


def _matched_job(db_session, title):
    job = JobPosting(title=title, company="Relay Financial", posting_date=datetime.utcnow(), description="x")
    db_session.add(job)
    db_session.flush()
    db_session.add(MatchResult(job_id=job.id, resume_id=1, match_score=80, match_engine="gemini"))
    return job


def test_jobs_list_shows_closed_only_when_every_posting_closed(client, db_session):
    target_id = add(client).json()["id"]
    db_session.add(Resume(id=1, skills=["SQL"], experience_years=15.0))
    closed_job = _matched_job(db_session, "Senior Product Manager")
    half_open = _matched_job(db_session, "Product Lead")
    untracked = _matched_job(db_session, "Group Product Manager")
    when = datetime(2026, 12, 20, 9, 0)
    db_session.add_all([
        TargetPosting(target_company_id=target_id, external_id="1", title=closed_job.title, status="alerted",
                      job_posting_id=closed_job.id, closed_at=when),
        TargetPosting(target_company_id=target_id, external_id="2", title=half_open.title, status="alerted",
                      job_posting_id=half_open.id, closed_at=when),
        TargetPosting(target_company_id=target_id, external_id="3", title=half_open.title, status="alerted",
                      job_posting_id=half_open.id),
    ])
    db_session.commit()
    jobs = {j["title"]: j for j in client.get("/api/jobs").json()["jobs"]}
    assert jobs["Senior Product Manager"]["closed_at"].startswith("2026-12-20T09:00")
    assert jobs["Product Lead"]["closed_at"] is None
    assert jobs["Group Product Manager"]["closed_at"] is None
    assert client.get(f"/api/jobs/{closed_job.id}").json()["closed_at"].startswith("2026-12-20")
    assert untracked.id


def test_resuming_a_paused_target_rebaselines_it(client, db_session):
    target_id = add(client).json()["id"]
    target = db_session.get(TargetPosting.target_company.property.mapper.class_, target_id)
    target.baselined_at = datetime(2026, 12, 18)
    db_session.commit()
    client.patch(f"/api/targets/{target_id}", json={"enabled": False})
    db_session.expire_all()
    assert db_session.get(type(target), target_id).baselined_at is not None  # pausing keeps it
    client.patch(f"/api/targets/{target_id}", json={"enabled": True})
    db_session.expire_all()
    resumed = db_session.get(type(target), target_id)
    assert resumed.baselined_at is None
    assert resumed.watch_from > datetime(2026, 12, 18)


def test_watch_settings(client):
    with patch("src.config.get_config") as get_config:
        get_config.return_value.get.side_effect = lambda key, default=None: {
            "target_companies.enabled": True, "target_companies.alert_min_score": 55,
            "target_companies.check_times": ["08:00", "20:00"]}.get(key, default)
        body = client.get("/api/targets/settings").json()
    assert body == {"enabled": True, "check_times": ["08:00", "20:00"], "alert_min_score": 55.0}
