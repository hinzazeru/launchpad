"""Scheduler router for managing scheduled job searches.

Provides CRUD endpoints for scheduling automated job searches,
with integration to the WebAppScheduler service.
"""

import logging
from pathlib import Path
from typing import List
import uuid

from fastapi import APIRouter, HTTPException, BackgroundTasks, Depends, Request
from sqlalchemy import case
from sqlalchemy.orm import Session

from src.database.db import SessionLocal, get_db
from src.database.models import ScheduledSearch, SearchPerformance

# Resume library path for validation
PROJECT_ROOT = Path(__file__).parent.parent.parent
RESUME_LIBRARY_DIR = PROJECT_ROOT / "data" / "resumes"
from backend.schemas.scheduler import (
    ScheduleCreate,
    ScheduleUpdate,
    ScheduleResponse,
    ScheduleListResponse,
    SchedulerStatus,
    ScheduleToggleResponse,
    ScheduleRunNowResponse,
    ScheduleRunHistory,
    ScheduleHistoryResponse,
)
from backend.services.webapp_scheduler import get_scheduler
from backend.limiter import limiter

logger = logging.getLogger(__name__)

router = APIRouter()


# ============================================================================
# Schedule CRUD Endpoints
# ============================================================================

@router.get("/schedules", response_model=ScheduleListResponse)
@limiter.limit("200/minute")
async def list_schedules(request: Request, db: Session = Depends(get_db)):
    """List all scheduled searches."""
    schedules = db.query(ScheduledSearch).order_by(
        ScheduledSearch.created_at.desc()
    ).all()

    return ScheduleListResponse(
        schedules=[ScheduleResponse.model_validate(s) for s in schedules],
        total=len(schedules)
    )


@router.post("/schedules", response_model=ScheduleResponse, status_code=201)
@limiter.limit("60/minute")
async def create_schedule(request: Request, schedule: ScheduleCreate, db: Session = Depends(get_db)):
    """Create a new scheduled search."""
    # Validate resume file exists
    resume_path = RESUME_LIBRARY_DIR / schedule.resume_filename
    if not resume_path.exists():
        raise HTTPException(
            status_code=400,
            detail=f"Resume file not found: {schedule.resume_filename}"
        )

    try:
        # Create database record
        db_schedule = ScheduledSearch(
            name=schedule.name,
            keyword=schedule.keyword,
            location=schedule.location,
            job_type=schedule.job_type,
            experience_level=schedule.experience_level,
            work_arrangement=schedule.work_arrangement,
            max_results=schedule.max_results,
            resume_filename=schedule.resume_filename,
            export_to_sheets=schedule.export_to_sheets,
            enabled=schedule.enabled,
            run_times=schedule.run_times,
            timezone=schedule.timezone,
            max_retries=schedule.max_retries,
            retry_delay_minutes=schedule.retry_delay_minutes,
            weekdays_only=schedule.weekdays_only,
        )

        db.add(db_schedule)
        db.commit()
        db.refresh(db_schedule)

        # Register with scheduler if enabled
        if schedule.enabled:
            scheduler = get_scheduler()
            if scheduler.running:
                scheduler.add_schedule(db_schedule)

        logger.info(f"Created schedule '{db_schedule.name}' (id={db_schedule.id})")

        return ScheduleResponse.model_validate(db_schedule)

    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.error(f"Failed to create schedule: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/schedules/{schedule_id}", response_model=ScheduleResponse)
@limiter.limit("200/minute")
async def get_schedule(request: Request, schedule_id: int, db: Session = Depends(get_db)):
    """Get details of a specific schedule."""
    schedule = db.query(ScheduledSearch).filter(
        ScheduledSearch.id == schedule_id
    ).first()

    if not schedule:
        raise HTTPException(status_code=404, detail="Schedule not found")

    return ScheduleResponse.model_validate(schedule)


@router.put("/schedules/{schedule_id}", response_model=ScheduleResponse)
@limiter.limit("60/minute")
async def update_schedule(request: Request, schedule_id: int, schedule_update: ScheduleUpdate, db: Session = Depends(get_db)):
    """Update an existing schedule."""
    schedule = db.query(ScheduledSearch).filter(
        ScheduledSearch.id == schedule_id
    ).first()

    if not schedule:
        raise HTTPException(status_code=404, detail="Schedule not found")

    # Validate resume file if being updated
    if schedule_update.resume_filename:
        resume_path = RESUME_LIBRARY_DIR / schedule_update.resume_filename
        if not resume_path.exists():
            raise HTTPException(
                status_code=400,
                detail=f"Resume file not found: {schedule_update.resume_filename}"
            )

    try:
        # Update only provided fields
        update_data = schedule_update.model_dump(exclude_unset=True)
        for field, value in update_data.items():
            if value is not None:
                setattr(schedule, field, value)

        db.commit()
        db.refresh(schedule)

        # Update scheduler registration
        scheduler = get_scheduler()
        if scheduler.running:
            scheduler.update_schedule(schedule)

        logger.info(f"Updated schedule '{schedule.name}' (id={schedule.id})")

        return ScheduleResponse.model_validate(schedule)

    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.error(f"Failed to update schedule {schedule_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/schedules/{schedule_id}", status_code=204)
@limiter.limit("60/minute")
async def delete_schedule(request: Request, schedule_id: int, db: Session = Depends(get_db)):
    """Delete a schedule."""
    schedule = db.query(ScheduledSearch).filter(
        ScheduledSearch.id == schedule_id
    ).first()

    if not schedule:
        raise HTTPException(status_code=404, detail="Schedule not found")

    try:
        # Remove from scheduler first
        scheduler = get_scheduler()
        if scheduler.running:
            scheduler.remove_schedule(schedule_id)

        # Delete from database
        db.delete(schedule)
        db.commit()

        logger.info(f"Deleted schedule (id={schedule_id})")

        return None

    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.error(f"Failed to delete schedule {schedule_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ============================================================================
# Schedule Actions
# ============================================================================

@router.post("/schedules/{schedule_id}/toggle", response_model=ScheduleToggleResponse)
@limiter.limit("60/minute")
async def toggle_schedule(request: Request, schedule_id: int, db: Session = Depends(get_db)):
    """Toggle a schedule's enabled status."""
    schedule = db.query(ScheduledSearch).filter(
        ScheduledSearch.id == schedule_id
    ).first()

    if not schedule:
        raise HTTPException(status_code=404, detail="Schedule not found")

    try:
        # Toggle enabled status
        schedule.enabled = not schedule.enabled
        db.commit()
        db.refresh(schedule)

        # Update scheduler registration
        scheduler = get_scheduler()
        if scheduler.running:
            scheduler.update_schedule(schedule)

        status_text = "enabled" if schedule.enabled else "disabled"
        logger.info(f"Schedule '{schedule.name}' (id={schedule_id}) {status_text}")

        return ScheduleToggleResponse(
            id=schedule.id,
            name=schedule.name,
            enabled=schedule.enabled,
            next_run_at=schedule.next_run_at,
            message=f"Schedule {status_text}"
        )

    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.error(f"Failed to toggle schedule {schedule_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/schedules/{schedule_id}/run-now", response_model=ScheduleRunNowResponse)
@limiter.limit("10/minute")
async def run_schedule_now(request: Request, schedule_id: int, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    """Trigger an immediate run of a schedule.

    The search runs in the background and returns immediately with the search
    ID the run is recorded under. Track it via
    /api/scheduler/schedules/{id}/history; scheduled runs create no SearchJob
    row, so /api/search/jobs/{id}/status will not find it.
    """
    schedule = db.query(ScheduledSearch).filter(
        ScheduledSearch.id == schedule_id
    ).first()

    if not schedule:
        raise HTTPException(status_code=404, detail="Schedule not found")

    # Generate search ID for tracking
    search_id = str(uuid.uuid4())

    # Get scheduler and trigger background execution
    scheduler = get_scheduler()

    if not scheduler.running:
        raise HTTPException(
            status_code=503,
            detail="Scheduler is not running"
        )

    # Run in background
    async def run_search():
        try:
            await scheduler.execute_scheduled_search(schedule_id, search_id=search_id)
        except Exception as e:
            logger.error(f"Background search failed: {e}", exc_info=True)

    background_tasks.add_task(run_search)

    logger.info(f"Triggered immediate run for schedule '{schedule.name}' (search_id={search_id})")

    return ScheduleRunNowResponse(
        id=schedule.id,
        name=schedule.name,
        message="Search started in background",
        search_id=search_id
    )


# ============================================================================
# Schedule History
# ============================================================================

@router.get("/schedules/{schedule_id}/history", response_model=ScheduleHistoryResponse)
@limiter.limit("200/minute")
async def get_schedule_history(
    request: Request,
    schedule_id: int,
    limit: int = 10,
    db: Session = Depends(get_db)
):
    """Get run history for a specific schedule."""
    # Verify schedule exists
    schedule = db.query(ScheduledSearch).filter(
        ScheduledSearch.id == schedule_id
    ).first()

    if not schedule:
        raise HTTPException(status_code=404, detail="Schedule not found")

    # Query SearchPerformance for this schedule
    query = db.query(SearchPerformance).filter(
        SearchPerformance.schedule_id == schedule_id
    ).order_by(SearchPerformance.created_at.desc())

    total = query.count()
    runs = query.limit(limit).all()

    return ScheduleHistoryResponse(
        runs=[
            ScheduleRunHistory(
                search_id=run.search_id,
                created_at=run.created_at,
                status=run.status or 'unknown',
                total_duration_ms=run.total_duration_ms,
                jobs_fetched=run.jobs_fetched or 0,
                jobs_matched=run.jobs_matched or 0,
                high_matches=run.high_matches or 0,
                error_message=run.error_message,
                jobs_imported=run.jobs_imported,
                fetch_ms=run.fetch_ms,
                import_ms=run.import_ms,
                match_ms=run.match_ms,
                gemini_attempted=run.gemini_attempted,
                gemini_succeeded=run.gemini_succeeded,
                gemini_failed=run.gemini_failed,
                jobs_skipped=run.jobs_skipped,
                rematch_type=run.rematch_type,
            )
            for run in runs
        ],
        total=total
    )


# ============================================================================
# Scheduler Status
# ============================================================================

@router.get("/status", response_model=SchedulerStatus)
@limiter.limit("200/minute")
async def get_scheduler_status(request: Request):
    """Get the current status of the scheduler."""
    scheduler = get_scheduler()
    status = scheduler.get_status()
    
    return SchedulerStatus(
        running=status['running'],
        active_schedules=status['active_schedules'],
        next_run_at=status['next_run_at'],
        next_schedule_name=status['next_schedule_name']
    )


# ============================================================================
# Weekly roles digest
# ============================================================================

@router.get("/digest/preview")
@limiter.limit("60/minute")
async def digest_preview(request: Request):
    """Render the digest for the week that just ended without sending it.

    Writes nothing and sends nothing, so it is safe to poll while tuning
    `max_rows` or the score floor. `message_length` is returned so the 4096-char
    Telegram limit can be checked before a real send rather than after one
    silently fails.
    """
    scheduler = get_scheduler()
    return scheduler.preview_weekly_digest()


@router.post("/digest/send-now")
@limiter.limit("5/minute")
async def digest_send_now(request: Request, force: bool = True):
    """Send the digest immediately.

    Defaults to `force=true` so a manual trigger is not silently swallowed by
    the week's existing DigestLog row — pass `?force=false` to exercise the
    real idempotency path instead.
    """
    scheduler = get_scheduler()
    result = await scheduler.send_weekly_digest(force=force)

    if result.get("error") and not result.get("week_start"):
        raise HTTPException(status_code=503, detail=result["error"])
    return result


# ============================================================================
# Score-drift canary
# ============================================================================

@router.get("/canary/status")
@limiter.limit("200/minute")
async def canary_status(request: Request, limit: int = 10, session: Session = Depends(get_db)):
    """Recent canary runs, newest first — the drift series.

    Read this rather than only the alerts: a slow creep that never trips a
    single run's threshold is still visible as a trend here.
    """
    from sqlalchemy import func

    from src.database.models import ScoreCanaryRun
    from src.matching.canary import load_canary_set

    runs = (
        session.query(
            ScoreCanaryRun.run_at,
            func.count(ScoreCanaryRun.id).label("n"),
            func.avg(func.abs(ScoreCanaryRun.delta)).label("mean_abs_delta"),
            func.max(func.abs(ScoreCanaryRun.delta)).label("max_abs_delta"),
            func.max(ScoreCanaryRun.model_name).label("model_name"),
            func.sum(case((ScoreCanaryRun.score.is_(None), 1), else_=0)).label("n_failed"),
        )
        .group_by(ScoreCanaryRun.run_at)
        .order_by(ScoreCanaryRun.run_at.desc())
        .limit(max(1, min(limit, 100)))
        .all()
    )

    return {
        "canary_set_size": len(load_canary_set()),
        "runs": [
            {
                "run_at": r.run_at.isoformat() if r.run_at else None,
                "n_jobs": r.n,
                "n_failed": int(r.n_failed or 0),
                "mean_abs_delta": round(float(r.mean_abs_delta), 2) if r.mean_abs_delta is not None else None,
                "max_abs_delta": round(float(r.max_abs_delta), 2) if r.max_abs_delta is not None else None,
                "model_name": r.model_name,
            }
            for r in runs
        ],
    }


@router.post("/canary/run-now")
@limiter.limit("5/minute")
async def canary_run_now(request: Request, notify: bool = False):
    """Run the canary immediately.

    Costs roughly 20 Gemini calls (~$0.15), so it is rate-limited and defaults
    to `notify=false` — pass `?notify=true` to also exercise the Telegram path.
    """
    scheduler = get_scheduler()
    result = await scheduler.run_score_canary(notify=notify)

    if result.get("error"):
        raise HTTPException(status_code=503, detail=result["error"])

    return {
        "model_name": result.get("model_name"),
        "baseline_model": result.get("baseline_model"),
        "is_first_run": result.get("is_first_run"),
        "n_requested": result.get("n_requested"),
        "missing": result.get("missing"),
        "summary": result.get("summary"),
        "verdict": result.get("verdict"),
        "notified": result.get("notified", False),
    }
