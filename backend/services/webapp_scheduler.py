"""Web App Scheduler Service.

APScheduler-based service for running scheduled job searches.
Integrates with the existing search pipeline and tracks trigger source.
"""

import asyncio
import html
import logging
import threading
from datetime import datetime, timedelta, timezone
from typing import Optional, Dict, Any, List
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.jobstores.memory import MemoryJobStore
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from sqlalchemy.orm import Session

from backend.routers.analytics import clear_cache as clear_analytics_cache
from src.database.db import SessionLocal
from src.database.models import ScheduledSearch, SearchPerformance
from src.matching.engine import GeminiUnavailableError
from src.matching.rubric import GRADE_LABELS, rubric_highlights
from src.matching.thresholds import (
    count_high_matches, format_high_match_threshold, get_digest_min_score,
)
from src.notifications.telegram_sender import send_telegram_message, telegram_configured
from src.notifications.weekly_digest import (
    fetch_top_roles,
    format_week_label,
    previous_week_bounds,
    render_digest,
)
from src.matching.canary import (
    format_report,
    persist_canary_run,
    run_canary,
)
from src.matching.rematch_filter import (
    format_repost_flag,
    get_repost_cooldown_days,
    incremental_candidate_filter,
)

logger = logging.getLogger(__name__)

# APScheduler job id for the weekly score-drift canary.
CANARY_JOB_ID = "score_canary"

# The canary is not tied to any one schedule, so it uses the scheduler's own
# zone rather than a schedule's.
CANARY_TIMEZONE = "America/Toronto"

# APScheduler job ids for the weekly roles digest and its boot catch-up.
DIGEST_JOB_ID = "weekly_digest"
DIGEST_CATCHUP_JOB_ID = "weekly_digest_catchup"

# Same reasoning as CANARY_TIMEZONE: not tied to any one schedule's zone.
DIGEST_TIMEZONE = "America/Toronto"



def format_top_match(i: int, match: Dict) -> List[str]:
    """One top match in the run notification, HTML-escaped for Telegram.

    Titles and companies go in escaped: the message is sent as HTML, and a name
    like "S&P Global" made Telegram reject the whole notification. With the
    rubric on, the grade and the two strongest pieces of evidence follow.
    """
    title = html.escape(str(match.get('title') or 'Unknown'))
    company = html.escape(str(match.get('company') or 'Unknown'))
    grade = GRADE_LABELS.get(match.get('grade') or '')
    flag = format_repost_flag(match.get('repost_count'))
    line = f"{i}. {title} @ {company} ({match.get('score', 0)}%)" + (f" · {grade}" if grade else "") + flag
    why = [f"   – {html.escape(str(e)[:100])}" for e in (match.get('why') or [])]
    return [line] + why

class WebAppScheduler:
    """Scheduler service for automated job searches.
    
    Uses APScheduler with AsyncIO scheduler for FastAPI compatibility.
    Schedules are loaded from the database at startup.
    """
    
    def __init__(self):
        """Initialize the scheduler with memory job store."""
        self._scheduler = AsyncIOScheduler(
            jobstores={'default': MemoryJobStore()},
            job_defaults={
                'max_instances': 1,  # Prevent overlapping runs
                'coalesce': True,    # Combine missed runs
                'misfire_grace_time': 300  # 5 minute grace period
            },
            timezone=ZoneInfo('America/Toronto')
        )
        self._running = False
        self._lock = threading.RLock()  # Reentrant lock for nested calls
    
    @property
    def running(self) -> bool:
        """Check if scheduler is running."""
        return self._running and self._scheduler.running
    
    def start(self) -> None:
        """Start the scheduler."""
        if not self._running:
            self._scheduler.start()
            self._running = True
            logger.info("WebAppScheduler started")
    
    def shutdown(self) -> None:
        """Shutdown the scheduler gracefully."""
        if self._running:
            self._scheduler.shutdown(wait=True)
            self._running = False
            logger.info("WebAppScheduler stopped")
    
    def load_schedules_from_db(self) -> int:
        """Load all enabled schedules from database and register jobs.
        
        Should be called at application startup.
        
        Returns:
            Number of schedules loaded
        """
        db = SessionLocal()
        try:
            schedules = db.query(ScheduledSearch).filter(
                ScheduledSearch.enabled == True
            ).all()
            
            loaded = 0
            for schedule in schedules:
                try:
                    self._register_schedule_jobs(schedule)
                    loaded += 1
                except Exception as e:
                    logger.error(f"Failed to load schedule {schedule.id}: {e}")
            
            logger.info(f"Loaded {loaded} schedules from database")
            return loaded
        finally:
            db.close()
    
    def add_schedule(self, schedule: ScheduledSearch) -> None:
        """Add a new schedule to the scheduler.

        Args:
            schedule: ScheduledSearch model instance
        """
        if not schedule.enabled:
            logger.debug(f"Schedule {schedule.id} is disabled, skipping registration")
            return

        with self._lock:
            self._register_schedule_jobs(schedule)
        logger.info(f"Added schedule '{schedule.name}' (id={schedule.id}) with {len(schedule.run_times or [])} daily times")
    
    def remove_schedule(self, schedule_id: int) -> None:
        """Remove a schedule from the scheduler.

        Args:
            schedule_id: ID of the schedule to remove
        """
        with self._lock:
            # Remove all jobs for this schedule (one per run_time)
            removed = 0
            for job in self._scheduler.get_jobs():
                if job.id.startswith(f"schedule_{schedule_id}_"):
                    job.remove()
                    removed += 1

            if removed > 0:
                logger.info(f"Removed {removed} jobs for schedule {schedule_id}")
            else:
                logger.debug(f"No jobs found for schedule {schedule_id}")
    
    def update_schedule(self, schedule: ScheduledSearch) -> None:
        """Update an existing schedule in the scheduler.

        Removes old jobs and adds new ones based on updated config.

        Args:
            schedule: Updated ScheduledSearch model instance
        """
        with self._lock:
            # Acquire lock for the entire update to make it atomic
            self.remove_schedule(schedule.id)
            if schedule.enabled:
                self.add_schedule(schedule)
    
    def _register_schedule_jobs(self, schedule: ScheduledSearch) -> None:
        """Register APScheduler jobs for a schedule.
        
        Creates one job per run_time in the schedule.
        
        Args:
            schedule: ScheduledSearch model instance
        """
        tz = ZoneInfo(schedule.timezone or 'America/Toronto')
        run_times = schedule.run_times or ["08:00", "12:00", "16:00", "20:00"]
        
        for time_str in run_times:
            hour, minute = map(int, time_str.split(':'))
            job_id = f"schedule_{schedule.id}_{time_str.replace(':', '')}"
            
            # Remove existing job if present
            existing = self._scheduler.get_job(job_id)
            if existing:
                existing.remove()
            
            # Add new job with cron trigger
            trigger_kwargs = dict(hour=hour, minute=minute, timezone=tz)
            if schedule.weekdays_only:
                trigger_kwargs['day_of_week'] = '0-4'  # Mon-Fri

            self._scheduler.add_job(
                func=self.execute_scheduled_search,
                trigger=CronTrigger(**trigger_kwargs),
                id=job_id,
                args=[schedule.id],
                name=f"{schedule.name} @ {time_str}"
            )
        
        # Update next_run_at in database
        self._update_next_run(schedule.id)
    
    async def execute_scheduled_search(
        self, schedule_id: int, search_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """Execute a scheduled search.
        
        Runs the full search pipeline and records metrics with trigger_source='scheduled'.
        
        Args:
            schedule_id: ID of the schedule to execute
            search_id: ID to record the run under. Run-now passes the one it
                returned to the caller; cron and retry runs omit it and get a
                fresh one.
            
        Returns:
            Dict with search results or error info
        """
        db = SessionLocal()
        result = {'success': False, 'schedule_id': schedule_id}
        
        try:
            # Get schedule from database
            schedule = db.query(ScheduledSearch).filter(
                ScheduledSearch.id == schedule_id
            ).first()
            
            if not schedule:
                logger.error(f"Schedule {schedule_id} not found")
                result['error'] = 'Schedule not found'
                return result
            
            if not schedule.enabled:
                logger.info(f"Schedule {schedule_id} is disabled, skipping execution")
                result['error'] = 'Schedule is disabled'
                return result
            
            logger.info(f"Executing scheduled search: '{schedule.name}' (id={schedule_id})")

            # Update last_run_at and mark as running (so crash detection works on restart)
            schedule.last_run_at = datetime.now(timezone.utc)
            schedule.last_run_status = 'running'
            db.commit()
            
            # Execute the search pipeline
            search_result = await self._run_search_pipeline(
                db=db,
                schedule=schedule,
                search_id=search_id,
            )
            
            # Update schedule status and rematch tracking
            schedule.last_run_status = 'success' if search_result.get('success') else 'error'
            if search_result.get('success'):
                schedule.resume_content_hash = search_result.get('_resume_hash')
                schedule.last_engine_version = search_result.get('_engine_version')
            self._update_next_run(schedule_id, db)
            db.commit()
            
            # Send Telegram notification if configured
            if search_result.get('success'):
                await self._send_notification(schedule, search_result)
            else:
                from src.integrations.gemini_client import is_billing_error
                pipeline_error = search_result.get('error', 'Unknown error')
                await self._send_failure_notification(
                    schedule, pipeline_error, billing=is_billing_error(str(pipeline_error))
                )
            
            result = search_result
            result['success'] = True
            
        except Exception as e:
            logger.error(f"Scheduled search {schedule_id} failed: {e}", exc_info=True)
            result['error'] = str(e)
            
            # Update status to error and schedule retry if applicable
            try:
                schedule = db.query(ScheduledSearch).filter(
                    ScheduledSearch.id == schedule_id
                ).first()
                if schedule:
                    schedule.last_run_status = 'error'
                    db.commit()

                    # Check if retry is warranted. A billing (402) failure is
                    # not transient — credits only return when someone tops the
                    # account up, so retrying just burns runs and re-alerts.
                    from src.integrations.gemini_client import is_billing_error
                    billing_failure = is_billing_error(str(e))
                    if billing_failure:
                        logger.error(
                            f"Gemini billing credits depleted — skipping retries for "
                            f"'{schedule.name}'. Add credits and re-run manually."
                        )

                    max_retries = schedule.max_retries or 0
                    if max_retries > 0 and not billing_failure:
                        import time as time_module
                        recent_failures = db.query(SearchPerformance).filter(
                            SearchPerformance.schedule_id == schedule_id,
                            SearchPerformance.status == 'error',
                            SearchPerformance.created_at >= datetime.now(timezone.utc) - timedelta(hours=1)
                        ).count()

                        if recent_failures < max_retries:
                            tz = ZoneInfo(schedule.timezone or 'America/Toronto')
                            retry_delay = schedule.retry_delay_minutes or 10
                            retry_time = datetime.now(tz) + timedelta(minutes=retry_delay)
                            self._scheduler.add_job(
                                func=self.execute_scheduled_search,
                                trigger=DateTrigger(run_date=retry_time),
                                id=f"retry_{schedule_id}_{int(time_module.time())}",
                                args=[schedule_id],
                                name=f"Retry: {schedule.name} (attempt {recent_failures + 1})"
                            )
                            logger.info(f"Scheduled retry for '{schedule.name}' at {retry_time} (attempt {recent_failures + 1}/{max_retries})")

                    # Send failure notification
                    await self._send_failure_notification(
                        schedule, str(e), billing=billing_failure
                    )
            except Exception:
                db.rollback()
        finally:
            db.close()
            # Let idle-based unloading handle model lifecycle instead of
            # releasing after every run.  With runs at 09:30/12:00/14:00/16:00
            # the model stays warm all day and frees ~80MB after 30 min idle.

        return result

    async def _run_search_pipeline(
        self,
        db: Session,
        schedule: ScheduledSearch,
        search_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Run the job search pipeline for a scheduled search.
        
        This is a non-streaming version of the search pipeline from search.py.
        
        Args:
            db: Database session
            schedule: ScheduledSearch model
            
        Returns:
            Dict with search results
        """
        import hashlib
        import time as time_module
        import re
        from datetime import timedelta
        from pathlib import Path
        from sqlalchemy import or_
        
        from src.config import get_config
        from src.database.models import Resume, JobPosting, MatchResult
        from src.importers.provider_factory import get_job_provider
        from backend.services.matcher_service import get_job_matcher
        from src.integrations.gemini_client import get_gemini_reranker
        from src.resume.parser import ResumeParser
        from src.services.performance_logger import PerformanceLogger
        
        start_time = time_module.perf_counter()
        config = get_config()
        perf_logger = PerformanceLogger(search_id=search_id)
        
        PROJECT_ROOT = Path(__file__).parent.parent.parent
        RESUME_LIBRARY_DIR = PROJECT_ROOT / "data" / "resumes"
        
        result = {
            'success': False,
            'jobs_fetched': 0,
            'jobs_imported': 0,
            'jobs_matched': 0,
            'high_matches': 0,
            'top_matches': []
        }
        
        try:
            # ====================================================================
            # STAGE 1: Initialize - Load resume
            # ====================================================================
            with perf_logger.time('initialize'):
                file_path = RESUME_LIBRARY_DIR / schedule.resume_filename
                if not file_path.exists():
                    raise FileNotFoundError(f"Resume not found: {schedule.resume_filename}")
                
                with open(file_path, 'r', encoding='utf-8') as f:
                    resume_content = f.read()

                # Compute resume hash for smart rematch detection
                resume_hash = hashlib.sha256(resume_content.encode()).hexdigest()

                parser = ResumeParser()
                parsed = parser.parse_auto(resume_content)
                
                # Extract skills
                flat_skills = []
                for category_skills in parsed.skills.values():
                    flat_skills.extend(category_skills)
                
                # Estimate experience years
                # Structured start_date/end_date when present, falling back to the
                # duration string. The previous regex silently skipped any role
                # ending in "Present" — the current one — understating resume_2026
                # by 2 years (13.0 vs 15.0). Experience is 25% of the match score.
                from src.resume.experience import compute_experience_years
                
                experience_years = compute_experience_years(parsed.roles)
                
                class ParsedResume:
                    def __init__(self, skills, experience_years, domains=None, job_titles=None):
                        self.id = 0
                        self.skills = skills
                        self.experience_years = experience_years
                        self.domains = domains or []
                        self.job_titles = job_titles or []

                # Extract job titles from parsed roles
                job_titles = [role.title for role in parsed.roles if role.title]
                resume = ParsedResume(flat_skills, experience_years, [], job_titles)
                from src.matching.rubric_prompt import rubric_profile
                resume.rubric_profile = rubric_profile(parsed, experience_years)  # for the matching rubric
                logger.info(f"Parsed resume: {len(flat_skills)} skills, {experience_years} years")

                # Store hash in result for tracking update after success
                result['_resume_hash'] = resume_hash
            
            # ====================================================================
            # STAGE 2: Fetch jobs from the provider
            # ====================================================================
            with perf_logger.time('fetch'):
                keyword = schedule.keyword.strip()
                is_remote_search = keyword.lower().endswith("remote")
                
                if is_remote_search:
                    actual_keyword = keyword[:-6].strip()
                    search_location = "United States"
                    work_arrangement = "Remote"
                else:
                    actual_keyword = keyword
                    search_location = schedule.location or "Canada"
                    work_arrangement = schedule.work_arrangement
                
                provider = get_job_provider()
                jobs = await provider.search_jobs_async(
                    keywords=actual_keyword,
                    location=search_location,
                    job_type=schedule.job_type,
                    max_results=schedule.max_results or 25,
                    experience_level=schedule.experience_level,
                    work_arrangement=work_arrangement,
                    split_calls=True
                )
                
                # Deduplicate fetched jobs by (title, company) - split_calls can return duplicates
                if jobs:
                    seen_raw = {}
                    for job in jobs:
                        try:
                            norm = provider.normalize_job(job)
                            title = norm.get('title', '').strip().lower()
                            company = norm.get('company', '').strip().lower()
                            dedup_key = (title, company)
                            if dedup_key not in seen_raw:
                                seen_raw[dedup_key] = job
                        except Exception:
                            continue
                    duplicate_count = len(jobs) - len(seen_raw)
                    if duplicate_count > 0:
                        logger.info(f"Removed {duplicate_count} duplicate jobs from provider results")
                    jobs = list(seen_raw.values())

                result['jobs_fetched'] = len(jobs) if jobs else 0

                if not jobs:
                    logger.info(f"No jobs found for scheduled search '{schedule.name}'")
                    result['success'] = True
                    return result
            
            # ====================================================================
            # STAGE 3: Import jobs to database
            # ====================================================================
            with perf_logger.time('import'):
                jobs_imported = await asyncio.to_thread(provider.import_jobs, jobs)
                result['jobs_imported'] = jobs_imported
            
            # ====================================================================
            # STAGE 4: Match jobs against resume
            # ====================================================================
            with perf_logger.time('match'):
                # Smart rematch: detect if resume or engine changed
                matcher = await asyncio.to_thread(get_job_matcher)
                resume_changed = schedule.resume_content_hash != resume_hash
                engine_changed = schedule.last_engine_version != matcher.engine_version
                force_rematch = resume_changed or engine_changed

                result['_engine_version'] = matcher.engine_version

                if force_rematch:
                    reason = "resume changed" if resume_changed else "engine version changed"
                    if resume_changed and engine_changed:
                        reason = "resume and engine version changed"
                        rematch_type = 'full_both'
                    elif resume_changed:
                        rematch_type = 'full_resume'
                    else:
                        rematch_type = 'full_engine'
                    logger.info(f"Full rematch triggered for '{schedule.name}': {reason}")
                else:
                    rematch_type = 'incremental'
                    logger.info(f"Incremental match for '{schedule.name}': only jobs imported since {schedule.last_run_at}")

                perf_logger.record_extra('rematch_type', rematch_type)

                # Query matching jobs
                # See src/matching/title_filter.py — the literal keyword match
                # this replaces was excluding ~40% of genuine PM roles.
                from src.matching.title_filter import apply_title_filter

                query = db.query(JobPosting)
                query, _role_profile = apply_title_filter(query, actual_keyword)
                
                # Skip DB location filter for remote searches and broad geographic terms
                # that won't appear in LinkedIn job locations (e.g. "North America", "Europe")
                BROAD_LOCATIONS = {"north america", "south america", "europe", "asia", "worldwide", "global", "anywhere"}
                is_remote_request = is_remote_search or work_arrangement == "Remote"
                is_broad_location = search_location and search_location.strip().lower() in BROAD_LOCATIONS
                if not is_remote_request and not is_broad_location and search_location:
                    location_filter = search_location.split(',')[-1].strip()
                    query = query.filter(JobPosting.location.ilike(f"%{location_filter}%"))
                
                max_job_age_days = config.get("matching.max_job_age_days", 7)
                if max_job_age_days and max_job_age_days > 0:
                    cutoff_date = datetime.now(timezone.utc) - timedelta(days=max_job_age_days)
                    query = query.filter(
                        or_(
                            JobPosting.posting_date >= cutoff_date,
                            (JobPosting.posting_date.is_(None)) & (JobPosting.import_date >= cutoff_date)
                        )
                    )

                # Count total eligible before incremental filter for jobs_skipped metric
                total_eligible = query.count()

                # Smart rematch: newly imported jobs, plus reposts re-listed
                # since the last run. See src/matching/rematch_filter.py — a
                # repost refreshes posting_date but not import_date, so an
                # import_date-only filter hid them permanently.
                if not force_rematch and schedule.last_run_at:
                    cooldown_days = get_repost_cooldown_days(config)
                    query = query.filter(
                        incremental_candidate_filter(schedule.last_run_at, cooldown_days)
                    )

                all_jobs = query.limit(500).all()

                # Filter low-quality jobs
                min_description_length = 200
                all_jobs = [j for j in all_jobs if j.description and len(j.description) >= min_description_length]

                # Deduplicate
                seen_jobs = {}
                for job in all_jobs:
                    dedup_key = (job.title.strip().lower(), job.company.strip().lower())
                    if dedup_key not in seen_jobs or (job.posting_date and (
                        not seen_jobs[dedup_key].posting_date or
                        job.posting_date > seen_jobs[dedup_key].posting_date
                    )):
                        seen_jobs[dedup_key] = job
                all_jobs = list(seen_jobs.values())
                del seen_jobs  # Free dedup dict

                # Track jobs skipped by smart rematch
                jobs_skipped = total_eligible - len(all_jobs)
                if jobs_skipped > 0:
                    perf_logger.record_count('jobs_skipped', jobs_skipped)

                # Run matching (matcher already initialized above for version check)
                # Use asyncio.to_thread to avoid blocking the event loop (and
                # Gunicorn heartbeat) during CPU/network-heavy matching.
                matches, gemini_stats = await asyncio.to_thread(
                    matcher.match_jobs, resume, all_jobs, min_score=0.0
                )
                
                # Gemini re-ranking
                gemini_reranker = get_gemini_reranker()
                if matches and gemini_reranker and gemini_reranker.is_available():
                    try:
                        with perf_logger.time('gemini_rerank'):
                            matches = await asyncio.to_thread(
                                gemini_reranker.rerank_matches,
                                matches=matches,
                                resume_skills=resume.skills or [],
                                experience_years=resume.experience_years or 0,
                                resume_domains=resume.domains or []
                            )
                        perf_logger.record_count('gemini_calls', 1)
                    except Exception as e:
                        logger.warning(f"Gemini re-ranking failed: {e}")
                
                # Save match results
                resume_id_for_save = resume.id
                if resume_id_for_save == 0:
                    db_resume = db.query(Resume).first()
                    if db_resume:
                        resume_id_for_save = db_resume.id
                
                if matches and resume_id_for_save > 0:
                    try:
                        matcher.save_match_results(
                            db_session=db,
                            resume_id=resume_id_for_save,
                            match_results=matches
                        )
                        db.commit()
                        clear_analytics_cache()  # dashboard shows this run, not a cached one
                    except Exception as e:
                        logger.warning(f"Failed to save matches: {e}")
                        db.rollback()
                
                # Sort by blended score
                ai_weight = config.get("matching.gemini_rerank.blend_weights.ai", 0.75)
                nlp_weight = config.get("matching.gemini_rerank.blend_weights.nlp", 0.25)
                
                def get_blended_score(match):
                    nlp_score = match.get('overall_score', 0)
                    ai_score = match.get('gemini_score')
                    if ai_score is not None:
                        return (ai_score * ai_weight) + (nlp_score * nlp_weight)
                    return nlp_score
                
                matches.sort(key=get_blended_score, reverse=True)
                
                result['jobs_matched'] = len(matches)
                result['high_matches'] = count_high_matches(matches, get_blended_score, config)

                # Repost counts come from the candidate rows, not the match
                # dicts, so carry them across by job_id for the notification.
                repost_counts = {
                    j.id: (j.repost_count or 0) for j in all_jobs if j.is_repost
                }
                reposts_rematched = sum(
                    1 for m in matches if m.get('job_id') in repost_counts
                )
                result['reposts_rematched'] = reposts_rematched

                # Persisted so a repost filter that admits nothing says so. The
                # first version of that filter ran dead for three days and only
                # surfaced on a manual review; a column that sits at 0 is the
                # cheapest way for it to report its own failure.
                perf_logger.record_count('reposts_rematched', reposts_rematched)
                logger.info(
                    f"Rematched {reposts_rematched} reposted job(s) "
                    f"of {len(matches)} matches"
                )

                result['top_matches'] = [
                    {
                        'title': m.get('job_title', 'Unknown'),
                        'company': m.get('company', 'Unknown'),
                        'score': round(get_blended_score(m) * 100, 1),
                        'repost_count': repost_counts.get(m.get('job_id'), 0),
                        'grade': (m.get('rubric') or {}).get('grade'),
                        'why': rubric_highlights(m.get('rubric')),
                    }
                    for m in matches[:5]
                ]
            
            # ====================================================================
            # STAGE 5: Export to Google Sheets
            # ====================================================================
            if schedule.export_to_sheets and matches:
                with perf_logger.time('export'):
                    try:
                        from src.integrations.sheets_connector import SheetsConnector
                        sheets = SheetsConnector()
                        
                        if sheets.enabled:
                            sheets.cleanup_old_matches(days=7)
                            result['exported_count'] = sheets.export_matches_batch(matches)
                    except Exception as e:
                        logger.warning(f"Sheets export failed: {e}")
            
            # Record performance metrics with trigger_source
            duration = time_module.perf_counter() - start_time
            perf_logger.record_count('jobs_fetched', result['jobs_fetched'])
            perf_logger.record_count('jobs_imported', result['jobs_imported'])
            perf_logger.record_count('jobs_matched', result['jobs_matched'])
            perf_logger.record_count('high_matches', result['high_matches'])

            # Record Gemini matching stats
            if gemini_stats:
                perf_logger.record_count('gemini_attempted', gemini_stats.attempted)
                perf_logger.record_count('gemini_succeeded', gemini_stats.succeeded)
                perf_logger.record_count('gemini_failed', gemini_stats.failed)
                if gemini_stats.failure_reasons:
                    perf_logger.record_extra('gemini_failure_reasons', gemini_stats.failure_reasons)
                timing = gemini_stats.timing_summary()
                if timing:
                    perf_logger.record_extra('gemini_timing_summary', timing)

            perf_logger.save(
                db,
                status='success',
                trigger_source='scheduled',
                schedule_id=schedule.id
            )
            
            result['success'] = True
            result['duration_seconds'] = round(duration, 1)
            
            logger.info(
                f"Scheduled search '{schedule.name}' complete: "
                f"{result['jobs_matched']} matches, {result['high_matches']} high quality"
            )
            
        except GeminiUnavailableError as e:
            # Matching is Gemini-only with no NLP fallback. Record the error
            # metric (so the retry counter can see it) and re-raise so
            # execute_scheduled_search schedules a retry per the schedule's policy.
            logger.error(f"Gemini unavailable during scheduled search '{schedule.name}': {e}")
            result['error'] = str(e)
            try:
                perf_logger.save(
                    db,
                    status='error',
                    trigger_source='scheduled',
                    schedule_id=schedule.id,
                    error_stage='matching',
                    error_message=str(e)
                )
            except Exception:
                pass
            raise

        except Exception as e:
            logger.error(f"Search pipeline failed: {e}", exc_info=True)
            result['error'] = str(e)

            # Record failed performance metrics
            try:
                perf_logger.save(
                    db,
                    status='error',
                    trigger_source='scheduled',
                    schedule_id=schedule.id,
                    error_stage='pipeline',
                    error_message=str(e)
                )
            except Exception:
                pass

        return result
    
    async def _send_notification(
        self,
        schedule: ScheduledSearch,
        result: Dict[str, Any]
    ) -> None:
        """Send Telegram notification for completed scheduled search.
        
        Args:
            schedule: The schedule that was executed
            result: Search results dict
        """
        try:
            from src.config import get_config
            config = get_config()
            
            # Check if Telegram is configured
            if not telegram_configured(config):
                return

            # Build notification message
            high_matches = result.get('high_matches', 0)
            top_matches = result.get('top_matches', [])
            jobs_matched = result.get('jobs_matched', 0)
            jobs_fetched = result.get('jobs_fetched', 0)

            bar = format_high_match_threshold(config)

            if high_matches > 0:
                message_lines = [
                    f"✅ Scheduled Search Complete: \"{html.escape(schedule.name or '')}\"",
                    "",
                    f"Found {high_matches} high-quality matches ({bar}+) from {jobs_fetched} jobs:"
                ]
            else:
                message_lines = [
                    f"✅ Scheduled Search Complete: \"{html.escape(schedule.name or '')}\"",
                    "",
                    f"Fetched {jobs_fetched} jobs, matched {jobs_matched} — no high-quality matches ({bar}+) this run."
                ]
            
            for i, match in enumerate(top_matches[:3], 1):
                message_lines.extend(format_top_match(i, match))
            
            webapp_url = config.get("webapp.url", "http://localhost:5173")
            message_lines.extend([
                "",
                f"View in Job Matches: {webapp_url}/matches"
            ])
            
            message = "\n".join(message_lines)

            await send_telegram_message(
                message,
                config=config,
                context=f"run notification for '{schedule.name}'",
            )

        except Exception as e:
            logger.warning(f"Failed to send Telegram notification: {e}")

    async def _send_failure_notification(
        self,
        schedule: ScheduledSearch,
        error_message: str,
        billing: bool = False
    ) -> None:
        """Send Telegram notification when a scheduled search fails.

        Args:
            schedule: The schedule that failed
            error_message: Error description
            billing: True if Gemini rejected the calls for billing (402), in
                which case no retry is scheduled and the operator must top up.
        """
        try:
            from src.config import get_config
            config = get_config()

            if not telegram_configured(config):
                return

            # Messages go out as HTML — raw API error text can contain & or <,
            # which Telegram rejects outright, losing the alert entirely.
            import html
            safe_name = html.escape(schedule.name or "")
            safe_error = html.escape(error_message or "")

            if billing:
                from src.integrations.gemini_client import BILLING_FIX_HINT
                message = "\n".join([
                    f"💳 Scheduled Search Failed: \"{safe_name}\"",
                    "",
                    "Gemini billing credits are depleted (HTTP 402).",
                    BILLING_FIX_HINT,
                    "",
                    "No retry scheduled — this will not recover on its own.",
                    "Re-run the search once credits are added.",
                    "",
                    f"Error: {safe_error[:300]}",
                ])
            else:
                message = "\n".join([
                    f"❌ Scheduled Search Failed: \"{safe_name}\"",
                    "",
                    f"Error: {safe_error[:500]}",
                    "",
                    f"Retries configured: {schedule.max_retries or 0}",
                ])

            await send_telegram_message(
                message,
                config=config,
                context=f"failure notification for '{schedule.name}'",
            )

        except Exception as e:
            logger.warning(f"Failed to send failure notification: {e}")

    # ------------------------------------------------------------------
    # Score-drift canary
    # ------------------------------------------------------------------

    def register_canary_job(self) -> bool:
        """Register the weekly score-canary cron.

        Not backed by a ScheduledSearch row, so it is registered from
        init_scheduler() rather than load_schedules_from_db().
        """
        from src.config import get_config
        config = get_config()

        if not config.get("canary.enabled", True):
            logger.info("Score canary disabled by config; not registering")
            return False

        run_time = str(config.get("canary.run_time", "07:00"))
        try:
            hour, minute = map(int, run_time.split(":"))
            if not (0 <= hour <= 23 and 0 <= minute <= 59):
                raise ValueError(run_time)
        except (ValueError, AttributeError):
            logger.warning("Invalid canary.run_time %r; using 07:00", run_time)
            hour, minute = 7, 0

        day = str(config.get("canary.day_of_week", "sun")).strip().lower()
        if day not in {"mon", "tue", "wed", "thu", "fri", "sat", "sun"}:
            logger.warning("Invalid canary.day_of_week %r; using sun", day)
            day = "sun"

        tz = ZoneInfo(CANARY_TIMEZONE)
        existing = self._scheduler.get_job(CANARY_JOB_ID)
        if existing:
            existing.remove()

        self._scheduler.add_job(
            func=self.run_score_canary,
            trigger=CronTrigger(day_of_week=day, hour=hour, minute=minute, timezone=tz),
            id=CANARY_JOB_ID,
            name=f"Score canary @ {day} {hour:02d}:{minute:02d}",
        )
        logger.info("Registered score canary for %s at %02d:%02d %s",
                    day, hour, minute, CANARY_TIMEZONE)
        return True

    async def run_score_canary(self, notify: bool = True) -> Dict[str, Any]:
        """Re-score the pinned canary set and alert on drift.

        Runs the real matcher against the real resume, so a change in either the
        model or the resume shows up here. Roughly 20 Gemini calls (~$0.15).
        """
        from src.config import get_config
        from src.database.models import Resume
        from src.matching.thresholds import get_high_match_threshold
        from src.resume.parser import ResumeParser
        from backend.services.matcher_service import get_job_matcher

        config = get_config()
        db = SessionLocal()
        try:
            matcher = get_job_matcher()
            resume = db.query(Resume).first()
            if resume is None:
                return {"error": "no resume in database"}

            threshold = get_high_match_threshold(config) * 100
            result = await asyncio.to_thread(
                run_canary, db, resume, matcher, threshold
            )
            if result.get("error"):
                logger.warning("Score canary: %s", result["error"])
                return result

            persist_canary_run(
                db, result,
                engine_version=matcher.engine_version,
                resume_filename=config.get("scheduling.resume_filename"),
            )

            summary, verdict = result["summary"], result["verdict"]
            logger.info(
                "Score canary: compared %d, mean |delta| %.2f, max %.2f, crossings %d, alert=%s",
                summary["n_compared"], summary["mean_abs_delta"],
                summary["max_abs_delta"], summary["n_crossings"], verdict["alert"],
            )

            # The first run has no baseline, so every delta is undefined — it
            # establishes the reference rather than reporting drift.
            should_notify = (
                notify
                and not result.get("is_first_run")
                and (verdict["alert"] or config.get("canary.alert_on_stable", False))
            )
            if should_notify and telegram_configured(config):
                await send_telegram_message(
                    format_report(summary, verdict, result["model_name"],
                                  result.get("baseline_model"), result.get("missing")),
                    config=config, context="score canary alert",
                )
            result["notified"] = should_notify
            return result

        except Exception as e:
            logger.error(f"Score canary failed: {e}", exc_info=True)
            return {"error": str(e)}
        finally:
            db.close()

    # ------------------------------------------------------------------
    # Weekly roles digest
    # ------------------------------------------------------------------

    @staticmethod
    def _digest_send_time() -> tuple:
        """(hour, minute) for the digest, falling back to 08:00 when malformed.

        A bad value must not take the digest out of service silently — an
        unparseable send_time returns the default and warns, rather than
        raising out of init_scheduler() and leaving no job registered at all.
        """
        from src.config import get_config

        raw = str(get_config().get("notifications.weekly_digest.send_time", "08:00"))
        try:
            hour, minute = map(int, raw.split(":"))
            if not (0 <= hour <= 23 and 0 <= minute <= 59):
                raise ValueError(raw)
            return hour, minute
        except (ValueError, AttributeError):
            logger.warning("Invalid weekly_digest.send_time %r; using 08:00", raw)
            return 8, 0

    def register_digest_job(self) -> bool:
        """Register the Monday digest cron.

        Independent of ScheduledSearch rows, so this is called from
        init_scheduler() rather than load_schedules_from_db().
        """
        from src.config import get_config
        config = get_config()

        if not config.get("notifications.weekly_digest.enabled", True):
            logger.info("Weekly digest disabled by config; not registering")
            return False

        hour, minute = self._digest_send_time()
        tz = ZoneInfo(DIGEST_TIMEZONE)

        # Replace rather than add: init_scheduler() can run more than once in a
        # process (tests, reloads), and APScheduler would otherwise raise on a
        # duplicate id — or, worse, fire twice.
        existing = self._scheduler.get_job(DIGEST_JOB_ID)
        if existing:
            existing.remove()

        self._scheduler.add_job(
            func=self.send_weekly_digest,
            trigger=CronTrigger(day_of_week="mon", hour=hour, minute=minute, timezone=tz),
            id=DIGEST_JOB_ID,
            name=f"Weekly roles digest @ mon {hour:02d}:{minute:02d}",
        )
        logger.info("Registered weekly digest for mon at %02d:%02d %s",
                    hour, minute, DIGEST_TIMEZONE)
        return True

    def schedule_digest_catchup(self) -> bool:
        """Queue a one-off send when this week's digest was missed.

        The scheduler uses a MemoryJobStore with a 300s misfire grace, so a
        Monday 08:00 cron that lands inside a redeploy is dropped and the next
        fire is seven days away. Without this, one unlucky deploy costs a whole
        week's digest and nothing says so.

        Fires ~60s after boot so the app is serving before it sends.
        """
        from src.config import get_config
        from src.database.models import DigestLog

        config = get_config()
        if not config.get("notifications.weekly_digest.enabled", True):
            return False

        hour, minute = self._digest_send_time()
        tz = ZoneInfo(DIGEST_TIMEZONE)
        now_local = datetime.now(tz)

        # Only a Monday past send time can have missed anything; earlier in the
        # week the cron has not been due yet.
        send_moment = now_local.replace(hour=hour, minute=minute, second=0, microsecond=0)
        this_monday = send_moment - timedelta(days=now_local.weekday())
        if now_local < this_monday:
            return False

        _start, _end, week_start_local = previous_week_bounds(
            datetime.now(timezone.utc), DIGEST_TIMEZONE
        )
        week_start = week_start_local.astimezone(timezone.utc).replace(tzinfo=None)

        db = SessionLocal()
        try:
            already = (
                db.query(DigestLog)
                .filter(DigestLog.week_start == week_start)
                .first()
            )
            ever_sent = db.query(DigestLog).first() is not None
        finally:
            db.close()

        if already is not None:
            logger.info("Weekly digest already recorded for %s; no catch-up", week_start.date())
            return False

        # No rows at all means the feature has never run — most likely this is
        # its first deploy. A catch-up recovers a send that was *missed*, and
        # nothing was missed if nothing was ever scheduled to happen, so firing
        # here would push an unrequested digest within a minute of boot. Wait
        # for the first real Monday; /digest/send-now covers "I want it now".
        if not ever_sent:
            logger.info("No digest history yet; skipping catch-up until the first scheduled run")
            return False

        existing = self._scheduler.get_job(DIGEST_CATCHUP_JOB_ID)
        if existing:
            existing.remove()

        self._scheduler.add_job(
            func=self.send_weekly_digest,
            trigger=DateTrigger(run_date=datetime.now(timezone.utc) + timedelta(seconds=60)),
            id=DIGEST_CATCHUP_JOB_ID,
            name="Weekly roles digest (catch-up)",
        )
        logger.info("Queued weekly digest catch-up for week of %s", week_start.date())
        return True

    async def send_weekly_digest(self, force: bool = False) -> Dict[str, Any]:
        """Render and send the digest for the week that just ended.

        Idempotent on `week_start`: a catch-up racing the real cron produces one
        digest, not two. Failures are recorded as rows too, so a broken send is
        visible rather than looking like a quiet week.
        """
        from src.config import get_config
        from src.database.models import DigestLog

        config = get_config()
        db = SessionLocal()
        try:
            start_utc, end_utc, week_start_local = previous_week_bounds(
                datetime.now(timezone.utc), DIGEST_TIMEZONE
            )
            week_start = week_start_local.astimezone(timezone.utc).replace(tzinfo=None)

            if not force:
                existing = (
                    db.query(DigestLog)
                    .filter(DigestLog.week_start == week_start)
                    .first()
                )
                if existing is not None:
                    logger.info("Weekly digest for %s already %s; skipping",
                                week_start.date(), existing.status)
                    return {"skipped": True, "week_start": week_start.isoformat(),
                            "status": existing.status}

            min_score = get_digest_min_score(config)
            max_rows = int(config.get("notifications.weekly_digest.max_rows", 10))
            webapp_url = config.get("webapp.url", "http://localhost:5173")

            roles = fetch_top_roles(db, start_utc, end_utc, min_score)
            message = render_digest(
                roles, format_week_label(week_start_local), min_score, max_rows, webapp_url
            )

            sent = False
            error = None
            if telegram_configured(config):
                sent = await send_telegram_message(
                    message, config=config, context="weekly roles digest"
                )
                if not sent:
                    error = "Telegram rejected or could not send the digest"
            else:
                error = "Telegram not configured"

            # Recorded on failure too: a retry next boot should see a row and
            # know the attempt happened, rather than looping on it.
            db.add(DigestLog(
                week_start=week_start,
                roles_count=len(roles),
                min_score=min_score,
                status="sent" if sent else "failed",
                error_message=error,
            ))
            db.commit()

            logger.info("Weekly digest for %s: %d roles, sent=%s",
                        week_start.date(), len(roles), sent)
            return {
                "week_start": week_start.isoformat(),
                "roles_count": len(roles),
                "sent": sent,
                "message_length": len(message),
                "error": error,
            }

        except Exception as e:
            db.rollback()
            logger.error(f"Weekly digest failed: {e}", exc_info=True)
            return {"error": str(e)}
        finally:
            db.close()

    def preview_weekly_digest(self) -> Dict[str, Any]:
        """Render the digest without sending it or writing anything."""
        from src.config import get_config

        config = get_config()
        db = SessionLocal()
        try:
            start_utc, end_utc, week_start_local = previous_week_bounds(
                datetime.now(timezone.utc), DIGEST_TIMEZONE
            )
            min_score = get_digest_min_score(config)
            max_rows = int(config.get("notifications.weekly_digest.max_rows", 10))
            webapp_url = config.get("webapp.url", "http://localhost:5173")

            roles = fetch_top_roles(db, start_utc, end_utc, min_score)
            week_label = format_week_label(week_start_local)
            message = render_digest(roles, week_label, min_score, max_rows, webapp_url)

            return {
                "week_start": week_start_local.isoformat(),
                "week_label": week_label,
                "roles_count": len(roles),
                "min_score": min_score,
                "max_rows": max_rows,
                "message": message,
                # Surfaced so the 4096 limit can be checked before a real send.
                "message_length": len(message),
                "telegram_configured": telegram_configured(config),
            }
        finally:
            db.close()

    def _update_next_run(self, schedule_id: int, db: Optional[Session] = None) -> None:
        """Calculate and update the next_run_at for a schedule.
        
        Args:
            schedule_id: Schedule ID to update
            db: Optional database session (creates new one if not provided)
        """
        close_db = db is None
        if db is None:
            db = SessionLocal()
        
        try:
            schedule = db.query(ScheduledSearch).filter(
                ScheduledSearch.id == schedule_id
            ).first()
            
            if not schedule:
                return
            
            # Find next run from APScheduler jobs
            next_run = None
            for job in self._scheduler.get_jobs():
                if job.id.startswith(f"schedule_{schedule_id}_"):
                    if job.next_run_time:
                        if next_run is None or job.next_run_time < next_run:
                            next_run = job.next_run_time
            
            schedule.next_run_at = next_run
            db.commit()
            
        except Exception as e:
            logger.error(f"Failed to update next_run_at: {e}")
            db.rollback()
        finally:
            if close_db:
                db.close()
    
    def get_status(self) -> Dict[str, Any]:
        """Get scheduler status.
        
        Returns:
            Dict with scheduler status info
        """
        jobs = self._scheduler.get_jobs()
        
        # Find next job across all schedules
        next_run = None
        next_schedule_name = None
        for job in jobs:
            if job.next_run_time:
                if next_run is None or job.next_run_time < next_run:
                    next_run = job.next_run_time
                    next_schedule_name = job.name
        
        return {
            'running': self.running,
            'active_schedules': len(set(
                j.id.split('_')[1] for j in jobs if j.id.startswith('schedule_')
            )),
            'total_jobs': len(jobs),
            'next_run_at': next_run.isoformat() if next_run else None,
            'next_schedule_name': next_schedule_name
        }
    
    async def trigger_now(self, schedule_id: int) -> Dict[str, Any]:
        """Trigger an immediate run of a schedule.
        
        Args:
            schedule_id: ID of schedule to run
            
        Returns:
            Dict with run status
        """
        import uuid
        search_id = str(uuid.uuid4())
        
        logger.info(f"Triggering immediate run for schedule {schedule_id}")
        result = await self.execute_scheduled_search(schedule_id, search_id=search_id)
        result['search_id'] = search_id
        
        return result


# Global scheduler instance
_scheduler: Optional[WebAppScheduler] = None


def get_scheduler() -> WebAppScheduler:
    """Get the global scheduler instance.
    
    Creates a new instance if one doesn't exist.
    """
    global _scheduler
    if _scheduler is None:
        _scheduler = WebAppScheduler()
    return _scheduler


def init_scheduler() -> WebAppScheduler:
    """Initialize and start the scheduler.
    
    Should be called at application startup.
    """
    scheduler = get_scheduler()
    scheduler.start()
    scheduler.load_schedules_from_db()
    # Independent of ScheduledSearch rows, so registered here rather than in
    # load_schedules_from_db().
    try:
        scheduler.register_canary_job()
    except Exception as e:
        logger.warning(f"Could not register score canary (non-fatal): {e}")
    try:
        scheduler.register_digest_job()
        # Recovers a Monday send that a redeploy swallowed; a no-op otherwise.
        scheduler.schedule_digest_catchup()
    except Exception as e:
        logger.warning(f"Could not register weekly digest (non-fatal): {e}")
    return scheduler


def shutdown_scheduler() -> None:
    """Shutdown the scheduler.
    
    Should be called at application shutdown.
    """
    global _scheduler
    if _scheduler:
        _scheduler.shutdown()
        _scheduler = None
