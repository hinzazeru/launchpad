"""Target companies watch: baseline, filtering, matching, closing, failures and the alert."""

import asyncio
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy.exc import IntegrityError

from backend.services import target_watch
from backend.services.target_watch import (
    WatchRun, check_all_targets, format_target_alert,
)
from backend.tests.conftest import TestingSessionLocal
from src.database.models import JobPosting, MatchResult, Resume, TargetCompany, TargetPosting
from src.importers.job_import import ImportResult, dedup_key, import_normalized_jobs
from src.targets.boards import BoardFetchError, BoardPosting

START = datetime(2026, 12, 18)
OLD = datetime(2026, 11, 1)
NEW = datetime(2026, 12, 19)
DESCRIPTION = "Own the roadmap for small-business banking. " * 10


class Config(dict):
    def get(self, key, default=None):
        return super().get(key, default)


CONFIG = Config({"target_companies.start_date": "2026-12-18", "target_companies.alert_min_score": 50})


def posting(n, title="Senior Product Manager", location="Toronto, ON", published=OLD):
    return BoardPosting(f"id-{n}", title, location, f"https://jobs.example.com/{n}", published)


def add_target(db, name="Relay Financial", source="ashby", board="relayfi", **kw):
    target = TargetCompany(name=name, source=source, board=board, **kw)
    db.add(target)
    db.commit()
    return target


class Board:
    """A fake board: set .postings, or .error to make the read fail."""

    def __init__(self, postings=None):
        self.postings = list(postings or [])
        self.error = None

    def __call__(self, target):
        if self.error:
            raise self.error
        return list(self.postings)


class FakeImport:
    """Stands in for import_normalized_jobs, writing to the test session."""

    def __init__(self, db):
        self.db = db
        self.calls = []

    def __call__(self, jobs, track_reposts=True):
        self.calls.append((jobs, track_reposts))
        result = ImportResult()
        for job in jobs:
            key = dedup_key(job["title"], job["company"])
            row = next((j for j in self.db.query(JobPosting) if dedup_key(j.title, j.company) == key), None)
            if row is None:
                row = JobPosting(title=job["title"], company=job["company"], description=job["description"],
                                 location=job["location"], url=job["url"], posting_date=job["posting_date"],
                                 source=job["source"])
                self.db.add(row)
                self.db.commit()
                result.new_ids.append(row.id)
                result.imported += 1
            result.job_ids[key] = row.id
        return result


def fake_matcher(scores):
    """A matcher returning the given 0-100 score per job title."""
    matcher = MagicMock()

    def match_jobs(resume, jobs, min_score=0.0):
        return [{"job_id": j.id, "overall_score": scores.get(j.title, 0.8 * 100) / 100,
                 "job_title": j.title} for j in jobs], None

    matcher.match_jobs.side_effect = match_jobs

    def save_match_results(db_session, resume_id, match_results):
        # Like the real matcher: one MatchResult row per match
        for m in match_results:
            db_session.add(MatchResult(job_id=m["job_id"], resume_id=resume_id,
                                       match_score=m["overall_score"] * 100, match_engine="gemini"))
        db_session.flush()

    matcher.save_match_results.side_effect = save_match_results
    return matcher


@pytest.fixture
def env(db_session):
    db_session.add(Resume(id=1, skills=["SQL"], experience_years=15.0))
    db_session.commit()
    board = Board()
    importer = FakeImport(db_session)
    matcher = fake_matcher({})
    describe = MagicMock(return_value=DESCRIPTION)

    def run(include_brightdata=True):
        return check_all_targets(
            db_session, include_brightdata=include_brightdata, config=CONFIG, fetch=board,
            load_matching=lambda db: (matcher, object()), describe=describe, import_jobs=importer,
        )

    with patch("backend.routers.analytics.clear_cache"):
        yield {"db": db_session, "board": board, "import": importer, "matcher": matcher,
               "describe": describe, "run": run}


def statuses(db):
    return {tp.external_id: tp.status for tp in db.query(TargetPosting)}


def test_first_check_baselines_old_postings_and_matches_new_ones(env):
    db, board = env["db"], env["board"]
    add_target(db)
    board.postings = [posting(1), posting(2, "Product Manager, Payments"), posting(3, published=NEW)]
    run = env["run"]()
    assert statuses(db) == {"id-1": "baseline", "id-2": "baseline", "id-3": "matched"}
    assert env["matcher"].match_jobs.call_count == 1
    assert len(run.alert_ids) == 1
    assert db.query(TargetCompany).one().baselined_at is not None


def test_second_check_with_the_same_postings_does_nothing(env):
    db, board = env["db"], env["board"]
    add_target(db)
    board.postings = [posting(1), posting(2)]
    env["run"]()
    env["run"]()
    assert env["matcher"].match_jobs.call_count == 0
    assert env["import"].calls == []


def test_new_product_role_is_matched_and_non_product_is_filtered_without_gemini(env):
    db, board = env["db"], env["board"]
    add_target(db)
    board.postings = [posting(1)]
    env["run"]()
    board.postings += [posting(2, "Senior Product Manager, Growth"), posting(3, "Senior Product Designer")]
    run = env["run"]()
    assert statuses(db)["id-2"] == "matched"
    assert statuses(db)["id-3"] == "filtered"
    assert db.query(TargetPosting).filter_by(external_id="id-3").one().filter_reason == "product designer"
    (jobs, track_reposts), = env["import"].calls
    assert [j["title"] for j in jobs] == ["Senior Product Manager, Growth"]
    assert track_reposts is False
    assert run.matched == 1


def test_wrong_location_is_filtered(env):
    db, board = env["db"], env["board"]
    add_target(db)
    env["run"]()  # first check of an empty board sets the baseline
    board.postings = [posting(1, location="Singapore")]
    env["run"]()
    tp = db.query(TargetPosting).one()
    assert (tp.status, tp.filter_reason) == ("filtered", "outside canada")


def test_imported_job_uses_first_seen_date_and_linkedin_spelling(env):
    db, board = env["db"], env["board"]
    add_target(db, name="WealthSimple", linkedin_name="Wealthsimple", board="wealthsimple")
    env["run"]()
    board.postings = [posting(1, published=OLD)]
    env["run"]()
    (jobs, _), = env["import"].calls
    tp = db.query(TargetPosting).one()
    assert jobs[0]["company"] == "Wealthsimple"
    assert jobs[0]["posting_date"] == tp.first_seen_at
    assert jobs[0]["source"] == "ashby:wealthsimple"
    assert tp.job_posting_id is not None


def test_role_already_matched_from_linkedin_is_linked_not_alerted(env):
    db, board = env["db"], env["board"]
    target = add_target(db)
    job = JobPosting(title="Senior Product Manager", company="Relay Financial", posting_date=OLD, description="x")
    db.add(job)
    db.flush()
    db.add(MatchResult(job_id=job.id, resume_id=1, match_score=80, match_engine="gemini"))
    db.commit()
    env["run"]()
    board.postings = [posting(1)]
    run = env["run"]()
    tp = db.query(TargetPosting).one()
    assert (tp.status, tp.job_posting_id) == ("known", job.id)
    assert env["matcher"].match_jobs.call_count == 0
    assert run.alert_ids == []
    assert target.id


def test_existing_unmatched_job_is_matched(env):
    db, board = env["db"], env["board"]
    add_target(db)
    db.add(JobPosting(title="Senior Product Manager", company="Relay Financial", posting_date=OLD, description="x"))
    db.commit()
    env["run"]()
    board.postings = [posting(1)]
    env["run"]()
    assert statuses(db) == {"id-1": "matched"}


def test_posting_closes_after_two_missed_reads_and_reopens(env):
    db, board = env["db"], env["board"]
    add_target(db)
    board.postings = [posting(1), posting(2)]
    env["run"]()
    board.postings = [posting(2)]
    env["run"]()
    tp = db.query(TargetPosting).filter_by(external_id="id-1").one()
    assert (tp.missing_count, tp.closed_at) == (1, None)
    env["run"]()
    db.refresh(tp)
    assert tp.closed_at is not None
    board.postings = [posting(1), posting(2)]
    env["run"]()
    db.refresh(tp)
    assert (tp.missing_count, tp.closed_at) == (0, None)


def test_failed_read_changes_no_postings(env):
    db, board = env["db"], env["board"]
    target = add_target(db)
    board.postings = [posting(1)]
    env["run"]()
    board.error = BoardFetchError("HTTP 500")
    for _ in range(3):
        env["run"]()
    tp = db.query(TargetPosting).one()
    assert (tp.missing_count, tp.closed_at) == (0, None)
    db.refresh(target)
    assert (target.consecutive_failures, target.last_status) == (3, "error")


def test_empty_board_after_jobs_is_a_failure_not_all_closed(env):
    db, board = env["db"], env["board"]
    target = add_target(db)
    board.postings = [posting(1)]
    env["run"]()
    board.postings = []
    env["run"]()
    env["run"]()
    db.refresh(target)
    assert target.consecutive_failures == 2
    assert db.query(TargetPosting).one().closed_at is None


def test_failure_warning_is_sent_once_at_the_third_failure(env):
    db, board = env["db"], env["board"]
    add_target(db, name="Mercury", source="greenhouse", board="mercury")
    board.error = BoardFetchError("HTTP 500")
    warnings = [env["run"]().warnings for _ in range(4)]
    assert [len(w) for w in warnings] == [0, 0, 1, 0]
    assert "Mercury" in warnings[2][0]
    board.error = None
    env["run"]()
    board.error = BoardFetchError("HTTP 500")
    warnings = [env["run"]().warnings for _ in range(3)]
    assert [len(w) for w in warnings] == [0, 0, 1]


def test_same_title_in_two_cities_is_two_postings_one_job(env):
    db, board = env["db"], env["board"]
    add_target(db)
    env["run"]()
    board.postings = [posting(1, location="Toronto, ON"), posting(2, location="Remote (Canada)")]
    env["run"]()
    tps = db.query(TargetPosting).all()
    assert len(tps) == 2
    assert len({tp.job_posting_id for tp in tps}) == 1
    assert db.query(JobPosting).count() == 1


def test_one_failing_company_does_not_stop_the_others(env):
    db = env["db"]
    add_target(db, name="Broken", source="greenhouse", board="broken")
    add_target(db, name="Relay Financial")

    def fetch(target):
        if target.board == "broken":
            raise BoardFetchError("HTTP 404")
        return [posting(1, published=NEW)]

    run = check_all_targets(db, config=CONFIG, fetch=fetch, load_matching=lambda db: (env["matcher"], object()),
                            describe=env["describe"], import_jobs=env["import"])
    assert [c.ok for c in run.checks] == [False, True]
    assert len(run.alert_ids) == 1


def test_below_bar_is_stored_not_alerted(env):
    db, board = env["db"], env["board"]
    add_target(db)
    env["matcher"].match_jobs.side_effect = None
    env["run"]()
    board.postings = [posting(1, "Senior Product Manager"), posting(2, "Group Product Manager")]
    env["matcher"].match_jobs.side_effect = lambda resume, jobs, min_score=0.0: (
        [{"job_id": j.id, "overall_score": 0.49 if j.title == "Senior Product Manager" else 0.50} for j in jobs], None)
    run = env["run"]()
    assert statuses(db) == {"id-1": "below_bar", "id-2": "matched"}
    assert len(run.alert_ids) == 1


def test_matching_failure_leaves_postings_new_for_retry(env):
    db, board = env["db"], env["board"]
    add_target(db)
    env["run"]()
    board.postings = [posting(1)]
    env["matcher"].match_jobs.side_effect = RuntimeError("Gemini unavailable")
    run = env["run"]()
    assert statuses(db) == {"id-1": "new"}
    assert run.errors
    env["matcher"].match_jobs.side_effect = fake_matcher({}).match_jobs.side_effect
    env["run"]()
    assert statuses(db) == {"id-1": "matched"}


def test_brightdata_targets_only_when_included(env):
    db = env["db"]
    add_target(db, name="Revolut", source="brightdata", board="Revolut")
    run = env["run"](include_brightdata=False)
    assert run.checks[0].skipped
    assert db.query(TargetCompany).one().last_checked_at is None
    env["run"](include_brightdata=True)
    assert db.query(TargetCompany).one().last_checked_at is not None


def test_brightdata_targets_never_close_postings(env):
    db, board = env["db"], env["board"]
    add_target(db, name="Revolut", source="brightdata", board="Revolut")
    board.postings = [posting(1), posting(2)]
    env["run"]()
    board.postings = [posting(2)]
    env["run"]()
    env["run"]()
    assert db.query(TargetPosting).filter_by(external_id="id-1").one().closed_at is None


# --- alert -------------------------------------------------------------------

_ids = iter(range(1, 10_000))


def alert_row(title, company, score, url="https://x.test/a?b=1&c=2", location="Toronto, ON", job_id=None):
    tp = TargetPosting(id=next(_ids), title=title, location=location, url=url, match_score=score,
                       status="matched", external_id="e", job_posting_id=job_id)
    tp.target_company = TargetCompany(name=company, source="ashby", board="b")
    return tp


def test_alert_is_escaped_and_links_to_the_posting():
    text = format_target_alert([alert_row("PM <Payments>", "S&P Global", 82.0)], [])
    assert text.startswith("🎯 <b>Target companies</b>: 1 new Product role")
    assert "1. PM &lt;Payments&gt; @ S&amp;P Global (Toronto, ON), 82%" in text
    assert '<a href="https://x.test/a?b=1&amp;c=2">Apply</a>' in text


def test_alert_empty_when_nothing_to_say():
    assert format_target_alert([], []) == ""


def test_alert_clips_long_lists_and_stays_under_telegram_limit():
    rows = [alert_row(f"Senior Product Manager, Area {i} " + "x" * 60, "Stripe", 70.0) for i in range(30)]
    text = format_target_alert(rows, ["Couldn't read Mercury's board 3 checks in a row: " + "e" * 500])
    assert "+10 more in the app" in text
    assert len(text) < 4096


def test_run_target_watch_marks_alerted_only_after_a_successful_send(db_session):
    target = add_target(db_session)
    db_session.add(TargetPosting(target_company_id=target.id, external_id="e1", title="Senior Product Manager",
                                 status="matched", match_score=80.0, url="https://x.test"))
    db_session.commit()

    def fake_check(db, include_brightdata=True, config=None):
        run = WatchRun()
        run.alert_ids = [tp.id for tp in db.query(TargetPosting)]
        return run

    send = MagicMock()

    async def fake_send(text, config=None, context=""):
        send(text)
        return send.return_value

    with patch.object(target_watch, "check_all_targets", fake_check), \
         patch("src.database.db.SessionLocal", TestingSessionLocal), \
         patch("src.notifications.telegram_sender.telegram_configured", return_value=True), \
         patch("src.notifications.telegram_sender.send_telegram_message", fake_send):
        send.return_value = False
        asyncio.run(target_watch.run_target_watch())
        db_session.expire_all()
        assert db_session.query(TargetPosting).one().status == "matched"
        send.return_value = True
        summary = asyncio.run(target_watch.run_target_watch())
        db_session.expire_all()
        assert db_session.query(TargetPosting).one().status == "alerted"
        assert summary["alerted"] == 1
    assert "Senior Product Manager @ Relay Financial" in send.call_args[0][0]


# --- tables and the shared import ---------------------------------------------

def test_target_tables_enforce_uniqueness(db_session):
    add_target(db_session)
    db_session.add(TargetCompany(name="Relay again", source="ashby", board="relayfi"))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()
    target = db_session.query(TargetCompany).one()
    db_session.add_all([TargetPosting(target_company_id=target.id, external_id="1", title="a", status="new"),
                        TargetPosting(target_company_id=target.id, external_id="1", title="b", status="new")])
    with pytest.raises(IntegrityError):
        db_session.commit()


def test_shared_import_returns_existing_row_for_a_different_case(db_session):
    db_session.add(JobPosting(title="Senior Product Manager", company="Wealthsimple", posting_date=OLD,
                              description="x"))
    db_session.commit()
    jobs = [{"title": "senior product manager", "company": "WEALTHSIMPLE", "posting_date": NEW,
             "description": DESCRIPTION, "location": "Toronto, ON", "url": "u", "source": "ashby:wealthsimple"}]
    with patch("src.database.db.SessionLocal", TestingSessionLocal), \
         patch("src.integrations.gemini_client.GeminiDomainExtractor", side_effect=RuntimeError("no gemini")):
        result = import_normalized_jobs(jobs, track_reposts=False)
    existing = db_session.query(JobPosting).one()
    assert result.imported == 0
    assert result.job_ids == {("senior product manager", "wealthsimple"): existing.id}
    db_session.refresh(existing)
    assert existing.is_repost is False


# --- fixes from review ---------------------------------------------------------

def test_aware_posting_date_from_brightdata_does_not_break_the_first_check(env):
    db, board = env["db"], env["board"]
    add_target(db, name="Revolut", source="brightdata", board="Revolut")
    aware = datetime(2026, 11, 1, tzinfo=timezone.utc)
    board.postings = [BoardPosting("1", "Senior Product Manager", "Toronto, ON", "u", aware)]
    run = env["run"]()
    assert run.errors == []
    assert db.query(TargetCompany).one().baselined_at is not None
    assert statuses(db) == {"1": "baseline"}


def test_empty_linkedin_search_is_not_a_failed_read(env):
    db, board = env["db"], env["board"]
    target = add_target(db, name="Revolut", source="brightdata", board="Revolut")
    board.postings = [posting(1)]
    env["run"]()
    board.postings = []
    for _ in range(3):
        assert env["run"]().warnings == []
    db.refresh(target)
    assert (target.consecutive_failures, target.last_status) == (0, "success")


def test_a_check_that_crashes_counts_as_a_failed_read(env):
    db, board = env["db"], env["board"]
    target = add_target(db)
    board.postings = [BoardPosting("1", "Senior Product Manager", "Toronto, ON", "u", "not a date")]
    for _ in range(3):
        run = env["run"]()
    db.refresh(target)
    assert target.consecutive_failures == 3
    assert len(run.warnings) == 1


def test_company_added_later_baselines_roles_posted_before_it_was_added(env):
    db, board = env["db"], env["board"]
    add_target(db, watch_from=datetime(2027, 1, 10, 15, 0))
    board.postings = [posting(1, published=datetime(2026, 12, 20)), posting(2, published=datetime(2027, 1, 10, 9))]
    env["run"]()
    assert statuses(db) == {"id-1": "baseline", "id-2": "matched"}


def test_same_title_in_two_cities_alerts_once_with_both_places(env):
    db, board = env["db"], env["board"]
    add_target(db)
    env["run"]()
    board.postings = [posting(1, location="Toronto, ON"), posting(2, location="Remote (Canada)")]
    run = env["run"]()
    rows = db.query(TargetPosting).filter(TargetPosting.id.in_(run.alert_ids)).all()
    text = format_target_alert(rows, [])
    assert "1 new Product role" in text
    assert "(Toronto, ON / Remote (Canada))" in text
    assert env["matcher"].match_jobs.call_count == 1


def test_later_same_title_opening_reuses_the_score_and_alerts(env):
    db, board = env["db"], env["board"]
    add_target(db)
    env["run"]()
    board.postings = [posting(1, location="Toronto, ON")]
    env["run"]()
    db.query(TargetPosting).filter_by(external_id="id-1").one().status = "alerted"
    db.commit()
    board.postings += [posting(2, location="Vancouver, BC")]
    run = env["run"]()
    tp = db.query(TargetPosting).filter_by(external_id="id-2").one()
    assert (tp.status, tp.match_score) == ("matched", 80.0)
    assert env["matcher"].match_jobs.call_count == 1  # not re-matched
    assert run.alert_ids == [tp.id]


def test_listing_only_postings_wait_for_a_fresh_listing(env):
    db, board = env["db"], env["board"]
    add_target(db)  # ashby: descriptions only come with the listing
    env["run"]()
    board.postings = [posting(1)]
    with patch.object(target_watch, "match_new_postings", side_effect=RuntimeError("no gemini")):
        env["run"]()
    board.error = BoardFetchError("HTTP 500")
    env["run"]()
    assert env["import"].calls == []
    assert statuses(db) == {"id-1": "new"}


def test_one_unmatchable_posting_does_not_block_the_rest_and_is_given_up_on(env):
    db, board = env["db"], env["board"]
    add_target(db)
    env["run"]()
    board.postings = [posting(1, "Senior Product Manager"), posting(2, "Group Product Manager")]

    def match_jobs(resume, jobs, min_score=0.0):
        if jobs[0].title == "Senior Product Manager":
            raise RuntimeError("bad response")
        return [{"job_id": jobs[0].id, "overall_score": 0.7}], None

    env["matcher"].match_jobs.side_effect = match_jobs
    run = env["run"]()
    assert statuses(db) == {"id-1": "new", "id-2": "matched"}
    assert run.errors
    for _ in range(target_watch.MAX_MATCH_ATTEMPTS - 1):
        env["run"]()
    tp = db.query(TargetPosting).filter_by(external_id="id-1").one()
    assert (tp.status, tp.match_attempts) == ("error", target_watch.MAX_MATCH_ATTEMPTS)


def test_paused_targets_are_not_alerted(env):
    db = env["db"]
    target = add_target(db)
    db.add(TargetPosting(target_company_id=target.id, external_id="x", title="Product Manager",
                         status="matched", match_score=80.0))
    target.enabled = False
    db.commit()
    assert env["run"]().alert_ids == []


def test_brightdata_fetch_hashes_long_ids_and_keeps_only_the_company():
    provider = MagicMock()
    long_url = "https://www.linkedin.com/jobs/view/" + "x" * 300
    provider.search_jobs_async = MagicMock(return_value=None)
    raw = [{"company_name": "Revolut", "job_title": "Senior Product Manager", "url": long_url},
           {"company_name": "Revolut Ltd Fan Club", "job_title": "Product Manager", "url": "u2"}]
    provider.normalize_job.side_effect = lambda j: {"company": j["company_name"], "title": j["job_title"],
                                                    "url": j["url"], "location": "Toronto, ON"}

    async def search(**kwargs):
        return raw

    provider.search_jobs_async = search
    target = TargetCompany(name="Revolut", source="brightdata", board="Revolut")
    with patch("src.importers.provider_factory.get_job_provider", return_value=provider):
        (posting,) = target_watch._fetch_brightdata(target)
    assert posting.external_id.startswith("h-") and len(posting.external_id) <= 200


def test_warnings_are_capped_so_the_alert_still_fits():
    warnings = [f"Couldn't read Company {i}'s board 3 checks in a row: " + "e" * 300 for i in range(20)]
    text = format_target_alert([alert_row("Product Manager", "Stripe", 70.0)], warnings)
    assert len(text) < 4096
    assert "…and 17 more boards failing" in text
    assert text.count("⚠️") == 4
