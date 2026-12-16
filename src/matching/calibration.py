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

from src.database.models import (
    MATCH_REASONS, CalibrationRepeat, CalibrationSample, JobPosting, MatchResult,
)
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
    """Delete the sample and its repeats (not the ratings). Returns sample rows removed."""
    db.query(CalibrationRepeat).delete()
    removed = db.query(CalibrationSample).delete()
    db.commit()
    return removed


# Picked in this order so a few repeats still span the scale: extremes first.
_REPEAT_ORDER = ("strong_apply", "skip", "apply", "maybe")


def add_repeats(db, n: int = 6, seed: Optional[int] = None) -> int:
    """Re-show `n` jobs rated in earlier batches, among the latest batch's unrated jobs.

    Picked across labels (round robin) so agreement is measured over the whole
    scale, not just the easy skips. Inserted at random places after the first
    unrated job, so they aren't recognisable by position. Returns the number
    added: fewer than `n` when too few earlier jobs are rated. Raises
    ValueError when there's no later batch, or it already has repeats.
    """
    from src.database.models import MatchLabel

    latest = db.query(func.max(CalibrationSample.batch)).scalar()
    if not latest or latest < 2:
        raise ValueError("Repeats go in a later batch; extend the sample first")
    if db.query(CalibrationRepeat).filter(CalibrationRepeat.batch == latest).count():
        raise ValueError(f"Batch {latest} already has repeats")

    rng = random.Random(seed)
    already = {r.job_id for r in db.query(CalibrationRepeat.job_id)}
    by_label: Dict[str, List[int]] = {l: [] for l in _REPEAT_ORDER}
    rated = (
        db.query(CalibrationSample.job_id, MatchLabel.label)
        .join(MatchLabel, MatchLabel.job_id == CalibrationSample.job_id)
        .filter(CalibrationSample.batch < latest)
        .order_by(CalibrationSample.position)
    )
    for job_id, label in rated:
        if job_id not in already and label in by_label:
            by_label[label].append(job_id)
    for jobs in by_label.values():
        rng.shuffle(jobs)
    picks: List[int] = []
    while len(picks) < n and any(by_label.values()):
        for label in _REPEAT_ORDER:
            if by_label[label] and len(picks) < n:
                picks.append(by_label[label].pop())

    rows = (db.query(CalibrationSample).filter(CalibrationSample.batch == latest)
            .order_by(CalibrationSample.position).all())
    labelled = {j for (j,) in db.query(MatchLabel.job_id)
                .filter(MatchLabel.job_id.in_([r.job_id for r in rows]))}
    first_open = next((i for i, r in enumerate(rows) if r.job_id not in labelled), len(rows))
    tail: list = rows[first_open:]
    for job_id in picks:
        repeat = CalibrationRepeat(job_id=job_id, batch=latest, position=0)
        db.add(repeat)
        tail.insert(rng.randint(0, len(tail)), repeat)
    base = rows[0].position if rows else 0
    for i, row in enumerate(rows[:first_open] + tail):
        row.position = base + i
    db.commit()
    logger.info(f"Calibration batch {latest}: {len(picks)} repeats added")
    return len(picks)


def consistency(pairs: List[Tuple[str, str, Optional[str], Optional[str]]]) -> Dict:
    """Agreement between a first rating and its repeat.

    `pairs` is (first label, repeat label, first location, repeat location).
    The share rated identically is the ceiling for any scorer; within one
    level shows whether disagreements are near-misses or reversals.
    """
    pairs = [p for p in pairs if p[0] in LABEL_RANK and p[1] in LABEL_RANK]
    located = [(a, b) for *_, a, b in pairs if a and b]
    n = len(pairs)
    return {
        "n": n,
        "same_label": round(sum(a == b for a, b, *_ in pairs) / n, 3) if n else None,
        "within_one": round(sum(abs(LABEL_RANK[a] - LABEL_RANK[b]) <= 1
                                for a, b, *_ in pairs) / n, 3) if n else None,
        "same_location": round(sum(a == b for a, b in located) / len(located), 3) if located else None,
    }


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
    labelled = (
        samples.with_entities(CalibrationSample.score_at_selection, MatchLabel.label,
                              MatchLabel.location_fit, MatchLabel.reasons)
        .join(MatchLabel, MatchLabel.job_id == CalibrationSample.job_id)
        .all()
    )
    rows = [(s, label, loc) for s, label, loc, _ in labelled]
    # How often each reason was given, per role label.
    reasons = {r: {} for r in MATCH_REASONS}
    for _, label, _, given in labelled:
        for r in given or []:
            if r in reasons:
                reasons[r][label] = reasons[r].get(label, 0) + 1

    repeats = db.query(CalibrationRepeat.label, CalibrationRepeat.location_fit,
                       MatchLabel.label, MatchLabel.location_fit) \
        .join(MatchLabel, MatchLabel.job_id == CalibrationRepeat.job_id) \
        .filter(CalibrationRepeat.label.isnot(None))
    if batch is not None:
        repeats = repeats.filter(CalibrationRepeat.batch == batch)

    threshold = get_high_match_threshold() * 100
    return {
        "reasons": {r: counts for r, counts in reasons.items() if counts},
        "consistency": consistency([(first, again, first_loc, again_loc)
                                    for again, again_loc, first, first_loc in repeats]),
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
