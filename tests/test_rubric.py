"""Tests for the matching rubric (tasks/tasks-matching-rubric.md, Tasks B.1 and B.2).

The rubric's promise is that the model only picks labels and everything numeric
is decided here, so these tests pin the numeric side: points, gates, pay and
location parsing, the grade, and the parser's refusal of unknown anchors.
"""

import json

import pytest

from src.matching import rubric
from src.matching.rubric import (
    Pay, Place, grade, is_core_company, location_gate, parse_location, parse_salary,
    pay_anchor, score_rubric,
)
from src.matching.rubric_prompt import (
    RUBRIC_PROMPT, RubricParseError, build_rubric_prompt, parse_rubric_response,
)

PREFS = {
    "target_levels": ["Senior", "Principal"],
    "pay": {"floor_cad": 165000, "usd_to_cad": 1.5, "hours_per_year": 2000},
    "contract_roles": "exclude",
    "location": {"preferred_regions": ["Ontario"], "home_country": "Canada"},
    "domains": {"core_companies": ["MSCI", "Charles River Development", "FIS"]},
}

BEST = {"domain": "core", "level": "target", "requirements": "met", "pm_type": "fit",
        "company_stage": "established", "work_arrangement": "hybrid",
        "employment_type": "permanent"}


def score(anchors=None, location="Toronto, Ontario, Canada", salary="CA$170,000-CA$200,000",
          company="Acme", **kw):
    return score_rubric({**BEST, **(anchors or {})}, location, salary, company, prefs=PREFS, **kw)


# --- points and totals ---------------------------------------------------------------

def test_best_anchors_score_100():
    s = score()
    assert s.total == 100.0 and s.role_score == 100.0 and s.gates == [] and s.grade == "strong_apply"


def test_total_is_the_rescaled_sum_of_points():
    s = score({"domain": "neutral", "level": "one_off"})  # 25->10, 20->8
    assert s.points["domain"] == 10 and s.points["level"] == 8
    role_max = 25 + 20 + 20 + 15 + 10 + 10
    assert s.role_score == round(100 * (role_max - 15 - 12) / role_max, 1)
    assert s.total == round(100 * (role_max - 27 + 10) / (role_max + 10), 1)


def test_weights_can_be_overridden_for_tuning():
    weights = {**rubric.ROLE_CATEGORIES, "domain": {"core": 50, "pursue": 0, "neutral": 0, "avoid": 0}}
    assert score({"domain": "neutral"}, weights=weights).role_score < score({"domain": "neutral"}).role_score


@pytest.mark.parametrize("total,expected", [
    (80, "strong_apply"), (79.9, "apply"), (65, "apply"), (64.9, "maybe"), (50, "maybe"), (49.9, "skip"),
])
def test_grade_boundaries(total, expected):
    assert grade(total) == expected


# --- gates -------------------------------------------------------------------------------

def test_us_onsite_is_gated_but_its_role_score_is_not():
    s = score(location="Charlotte, NC", salary=None)
    assert s.gates == ["location"]
    assert s.total < 25 and s.role_score > 90  # a great role in a place the user won't work


def test_us_remote_is_not_gated():
    assert score({"work_arrangement": "remote"}, location="New York, NY").gates == []


def test_bare_united_states_with_unclear_arrangement_is_not_gated():
    assert score({"work_arrangement": "unclear"}, location="United States").gates == []
    assert score({"work_arrangement": "unclear"}, location="Austin, TX").gates == ["location"]


def test_contract_gates_the_role_too():
    s = score({"employment_type": "contract"})
    assert s.gates == ["contract"] and s.role_score <= 20 and s.total <= 20


def test_gated_jobs_keep_their_order():
    good = score(location="Irvine, CA")
    poor = score({"level": "poor", "pm_type": "wrong"}, location="Irvine, CA")
    assert good.total > poor.total


# --- domain: the company list -------------------------------------------------------------

def test_listed_company_lifts_domain_to_core_but_never_overrides_avoid():
    assert score({"domain": "neutral"}, company="MSCI Inc.").anchors["domain"] == "core"
    assert score({"domain": "avoid"}, company="MSCI Inc.").anchors["domain"] == "avoid"


def test_company_list_matches_whole_leading_words_only():
    assert is_core_company("FIS Global", PREFS)
    assert not is_core_company("Fisher Investments", PREFS)
    assert not is_core_company("Charles River Laboratories", PREFS)


# --- location -------------------------------------------------------------------------------

@pytest.mark.parametrize("text,country,region,country_only", [
    ("Toronto, Ontario, Canada", "Canada", "Ontario", False),
    ("Canada", "Canada", None, True),
    ("Halifax, Nova Scotia, Canada", "Canada", "Nova Scotia", False),
    ("Charlotte, NC", "US", None, False),
    ("Utah, United States", "US", None, False),
    ("United States", "US", None, True),
    ("San Francisco Bay Area", "US", None, False),
    ("Los Angeles Metropolitan Area", "US", None, False),
    ("Toronto, ON", "Canada", "Ontario", False),
    ("Miami-Fort Lauderdale Area", "US", None, False),
    ("Greater Minneapolis-St. Paul Area", "US", None, False),
    ("Austin, Texas Metropolitan Area", "US", None, False),
    ("Albuquerque, New Mexico", "US", None, False),
    ("Greater Vancouver Metropolitan Area", "Canada", "British Columbia", False),
    ("Greater Montreal Metropolitan Area", "Canada", "Quebec", False),
    ("London, England, United Kingdom", "Other", None, False),
    ("Mexico City, Mexico", "Other", None, False),
    ("Garza García, Nuevo León, Mexico", "Other", None, False),
    ("Mexico", "Other", None, False),
    ("Dominican Republic", "Other", None, False),
    ("Remote", None, None, False),
    ("", None, None, False),
])
def test_parse_location(text, country, region, country_only):
    p = parse_location(text)
    assert (p.country, p.region, p.country_only) == (country, region, country_only)


def test_location_points():
    assert score().anchors["location"] == "preferred"  # Toronto
    assert score(location="Vancouver, British Columbia, Canada").anchors["location"] == "acceptable"
    assert score({"work_arrangement": "remote"},
                 location="Calgary, Alberta, Canada").anchors["location"] == "preferred"
    assert score({"work_arrangement": "remote"}, location="Denver, CO").anchors["location"] == "acceptable"


def test_location_gate_ignores_canada_and_unknown():
    assert not location_gate(Place("Canada", "Alberta"), "onsite")
    assert not location_gate(Place(None), "onsite")


@pytest.mark.parametrize("arrangement", ["remote", "hybrid", "onsite", "unclear"])
def test_location_gate_excludes_outside_north_america(arrangement):
    assert location_gate(Place("Other"), arrangement)


def test_us_metro_without_state_is_gated():
    # Toast, hybrid in Miami, scored 82 and alerted before the metro was known.
    assert "location" in score({"work_arrangement": "hybrid"}, location="Miami-Fort Lauderdale Area").gates
    assert "location" in score({"work_arrangement": "unclear"}, location="Mexico City, Mexico").gates


# --- pay -------------------------------------------------------------------------------------

@pytest.mark.parametrize("text,low,high,currency,hourly", [
    ("$180K-$220K CAD", 180000, 220000, "CAD", False),
    ("USD 200,000", 200000, 200000, "USD", False),
    ("$110,000-$136,000", 110000, 136000, None, False),
    ("CA$70,000.00/yr - CA$110,000.00/yr", 70000, 110000, "CAD", False),
    ("$120-150K", 120000, 150000, None, False),
    ("$65/hr", 65, 65, None, True),
])
def test_parse_salary(text, low, high, currency, hourly):
    p = parse_salary(text)
    assert (p.low, p.high, p.currency, p.hourly) == (low, high, currency, hourly)


def test_unknown_currency_and_empty_are_not_posted():
    assert parse_salary("€90,000") is None
    assert parse_salary(None) is None
    assert pay_anchor(None, Place("Canada"), PREFS) == "not_posted"


def test_bare_dollar_takes_the_job_countrys_currency():
    pay = parse_salary("$120,000-$140,000")
    assert pay_anchor(pay, Place("Canada"), PREFS) == "below_floor"      # CAD 140K < 165K
    assert pay_anchor(pay, Place("US"), PREFS) == "above_floor"          # USD -> CAD 180-210K
    assert pay_anchor(pay, Place(None), PREFS) == "not_posted"           # no country: no guess


def test_pay_anchors():
    canada = Place("Canada")
    assert pay_anchor(Pay(170000, 200000, "CAD"), canada, PREFS) == "above_floor"
    assert pay_anchor(Pay(150000, 180000, "CAD"), canada, PREFS) == "straddles_floor"
    assert pay_anchor(Pay(120000, 150000, "CAD"), canada, PREFS) == "below_floor"
    assert pay_anchor(Pay(80, 90, "CAD", hourly=True), canada, PREFS) == "straddles_floor"  # 160-180K


def test_soft_floor_margin():
    prefs = {**PREFS, "pay": {**PREFS["pay"], "floor_margin": 0.05}}
    canada = Place("Canada")
    assert pay_anchor(Pay(150000, 164200, "CAD"), canada, prefs) == "straddles_floor"  # within 5%
    assert pay_anchor(Pay(150000, 156000, "CAD"), canada, prefs) == "below_floor"      # 5.5% under
    assert pay_anchor(Pay(150000, 164200, "CAD"), canada, PREFS) == "below_floor"      # no margin set


def test_salary_field_wins_over_the_models_reading():
    s = score(salary="CA$100,000", posted_pay=Pay(200000, 220000, "CAD"))
    assert s.anchors["pay"] == "below_floor"
    assert score(salary=None, posted_pay=Pay(200000, 220000, "CAD")).anchors["pay"] == "above_floor"


# --- prompt and parser ------------------------------------------------------------------------

def response(**overrides):
    body = {c: {"anchor": a, "evidence": "x"} for c, a in BEST.items()}
    body.update({"posted_pay": None, "strengths": ["a"], "concerns": [], "recommendations": [],
                 "skill_matches": [], "skill_gaps": [], "reasoning": "fine"})
    body.update(overrides)
    return json.dumps(body)


def test_parser_accepts_a_valid_response():
    r = parse_rubric_response("```json\n" + response() + "\n```")
    assert r.anchors == BEST and r.strengths == ["a"] and r.posted_pay is None


def test_parser_rejects_an_unknown_anchor():
    with pytest.raises(RubricParseError):
        parse_rubric_response(response(level={"anchor": "senior", "evidence": "x"}))


def test_parser_rejects_a_missing_category():
    body = json.loads(response())
    del body["employment_type"]
    with pytest.raises(RubricParseError):
        parse_rubric_response(json.dumps(body))


def test_parser_rejects_a_truncated_response():
    with pytest.raises(ValueError):  # JSONDecodeError is a ValueError
        parse_rubric_response(response()[:120])


def test_parser_reads_posted_pay():
    r = parse_rubric_response(response(posted_pay={"low": 150000, "high": 190000,
                                                   "currency": "CAD", "period": "year"}))
    assert (r.posted_pay.low, r.posted_pay.high, r.posted_pay.currency) == (150000, 190000, "CAD")


def test_prompt_has_no_engineering_tool_examples():
    for tool in ("Kubernetes", "React", "GraphQL", "Terraform", "gRPC"):
        assert tool not in RUBRIC_PROMPT


def test_prompt_builds_with_real_preferences():
    prompt = build_rubric_prompt(
        {"summary": "PM", "recent_roles": ["VP Product"], "experience_years": 15,
         "resume_domains": ["financial_services"], "resume_skills": ["SQL"]},
        {"title": "Senior PM", "company": "MSCI", "location": "Toronto", "description": "x" * 9000},
        rubric.load_preferences(),
    )
    assert "Broadridge" in prompt and "Senior PM" in prompt and "x" * 8001 not in prompt
