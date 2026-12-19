"""Target companies watch: read each target's careers board, match new Product roles, alert.

One check run:
1. Reads every enabled target's board (or, for "brightdata" targets, a
   company-filtered LinkedIn search, once a day).
2. Records each posting as a TargetPosting. A company's first check records
   what is already open as "baseline" without matching it; only postings
   published on or after `target_companies.start_date` go further.
3. New postings that are Product roles in Canada or remote get imported,
   matched with the rubric and saved like any other match.
4. Postings missing from two reads in a row are marked closed.
5. Roles scoring at least `target_companies.alert_min_score` go out in one
   Telegram message, separate from the scheduled-run alerts.

TargetPosting.status: baseline | filtered | new (waiting to be matched,
retried next check) | known (already matched before, e.g. found on LinkedIn) |
below_bar | matched (waiting to be alerted) | alerted | error (matching kept
failing for this posting).
"""

import asyncio
import hashlib
import html
import logging
import threading
from dataclasses import dataclass, field
from datetime import datetime, time, timezone
from typing import Any, Callable, Dict, List, Optional

from sqlalchemy.orm import Session

from src.database.models import JobPosting, MatchResult, Resume, TargetCompany, TargetPosting
from src.importers.job_import import dedup_key, import_normalized_jobs
from src.targets.boards import BOARD_SOURCES, BoardFetchError, BoardPosting, fetch_description, list_board
from src.notifications.telegram_sender import TELEGRAM_MAX_MESSAGE_CHARS
from src.targets.filters import is_product_role, is_wanted_location

logger = logging.getLogger(__name__)

DEFAULT_START_DATE = "2026-12-18"
DEFAULT_ALERT_MIN_SCORE = 50.0
# Reads a posting must be missing from before it counts as closed: one missed
# read can be a board hiccup or a posting briefly unlisted while edited.
MISSES_BEFORE_CLOSED = 2
# Consecutive failed reads before a "couldn't read the board" warning goes out.
FAILURES_BEFORE_WARNING = 3
# Failed matching attempts (one per check) before a posting is given up on, so
# one posting Gemini can't score doesn't get re-billed every 4 hours forever.
# Six checks is about a day: longer than a typical Gemini outage.
MAX_MATCH_ATTEMPTS = 6
# Warnings shown in one alert before the rest are summarised
MAX_ALERT_WARNINGS = 3
# Sources whose listing carries the description; there's no detail call to
# fetch it again on a later check
LISTING_ONLY_SOURCES = ("ashby", "brightdata")
MAX_ALERT_ROWS = 20
BRIGHTDATA_KEYWORD = "Product Manager"
BRIGHTDATA_LOCATION = "Canada"
BRIGHTDATA_MAX_RESULTS = 25

_run_lock = threading.Lock()


@dataclass
class CheckResult:
    target_id: int
    name: str
    ok: bool = True
    skipped: bool = False
    error: Optional[str] = None
    seen: int = 0
    baseline: int = 0
    filtered: int = 0
    new: int = 0
    closed: int = 0
    reopened: int = 0


@dataclass
class WatchRun:
    checks: List[CheckResult] = field(default_factory=list)
    matched: int = 0
    alert_ids: List[int] = field(default_factory=list)  # TargetPosting ids to alert on
    warnings: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    # target id → external id → posting as read this run (the listing may carry descriptions)
    postings: Dict[int, Dict[str, BoardPosting]] = field(default_factory=dict)


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _naive_utc(dt: Optional[datetime]) -> Optional[datetime]:
    """Naive UTC, which is how the database stores datetimes. Aware values (Bright
    Data's fallback posting date) can't be compared with naive ones."""
    if dt is not None and dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def first_check_cutoff(target: TargetCompany, start_date: datetime) -> datetime:
    """Postings the board dates before this are recorded silently on a target's first check.

    The later of the feature's start date and the day watching (re)started, so a
    company added or resumed later doesn't alert on everything since the start date.
    """
    watch_from = _naive_utc(target.watch_from or target.created_at)
    if watch_from is None:
        return start_date
    return max(start_date, datetime.combine(watch_from.date(), time.min))


def get_start_date(config: Any) -> datetime:
    raw = str(config.get("target_companies.start_date", DEFAULT_START_DATE) or DEFAULT_START_DATE)
    try:
        return datetime.fromisoformat(raw.strip())
    except ValueError:
        logger.warning("Invalid target_companies.start_date %r; using %s", raw, DEFAULT_START_DATE)
        return datetime.fromisoformat(DEFAULT_START_DATE)


def get_alert_min_score(config: Any) -> float:
    try:
        return float(config.get("target_companies.alert_min_score", DEFAULT_ALERT_MIN_SCORE))
    except (TypeError, ValueError):
        return DEFAULT_ALERT_MIN_SCORE


def company_name(target: TargetCompany) -> str:
    """The company name stored on imported jobs: LinkedIn's spelling, so duplicates line up."""
    return (target.linkedin_name or target.name).strip()


# ---------------------------------------------------------------------------
# Fetching
# ---------------------------------------------------------------------------

def _fetch_brightdata(target: TargetCompany) -> List[BoardPosting]:
    """Product roles at this company in Canada from a company-filtered LinkedIn search."""
    from src.importers.provider_factory import get_job_provider

    provider = get_job_provider()
    raw = asyncio.run(provider.search_jobs_async(
        keywords=BRIGHTDATA_KEYWORD, location=BRIGHTDATA_LOCATION, company_name=target.board,
        max_results=BRIGHTDATA_MAX_RESULTS, posted_when="Past week", split_calls=False,
    ))
    wanted = company_name(target).lower()
    postings = []
    for job in raw or []:
        norm = provider.normalize_job(job)
        # The company filter is a LinkedIn search, not an exact match
        if (norm.get("company") or "").strip().lower() != wanted or not norm.get("title"):
            continue
        # LinkedIn's job id, else a short hash: a URL can exceed the 200-char column
        external_id = str(job.get("job_posting_id") or "").strip()[:200] or "h-" + hashlib.sha1(
            (norm.get("url") or norm["title"]).encode()).hexdigest()[:20]
        postings.append(BoardPosting(
            external_id=external_id,
            title=norm["title"].strip(),
            location=norm.get("location") or "",
            url=norm.get("url") or "",
            published_at=_naive_utc(norm.get("posting_date")),
            description=norm.get("description") or None,
        ))
    return postings


def fetch_postings(target: TargetCompany) -> List[BoardPosting]:
    if target.source == "brightdata":
        return _fetch_brightdata(target)
    if target.source not in BOARD_SOURCES:
        raise BoardFetchError(f"unknown source {target.source!r}")
    return list_board(target.source, target.board)


# ---------------------------------------------------------------------------
# One company
# ---------------------------------------------------------------------------

def _record_failure(db: Session, target: TargetCompany, error: str, result: CheckResult,
                    run: WatchRun) -> CheckResult:
    target.last_checked_at = _now()
    target.last_status = "error"
    target.last_error = error[:1000]
    target.consecutive_failures = (target.consecutive_failures or 0) + 1
    db.commit()
    result.ok, result.error = False, error
    logger.warning("Target %s: board read failed (%d in a row): %s",
                   target.name, target.consecutive_failures, error)
    if target.consecutive_failures == FAILURES_BEFORE_WARNING:
        run.warnings.append(
            f"Couldn't read {target.name}'s board {FAILURES_BEFORE_WARNING} checks in a row: {error[:200]}"
        )
    return result


def check_target(db: Session, target: TargetCompany, run: WatchRun, start_date: datetime,
                 fetch: Callable[[TargetCompany], List[BoardPosting]] = fetch_postings) -> CheckResult:
    """Read one target's board and update its TargetPostings. Matching happens afterwards."""
    result = CheckResult(target_id=target.id, name=target.name)
    try:
        postings = fetch(target)
    except Exception as e:
        return _record_failure(db, target, str(e) or type(e).__name__, result, run)

    # A board doesn't go from N jobs to none: treat it as a failed read. A week's
    # LinkedIn search for one company often does come back empty, though.
    if not postings and (target.last_job_count or 0) > 0 and target.source != "brightdata":
        return _record_failure(
            db, target, f"board returned 0 jobs (had {target.last_job_count})", result, run)

    now = _now()
    first_check = target.baselined_at is None
    cutoff = first_check_cutoff(target, start_date)
    existing = {tp.external_id: tp for tp in target.postings}
    seen_ids = set()

    for p in postings:
        if p.external_id in seen_ids:
            continue
        seen_ids.add(p.external_id)
        tp = existing.get(p.external_id)
        if tp is not None:
            tp.last_seen_at = now
            tp.missing_count = 0
            tp.title, tp.url = p.title[:255], (p.url or tp.url)[:500]
            if tp.closed_at is not None:
                tp.closed_at = None
                result.reopened += 1
            continue

        published = _naive_utc(p.published_at)
        tp = TargetPosting(
            target_company_id=target.id, external_id=p.external_id[:200], title=p.title[:255],
            location=(p.location or "")[:255], url=(p.url or "")[:500], published_at=published,
            first_seen_at=now, last_seen_at=now, missing_count=0, match_attempts=0,
        )
        if first_check and not (published and published >= cutoff):
            tp.status = "baseline"
            result.baseline += 1
        else:
            keep, reason = is_product_role(p.title)
            if keep:
                keep, reason = is_wanted_location(p.location)
            tp.status = "new" if keep else "filtered"
            tp.filter_reason = reason
            if keep:
                result.new += 1
            else:
                result.filtered += 1
        db.add(tp)
        target.postings.append(tp)

    # A LinkedIn search returning fewer results doesn't mean a role closed
    if target.source != "brightdata":
        for tp in existing.values():
            if tp.external_id in seen_ids or tp.closed_at is not None:
                continue
            tp.missing_count = (tp.missing_count or 0) + 1
            if tp.missing_count >= MISSES_BEFORE_CLOSED:
                tp.closed_at = now
                result.closed += 1

    target.baselined_at = target.baselined_at or now
    target.last_checked_at = now
    target.last_status = "success"
    target.last_error = None
    target.consecutive_failures = 0
    target.last_job_count = len(seen_ids)
    result.seen = len(seen_ids)
    db.commit()
    run.postings[target.id] = {p.external_id: p for p in postings}
    return result


# ---------------------------------------------------------------------------
# Matching
# ---------------------------------------------------------------------------

def _normalized_job(target: TargetCompany, tp: TargetPosting, description: str) -> Dict[str, Any]:
    from src.matching.skill_extractor import extract_domain_requirements, extract_salary_from_description

    job = {
        "title": tp.title,
        "company": company_name(target),
        "location": tp.location or "",
        "description": description,
        "url": tp.url or "",
        # When we first saw it open: the board's own date can be months old after
        # an edit or repost, and matching only considers recent postings.
        "posting_date": tp.first_seen_at,
        "source": f"{target.source}:{target.board}"[:100],
        "required_skills": [],
    }
    salary = extract_salary_from_description(description) if description else None
    if salary:
        job["salary"] = salary
    domains = extract_domain_requirements(description) if description else {}
    if domains.get("required"):
        job["required_domains"] = domains["required"]
    return job


def match_new_postings(db: Session, run: WatchRun, matcher: Any, resume: Any, alert_min_score: float,
                       describe: Callable = fetch_description,
                       import_jobs: Callable = import_normalized_jobs) -> None:
    """Import, match and save every TargetPosting waiting in status "new"."""
    pending = (
        db.query(TargetPosting).join(TargetCompany)
        .filter(TargetPosting.status == "new", TargetPosting.closed_at.is_(None),
                TargetCompany.enabled.is_(True))
        .all()
    )
    if not pending:
        return

    jobs, owners = [], []
    for tp in pending:
        target = tp.target_company
        posting = run.postings.get(target.id, {}).get(tp.external_id)
        if posting is None:
            if target.source in LISTING_ONLY_SOURCES:
                continue  # its description came with a listing this run didn't read; wait for one
            posting = BoardPosting(tp.external_id, tp.title, tp.location or "", tp.url or "", tp.published_at)
        try:
            description = describe(target.source, target.board, posting) or ""
        except Exception as e:
            logger.warning("Target %s: couldn't fetch description for %r: %s", target.name, tp.title, e)
            continue  # stays "new"; retried next check
        if posting.url:
            tp.url = posting.url[:500]
        if posting.location:
            tp.location = posting.location[:255]
        jobs.append(_normalized_job(target, tp, description))
        owners.append(tp)
    db.commit()
    if not jobs:
        return

    imported = import_jobs(jobs, track_reposts=False)
    to_match: Dict[int, List[TargetPosting]] = {}
    for tp, job in zip(owners, jobs):
        job_id = imported.job_ids.get(dedup_key(job["title"], job["company"]))
        if job_id is None:
            continue  # failed validation; stays "new"
        tp.job_posting_id = job_id
        to_match.setdefault(job_id, []).append(tp)

    # Jobs that already have a match. If another posting from a target board
    # already scored it, this is the same title opening somewhere else (a new
    # requisition): reuse that score. Otherwise it was found by a LinkedIn search
    # and already shown to the user: link it, don't alert on it again.
    already = {
        jid for (jid,) in db.query(MatchResult.job_id)
        .filter(MatchResult.job_id.in_(list(to_match))).distinct()
    } if to_match else set()
    batch_ids = {tp.id for tps in to_match.values() for tp in tps}
    for jid in already:
        sibling = (
            db.query(TargetPosting)
            .filter(TargetPosting.job_posting_id == jid, TargetPosting.match_score.isnot(None),
                    TargetPosting.status.in_(("matched", "alerted", "below_bar")),
                    ~TargetPosting.id.in_(batch_ids))
            .order_by(TargetPosting.id.desc()).first()
        )
        for tp in to_match.pop(jid):
            if sibling is None:
                tp.status = "known"
            else:
                tp.match_score = sibling.match_score
                tp.status = "matched" if sibling.match_score >= alert_min_score else "below_bar"
    db.commit()
    if not to_match:
        return

    # One job at a time, so a posting Gemini can't score doesn't hold up the rest
    matches: List[Dict[str, Any]] = []
    failures: List[str] = []
    for job in db.query(JobPosting).filter(JobPosting.id.in_(list(to_match))).all():
        try:
            job_matches, _stats = matcher.match_jobs(resume, [job], min_score=0.0)
            matches.extend(job_matches)
        except Exception as e:
            failures.append(f"{job.title}: {e}")
            for tp in to_match[job.id]:
                tp.match_attempts = (tp.match_attempts or 0) + 1
                if tp.match_attempts >= MAX_MATCH_ATTEMPTS:
                    tp.status = "error"
                    tp.filter_reason = f"matching failed {tp.match_attempts} times"
    if failures:
        logger.warning("Target companies: %d posting(s) couldn't be matched, retried next check: %s",
                       len(failures), "; ".join(failures)[:500])
        run.errors.append(f"matching: {len(failures)} posting(s) failed, e.g. {failures[0][:200]}")

    stored = db.query(Resume).first()
    if matches and stored is not None:
        matcher.save_match_results(db_session=db, resume_id=stored.id, match_results=matches)
        from backend.routers.analytics import clear_cache as clear_analytics_cache
        clear_analytics_cache()

    for m in matches:
        score = round((m.get("overall_score") or 0) * 100, 1)
        for tp in to_match.get(m.get("job_id"), []):
            tp.match_score = score
            tp.status = "matched" if score >= alert_min_score else "below_bar"
            run.matched += 1
    db.commit()


# ---------------------------------------------------------------------------
# The whole run
# ---------------------------------------------------------------------------

def _load_matching(db: Session):
    """(matcher, resume) for matching, from the scheduled runs' resume file."""
    from backend.services.matcher_service import get_job_matcher
    from src.resume.match_resume import build_match_resume, scheduled_resume_file

    path = scheduled_resume_file(db)
    if path is None:
        raise RuntimeError("no scheduled resume file to match against")
    resume = build_match_resume(path.read_text(encoding="utf-8"))
    return get_job_matcher(), resume


def check_all_targets(db: Session, include_brightdata: bool = True, config: Any = None,
                      fetch: Callable = fetch_postings, load_matching: Callable = _load_matching,
                      **match_kwargs) -> WatchRun:
    """Check every enabled target, then match what's new. One failing board doesn't stop the rest."""
    if config is None:
        from src.config import get_config
        config = get_config()
    run = WatchRun()
    start_date = get_start_date(config)

    targets = db.query(TargetCompany).filter(TargetCompany.enabled.is_(True)).order_by(TargetCompany.id).all()
    for target in targets:
        if target.source == "brightdata" and not include_brightdata:
            run.checks.append(CheckResult(target_id=target.id, name=target.name, skipped=True))
            continue
        try:
            run.checks.append(check_target(db, target, run, start_date, fetch=fetch))
        except Exception as e:
            # Recorded like a failed read, so it counts towards the warning
            db.rollback()
            logger.error("Target %s: check failed: %s", target.name, e, exc_info=True)
            run.errors.append(f"{target.name}: {e}")
            try:
                run.checks.append(_record_failure(
                    db, target, f"check failed: {e}", CheckResult(target_id=target.id, name=target.name), run))
            except Exception:
                db.rollback()

    has_pending = db.query(TargetPosting.id).filter(TargetPosting.status == "new").first() is not None
    if has_pending:
        try:
            matcher, resume = load_matching(db)
            match_new_postings(db, run, matcher, resume, get_alert_min_score(config), **match_kwargs)
        except Exception as e:
            # Gemini down, no resume file...: postings stay "new" and are retried next check
            db.rollback()
            logger.error("Target companies: matching failed, will retry next check: %s", e, exc_info=True)
            run.errors.append(f"matching: {e}")

    run.alert_ids = [
        tp_id for (tp_id,) in db.query(TargetPosting.id).join(TargetCompany)
        .filter(TargetPosting.status == "matched", TargetCompany.enabled.is_(True))
        .order_by(TargetPosting.match_score.desc(), TargetPosting.id)
    ]
    return run


# ---------------------------------------------------------------------------
# Alert
# ---------------------------------------------------------------------------

def format_target_alert(rows: List[TargetPosting], warnings: List[str]) -> str:
    """The Telegram message, HTML-escaped (an unescaped "&" makes Telegram reject it). Empty when nothing to say.

    One line per job: postings of the same title at one company (Toronto and
    Remote Canada, say) are one JobPosting and one match, so they share a line.
    """
    def clip(text: str, limit: int) -> str:
        return text if len(text) <= limit else text[:limit - 1] + "…"

    shown_warnings = [clip(w, 300) for w in warnings[:MAX_ALERT_WARNINGS]]
    if len(warnings) > MAX_ALERT_WARNINGS:
        shown_warnings.append(f"…and {len(warnings) - MAX_ALERT_WARNINGS} more boards failing (see the Targets page)")
    footer = [f"⚠️ {html.escape(w)}" for w in shown_warnings]

    groups: Dict[Any, List[TargetPosting]] = {}
    for tp in rows:
        groups.setdefault(tp.job_posting_id or ("posting", tp.id), []).append(tp)

    lines: List[str] = []
    if groups:
        noun = "role" if len(groups) == 1 else "roles"
        lines.append(f"🎯 <b>Target companies</b>: {len(groups)} new Product {noun}")
        # Room for the rows: Telegram's limit, less the warnings and a "+N more" line
        budget = TELEGRAM_MAX_MESSAGE_CHARS - 100 - sum(len(f) + 2 for f in footer) - len(lines[0])
        shown = 0
        for i, group in enumerate(list(groups.values())[:MAX_ALERT_ROWS], 1):
            tp = group[0]
            title = html.escape(clip(tp.title or "Unknown", 100))
            company = html.escape(clip(tp.target_company.name if tp.target_company else "Unknown", 60))
            places = list(dict.fromkeys(g.location for g in group if g.location))
            where = f" ({html.escape(clip(' / '.join(places), 80))})" if places else ""
            score = f"{tp.match_score:g}%" if tp.match_score is not None else "?"
            link = f' · <a href="{html.escape(tp.url, quote=True)}">Apply</a>' if tp.url and len(tp.url) <= 400 else ""
            line = f"{i}. {title} @ {company}{where}, {score}{link}"
            if len(line) + 1 > budget:
                break
            budget -= len(line) + 1
            lines.append(line)
            shown += 1
        if len(groups) > shown:
            lines.append(f"+{len(groups) - shown} more in the app")
    for warning in footer:
        if lines:
            lines.append("")
        lines.append(warning)
    return "\n".join(lines)


async def run_target_watch(include_brightdata: bool = True, notify: bool = True) -> Dict[str, Any]:
    """One full check run: read boards, match, alert. Skipped if a run is already going."""
    from src.config import get_config
    from src.database.db import SessionLocal
    from src.notifications.telegram_sender import send_telegram_message, telegram_configured

    if not _run_lock.acquire(blocking=False):
        logger.info("Target companies check already running; skipping this one")
        return {"skipped": True}
    try:
        config = get_config()

        def work() -> WatchRun:
            db = SessionLocal()
            try:
                return check_all_targets(db, include_brightdata=include_brightdata, config=config)
            finally:
                db.close()

        run = await asyncio.to_thread(work)

        sent = False
        db = SessionLocal()
        try:
            rows = []
            if run.alert_ids:
                by_id = {tp.id: tp for tp in db.query(TargetPosting).filter(TargetPosting.id.in_(run.alert_ids))}
                rows = [by_id[i] for i in run.alert_ids if i in by_id]
            text = format_target_alert(rows, run.warnings)
            if text and notify and telegram_configured(config):
                sent = await send_telegram_message(text, config=config, context="target companies alert")
                if sent:
                    for tp in rows:
                        tp.status = "alerted"
                    db.commit()
        finally:
            db.close()

        summary = {
            "checked": sum(1 for c in run.checks if not c.skipped),
            "failed": [c.name for c in run.checks if not c.ok],
            "new": sum(c.new for c in run.checks),
            "closed": sum(c.closed for c in run.checks),
            "matched": run.matched,
            "alerted": len(run.alert_ids) if sent else 0,
            "errors": run.errors,
        }
        logger.info("Target companies check: %s", summary)
        return summary
    finally:
        _run_lock.release()
