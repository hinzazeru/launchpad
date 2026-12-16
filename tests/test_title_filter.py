"""Tests for role-profile title filtering.

Guards the behaviour that motivated the change: the previous
`title.ilike('%{keyword}%')` required the keyword to appear as one contiguous
phrase, so 126 of 315 real recent postings — Netflix, Adobe, Okta, NVIDIA,
Scotiabank among them — were imported and then never scored.
"""

import pytest

from src.matching.role_profiles import (
    GENERIC,
    get_profile,
    infer_profile_id,
    resolve_profile,
    title_matches,
)

PM = get_profile("product_manager")


# --- the titles the literal filter used to miss --------------------------------

@pytest.mark.parametrize("title", [
    "Senior Growth Product Manager",              # word inserted mid-phrase
    "Sr. Product Mgr, eBay Live - Discovery",     # abbreviated
    "Product Manager, Self Managed Service",      # no seniority prefix
    "Senior Staff Product Manager",
    "Product Manager – Orders Management",
    "Technical Product Manager - Veeva Labeling AI",
    "Senior AI Product Owner - Global Wealth Management",
    "VP, Product",
    "Head of Product",
    "Group Product Manager",
    "Chef de produit numérique",
])
def test_real_pm_titles_are_matched(title):
    assert title_matches(title, PM), f"should match: {title}"
    assert "senior product manager" not in title.lower(), (
        "this test is only meaningful for titles the literal filter missed"
    )


# --- titles that must stay excluded --------------------------------------------

@pytest.mark.parametrize("title", [
    "Senior Product Designer (Audiences & Data Hub)",
    "Product Marketing Lead - US (West Coast)",
    "Product Design Manager, Enterprise",
    "Staff Software Engineer",
    "Senior Data Scientist, Crypto",
    "Senior Portfolio Manager",
    "Backend Engineer, Product Platform",
])
def test_non_pm_titles_are_excluded(title):
    assert not title_matches(title, PM), f"should NOT match: {title}"


def test_exclude_beats_include():
    """A title carrying both an include and an exclude term is excluded."""
    assert not title_matches("Product Manager / Software Engineer", PM)


# --- profile resolution --------------------------------------------------------

def test_pm_keywords_infer_pm_profile():
    for kw in ("Senior Product Manager", "Principal Product Manager",
               "Product Owner", "Group Product Manager"):
        assert infer_profile_id(kw) == "product_manager", kw


def test_unknown_keyword_falls_back_to_generic():
    assert infer_profile_id("Data Scientist") == "generic"
    assert infer_profile_id("") == "generic"
    assert infer_profile_id(None) == "generic"


def test_generic_profile_matches_everything():
    """Empty vocabulary must not silently exclude — callers fall back to the
    literal keyword match, so the profile itself has to be permissive."""
    assert title_matches("Anything At All", GENERIC)
    assert GENERIC.title_include == []


def test_explicit_id_overrides_inference():
    assert resolve_profile("Data Scientist", "product_manager").id == "product_manager"


def test_unknown_profile_id_does_not_raise():
    assert get_profile("no_such_profile").id == "generic"


# --- SQL query construction ----------------------------------------------------

def test_apply_title_filter_falls_back_for_generic():
    """An unrecognised keyword must behave exactly as it does today."""
    from src.matching.title_filter import apply_title_filter

    class FakeQuery:
        def __init__(self):
            self.filters = []

        def filter(self, cond):
            self.filters.append(cond)
            return self

    q, profile = apply_title_filter(FakeQuery(), "Data Scientist")
    assert profile.id == "generic"
    assert len(q.filters) == 1  # the single literal ilike, not a vocabulary OR


def test_apply_title_filter_uses_vocabulary_for_pm():
    from src.matching.title_filter import apply_title_filter

    class FakeQuery:
        def __init__(self):
            self.filters = []

        def filter(self, cond):
            self.filters.append(cond)
            return self

    q, profile = apply_title_filter(FakeQuery(), "Senior Product Manager")
    assert profile.id == "product_manager"
    assert len(q.filters) == 1  # one and_() wrapping include-OR and exclude-NOT


# --- strong PM phrases override soft excludes ----------------------------------
# Measured 2026-12-16 over all 8,879 stored postings: 39 titles carrying an
# unambiguous PM phrase were dropped by an exclude substring, 37 of them by
# "developer", "architect" (inside "architecture") or "data engineer" naming the
# team or scope rather than the job.

REAL_PM_TITLES_PREVIOUSLY_DROPPED = [
    "Senior Product Manager, Developer Experience",
    "Principal Product Manager, Gen AI Developer Tools",
    "Lead Product Manager - AI Developer Platform",
    "Senior Product Manager - SDK's, Developer Platform & Documentation",
    "Group PM / Principal Product Manager, AI Developer Tools",
    "Principal Product Manager - Performance Solutions Delivery Architecture",
    "Lead Technical Product Manager, Enterprise Architecture",
    "Senior Product Manager - Architecture, Engineering & Construction Industry",
    "Principal Product Manager -Data Engineering",
]


@pytest.mark.parametrize("title", REAL_PM_TITLES_PREVIOUSLY_DROPPED)
def test_strong_phrase_overrides_soft_exclude(title):
    assert title_matches(title, PM), f"should match: {title}"


@pytest.mark.parametrize("title", [
    "Senior Developer Advocate",                  # soft term, no PM phrase at all
    "Solutions Architect, Product",               # include hit ("product") is weak
    "Developer Relations Lead, Product Platform", # "product lead" is not a strong phrase
    "Senior Data Engineer, Product Analytics",
])
def test_soft_exclude_still_applies_without_strong_phrase(title):
    assert not title_matches(title, PM), f"should NOT match: {title}"


@pytest.mark.parametrize("title", [
    # Hard excludes name the person's function, so they win over a PM phrase.
    "Senior Software Engineering Manager - AWS Product Owner",
    "Product Manager / Software Engineer",
    "Product Marketing Manager",
])
def test_hard_exclude_beats_strong_phrase(title):
    assert not title_matches(title, PM), f"should NOT match: {title}"


def test_sql_filter_agrees_with_python_mirror():
    """Runs the real SQL against SQLite; title_matches must give the same answer.

    The two implementations are kept in step by hand, so this is what stops
    them drifting apart.
    """
    from datetime import datetime

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from src.database.db import Base
    from src.database.models import JobPosting
    from src.matching.title_filter import apply_title_filter

    titles = REAL_PM_TITLES_PREVIOUSLY_DROPPED + [
        "Senior Product Manager",
        "Senior Developer Advocate",
        "Solutions Architect, Product",
        "Senior Software Engineering Manager - AWS Product Owner",
        "Product Manager / Software Engineer",
        "Product Marketing Manager",
        "Senior Product Designer (Audiences & Data Hub)",
        "Head of Product",
    ]
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    for i, t in enumerate(titles):
        session.add(JobPosting(title=t, company=f"Co{i}", posting_date=datetime(2026, 12, 1)))
    session.commit()

    query, profile = apply_title_filter(session.query(JobPosting), "Senior Product Manager")
    via_sql = {j.title for j in query.all()}
    via_python = {t for t in titles if title_matches(t, profile)}
    session.close()

    assert via_sql == via_python
    assert set(REAL_PM_TITLES_PREVIOUSLY_DROPPED) <= via_sql
