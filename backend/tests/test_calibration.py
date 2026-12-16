"""Tests for the calibration sample and ratings (tasks/tasks-matching-rubric.md, Phase A).

The ratings are the ground truth the matching rubric is judged by, so the
properties guarded here are about not biasing or losing them: the sample spans
every score band, the API never reveals a score while rating, one rating per
job, and redrawing a sample never deletes ratings already given.
"""

from datetime import datetime, timedelta, timezone

import pytest

from backend.limiter import limiter
from src.database.models import CalibrationSample, JobPosting, MatchLabel, MatchResult, Resume
from src.matching import calibration

NOW = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _reset_rate_limits():
    limiter.reset()
    yield
    limiter.reset()


@pytest.fixture
def resume(db_session):
    r = Resume(id=1, skills=["product management"], experience_years=15.0)
    db_session.add(r)
    db_session.commit()
    return r


def add_match(db, title, company, score, days_ago=5, resume_id=1):
    job = db.query(JobPosting).filter_by(title=title, company=company).first()
    if not job:
        job = JobPosting(title=title, company=company, posting_date=NOW.replace(tzinfo=None))
        db.add(job)
        db.flush()
    generated = (NOW - timedelta(days=days_ago)).replace(tzinfo=None)
    db.add(MatchResult(job_id=job.id, resume_id=resume_id, match_score=score,
                       generated_date=generated))
    db.commit()
    return job


def seed_bands(db, per_band=10):
    for i in range(per_band):
        add_match(db, "Senior Product Manager", f"High Co {i}", 90)
        add_match(db, "Senior Product Manager", f"Mid Co {i}", 75)
        add_match(db, "Senior Product Manager", f"Low Co {i}", 50)


def drawn(db):
    return {s.job_id: s for s in db.query(CalibrationSample).all()}


# --- sampling ------------------------------------------------------------------

def test_sample_is_stratified(db_session, resume):
    seed_bands(db_session)
    counts = calibration.draw_sample(db_session, size=9, seed=1, now=NOW)
    assert counts == {"high": 3, "mid": 3, "low": 3}


def test_short_band_is_topped_up_from_others(db_session, resume):
    add_match(db_session, "Senior Product Manager", "Only High Co", 92)
    for i in range(10):
        add_match(db_session, "Senior Product Manager", f"Mid Co {i}", 75)
        add_match(db_session, "Senior Product Manager", f"Low Co {i}", 50)
    counts = calibration.draw_sample(db_session, size=9, seed=1, now=NOW)
    assert counts["high"] == 1
    assert sum(counts.values()) == 9


def test_non_pm_titles_and_repeat_companies_are_skipped(db_session, resume):
    add_match(db_session, "Senior Software Engineer", "Eng Co", 95)
    add_match(db_session, "Senior Product Manager", "Busy Co", 90)
    add_match(db_session, "Principal Product Manager", "Busy Co", 88)
    calibration.draw_sample(db_session, size=9, seed=1, now=NOW)
    titles = [db_session.get(JobPosting, j).title for j in drawn(db_session)]
    companies = [db_session.get(JobPosting, j).company for j in drawn(db_session)]
    assert "Senior Software Engineer" not in titles
    assert companies.count("Busy Co") == 1


def test_uses_each_jobs_newest_score_within_window(db_session, resume):
    job = add_match(db_session, "Senior Product Manager", "Rematched Co", 90, days_ago=20)
    add_match(db_session, "Senior Product Manager", "Rematched Co", 55, days_ago=2)
    add_match(db_session, "Senior Product Manager", "Ancient Co", 90, days_ago=400)
    calibration.draw_sample(db_session, size=9, seed=1, now=NOW)
    sample = drawn(db_session)
    assert sample[job.id].stratum == "low"
    assert sample[job.id].score_at_selection == 55
    assert all(db_session.get(JobPosting, j).company != "Ancient Co" for j in sample)


def test_second_draw_refused_until_reset(db_session, resume):
    seed_bands(db_session)
    calibration.draw_sample(db_session, size=9, seed=1, now=NOW)
    with pytest.raises(ValueError):
        calibration.draw_sample(db_session, size=9, seed=2, now=NOW)
    assert calibration.reset_sample(db_session) == 9
    assert sum(calibration.draw_sample(db_session, size=9, seed=2, now=NOW).values()) == 9


def test_extend_adds_a_batch_of_new_companies(db_session, resume):
    seed_bands(db_session)
    calibration.draw_sample(db_session, size=9, seed=1, now=NOW)
    first = drawn(db_session)
    # A second job at an already-sampled company must not be drawn.
    sampled_company = next(iter(first.values())).job_posting.company
    add_match(db_session, "Principal Product Manager", sampled_company, 90)

    assert sum(calibration.draw_sample(db_session, size=9, seed=2, now=NOW, extend=True).values()) == 9
    new = {j: s for j, s in drawn(db_session).items() if j not in first}
    assert len(new) == 9
    assert {s.batch for s in first.values()} == {1} and {s.batch for s in new.values()} == {2}
    assert min(s.position for s in new.values()) == max(s.position for s in first.values()) + 1
    first_companies = {s.job_posting.company for s in first.values()}
    assert not first_companies & {s.job_posting.company for s in new.values()}


def test_extend_on_an_empty_sample_is_batch_one(db_session, resume):
    seed_bands(db_session, per_band=3)
    calibration.draw_sample(db_session, size=9, seed=1, now=NOW, extend=True)
    assert {s.batch for s in drawn(db_session).values()} == {1}


# --- API -----------------------------------------------------------------------

def test_items_never_reveal_the_score(client, db_session, resume):
    seed_bands(db_session, per_band=3)
    assert client.post("/api/calibration/sample", json={"size": 9}).status_code == 201
    body = client.get("/api/calibration/items").json()
    assert body["total"] == 9 and body["rated"] == 0
    for item in body["items"]:
        assert not any("score" in k or "stratum" in k for k in item), item.keys()


def test_items_keep_a_stable_order(client, db_session, resume):
    seed_bands(db_session, per_band=3)
    client.post("/api/calibration/sample", json={"size": 9})
    first = [i["job_id"] for i in client.get("/api/calibration/items").json()["items"]]
    second = [i["job_id"] for i in client.get("/api/calibration/items").json()["items"]]
    assert first == second


def test_second_sample_conflicts(client, db_session, resume):
    seed_bands(db_session, per_band=3)
    client.post("/api/calibration/sample", json={"size": 9})
    assert client.post("/api/calibration/sample", json={"size": 9}).status_code == 409


def test_empty_window_is_a_clear_error(client, db_session, resume):
    assert client.post("/api/calibration/sample", json={"size": 9}).status_code == 422


def test_extend_via_api_and_report_by_batch(client, db_session, resume):
    seed_bands(db_session, per_band=4)  # 12 companies: 6 + 6
    client.post("/api/calibration/sample", json={"size": 6})
    r = client.post("/api/calibration/sample", json={"size": 6, "extend": True})
    assert r.status_code == 201 and r.json()["total"] == 6
    items = client.get("/api/calibration/items").json()["items"]
    assert len(items) == 12
    for item in items:
        client.put(f"/api/calibration/labels/{item['job_id']}", json={"label": "apply"})

    everything = client.get("/api/calibration/report").json()
    assert everything["sample_size"] == 12 and everything["batches"] == {"1": 6, "2": 6}
    second = client.get("/api/calibration/report?batch=2").json()
    assert second["sample_size"] == 6 and second["role"]["rated"] == 6

    # Every company is now sampled: nothing left to add.
    assert client.post("/api/calibration/sample", json={"size": 6, "extend": True}).status_code == 422


def test_label_create_replace_clear(client, db_session, resume):
    job = add_match(db_session, "Senior Product Manager", "Acme", 80)
    url = f"/api/calibration/labels/{job.id}"
    assert client.put(url, json={"label": "apply"}).status_code == 200
    assert client.put(url, json={"label": "strong_apply", "note": "great team"}).status_code == 200
    rows = db_session.query(MatchLabel).filter_by(job_id=job.id).all()
    assert len(rows) == 1 and rows[0].label == "strong_apply" and rows[0].note == "great team"
    assert client.delete(url).status_code == 204
    db_session.expire_all()
    assert db_session.query(MatchLabel).filter_by(job_id=job.id).count() == 0


def test_invalid_label_rejected(client, db_session, resume):
    job = add_match(db_session, "Senior Product Manager", "Acme", 80)
    assert client.put(f"/api/calibration/labels/{job.id}", json={"label": "meh"}).status_code == 422


def test_label_for_unknown_job_is_404(client, db_session, resume):
    assert client.put("/api/calibration/labels/99999", json={"label": "skip"}).status_code == 404


def test_rated_count_and_label_show_in_items(client, db_session, resume):
    seed_bands(db_session, per_band=3)
    client.post("/api/calibration/sample", json={"size": 9})
    job_id = client.get("/api/calibration/items").json()["items"][0]["job_id"]
    client.put(f"/api/calibration/labels/{job_id}", json={"label": "maybe"})
    body = client.get("/api/calibration/items").json()
    assert body["rated"] == 1
    assert body["items"][0]["label"] == "maybe"


def test_resetting_the_sample_keeps_ratings(client, db_session, resume):
    seed_bands(db_session, per_band=3)
    client.post("/api/calibration/sample", json={"size": 9})
    job_id = client.get("/api/calibration/items").json()["items"][0]["job_id"]
    client.put(f"/api/calibration/labels/{job_id}", json={"label": "skip"})
    assert client.delete("/api/calibration/sample").status_code == 204
    db_session.expire_all()
    assert db_session.query(CalibrationSample).count() == 0
    assert db_session.query(MatchLabel).filter_by(job_id=job_id).count() == 1


# --- evaluation against labels -------------------------------------------------

def test_perfect_ordering_scores_one():
    r = calibration.evaluate([(95, "strong_apply"), (80, "apply"), (65, "maybe"), (40, "skip")], 85)
    assert r["pairwise_accuracy"] == 1.0


def test_reversed_ordering_scores_zero():
    r = calibration.evaluate([(40, "strong_apply"), (65, "apply"), (80, "maybe"), (95, "skip")], 85)
    assert r["pairwise_accuracy"] == 0.0


def test_ties_count_half_and_same_labels_are_not_compared():
    r = calibration.evaluate([(70, "apply"), (70, "skip"), (90, "apply")], 85)
    # Comparable pairs: (70 apply, 70 skip) tie -> 0.5; (90 apply, 70 skip) -> 1.
    assert r["pairwise_accuracy"] == 0.75


def test_alert_precision_and_strong_miss_rate():
    r = calibration.evaluate(
        [(90, "strong_apply"), (88, "skip"), (80, "strong_apply"), (60, "skip")], 85)
    assert r["alerted"] == 2
    assert r["alert_precision"] == 0.5          # 90 good, 88 skip
    assert r["strong_miss_rate"] == 0.5         # the 80 strong-apply never alerted


def test_right_order_wrong_threshold_is_diagnosed():
    # Every apply+ job outscores every other, but all sit below 85: the ordering
    # is fine and only the cut-off is wrong. best_threshold should say so.
    pairs = [(80, "strong_apply"), (78, "apply"), (76, "apply"), (60, "maybe"), (50, "skip")]
    r = calibration.evaluate(pairs, 85)
    assert r["pairwise_accuracy"] == 1.0
    assert r["alerted"] == 0 and r["strong_miss_rate"] == 1.0
    assert r["best_threshold"] == 76 and r["best_threshold_j"] == 1.0


def test_empty_labels_do_not_crash():
    r = calibration.evaluate([], 85)
    assert r["rated"] == 0 and r["pairwise_accuracy"] is None and r["best_threshold"] is None


def test_report_uses_score_at_selection(client, db_session, resume):
    seed_bands(db_session, per_band=3)
    client.post("/api/calibration/sample", json={"size": 9})
    for item in client.get("/api/calibration/items").json()["items"]:
        sample = db_session.query(CalibrationSample).filter_by(job_id=item["job_id"]).one()
        label = {"high": "strong_apply", "mid": "maybe", "low": "skip"}[sample.stratum]
        client.put(f"/api/calibration/labels/{item['job_id']}", json={"label": label})
    r = client.get("/api/calibration/report").json()
    assert r["sample_size"] == 9 and r["role"]["rated"] == 9
    assert r["role"]["pairwise_accuracy"] == 1.0
    assert r["role"]["alert_precision"] == 1.0 and r["role"]["strong_miss_rate"] == 0.0
    assert r["location"] == {"ok": 0, "not_ok": 0, "unanswered": 9}


# --- location rated separately from the role -------------------------------------

def test_location_fit_saved_kept_and_cleared(client, db_session, resume):
    job = add_match(db_session, "Senior Product Manager", "Acme", 80)
    url = f"/api/calibration/labels/{job.id}"
    client.put(url, json={"label": "strong_apply", "location_fit": "not_ok"})
    client.put(url, json={"label": "apply"})  # location omitted: keep it
    db_session.expire_all()
    row = db_session.query(MatchLabel).filter_by(job_id=job.id).one()
    assert (row.label, row.location_fit) == ("apply", "not_ok")
    client.put(url, json={"label": "apply", "location_fit": None})  # explicit null: clear
    db_session.expire_all()
    assert db_session.query(MatchLabel).filter_by(job_id=job.id).one().location_fit is None


def test_invalid_location_fit_rejected(client, db_session, resume):
    job = add_match(db_session, "Senior Product Manager", "Acme", 80)
    r = client.put(f"/api/calibration/labels/{job.id}", json={"label": "apply", "location_fit": "meh"})
    assert r.status_code == 422


def test_would_apply_derivation():
    assert calibration.would_apply("strong_apply", "not_ok") == "skip"
    assert calibration.would_apply("strong_apply", "ok") == "strong_apply"
    assert calibration.would_apply("apply", None) == "apply"  # unanswered taken as OK


def test_report_splits_role_from_would_apply(client, db_session, resume):
    # A great role in a not-ok location: right for the role view (the scorer
    # judged the role correctly), a wrong alert in the would-apply view.
    seed_bands(db_session, per_band=3)
    client.post("/api/calibration/sample", json={"size": 9})
    for item in client.get("/api/calibration/items").json()["items"]:
        sample = db_session.query(CalibrationSample).filter_by(job_id=item["job_id"]).one()
        label = {"high": "strong_apply", "mid": "maybe", "low": "skip"}[sample.stratum]
        location = "not_ok" if sample.stratum == "high" else "ok"
        client.put(f"/api/calibration/labels/{item['job_id']}",
                   json={"label": label, "location_fit": location})
    r = client.get("/api/calibration/report").json()
    assert r["location"] == {"ok": 6, "not_ok": 3, "unanswered": 0}
    assert r["role"]["alert_precision"] == 1.0          # every 85+ role was strong
    assert r["would_apply"]["alert_precision"] == 0.0   # ...but none is takeable
    item = client.get("/api/calibration/items").json()["items"][0]
    assert "location_fit" in item


def test_calibration_requires_auth(client, db_session, resume, monkeypatch):
    monkeypatch.setenv("APP_PASSWORD", "pw")
    monkeypatch.setenv("SESSION_SECRET", "s" * 64)
    monkeypatch.setenv("PRODUCTION", "false")
    assert client.get("/api/calibration/items").status_code == 401
    assert client.put("/api/calibration/labels/1", json={"label": "skip"}).status_code == 401
