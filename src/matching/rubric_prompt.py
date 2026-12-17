"""The rubric prompt and its parser (tasks/tasks-matching-rubric.md, Task B.2).

The model returns one anchor label per category, each with a line of
evidence, and never a score: src/matching/rubric.py turns labels into points.
An anchor outside the allowed set is a parse failure, not a guess, so a
drifting model shows up as failures rather than as silently shifted scores.
"""

import json
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from src.integrations.gemini_client import clean_json_text
from src.matching.rubric import GATE_FIELDS, ROLE_CATEGORIES, Pay

# Bump on any change to the prompt text, so cached offline results and stored
# breakdowns can say which prompt produced them.
RUBRIC_PROMPT_VERSION = "rubric-2"

RUBRIC_PROMPT = """You are screening a job posting for one specific product manager. Judge the posting
against their background and preferences, category by category. Pick exactly one anchor
label per category from the options given, and quote or paraphrase the posting as evidence
(one short line). Do not produce any overall score: the scoring is done elsewhere.

**CANDIDATE**
Summary: {summary}
Recent roles: {recent_roles}
Experience: {experience_years} years
Domains: {resume_domains}
Skills: {resume_skills}

**PREFERENCES**
- Target levels: {target_levels}
- Core domains (their background): {core_domains}. Example companies that serve financial firms: {core_companies}
- Also pursuing: {pursue_domains}
- Neutral: {neutral_domains}
- Avoid: {avoid_domains}
- Wrong kinds of PM role for them: {avoid_pm_types}
- Company stage: prefers established companies, not startups
- They do not speak French or Spanish

**JOB POSTING**
Title: {job_title}
Company: {company}
Location: {location}
Description:
{description}

**CATEGORIES AND ANCHORS**

domain — what the company and product serve
- "core": capital markets, asset or wealth management, banking, financial services or fintech,
  or a company whose primary clients are financial firms (market data, trading, investment
  operations, risk or compliance software for financial institutions)
- "pursue": security, cloud or data infrastructure, data platforms, developer tooling, or AI/ML
  platforms, sold to businesses
- "neutral": other B2B software, insurance, e-commerce, logistics, compliance software
- "avoid": any of the avoid domains above

level — the role's seniority against the target levels
- "target": a Senior, Staff, Principal, Lead, Group PM or Director of Product role, or the
  equivalent scope (owns a product area or portfolio, leads strategy, may manage PMs)
- "one_off": one step away: a plain "Product Manager" with clearly senior scope, or a VP/Head
  of Product role
- "poor": junior or mid-level, or far above (CPO). Judge by the title first: any title with
  "Analyst", "Associate" or a grade number (PM II, Product Owner II, "Lead Analyst") is "poor"
  even if the description sounds senior; bank grades like "Lead Analyst" sit below Senior PM

requirements — the stated must-haves against the candidate
- "met": meets the must-haves (experience, domain, skills), allowing normal stretch
- "one_stretch": one notable must-have is missing but learnable
- "gap": a hard credential or deep specialisation is missing (a licence, a regulated-industry
  background, years in a specific vertical they don't have)
- "unmet": several must-haves are missing, OR the role requires a language they don't speak
  (French, bilingual French/English, Spanish)

pm_type — the kind of product work, beyond the title
- "fit": B2B product management on data, analytics, platform, AI or infrastructure products,
  or on financial products and services
- "adjacent": other product management they could credibly do (other B2B software, technical
  PM on a different kind of product, internal platforms)
- "wrong": hardware or physical products; growth or acquisition PM; consumer marketing-led PM;
  delivery-focused Product Owner roles (running a scrum backlog for a team); project or program
  management, business analysis or product marketing under a PM title; an engineering role
  with a PM title

company_stage
- "established": public company, bank, large or long-standing private company
- "scaleup": later-stage, growing company (roughly Series C or later, or a few hundred people)
- "startup": seed to Series B, a small early team, or "founding PM"
- "unclear": the posting doesn't say

work_arrangement
- "remote", "hybrid", "onsite", or "unclear" when the posting doesn't say

employment_type
- "permanent": a permanent, full-time employee role
- "contract": contract, temporary, fixed-term, freelance or "expert" engagements, or a staffing
  agency hiring for a client
- "unclear"

**Response format (JSON only, no markdown):**
{{
  "domain": {{"anchor": "core", "evidence": "Builds index analytics used by asset managers"}},
  "level": {{"anchor": "target", "evidence": "Principal PM owning the data platform roadmap"}},
  "requirements": {{"anchor": "met", "evidence": "10+ years PM in B2B data products"}},
  "pm_type": {{"anchor": "fit", "evidence": "Data products for institutional clients"}},
  "company_stage": {{"anchor": "established", "evidence": "Publicly listed"}},
  "work_arrangement": {{"anchor": "hybrid", "evidence": "Three days a week in the Toronto office"}},
  "employment_type": {{"anchor": "permanent", "evidence": "Full-time role"}},
  "posted_pay": {{"low": 150000, "high": 190000, "currency": "CAD", "period": "year"}},
  "strengths": ["Direct experience with institutional data products"],
  "concerns": ["No mention of team size"],
  "recommendations": ["Lead with the ARR growth of the governance data portfolio"],
  "skill_matches": [
    {{"job_skill": "Data product strategy", "resume_skill": "Data Product Management", "confidence": 0.9, "context": "Owns a data product portfolio"}}
  ],
  "skill_gaps": [
    {{"skill": "Fixed income analytics", "importance": "nice_to_have", "transferable_from": "Index and ESG data"}}
  ],
  "reasoning": "Two or three sentences on the overall fit."
}}
posted_pay is null unless the description states a pay range; give the numbers as written,
with currency null when it isn't stated. Give 4-10 skill_matches and up to 5 skill_gaps:
product, domain and data skills, not generic soft skills.
"""


class RubricParseError(ValueError):
    """The response is missing a category or uses an anchor outside its set."""


@dataclass
class RubricResponse:
    anchors: Dict[str, str]
    evidence: Dict[str, str]
    posted_pay: Optional[Pay] = None
    strengths: List[str] = field(default_factory=list)
    concerns: List[str] = field(default_factory=list)
    recommendations: List[str] = field(default_factory=list)
    skill_matches: List[Dict] = field(default_factory=list)
    skill_gaps: List[Dict] = field(default_factory=list)
    reasoning: str = ""


ALLOWED_ANCHORS: Dict[str, tuple] = {
    **{c: tuple(a) for c, a in ROLE_CATEGORIES.items()},
    **GATE_FIELDS,
}


def rubric_profile(parsed, experience_years: Optional[float] = None) -> Dict:
    """The candidate as the rubric prompt sees them, from a parsed resume.

    One function for every caller (web search, scheduled runs, the offline
    evaluation), so production sends the model what the evaluation measured.
    Domain keys are kept apart from skills: the prompt lists them separately.
    """
    skills = parsed.skills or {}
    if experience_years is None:
        from src.resume.experience import compute_experience_years
        experience_years = compute_experience_years(parsed.roles)
    return {
        "summary": parsed.summary or "",
        "recent_roles": [f"{r.title} at {r.company}" if getattr(r, "company", None) else r.title
                         for r in parsed.roles if r.title][:3],
        "experience_years": round(experience_years or 0, 1),
        "resume_domains": list(skills.get("domains", [])),
        "resume_skills": [s for cat, values in skills.items() if cat != "domains" for s in values],
    }


def profile_from_resume(resume) -> Dict:
    """`resume.rubric_profile` when the caller set one, else what the resume row has
    (the score canary scores the stored Resume, which has no summary)."""
    profile = getattr(resume, "rubric_profile", None)
    if profile:
        return profile
    return {
        "summary": "",
        "recent_roles": list(getattr(resume, "job_titles", None) or [])[:3],
        "experience_years": getattr(resume, "experience_years", None) or 0,
        "resume_domains": list(getattr(resume, "domains", None) or []),
        "resume_skills": list(getattr(resume, "skills", None) or []),
    }


def build_rubric_prompt(profile: Dict, job: Dict, prefs: Dict, max_description: int = 8000) -> str:
    """`profile`: summary, recent_roles, experience_years, resume_domains, resume_skills.
    `job`: title, company, location, description."""
    domains = prefs.get("domains", {})
    description = job.get("description") or ""
    if len(description) > max_description:
        description = description[:max_description] + "..."
    return RUBRIC_PROMPT.format(
        summary=profile.get("summary") or "Not given",
        recent_roles="; ".join(profile.get("recent_roles") or []) or "Not given",
        experience_years=profile.get("experience_years", "Not given"),
        resume_domains=", ".join(profile.get("resume_domains") or []) or "Not given",
        resume_skills=", ".join((profile.get("resume_skills") or [])[:30]) or "Not given",
        target_levels=", ".join(prefs.get("target_levels", [])),
        core_domains=domains.get("core", ""),
        core_companies=", ".join(domains.get("core_companies", [])),
        pursue_domains=domains.get("pursue", ""),
        neutral_domains=domains.get("neutral", ""),
        avoid_domains=domains.get("avoid", ""),
        avoid_pm_types=", ".join(prefs.get("avoid_pm_types", [])),
        job_title=job.get("title") or "",
        company=job.get("company") or "",
        location=job.get("location") or "Not given",
        description=description,
    )


def _posted_pay(raw) -> Optional[Pay]:
    if not isinstance(raw, dict):
        return None
    try:
        low = float(raw["low"]) if raw.get("low") is not None else None
        high = float(raw["high"]) if raw.get("high") is not None else low
    except (TypeError, ValueError):
        return None
    if high is None:
        return None
    currency = raw.get("currency") if raw.get("currency") in ("CAD", "USD") else None
    return Pay(low if low is not None else high, high, currency, hourly=raw.get("period") == "hour")


def parse_rubric_response(text: str) -> RubricResponse:
    """Parse and validate. Raises RubricParseError (or json.JSONDecodeError)."""
    data = json.loads(clean_json_text(text))
    if not isinstance(data, dict):
        raise RubricParseError("response is not a JSON object")
    anchors, evidence = {}, {}
    for category, allowed in ALLOWED_ANCHORS.items():
        entry = data.get(category)
        anchor = entry.get("anchor") if isinstance(entry, dict) else None
        if anchor not in allowed:
            raise RubricParseError(f"{category}: anchor {anchor!r} not in {allowed}")
        anchors[category] = anchor
        evidence[category] = str(entry.get("evidence") or "")[:300]

    def strings(key):
        return [str(s) for s in data.get(key) or [] if s][:10]

    return RubricResponse(
        anchors=anchors,
        evidence=evidence,
        posted_pay=_posted_pay(data.get("posted_pay")),
        strengths=strings("strengths"),
        concerns=strings("concerns"),
        recommendations=strings("recommendations"),
        skill_matches=[m for m in data.get("skill_matches") or [] if isinstance(m, dict)],
        skill_gaps=[g for g in data.get("skill_gaps") or [] if isinstance(g, dict)],
        reasoning=str(data.get("reasoning") or ""),
    )
