"""SQLAlchemy database models."""

from datetime import datetime, timezone
from sqlalchemy import Column, Integer, String, Text, DateTime, Float, JSON, ForeignKey, Index, Boolean, UniqueConstraint
from sqlalchemy.orm import relationship
from src.database.db import Base


class Resume(Base):
    """Resume model for storing user resume data."""

    __tablename__ = "resumes"

    id = Column(Integer, primary_key=True, index=True)
    skills = Column(JSON, nullable=False)  # List of skills
    experience_years = Column(Float, nullable=True)
    job_titles = Column(JSON, nullable=True)  # List of previous job titles
    education = Column(Text, nullable=True)
    domains = Column(JSON, nullable=True)  # List of domain expertise (e.g., ["fintech", "b2b_saas"])
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    # Relationships
    match_results = relationship("MatchResult", back_populates="resume")

    def __repr__(self):
        return f"<Resume(id={self.id}, skills_count={len(self.skills) if self.skills else 0})>"


class JobPosting(Base):
    """Job posting model for storing job data."""

    __tablename__ = "job_postings"
    __table_args__ = (
        UniqueConstraint('title', 'company', name='uq_job_postings_title_company'),
        Index('ix_job_postings_title_company', 'title', 'company'),
    )

    id = Column(Integer, primary_key=True, index=True)
    title = Column(String(255), nullable=False, index=True)
    company = Column(String(255), nullable=False, index=True)
    description = Column(Text, nullable=True)
    required_skills = Column(JSON, nullable=True)  # List of required skills
    experience_required = Column(Float, nullable=True)  # Years of experience
    posting_date = Column(DateTime, nullable=False, index=True)
    import_date = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    source = Column(String(100), nullable=True)  # e.g., "api", "csv", "pdf"
    url = Column(String(500), nullable=True)
    location = Column(String(255), nullable=True)
    salary = Column(String(100), nullable=True)  # Extracted salary info (e.g., "$120K-$150K")
    required_domains = Column(JSON, nullable=True)  # List of required domain expertise (e.g., ["ecommerce", "headless_cms"])
    domain_extraction_method = Column(String(20), nullable=True)  # "keyword" or "llm" - tracks how domains were extracted
    summary = Column(Text, nullable=True)  # LLM-generated summary of the job description

    # Structured requirements for LLM matching
    structured_requirements = Column(JSON, nullable=True)  # StructuredRequirements dict
    requirements_extracted_at = Column(DateTime, nullable=True)
    requirements_extraction_model = Column(String(50), nullable=True)  # e.g., "gemini-2.0-flash"

    # Repost tracking
    is_repost = Column(Boolean, default=False, nullable=False)
    repost_count = Column(Integer, default=0, nullable=False)  # times seen reposted

    # Relationships
    match_results = relationship("MatchResult", back_populates="job_posting")
    application_tracking = relationship(
        "ApplicationTracking", back_populates="job_posting", uselist=False
    )

    def __repr__(self):
        return f"<JobPosting(id={self.id}, title='{self.title}', company='{self.company}')>"


class MatchResult(Base):
    """Match result model for storing job-resume matching scores."""

    __tablename__ = "match_results"
    __table_args__ = (
        Index('ix_match_score_date', 'match_score', 'generated_date'),
    )

    id = Column(Integer, primary_key=True, index=True)
    job_id = Column(Integer, ForeignKey("job_postings.id"), nullable=False, index=True)
    resume_id = Column(Integer, ForeignKey("resumes.id"), nullable=False, index=True)
    match_score = Column(Float, nullable=False, index=True)  # 0-100 score
    matching_skills = Column(JSON, nullable=True)  # List of matched skills
    experience_alignment = Column(Text, nullable=True)  # Experience match description
    missing_domains = Column(JSON, nullable=True)  # List of required domains candidate lacks
    generated_date = Column(DateTime, default=lambda: datetime.now(timezone.utc), index=True)
    engine_version = Column(String(20), nullable=True)  # Matching engine version (e.g., "1.0.0")
    notified_at = Column(DateTime, nullable=True, index=True)  # When user was notified via Telegram
    gemini_score = Column(Float, nullable=True)  # Gemini re-ranking score (0-100)
    gemini_reasoning = Column(Text, nullable=True)  # Gemini's explanation for the match quality
    gemini_strengths = Column(JSON, nullable=True)  # AI-identified candidate strengths
    gemini_gaps = Column(JSON, nullable=True)  # AI-identified candidate gaps
    bullet_suggestions = Column(JSON, nullable=True)  # Saved AI bullet suggestions

    # LLM-based matching scores (new AI matching system)
    ai_match_score = Column(Float, nullable=True)  # Primary AI score (0-100)
    skills_score = Column(Float, nullable=True)  # Skills component score (0-100)
    experience_score = Column(Float, nullable=True)  # Experience fit score (0-100)
    seniority_fit = Column(Float, nullable=True)  # Seniority alignment score (0-100)
    domain_score = Column(Float, nullable=True)  # Domain relevance score (0-100)

    # Rich AI insights
    ai_strengths = Column(JSON, nullable=True)  # ["Strong PM background", ...]
    ai_concerns = Column(JSON, nullable=True)  # ["Missing cloud certifications", ...]
    ai_recommendations = Column(JSON, nullable=True)  # ["Highlight scaling experience", ...]

    # Detailed skill analysis
    skill_matches = Column(JSON, nullable=True)  # [{job_skill, resume_skill, confidence}]
    skill_gaps_detailed = Column(JSON, nullable=True)  # [{skill, importance, transferable_from}]

    # Matching metadata
    match_engine = Column(String(20), default="nlp")  # "nlp" or "gemini"
    match_confidence = Column(Float, nullable=True)  # Model confidence (0-1)

    # User curation
    user_status = Column(String(20), nullable=True, index=True)  # 'hearted', 'ignored', or NULL

    # Relationships
    job_posting = relationship("JobPosting", back_populates="match_results")
    resume = relationship("Resume", back_populates="match_results")

    def __repr__(self):
        return f"<MatchResult(id={self.id}, job_id={self.job_id}, score={self.match_score})>"


class MatchRubricScore(Base):
    """The rubric breakdown behind one MatchResult (tasks/tasks-matching-rubric.md).

    MatchResult.ai_match_score holds the rubric total, so alerts, the digest and
    sorting work unchanged; this row says how the total was reached. A new table
    rather than new columns, because tables are auto-created and columns need a
    migration entry.
    """

    __tablename__ = "match_rubric_scores"

    id = Column(Integer, primary_key=True, index=True)
    match_result_id = Column(Integer, ForeignKey("match_results.id"), nullable=False,
                             unique=True, index=True)
    prompt_version = Column(String(20), nullable=False)
    total = Column(Float, nullable=False)  # = MatchResult.ai_match_score
    role_score = Column(Float, nullable=False)  # the role alone, location aside
    grade = Column(String(20), nullable=False)  # strong_apply | apply | maybe | skip
    anchors = Column(JSON, nullable=False)  # {category: anchor}
    points = Column(JSON, nullable=False)  # {category: points}
    evidence = Column(JSON, nullable=True)  # {category: one line from the posting}
    gates = Column(JSON, nullable=True)  # ["location", "contract"]
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    match_result = relationship("MatchResult")


class ApplicationTracking(Base):
    """Application tracking model for tracking job application status."""

    __tablename__ = "application_tracking"

    id = Column(Integer, primary_key=True, index=True)
    job_id = Column(
        Integer, ForeignKey("job_postings.id"), nullable=False, unique=True, index=True
    )
    status = Column(
        String(50), nullable=False, default="Saved", index=True
    )  # Saved, Applied, Interviewing, Rejected, Offer
    status_date = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    notes = Column(Text, nullable=True)

    # Relationships
    job_posting = relationship("JobPosting", back_populates="application_tracking")

    def __repr__(self):
        return f"<ApplicationTracking(id={self.id}, job_id={self.job_id}, status='{self.status}')>"


class LikedBullet(Base):
    """Model for storing liked/saved bullet points from AI suggestions."""

    __tablename__ = "liked_bullets"

    id = Column(Integer, primary_key=True, index=True)
    original_text = Column(Text, nullable=False)
    rewritten_text = Column(Text, nullable=False)
    # Context
    role_title = Column(String(255), nullable=True, index=True)  # Indexed for filtering
    company = Column(String(255), nullable=True)
    job_id = Column(Integer, ForeignKey("job_postings.id"), nullable=True, index=True)  # Indexed for lookups

    # Metadata
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    # Relationships
    job_posting = relationship("JobPosting")

    def __repr__(self):
        return f"<LikedBullet(id={self.id}, company='{self.company}')>"


class ScheduledSearch(Base):
    """Model for storing scheduled job search configurations."""

    __tablename__ = "scheduled_searches"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100), nullable=False)  # e.g., "Morning PM Search"
    keyword = Column(String(200), nullable=False)
    location = Column(String(200), default="Canada")
    job_type = Column(String(50), nullable=True)
    experience_level = Column(String(50), nullable=True)
    work_arrangement = Column(String(50), nullable=True)
    max_results = Column(Integer, default=25)
    resume_filename = Column(String(255), nullable=False)
    export_to_sheets = Column(Boolean, default=True)

    # Schedule config (fixed times approach)
    enabled = Column(Boolean, default=True, index=True)
    run_times = Column(JSON, default=["08:00", "12:00", "16:00", "20:00"])  # Daily times
    timezone = Column(String(50), default="America/Toronto")
    weekdays_only = Column(Boolean, default=False)  # Only run Mon-Fri

    # Metadata
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))
    last_run_at = Column(DateTime, nullable=True)
    next_run_at = Column(DateTime, nullable=True)
    last_run_status = Column(String(20), nullable=True)  # 'success' | 'error'
    max_retries = Column(Integer, default=2)
    retry_delay_minutes = Column(Integer, default=10)

    # Smart rematch tracking
    resume_content_hash = Column(String(64), nullable=True)  # SHA256 of resume file
    last_engine_version = Column(String(20), nullable=True)  # Engine version used in last run

    # Relationships
    search_runs = relationship("SearchPerformance", back_populates="scheduled_search")

    def __repr__(self):
        return f"<ScheduledSearch(id={self.id}, name='{self.name}', keyword='{self.keyword}', enabled={self.enabled})>"


class SearchPerformance(Base):
    """Model for tracking high-level job search performance metrics."""
    __tablename__ = "search_performance"

    id = Column(Integer, primary_key=True, index=True)
    search_id = Column(String(36), unique=True, index=True)  # UUID
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), index=True)
    status = Column(String(20))  # success, error, cancelled

    # Trigger tracking
    trigger_source = Column(String(20), default='manual', index=True)  # 'manual' | 'scheduled'
    schedule_id = Column(Integer, ForeignKey("scheduled_searches.id"), nullable=True, index=True)

    # High-level stage timings (ms)
    total_duration_ms = Column(Integer, nullable=True)
    initialize_ms = Column(Integer, nullable=True)
    fetch_ms = Column(Integer, nullable=True)
    import_ms = Column(Integer, nullable=True)
    match_ms = Column(Integer, nullable=True)
    export_ms = Column(Integer, nullable=True)

    # Sub-component timings (ms) - nullable
    # Legacy column from the removed Apify provider; retained for schema
    # compatibility with existing rows and no longer written to.
    apify_api_ms = Column(Integer, nullable=True)
    db_import_ms = Column(Integer, nullable=True)
    skills_extraction_ms = Column(Integer, nullable=True)
    nlp_embedding_ms = Column(Integer, nullable=True)
    gemini_rerank_ms = Column(Integer, nullable=True)
    sheets_export_ms = Column(Integer, nullable=True)

    # Counts
    jobs_fetched = Column(Integer, default=0)
    jobs_imported = Column(Integer, default=0)
    jobs_matched = Column(Integer, default=0)
    high_matches = Column(Integer, default=0)
    gemini_calls = Column(Integer, default=0)

    # Gemini matching stats
    gemini_attempted = Column(Integer, nullable=True)
    gemini_succeeded = Column(Integer, nullable=True)
    gemini_failed = Column(Integer, nullable=True)
    gemini_failure_reasons = Column(JSON, nullable=True)

    # Smart rematch tracking
    rematch_type = Column(String(30), nullable=True)  # 'incremental' | 'full_resume' | 'full_engine' | 'full_both'
    jobs_skipped = Column(Integer, nullable=True)

    # Reposted jobs re-scored this run (see src/matching/rematch_filter.py).
    # Exists because the first repost fix shipped broken and ran for three days
    # producing zero effect; nothing measured it, so nothing reported it.
    # A persistent 0 here means the repost branch is admitting nothing.
    reposts_rematched = Column(Integer, nullable=True)

    # Per-job Gemini timing summary
    gemini_timing_summary = Column(JSON, nullable=True)  # {min_ms, max_ms, avg_ms, p50_ms, p90_ms}

    # Error tracking
    error_stage = Column(String(50), nullable=True)
    error_message = Column(Text, nullable=True)

    # Relationships
    scheduled_search = relationship("ScheduledSearch", back_populates="search_runs")

    def __repr__(self):
        return f"<SearchPerformance(id={self.id}, status='{self.status}', duration={self.total_duration_ms}ms)>"


class APICallMetric(Base):
    """Model for tracking individual API call performance."""
    __tablename__ = "api_call_metrics"
    __table_args__ = (
        Index('ix_call_type_created', 'call_type', 'created_at'),
    )

    id = Column(Integer, primary_key=True, index=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), index=True)
    call_type = Column(String(50), index=True)  # gemini_rerank, gemini_suggestions, sheets_export
    duration_ms = Column(Integer)
    status = Column(String(20))  # success, error, timeout

    # Optional context
    search_id = Column(String(36), nullable=True, index=True)
    tokens_used = Column(Integer, nullable=True)  # For Gemini calls
    error_message = Column(Text, nullable=True)

    def __repr__(self):
        return f"<APICallMetric(id={self.id}, type='{self.call_type}', duration={self.duration_ms}ms)>"


class SearchJob(Base):
    """Model for tracking background job search execution.

    This model enables the background job queue architecture where:
    - POST /search/jobs returns immediately with a search_id
    - Backend runs search in background, persists progress here
    - Frontend polls GET /search/jobs/{search_id} for updates
    - Results are always retrievable, even after browser disconnection
    """
    __tablename__ = "search_jobs"
    __table_args__ = (
        Index('ix_search_jobs_status_created', 'status', 'created_at'),
    )

    id = Column(Integer, primary_key=True, index=True)
    search_id = Column(String(36), unique=True, nullable=False, index=True)  # UUID
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), index=True)
    updated_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    # Status tracking
    status = Column(String(20), default='pending', index=True)  # pending, running, completed, failed
    stage = Column(String(20), default='initializing')  # initializing, fetching, importing, matching, exporting, completed, error
    progress = Column(Integer, default=0)  # 0-100
    message = Column(String(500), nullable=True)

    # Request parameters (stored for reference)
    keyword = Column(String(200), nullable=False)
    location = Column(String(200), nullable=True)
    job_type = Column(String(50), nullable=True)
    experience_level = Column(String(50), nullable=True)
    work_arrangement = Column(String(50), nullable=True)
    max_results = Column(Integer, default=25)
    resume_filename = Column(String(255), nullable=False)
    export_to_sheets = Column(Boolean, default=True)

    # Progress counters
    jobs_found = Column(Integer, nullable=True)
    jobs_imported = Column(Integer, nullable=True)
    matches_found = Column(Integer, nullable=True)
    high_matches = Column(Integer, nullable=True)
    exported_count = Column(Integer, nullable=True)

    # Final results (JSON blob when completed)
    result = Column(JSON, nullable=True)  # Full SearchResult dict

    # Error tracking
    error = Column(Text, nullable=True)

    # Trigger tracking
    trigger_source = Column(String(20), default='manual')  # 'manual' or 'scheduled'
    schedule_id = Column(Integer, ForeignKey("scheduled_searches.id"), nullable=True)

    # Cancellation
    cancellation_requested = Column(Boolean, default=False)

    # Cleanup tracking
    expires_at = Column(DateTime, nullable=True)  # For auto-cleanup after 24 hours

    def __repr__(self):
        return f"<SearchJob(id={self.id}, search_id='{self.search_id}', status='{self.status}', progress={self.progress}%)>"


class DigestLog(Base):
    """One weekly-digest send attempt, keyed by the week it covers.

    The scheduler uses a MemoryJobStore with a 300s misfire grace period, so a
    weekly cron that falls inside a redeploy window is dropped silently — for
    the whole week, since the next fire is seven days out. This table is what
    makes the send recoverable: boot checks for the current week's row and
    queues a catch-up when it is missing.

    `week_start` is unique, which is the idempotency guarantee: a catch-up that
    races the real cron cannot produce two digests. Failures are recorded too
    (`status='failed'`), so a broken send is visible as a row rather than as
    silence indistinguishable from "nothing scored this week".

    `min_score` is stored per row because the floor is a config knob — without
    it a historical row's `roles_count` becomes uninterpretable the moment the
    threshold moves.

    New table rather than a column on an existing one: `create_all()` runs on
    every boot, which makes new tables free on Postgres and new columns a
    migration.
    """

    __tablename__ = "digest_logs"

    id = Column(Integer, primary_key=True, index=True)
    # Monday 00:00 local of the week being reported, stored as naive UTC.
    week_start = Column(DateTime, nullable=False, unique=True, index=True)
    sent_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    roles_count = Column(Integer, nullable=False, default=0)
    min_score = Column(Float, nullable=True)
    status = Column(String(20), nullable=False, default="sent")  # sent|failed|skipped
    error_message = Column(Text, nullable=True)

    def __repr__(self):
        return (f"<DigestLog(week_start={self.week_start}, status='{self.status}', "
                f"roles={self.roles_count})>")


class ScoreCanaryRun(Base):
    """One observation of one canary job's score at a point in time.

    Matching runs on gemini-3-flash-preview — a preview model Google can change
    or retire without notice. The whole calibration (senior ~71, principal ~84,
    exec ~98) and the 0.85 high-match threshold are tuned to its behaviour, so a
    silent model change would shift every score and quietly invalidate the
    threshold with nothing surfacing it.

    Precedent: commit b4fe360 pinned a preview model to GA and churned 86% of
    extracted domains. Nothing detected that at the time either.

    Re-scoring a fixed set of jobs on a schedule turns that invisible failure
    into a visible one. Rows accumulate, so drift is inspectable as a series
    rather than only as a pass/fail.
    """

    __tablename__ = "score_canary_runs"
    __table_args__ = (
        Index("ix_canary_run_job", "run_at", "job_id"),
    )

    id = Column(Integer, primary_key=True, index=True)
    run_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), index=True)
    job_id = Column(Integer, ForeignKey("job_postings.id"), nullable=False, index=True)

    score = Column(Float, nullable=True)          # None when this job failed to score
    baseline_score = Column(Float, nullable=True)  # the reference it was compared against
    delta = Column(Float, nullable=True)

    # Recorded per row: a model change is the single most likely cause of drift,
    # and knowing which run it changed on is the first question asked.
    model_name = Column(String(80), nullable=True)
    engine_version = Column(String(20), nullable=True)
    resume_filename = Column(String(255), nullable=True)

    error_message = Column(Text, nullable=True)

    def __repr__(self):
        return (f"<ScoreCanaryRun(job={self.job_id}, score={self.score}, "
                f"delta={self.delta}, model='{self.model_name}')>")


# Labels the user gives jobs, the ground truth the matching rubric is calibrated
# against (tasks/tasks-matching-rubric.md, Phase A). Before this there was none:
# 1 hearted and 0 ignored matches, so an August prompt A/B could only compare one
# score with another, never with what the user actually wanted.
MATCH_LABELS = ("strong_apply", "apply", "maybe", "skip")
LOCATION_FITS = ("ok", "not_ok")
# What held a role back. Mirrors the rubric's categories, so each tagged job is a
# check on one category's score, not just on the total.
MATCH_REASONS = ("wrong_domain", "too_junior", "too_senior", "wrong_pm_type",
                 "unmet_requirements", "company", "pay", "contract")


class MatchLabel(Base):
    """The user's rating of a job, split into the role and its location.

    `label` rates the ROLE assuming the location worked; `location_fit` says
    whether it does. Kept apart because the rubric scores them apart: location
    is decided in code from the user's preferences, the role by the model. One
    combined "Skip" for a great role in the wrong city would mark the model's
    role judgment wrong when it was right. Whether the user would actually
    apply is derived (a role in a not-ok location counts as skip).

    Keyed by job, not by MatchResult: re-matching writes new MatchResult rows,
    and the rating must outlive any one score. Kept apart from
    MatchResult.user_status (heart/ignore), which drives list filters and means
    "show me this / hide this", not "how good a fit is this".
    """

    __tablename__ = "match_labels"

    id = Column(Integer, primary_key=True, index=True)
    job_id = Column(Integer, ForeignKey("job_postings.id"), nullable=False, unique=True, index=True)
    label = Column(String(20), nullable=False)  # one of MATCH_LABELS: the role, location aside
    location_fit = Column(String(10), nullable=True)  # one of LOCATION_FITS; NULL = not given
    reasons = Column(JSON, nullable=True)  # list of MATCH_REASONS; NULL/empty = none given
    note = Column(Text, nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DateTime, default=lambda: datetime.now(timezone.utc),
                        onupdate=lambda: datetime.now(timezone.utc))

    job_posting = relationship("JobPosting")

    def __repr__(self):
        return f"<MatchLabel(job={self.job_id}, label='{self.label}')>"


class CalibrationSample(Base):
    """One job in the frozen calibration sample.

    Drawn once, stratified by score band, so the set doesn't shift while the
    user works through it. `score_at_selection` freezes the score the job had
    when drawn: the baseline the current scorer is measured on, unaffected by
    later re-matches.
    """

    __tablename__ = "calibration_samples"

    id = Column(Integer, primary_key=True, index=True)
    job_id = Column(Integer, ForeignKey("job_postings.id"), nullable=False, unique=True, index=True)
    stratum = Column(String(20), nullable=False)  # high | mid | low
    score_at_selection = Column(Float, nullable=False)
    position = Column(Integer, nullable=False)  # stable presentation order
    # Which draw the job came from: 1 for the first sample, 2+ for extensions.
    # Lets a rubric be tuned on one batch and checked on another.
    batch = Column(Integer, nullable=False, default=1)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    job_posting = relationship("JobPosting")

    def __repr__(self):
        return (f"<CalibrationSample(job={self.job_id}, stratum='{self.stratum}', "
                f"score={self.score_at_selection})>")


class CalibrationRepeat(Base):
    """An already-rated job shown again, unmarked, among a later batch.

    How often the user gives the same rating twice is the ceiling on how well
    any scorer can agree with them. Its own rating is stored here, apart from
    MatchLabel, so the second answer never overwrites the first. `position`
    shares CalibrationSample's numbering, which is what interleaves the two.
    """

    __tablename__ = "calibration_repeats"

    id = Column(Integer, primary_key=True, index=True)
    job_id = Column(Integer, ForeignKey("job_postings.id"), nullable=False, unique=True, index=True)
    batch = Column(Integer, nullable=False)  # the batch it is shown in
    position = Column(Integer, nullable=False)
    label = Column(String(20), nullable=True)  # NULL until rated again
    location_fit = Column(String(10), nullable=True)
    reasons = Column(JSON, nullable=True)
    note = Column(Text, nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    job_posting = relationship("JobPosting")



class TargetCompany(Base):
    """A company whose own careers board is watched for new Product roles.

    `source` is the board's system ("greenhouse", "ashby", "smartrecruiters",
    "rippling"), or "brightdata" for a company with no readable board, where
    `board` is the company name to filter a LinkedIn search by. `linkedin_name`
    is the spelling LinkedIn uses, stored on imported jobs so a role found on
    both the board and LinkedIn is one JobPosting, not two.
    """

    __tablename__ = "target_companies"
    __table_args__ = (
        UniqueConstraint('source', 'board', name='uq_target_companies_source_board'),
    )

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100), nullable=False)
    linkedin_name = Column(String(255), nullable=True)
    source = Column(String(20), nullable=False)
    board = Column(String(200), nullable=False)
    careers_url = Column(String(500), nullable=True)
    enabled = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    # When watching (re)started. The first check after it records what is already
    # open without alerting, except postings the board dates on or after this day.
    watch_from = Column(DateTime, default=lambda: datetime.now(timezone.utc), nullable=True)
    # Set by that first check; cleared when a paused target is resumed
    baselined_at = Column(DateTime, nullable=True)
    last_checked_at = Column(DateTime, nullable=True)
    last_status = Column(String(20), nullable=True)  # 'success' | 'error'
    last_error = Column(Text, nullable=True)
    consecutive_failures = Column(Integer, default=0, nullable=False)
    # Postings on the board at the last successful read; a later empty read
    # against a non-zero count is treated as a failed fetch, not "all closed"
    last_job_count = Column(Integer, nullable=True)

    postings = relationship("TargetPosting", back_populates="target_company", cascade="all, delete-orphan")

    def __repr__(self):
        return f"<TargetCompany(id={self.id}, name='{self.name}', source='{self.source}', board='{self.board}')>"


class TargetPosting(Base):
    """One posting seen on a target company's board.

    Tracked per board posting rather than per JobPosting: job_postings is
    unique on (title, company), and one company can post the same title in two
    cities. Closing is tracked here because new tables are free on Postgres and
    new columns on job_postings are not.
    """

    __tablename__ = "target_postings"
    __table_args__ = (
        UniqueConstraint('target_company_id', 'external_id', name='uq_target_postings_company_external'),
    )

    id = Column(Integer, primary_key=True, index=True)
    target_company_id = Column(Integer, ForeignKey("target_companies.id", ondelete="CASCADE"), nullable=False, index=True)
    external_id = Column(String(200), nullable=False)
    # SET NULL: the startup duplicate cleanup bulk-deletes job_postings rows
    job_posting_id = Column(Integer, ForeignKey("job_postings.id", ondelete="SET NULL"), nullable=True, index=True)
    title = Column(String(255), nullable=False)
    location = Column(String(255), nullable=True)
    url = Column(String(500), nullable=True)
    published_at = Column(DateTime, nullable=True)  # the board's own date
    first_seen_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)
    last_seen_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)
    missing_count = Column(Integer, default=0, nullable=False)  # consecutive reads it was absent from
    closed_at = Column(DateTime, nullable=True)
    # 'baseline' | 'filtered' | 'new' | 'known' | 'below_bar' | 'matched' | 'alerted' | 'error'
    status = Column(String(20), nullable=False)
    filter_reason = Column(String(100), nullable=True)
    match_score = Column(Float, nullable=True)  # 0-100, copied at match time for the alert
    match_attempts = Column(Integer, default=0, nullable=False)  # failed matching attempts

    target_company = relationship("TargetCompany", back_populates="postings")
    job_posting = relationship("JobPosting")

    def __repr__(self):
        return f"<TargetPosting(id={self.id}, title='{self.title}', status='{self.status}')>"
