"""The rubric wired into matching (tasks/tasks-matching-rubric.md, Tasks C.1 and C.2).

Guards the switch: off changes nothing; on, the saved score is the rubric
total and its breakdown is stored beside it; a rubric failure takes the same
retry-later path as any Gemini failure; scores from the old prompt are never
reused or used as a canary baseline once the rubric is on.
"""

from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from src.database import crud
from src.database.models import Base, MatchResult, MatchRubricScore
from src.matching.canary import scoring_epoch
from src.matching.engine import GeminiUnavailableError, JobMatcher
from src.matching.rubric import score_rubric
from src.matching.rubric_prompt import RUBRIC_PROMPT_VERSION, RubricResponse, rubric_profile
from src.matching.thresholds import get_digest_min_score, get_high_match_threshold

ANCHORS = {"domain": "core", "level": "target", "requirements": "met", "pm_type": "fit",
           "company_stage": "established", "work_arrangement": "hybrid",
           "employment_type": "permanent"}


@pytest.fixture
def db_session():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()
    Base.metadata.drop_all(bind=engine)


@pytest.fixture
def resume_and_job(db_session):
    resume = crud.create_resume(db_session, skills=["SQL"], experience_years=15.0)
    job = crud.create_job_posting(
        db_session, title="Senior Product Manager", company="Acme",
        posting_date=datetime.utcnow(), location="Toronto, Ontario, Canada",
        salary="CA$170,000-CA$200,000", description="Data products for asset managers",
    )
    return resume, job


def config(rubric_on: bool):
    cfg = MagicMock()
    values = {"matching.rubric.enabled": rubric_on}
    cfg.get.side_effect = lambda key, default=None: values.get(key, default)
    cfg.get_min_match_score.return_value = 0.0
    cfg.get_engine_version.return_value = "1.0.0"
    return cfg


def make_matcher(rubric_on: bool, rubric_response=None):
    with patch("src.matching.engine.get_config") as mock_cfg, \
         patch("src.matching.gemini_matcher.GeminiMatcher") as MockGM:
        mock_cfg.return_value = config(rubric_on)
        gm = MagicMock()
        gm.is_available.return_value = True
        gm.rubric_job.return_value = rubric_response
        MockGM.return_value = gm
        return JobMatcher()


def response(**anchors):
    return RubricResponse(anchors={**ANCHORS, **anchors}, evidence={"domain": "asset managers"},
                          strengths=["Data products"], reasoning="Good fit")


# --- the switch ------------------------------------------------------------------

def test_switch_off_uses_the_existing_prompt(resume_and_job):
    resume, job = resume_and_job
    matcher = make_matcher(rubric_on=False)
    assert matcher.engine_version == "1.0.0"
    matcher.gemini_matcher.match_job.return_value = None
    with pytest.raises(GeminiUnavailableError):
        matcher.match_job(resume, job)
    matcher.gemini_matcher.match_job.assert_called_once()
    matcher.gemini_matcher.rubric_job.assert_not_called()


def test_switch_on_scores_with_the_rubric(resume_and_job):
    resume, job = resume_and_job
    matcher = make_matcher(rubric_on=True, rubric_response=response(domain="neutral"))
    assert matcher.engine_version == f"1.0.0+{RUBRIC_PROMPT_VERSION}"

    result = matcher.match_job(resume, job)
    expected = score_rubric({**ANCHORS, "domain": "neutral"}, job.location, job.salary, job.company)
    assert result["ai_match_score"] == expected.total
    assert result["overall_score"] == expected.total / 100
    assert result["rubric"]["grade"] == expected.grade
    assert result["ai_domain_score"] == 40.0  # neutral: 10 of 25 points
    matcher.gemini_matcher.match_job.assert_not_called()


def test_saved_score_equals_the_stored_breakdown(db_session, resume_and_job):
    resume, job = resume_and_job
    matcher = make_matcher(rubric_on=True, rubric_response=response())
    match = {**matcher.match_job(resume, job), "job_id": job.id}
    [saved] = matcher.save_match_results(db_session, resume.id, [match])

    breakdown = db_session.query(MatchRubricScore).filter_by(match_result_id=saved.id).one()
    assert saved.ai_match_score == saved.match_score == breakdown.total
    assert breakdown.prompt_version == RUBRIC_PROMPT_VERSION
    assert breakdown.anchors["pay"] == "above_floor" and breakdown.points["domain"] == 25
    assert breakdown.evidence == {"domain": "asset managers"}
    assert saved.engine_version == matcher.engine_version


def test_rubric_failure_takes_the_retry_later_path(resume_and_job):
    resume, job = resume_and_job
    matcher = make_matcher(rubric_on=True, rubric_response=None)
    with pytest.raises(GeminiUnavailableError):
        matcher.match_job(resume, job)


def test_old_prompt_scores_are_not_reused_once_the_rubric_is_on(db_session, resume_and_job):
    resume, job = resume_and_job
    crud.create_match_result(db_session, job_id=job.id, resume_id=resume.id, match_score=90.0,
                             engine_version="1.0.0", match_engine="gemini", ai_match_score=90.0)
    matcher = make_matcher(rubric_on=True, rubric_response=response())
    matches, _ = matcher.match_jobs(resume, [job], min_score=0.0, db_session=db_session)
    assert not matches[0].get("cache_hit")
    matcher.gemini_matcher.rubric_job.assert_called_once()


def test_rubric_scores_are_reused_by_the_same_engine_version(db_session, resume_and_job):
    resume, job = resume_and_job
    matcher = make_matcher(rubric_on=True, rubric_response=response())
    crud.create_match_result(db_session, job_id=job.id, resume_id=resume.id, match_score=90.0,
                             engine_version=matcher.engine_version, match_engine="gemini",
                             ai_match_score=90.0)
    matches, _ = matcher.match_jobs(resume, [job], min_score=0.0, db_session=db_session)
    assert matches[0].get("cache_hit")
    matcher.gemini_matcher.rubric_job.assert_not_called()


def test_switch_off_cache_ignores_engine_version(db_session, resume_and_job):
    # Unchanged behaviour: rows from before engine versions were stored still count.
    resume, job = resume_and_job
    crud.create_match_result(db_session, job_id=job.id, resume_id=resume.id, match_score=80.0,
                             engine_version=None, match_engine="gemini", ai_match_score=80.0)
    matcher = make_matcher(rubric_on=False)
    matches, _ = matcher.match_jobs(resume, [job], min_score=0.0, db_session=db_session)
    assert matches[0].get("cache_hit")


# --- thresholds and the canary ---------------------------------------------------------

def test_thresholds_follow_the_switch():
    assert get_high_match_threshold(config(False)) == 0.85
    assert get_high_match_threshold(config(True)) == 0.80
    assert get_digest_min_score(config(False)) == 78.0
    assert get_digest_min_score(config(True)) == 65.0


def test_string_switch_values_from_env_vars():
    cfg = MagicMock()
    cfg.get.side_effect = lambda key, default=None: "true" if key == "matching.rubric.enabled" else default
    assert get_high_match_threshold(cfg) == 0.80
    cfg.get.side_effect = lambda key, default=None: "false" if key == "matching.rubric.enabled" else default
    assert get_high_match_threshold(cfg) == 0.85


def test_canary_epochs_separate_the_rubric_from_the_old_prompt():
    assert scoring_epoch(None) == scoring_epoch("1.0.0") == ""  # all pre-rubric runs agree
    assert scoring_epoch("1.0.0+rubric-2") == "rubric-2"
    assert scoring_epoch("1.0.0+rubric-2") != scoring_epoch("1.0.0+rubric-3")


# --- the profile the model sees ------------------------------------------------------------

def test_profile_from_the_real_resume_keeps_domains_apart_from_skills():
    from src.resume.parser import ResumeParser
    path = Path(__file__).resolve().parent.parent / "data" / "resumes" / "resume_2026.json"
    profile = rubric_profile(ResumeParser().parse_auto(path.read_text()))
    assert profile["summary"].startswith("Senior product leader")
    assert "financial_services" in profile["resume_domains"]
    assert "financial_services" not in profile["resume_skills"]
    assert profile["recent_roles"][0].endswith("at ISS-Stoxx")
    assert profile["experience_years"] > 14


# --- alerts ------------------------------------------------------------------------------

def test_highlights_lead_with_the_strongest_categories():
    from src.matching.rubric import rubric_highlights
    rubric = {"points": {"domain": 10, "level": 20, "pm_type": 15, "requirements": 4},
              "evidence": {"domain": "d", "level": "l", "pm_type": "p", "requirements": "r"}}
    assert rubric_highlights(rubric) == ["l", "p"]  # 20/20 and 15/15 beat 10/25
    assert rubric_highlights(None) == []


def test_top_match_line_is_escaped_and_shows_grade_and_evidence():
    from backend.services.webapp_scheduler import format_top_match
    lines = format_top_match(1, {"title": "PM <Data>", "company": "S&P Global", "score": 88.0,
                                 "grade": "strong_apply", "why": ["Index data & analytics"]})
    assert lines[0] == "1. PM &lt;Data&gt; @ S&amp;P Global (88.0%) · Strong apply"
    assert lines[1] == "   – Index data &amp; analytics"


def test_top_match_line_without_rubric_is_unchanged_apart_from_escaping():
    from backend.services.webapp_scheduler import format_top_match
    assert format_top_match(2, {"title": "Senior PM", "company": "Acme", "score": 90}) == \
        ["2. Senior PM @ Acme (90%)"]


# --- a separate rubric model ------------------------------------------------------------------

def make_matcher_with_model(rubric_model, threshold=None, rubric_response=None):
    values = {"matching.rubric.enabled": True}
    if threshold is not None:
        values["matching.rubric.high_match_threshold"] = threshold
    with patch("src.matching.engine.get_config") as mock_cfg, \
         patch("src.matching.gemini_matcher.GeminiMatcher") as MockGM:
        cfg = config(True)
        cfg.get.side_effect = lambda key, default=None: values.get(key, default)
        mock_cfg.return_value = cfg
        gm = MagicMock()
        gm.is_available.return_value = True
        gm.model_name = "gemini-3-flash-preview"
        gm.rubric_model_name = rubric_model
        gm.rubric_job.return_value = rubric_response
        MockGM.return_value = gm
        return JobMatcher()


def test_a_different_rubric_model_gets_its_own_short_engine_version():
    same = make_matcher_with_model("gemini-3-flash-preview")
    other = make_matcher_with_model("gemini-3.1-flash-lite")
    assert same.engine_version == f"1.0.0+{RUBRIC_PROMPT_VERSION}"
    assert other.engine_version.startswith(same.engine_version + ".")
    assert len(other.engine_version) <= 20  # stored in VARCHAR(20) columns
    assert scoring_epoch(other.engine_version) != scoring_epoch(same.engine_version)


def test_grades_follow_the_configured_alert_threshold(resume_and_job):
    resume, job = resume_and_job
    # neutral domain and one stretch: a total between the two thresholds
    anchors = {"domain": "neutral", "requirements": "one_stretch"}
    at_75 = make_matcher_with_model("gemini-3.1-flash-lite", 0.75, response(**anchors)).match_job(resume, job)
    at_90 = make_matcher_with_model("gemini-3.1-flash-lite", 0.90, response(**anchors)).match_job(resume, job)
    assert 75 <= at_75["ai_match_score"] < 90
    assert at_75["rubric"]["grade"] == "strong_apply"   # alerts, so graded the same
    assert at_90["rubric"]["grade"] == "apply"


def test_rubric_calls_go_to_the_rubric_model():
    from src.matching.gemini_matcher import GeminiMatcher
    gm = object.__new__(GeminiMatcher)
    gm.model_name, gm.batch_model_name, gm.rubric_model_name = "main", "batch", "rubric"
    seen = []
    limiter = MagicMock()
    limiter.call_with_retry.side_effect = lambda fn, **kw: seen.append(kw["model"])
    gm._rate_limiter = gm._batch_rate_limiter = gm._rubric_rate_limiter = limiter
    gm.client = MagicMock()
    gm._generate("p")
    gm._generate("p", use_batch_model=True)
    gm._generate("p", rubric=True)
    assert seen == ["main", "batch", "rubric"]


def test_canary_names_the_rubric_model_when_the_rubric_is_on():
    from src.matching.canary import resolve_model_name
    matcher = MagicMock()
    matcher.gemini_matcher.model_name = "gemini-3-flash-preview"
    matcher.gemini_matcher.rubric_model_name = "gemini-3.1-flash-lite"
    matcher.rubric_enabled = True
    assert resolve_model_name(matcher) == "gemini-3.1-flash-lite"
    matcher.rubric_enabled = False
    assert resolve_model_name(matcher) == "gemini-3-flash-preview"
