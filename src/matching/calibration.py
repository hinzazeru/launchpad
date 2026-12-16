"""Calibration sample for the matching rubric (tasks/tasks-matching-rubric.md, Phase A).

The user rates a fixed sample of matched jobs; those ratings are the ground truth
the current scorer, and later the rubric, are measured against. The sample is
stratified by score band on purpose: rating only top-scored jobs would show
whether the top is any good, but not whether the score *discriminates*, which
is the question.
"""

import logging
import random
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

from sqlalchemy import func

from src.database.models import CalibrationSample, JobPosting, MatchResult
from src.matching.role_profiles import get_profile, title_matches
from src.matching.thresholds import get_high_match_threshold

logger = logging.getLogger(__name__)

STRATA = ("high", "mid", "low")
MID_FLOOR = 70.0  # the August harness found over half the corpus at 70+


def stratum_for(score: float, high_threshold: float) -> str:
    """Score band, on the 0-100 scale MatchResult.match_score uses."""
    if score >= high_threshold:
        return "high"
    if score >= MID_FLOOR:
        return "mid"
    return "low"


def _latest_matches(db, since: datetime) -> List[Tuple[JobPosting, float]]:
    """(job, score) for each job's most recent MatchResult generated since `since`.

    A job re-matched several times has several rows; only the newest reflects
    what the user would see today.
    """
    newest = (
        db.query(MatchResult.job_id, func.max(MatchResult.id).label("match_id"))
        .filter(MatchResult.generated_date >= since)
        .group_by(MatchResult.job_id)
        .subquery()
    )
    rows = (
        db.query(JobPosting, MatchResult.match_score)
        .join(newest, newest.c.job_id == JobPosting.id)
        .join(MatchResult, MatchResult.id == newest.c.match_id)
        .all()
    )
    return [(job, float(score)) for job, score in rows if score is not None]


def draw_sample(
    db,
    size: int = 60,
    days: int = 180,
    seed: Optional[int] = None,
    now: Optional[datetime] = None,
    extend: bool = False,
) -> Dict[str, int]:
    """Draw and persist a stratified sample; returns jobs drawn per stratum.

    An equal share per stratum, filled from the others when a band runs short.
    Only PM titles (the PM profile's title filter) and one job per company,
    so a single prolific employer can't dominate the ratings. Raises
    ValueError if a sample already exists: redrawing would silently orphan
    ratings already given, so it has to be an explicit reset.

    `extend=True` adds a new batch to an existing sample instead, skipping
    every company already in it, so the batches are independent and one can
    serve as a held-out check on a rubric tuned on the other.
    """
    existing = db.query(CalibrationSample).all()
    if existing and not extend:
        raise ValueError("A calibration sample already exists; reset it first")
    batch = max((s.batch or 1 for s in existing), default=0) + 1
    first_position = max((s.position for s in existing), default=-1) + 1

    now = now or datetime.now(timezone.utc)
    high_threshold = get_high_match_threshold() * 100
    pm = get_profile("product_manager")
    rng = random.Random(seed)

    chosen: List[Tuple[JobPosting, float, str]] = []
    used_companies = {s.job_posting.company.strip().lower() for s in existing}

    pools: Dict[str, List[Tuple[JobPosting, float]]] = {s: [] for s in STRATA}
    seen_titles = set()
    for job, score in _latest_matches(db, (now - timedelta(days=days)).replace(tzinfo=None)):
        key = (job.title.strip().lower(), job.company.strip().lower())
        if (key in seen_titles or job.company.strip().lower() in used_companies
                or not title_matches(job.title, pm)):
            continue
        seen_titles.add(key)
        pools[stratum_for(score, high_threshold)].append((job, score))
    for pool in pools.values():
        rng.shuffle(pool)

    def take(stratum: str, n: int) -> int:
        taken = 0
        for job, score in pools[stratum]:
            if taken >= n:
                break
            company = job.company.strip().lower()
            if company in used_companies:
                continue
            used_companies.add(company)
            chosen.append((job, score, stratum))
            taken += 1
        pools[stratum] = [(j, s) for j, s in pools[stratum]
                          if j.company.strip().lower() not in used_companies]
        return taken

    per_stratum = size // len(STRATA)
    shortfall = 0
    for stratum in STRATA:
        shortfall += per_stratum - take(stratum, per_stratum)
    # Top up from whichever bands still have jobs (any rounding remainder too).
    shortfall += size - per_stratum * len(STRATA)
    for stratum in STRATA:
        if shortfall <= 0:
            break
        shortfall -= take(stratum, shortfall)

    # Presentation order is shuffled across bands so the user can't infer a
    # job's score from where it sits in the queue.
    rng.shuffle(chosen)
    for position, (job, score, stratum) in enumerate(chosen, start=first_position):
        db.add(CalibrationSample(job_id=job.id, stratum=stratum, batch=batch,
                                 score_at_selection=score, position=position))
    db.commit()

    counts = {s: sum(1 for _, _, st in chosen if st == s) for s in STRATA}
    logger.info(f"Calibration batch {batch} drawn: {counts} from the last {days} days")
    return counts


def reset_sample(db) -> int:
    """Delete the sample (not the ratings). Returns rows removed."""
    removed = db.query(CalibrationSample).delete()
    db.commit()
    return removed


# Ordinal value of each label, for "is a better-rated job scored higher?".
LABEL_RANK = {"skip": 0, "maybe": 1, "apply": 2, "strong_apply": 3}
POSITIVE = {"apply", "strong_apply"}  # what a high-match alert should surface


def evaluate(pairs: List[Tuple[float, str]], high_threshold: float) -> Dict:
    """Measure a scorer against the user's labels.

    `pairs` is (score 0-100, label). Pure function, so the same metrics can be
    run on the current scorer now and on rubric scores in Phase B.

    - pairwise_accuracy: over every pair with different labels, how often the
      better-rated job scored higher (ties count half). 0.5 is chance.
    - alert_precision: of jobs at or above the alert threshold, the share the
      user rated apply or strong apply.
    - strong_miss_rate: of strong-apply jobs, the share below the threshold,
      i.e. never alerted.
    - best_threshold: the cut-off that best separates apply+ from the rest
      (Youden's J). Far from the current threshold with good pairwise accuracy
      means the ordering is fine and only the cut-off is wrong.
    """
    pairs = [(float(s), l) for s, l in pairs if l in LABEL_RANK and s is not None]
    by_label = {l: sorted(s for s, lab in pairs if lab == l) for l in LABEL_RANK}

    concordant = comparable = 0.0
    for i, (si, li) in enumerate(pairs):
        for sj, lj in pairs[i + 1:]:
            if LABEL_RANK[li] == LABEL_RANK[lj]:
                continue
            comparable += 1
            hi, lo = (si, sj) if LABEL_RANK[li] > LABEL_RANK[lj] else (sj, si)
            concordant += 1.0 if hi > lo else 0.5 if hi == lo else 0.0

    alerted = [l for s, l in pairs if s >= high_threshold]
    strong = by_label["strong_apply"]

    positives = [s for s, l in pairs if l in POSITIVE]
    negatives = [s for s, l in pairs if l not in POSITIVE]
    best = None
    if positives and negatives:
        for t in sorted({s for s, _ in pairs}):
            tpr = sum(s >= t for s in positives) / len(positives)
            fpr = sum(s >= t for s in negatives) / len(negatives)
            if best is None or tpr - fpr > best[1]:
                best = (t, tpr - fpr)

    def stats(scores):
        if not scores:
            return {"n": 0}
        return {"n": len(scores), "min": scores[0], "median": scores[len(scores) // 2],
                "max": scores[-1]}

    return {
        "rated": len(pairs),
        "high_threshold": high_threshold,
        "pairwise_accuracy": round(concordant / comparable, 3) if comparable else None,
        "alert_precision": round(sum(l in POSITIVE for l in alerted) / len(alerted), 3) if alerted else None,
        "alerted": len(alerted),
        "strong_miss_rate": round(sum(s < high_threshold for s in strong) / len(strong), 3) if strong else None,
        "best_threshold": best[0] if best else None,
        "best_threshold_j": round(best[1], 3) if best else None,
        "scores_by_label": {l: stats(s) for l, s in by_label.items()},
    }


def would_apply(label: str, location_fit: Optional[str]) -> str:
    """The decision an alert should predict: the role rating, unless the
    location rules it out. An unanswered location is taken as OK."""
    return "skip" if location_fit == "not_ok" else label


def sample_report(db, batch: Optional[int] = None) -> Dict:
    """evaluate() over the sample, using each job's score when it was drawn.

    `batch` limits it to one draw; by default every batch counts.

    Two views, because the score is used for two things:
    - `role`: the score against the role rating alone. What the rubric's model
      categories (domain, level, requirements, PM type) are judged by; location
      is handled separately, in code.
    - `would_apply`: against the derived decision (role, unless the location
      rules it out). What alerts are judged by, since an alert for a role the
      user can't take is a wrong alert whatever the reason.
    """
    from src.database.models import MatchLabel

    samples = db.query(CalibrationSample)
    if batch is not None:
        samples = samples.filter(CalibrationSample.batch == batch)
    batches = dict(
        db.query(CalibrationSample.batch, func.count(CalibrationSample.id))
        .group_by(CalibrationSample.batch).all()
    )
    rows = (
        samples.with_entities(CalibrationSample.score_at_selection, MatchLabel.label,
                              MatchLabel.location_fit)
        .join(MatchLabel, MatchLabel.job_id == CalibrationSample.job_id)
        .all()
    )
    threshold = get_high_match_threshold() * 100
    return {
        "batch": batch,
        "batches": batches,
        "sample_size": samples.count(),
        "location": {
            "ok": sum(1 for *_, loc in rows if loc == "ok"),
            "not_ok": sum(1 for *_, loc in rows if loc == "not_ok"),
            "unanswered": sum(1 for *_, loc in rows if loc is None),
        },
        "role": evaluate([(s, label) for s, label, _ in rows], threshold),
        "would_apply": evaluate([(s, would_apply(label, loc)) for s, label, loc in rows], threshold),
    }
