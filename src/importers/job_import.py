"""Store normalized job dicts as JobPostings: validate, skip duplicates, insert, enrich.

Shared by the Bright Data provider and the target-company watch, so a role
found by both lands as one row (job_postings is unique on title+company,
compared case-insensitively here).
"""

import logging
from dataclasses import dataclass, field
from typing import Dict, List, Tuple

logger = logging.getLogger(__name__)

DedupKey = Tuple[str, str]


@dataclass
class ImportResult:
    imported: int = 0
    # (title, company) lowercased → JobPosting id, for new and already-stored jobs
    job_ids: Dict[DedupKey, int] = field(default_factory=dict)
    new_ids: List[int] = field(default_factory=list)


def dedup_key(title: str, company: str) -> DedupKey:
    return (title.strip().lower(), company.strip().lower())


def import_normalized_jobs(jobs: List[Dict], track_reposts: bool = True) -> ImportResult:
    """Import provider-normalized job dicts (see JobProvider.normalize_job).

    Args:
        jobs: Normalized job dicts.
        track_reposts: When an already-stored job comes in with a newer
            posting_date, mark it a repost. The target watch turns this off: its
            posting_date is when the board was read, not a LinkedIn re-listing.
    """
    from src.database.db import SessionLocal
    from src.database.models import JobPosting
    from src.database.crud import get_existing_jobs_for_repost_check
    from src.importers.validators import normalize_job_data, validate_job_posting

    # Try to initialize Gemini for domain extraction and requirements extraction
    gemini_extractor = None
    requirements_extractor = None
    try:
        from src.integrations.gemini_client import GeminiDomainExtractor, GeminiRequirementsExtractor
        extractor = GeminiDomainExtractor()
        if extractor.is_available():
            gemini_extractor = extractor

        # Also initialize requirements extractor if enabled
        req_extractor = GeminiRequirementsExtractor()
        if req_extractor.is_available():
            requirements_extractor = req_extractor
    except Exception:
        pass  # Gemini not available, will use keyword extraction

    session = SessionLocal()
    result = ImportResult()
    new_job_postings = []  # Track newly created jobs for Gemini extraction
    # Track jobs added in this batch to prevent duplicates
    seen_in_batch = set()

    try:
        # Phase 1: Normalize all jobs and collect dedup keys
        normalized_jobs = []
        for job in jobs:
            normalized_job = normalize_job_data(job)
            key = dedup_key(normalized_job['title'], normalized_job['company'])

            if key in seen_in_batch:
                continue

            is_valid, error = validate_job_posting(normalized_job, check_freshness=False)
            if not is_valid:
                logger.debug(f"Skipping invalid job: {error}")
                continue

            seen_in_batch.add(key)
            normalized_jobs.append((normalized_job, key))

        # Phase 2: Bulk check for existing jobs (1 query instead of N)
        if normalized_jobs:
            all_keys = [dk for _, dk in normalized_jobs]
            existing_jobs = get_existing_jobs_for_repost_check(session, all_keys)
            logger.debug(f"Bulk duplicate check: {len(all_keys)} candidates, {len(existing_jobs)} already exist")
        else:
            existing_jobs = {}

        # Phase 3: Create job objects for new entries; update posting_date for reposts
        repost_count_updated = 0
        for normalized_job, key in normalized_jobs:
            if key in existing_jobs:
                existing_id, existing_date, existing_repost_count = existing_jobs[key]
                result.job_ids[key] = existing_id
                incoming_date = normalized_job.get('posting_date')
                if track_reposts and incoming_date and existing_date and incoming_date > existing_date:
                    existing_obj = session.query(JobPosting).filter(JobPosting.id == existing_id).first()
                    if existing_obj:
                        existing_obj.posting_date = incoming_date
                        existing_obj.is_repost = True
                        existing_obj.repost_count = existing_repost_count + 1
                        repost_count_updated += 1
                        logger.debug(f"Repost detected: {existing_obj.title} @ {existing_obj.company} (repost #{existing_obj.repost_count})")
                continue

            job_posting = JobPosting(
                title=normalized_job['title'],
                company=normalized_job['company'],
                location=normalized_job.get('location', ''),
                description=normalized_job.get('description', ''),
                required_skills=normalized_job.get('required_skills', []),
                experience_required=normalized_job.get('experience_required', 0),
                posting_date=normalized_job.get('posting_date'),
                source=normalized_job.get('source', 'brightdata'),
                url=normalized_job.get('url', ''),
                salary=normalized_job.get('salary'),
                required_domains=normalized_job.get('required_domains'),
                domain_extraction_method='keyword' if normalized_job.get('required_domains') else None,
            )

            new_job_postings.append(job_posting)

        if repost_count_updated:
            session.commit()
            logger.info(f"Updated {repost_count_updated} reposted jobs")

        # Bulk add and commit (with unique constraint fallback)
        if new_job_postings:
            try:
                session.add_all(new_job_postings)
                session.commit()
            except Exception as e:
                session.rollback()
                if 'UNIQUE constraint failed' in str(e) or 'IntegrityError' in type(e).__name__:
                    logger.warning("Bulk insert hit unique constraint, falling back to one-by-one insert")
                    survived = []
                    for job in new_job_postings:
                        try:
                            session.add(job)
                            session.commit()
                            survived.append(job)
                        except Exception:
                            session.rollback()
                            logger.debug(f"Skipping duplicate: {job.title} @ {job.company}")
                    new_job_postings = survived
                else:
                    raise
        else:
            session.commit()

        result.imported = len(new_job_postings)
        for job in new_job_postings:
            result.job_ids[dedup_key(job.title, job.company)] = job.id
            result.new_ids.append(job.id)

        # Run Gemini extraction on newly imported jobs (parallel)
        if new_job_postings and (gemini_extractor or requirements_extractor):
            from src.importers.enrichment import enrich_jobs_parallel
            enriched = enrich_jobs_parallel(
                new_job_postings, gemini_extractor, requirements_extractor, session
            )
            logger.info(f"Enriched {enriched}/{len(new_job_postings)} jobs with Gemini")

        return result

    except Exception as e:
        logger.error(f"Error importing jobs: {e}", exc_info=True)
        session.rollback()
        raise
    finally:
        session.close()
