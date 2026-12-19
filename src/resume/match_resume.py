"""The resume object the matcher scores against, built from a resume file.

Scheduled runs, admin rematches and the target-company watch all match against
the scheduled runs' resume file, through the same rubric profile the offline
evaluation uses (CLAUDE.md #19).
"""

import logging
from pathlib import Path
from typing import Any, List, Optional

logger = logging.getLogger(__name__)

RESUME_LIBRARY_DIR = Path(__file__).resolve().parent.parent.parent / "data" / "resumes"


class ParsedResume:
    """Duck-types the Resume row for the matcher: id 0 means "not a stored row"."""

    def __init__(self, skills, experience_years, domains=None, job_titles=None):
        self.id = 0
        self.skills = skills
        self.experience_years = experience_years
        self.domains = domains or []
        self.job_titles = job_titles or []


def build_match_resume(resume_content: str) -> ParsedResume:
    """Parse resume text into the matcher's resume, with its rubric profile attached."""
    from src.matching.rubric_prompt import rubric_profile
    from src.resume.experience import compute_experience_years
    from src.resume.parser import ResumeParser

    parsed = ResumeParser().parse_auto(resume_content)
    flat_skills: List[str] = []
    for category_skills in parsed.skills.values():
        flat_skills.extend(category_skills)

    # Structured start_date/end_date when present, falling back to the
    # duration string. The previous regex silently skipped any role
    # ending in "Present" — the current one — understating resume_2026
    # by 2 years (13.0 vs 15.0). Experience is 25% of the match score.
    experience_years = compute_experience_years(parsed.roles)

    job_titles = [role.title for role in parsed.roles if role.title]
    resume = ParsedResume(flat_skills, experience_years, [], job_titles)
    resume.rubric_profile = rubric_profile(parsed, experience_years)  # for the matching rubric
    return resume


def scheduled_resume_file(db: Any, library: Optional[Path] = None) -> Optional[Path]:
    """The resume file of the most recently run enabled schedule, or None.

    Refuses filenames that resolve outside the resume library.
    """
    from src.database.models import ScheduledSearch

    schedule = (
        db.query(ScheduledSearch)
        .filter(ScheduledSearch.enabled.is_(True))
        .order_by(ScheduledSearch.last_run_at.desc().nullslast())
        .first()
    )
    if not schedule:
        logger.warning("No enabled schedule; no scheduled resume file")
        return None
    library = (library or RESUME_LIBRARY_DIR).resolve()
    path = (library / schedule.resume_filename).resolve()
    if library not in path.parents or not path.is_file():
        logger.warning(f"Resume {schedule.resume_filename!r} not found in the resume library")
        return None
    return path
