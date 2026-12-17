"""Admin endpoints for production maintenance operations."""

import json
import logging
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy import cast, String, func

from pathlib import Path
from typing import Optional

from src.database.db import SessionLocal
from src.database.models import JobPosting, MatchResult, Resume, ScheduledSearch
from src.matching.skill_extractor import extract_salary_from_description
from backend.auth import admin_token, secrets_match
from backend.limiter import limiter
from backend.routers.analytics import clear_cache as clear_analytics_cache

logger = logging.getLogger(__name__)

router = APIRouter()
_bearer = HTTPBearer(auto_error=False)

RESUME_LIBRARY_DIR = Path(__file__).resolve().parent.parent.parent / "data" / "resumes"


def _scheduled_rubric_profile(db) -> Optional[dict]:
    """The rubric profile scheduled runs send, built from their resume file.

    The stored Resume row has no summary and no companies, so scoring it as-is
    judges a thinner candidate than live search does. The file comes from the
    most recently run enabled schedule; None when there isn't one.
    """
    from src.matching.rubric_prompt import rubric_profile
    from src.resume.parser import ResumeParser

    schedule = (
        db.query(ScheduledSearch)
        .filter(ScheduledSearch.enabled.is_(True))
        .order_by(ScheduledSearch.last_run_at.desc().nullslast())
        .first()
    )
    if not schedule:
        logger.warning("rematch: no enabled schedule; scoring the stored resume row as-is")
        return None
    library = RESUME_LIBRARY_DIR.resolve()
    path = (library / schedule.resume_filename).resolve()
    if library not in path.parents or not path.is_file():
        logger.warning(f"rematch: resume {schedule.resume_filename!r} not found; scoring the stored row as-is")
        return None
    parsed = ResumeParser().parse_auto(path.read_text(encoding="utf-8"))
    return rubric_profile(parsed)


def _rematch_and_save(db, matcher, resume: Resume, job: JobPosting, profile: Optional[dict]) -> dict:
    """Match one job and save it as the job's newest MatchResult row.

    A new row rather than an edit of an old one: the Matches list shows each
    job's newest row, and saving through the matcher records the engine
    version and the rubric breakdown.
    """
    if profile:
        resume.rubric_profile = profile
    result = {**matcher.match_job(resume, job), "job_id": job.id}
    matcher.save_match_results(db_session=db, resume_id=resume.id, match_results=[result])
    db.commit()
    clear_analytics_cache()
    return result


def _require_admin(credentials: HTTPAuthorizationCredentials = Depends(_bearer)):
    if not credentials or not secrets_match(credentials.credentials, admin_token()):
        raise HTTPException(status_code=401, detail="Unauthorized")


@router.post("/backfill-salary", dependencies=[Depends(_require_admin)])
@limiter.limit("10/minute")
def backfill_salary(request: Request):
    """Re-run salary extraction on all jobs with NULL salary."""
    db = SessionLocal()
    try:
        jobs = db.query(JobPosting).filter(
            JobPosting.salary.is_(None),
            JobPosting.description.isnot(None),
            JobPosting.description != "",
        ).all()

        total = len(jobs)
        updated = 0
        skipped = 0

        for job in jobs:
            salary = extract_salary_from_description(job.description)
            if salary:
                job.salary = salary
                updated += 1
            else:
                skipped += 1

        if updated:
            db.commit()

        logger.info(f"backfill-salary: updated={updated}, skipped={skipped}, total={total}")
        return {"updated": updated, "skipped": skipped, "total": total}
    finally:
        db.close()


@router.post("/rematch-job/{job_id}", dependencies=[Depends(_require_admin)])
@limiter.limit("10/minute")
def rematch_job(request: Request, job_id: int):
    """Re-run Gemini matching for a specific job and save it as the job's newest result."""
    from backend.services.matcher_service import get_job_matcher
    from src.matching.engine import GeminiUnavailableError

    db = SessionLocal()
    try:
        job = db.query(JobPosting).filter(JobPosting.id == job_id).first()
        if not job:
            raise HTTPException(status_code=404, detail=f"Job {job_id} not found")

        match_record = db.query(MatchResult).filter(MatchResult.job_id == job_id).first()
        if not match_record:
            raise HTTPException(status_code=404, detail=f"No match result found for job {job_id}")

        resume = db.query(Resume).filter(Resume.id == match_record.resume_id).first()
        if not resume:
            raise HTTPException(status_code=404, detail="Resume not found")

        try:
            matcher = get_job_matcher()
            result = _rematch_and_save(db, matcher, resume, job, _scheduled_rubric_profile(db))
        except GeminiUnavailableError as e:
            # Matching is Gemini-only — leave the existing result unchanged and
            # signal that the caller should retry later.
            raise HTTPException(
                status_code=503,
                detail=f"Gemini matching unavailable — retry later: {e}",
            )

        gaps = result.get("skill_gaps_detailed") or []
        matched = result.get("matching_skills") or []
        logger.info(f"rematch-job {job_id}: success, {len(matched)} matched skills, {len(gaps)} gaps")
        return {
            "status": "updated",
            "job_id": job_id,
            "ai_match_score": result.get("ai_match_score"),
            "matching_skills": matched,
            "skill_gaps": [g.get("skill") if isinstance(g, dict) else str(g) for g in gaps],
        }
    finally:
        db.close()


def _do_rematch(label: str, job_ids: list):
    """Background worker: rematch a list of job IDs. Runs in a thread."""
    from backend.services.matcher_service import get_job_matcher
    from src.matching.engine import GeminiUnavailableError

    try:
        matcher = get_job_matcher()
    except GeminiUnavailableError as e:
        # Matching is Gemini-only; abort the batch and let it be retried later.
        logger.error(f"{label}: aborted — Gemini matching unavailable: {e}")
        return

    db = SessionLocal()
    try:
        profile = _scheduled_rubric_profile(db)
    finally:
        db.close()

    updated, skipped, failed = 0, 0, 0

    for job_id in job_ids:
        db = SessionLocal()
        try:
            job = db.query(JobPosting).filter(JobPosting.id == job_id).first()
            match_record = db.query(MatchResult).filter(MatchResult.job_id == job_id).first()
            resume = db.query(Resume).filter(Resume.id == match_record.resume_id).first() if match_record else None
            if not job or not match_record or not resume:
                skipped += 1
                continue

            _rematch_and_save(db, matcher, resume, job, profile)
            updated += 1
            logger.info(f"{label}: updated job {job_id} ({job.title} @ {job.company})")
        except Exception as e:
            logger.error(f"{label}: failed job {job_id}: {e}")
            db.rollback()
            failed += 1
        finally:
            db.close()

    logger.info(f"{label} complete: updated={updated}, skipped={skipped}, failed={failed}")


@router.post("/rematch-stale", dependencies=[Depends(_require_admin)])
@limiter.limit("10/minute")
def rematch_stale(request: Request, background_tasks: BackgroundTasks):
    """Re-run Gemini matching for all jobs with match_engine='gemini' but no ai_match_score (stale results)."""
    db = SessionLocal()
    try:
        stale = db.query(MatchResult.job_id).filter(
            MatchResult.match_engine == "gemini",
            MatchResult.ai_match_score.is_(None),
        ).all()
        job_ids = [r.job_id for r in stale]
    finally:
        db.close()

    if not job_ids:
        return {"status": "none_found", "queued": 0}

    background_tasks.add_task(_do_rematch, "rematch-stale", job_ids)

    logger.info(f"rematch-stale: queued {len(job_ids)} jobs in background")
    return {"status": "started", "queued": len(job_ids)}


def _do_rematch_by_gap(skill: str, job_ids: list):
    _do_rematch(f"rematch-by-gap '{skill}'", job_ids)


@router.post("/rematch-by-gap", dependencies=[Depends(_require_admin)])
@limiter.limit("10/minute")
def rematch_by_gap(
    request: Request,
    background_tasks: BackgroundTasks,
    skill: str = Query(..., description="Skill gap text to search for (case-insensitive)"),
):
    """Re-run Gemini matching for all jobs that have a specific skill gap (runs in background)."""
    db = SessionLocal()
    try:
        skill_lower = skill.lower()
        # Push search to DB — avoids loading all match results into Python memory
        target_ids = [
            r.job_id for r in db.query(MatchResult.job_id).filter(
                MatchResult.skill_gaps_detailed.isnot(None),
                func.lower(cast(MatchResult.skill_gaps_detailed, String)).contains(skill_lower),
            ).all()
        ]
    finally:
        db.close()

    if not target_ids:
        return {"status": "none_found", "skill": skill}

    background_tasks.add_task(_do_rematch_by_gap, skill, target_ids)

    logger.info(f"rematch-by-gap '{skill}': queued {len(target_ids)} jobs in background")
    return {"status": "started", "skill": skill, "queued": len(target_ids)}
