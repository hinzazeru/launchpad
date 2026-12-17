"""Score the rated calibration jobs with the rubric and compare against the current score.

tasks/tasks-matching-rubric.md, Task B.3. Read-only: writes nothing to any
database. The dataset comes from GET /api/calibration/export, because
production's database is only reachable from inside Railway.

The model's anchors are cached per prompt version, so changing weights, gates
or cut-offs in src/matching/rubric.py re-scores instantly with no Gemini calls.
Only a new RUBRIC_PROMPT_VERSION (or new jobs) triggers calls.

Tuning discipline: pick weights and cut-offs looking at batch 1 only; batch 2
is the held-out check. The report shows both.

Usage (railway run provides ADMIN_TOKEN and GEMINI_API_KEY without printing them)::

    railway run --service launchpad ./venv/bin/python scripts/eval_rubric.py \\
        --fetch https://launchpad-production-1ce9.up.railway.app

    ./venv/bin/python scripts/eval_rubric.py --no-score   # re-report from the cache only

Comparing models (same prompt, same ratings; only the model changes)::

    railway run ... scripts/eval_rubric.py --model gemini-3.1-flash-lite
    railway run ... scripts/eval_rubric.py --tag run2      # the current model again: its noise
    ./venv/bin/python scripts/eval_rubric.py --compare rubric-2,rubric-2#run2,rubric-2@gemini-3.1-flash-lite
"""

import argparse
import json
import os
import sys
import urllib.request
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
# `railway run` injects production's DATABASE_URL. Nothing here needs a database;
# dropping it guarantees nothing can reach production's by accident.
os.environ.pop("DATABASE_URL", None)

DATA_DIR = PROJECT_ROOT / "tasks" / "rubric_eval"  # local only: holds posting text and ratings
CURRENT_THRESHOLD = 85.0
RUBRIC_THRESHOLD = 80.0
DEFAULT_MODEL = "gemini-3-flash-preview"
CALLS_PER_MONTH = 1350  # ~42-80 matches a weekday x 22 weekdays (2026-12-17 estimate)

# USD per 1M tokens (input, output). Output includes thinking tokens. From
# aistudio.google.com/docs/pricing, 2026-12-17; "summary" rows were read from a
# summary of the page, not verbatim. Re-check before relying on them.
MODEL_RATES = {
    "gemini-3-flash-preview": (0.50, 3.00),   # summary
    "gemini-3.1-flash-lite": (0.25, 1.50),
    "gemini-3.5-flash-lite": (0.30, 2.50),
    "gemini-2.5-flash-lite": (0.10, 0.40),    # summary
    "gemini-3.6-flash": (0.75, 3.75),         # $1.50 / $7.50 from 2027-01-01
    "gemini-3.8-flash": (0.75, 3.75),         # $1.50 / $7.50 from 2027-01-01
}

# Which rubric category each rating reason should show up in.
REASON_CATEGORY = {
    "wrong_domain": ("domain", {"avoid", "neutral"}),
    "too_junior": ("level", {"poor", "one_off"}),
    "too_senior": ("level", {"poor", "one_off"}),
    "wrong_pm_type": ("pm_type", {"wrong", "adjacent"}),
    "unmet_requirements": ("requirements", {"unmet", "gap", "one_stretch"}),
    "company": ("company_stage", {"startup", "scaleup"}),
    "pay": ("pay", {"below_floor", "straddles_floor"}),
    "contract": ("employment_type", {"contract"}),
}


def fetch_dataset(base_url: str, path: Path) -> None:
    token = os.environ.get("ADMIN_TOKEN")
    if not token:
        raise SystemExit("ADMIN_TOKEN not set; run under `railway run`")
    req = urllib.request.Request(f"{base_url.rstrip('/')}/api/calibration/export",
                                 headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = json.load(resp)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=1))
    print(f"fetched {len(data['jobs'])} rated jobs -> {path}")


def load_profile(resume_path: Path) -> dict:
    """The same profile production builds (rubric_profile), so the two agree."""
    from src.matching.rubric_prompt import rubric_profile
    from src.resume.parser import ResumeParser
    return rubric_profile(ResumeParser().parse_auto(resume_path.read_text()))


def score_missing(jobs, cache: dict, profile: dict, workers: int, model=None) -> None:
    """Fill `cache` with the model's anchors (and token usage) for every job not in it."""
    import threading
    from src.integrations.gemini_client import get_rate_limiter
    from src.matching.gemini_matcher import GeminiMatcher
    from src.matching.rubric import load_preferences

    todo = [j for j in jobs if str(j["job_id"]) not in cache]
    if not todo:
        return
    matcher = GeminiMatcher()
    if not matcher.is_available():
        raise SystemExit("Gemini not available (GEMINI_API_KEY / GEMINI_ENABLED)")
    if model:
        matcher.rubric_model_name = model
        matcher._rubric_rate_limiter = get_rate_limiter(model)
    prefs = load_preferences()
    print(f"scoring {len(todo)} jobs with {matcher.rubric_model_name} ", end="", flush=True)

    # Token usage per call, read off the response envelope rubric_job discards.
    local = threading.local()
    raw_generate = matcher.client.models.generate_content

    def generate(*args, **kwargs):
        resp = raw_generate(*args, **kwargs)
        meta = getattr(resp, "usage_metadata", None)
        local.usage = {
            "prompt": getattr(meta, "prompt_token_count", 0) or 0,
            "output": getattr(meta, "candidates_token_count", 0) or 0,
            "thinking": getattr(meta, "thoughts_token_count", 0) or 0,
        }
        return resp

    matcher.client.models.generate_content = generate

    def one(job):
        local.usage = None
        result = matcher.rubric_job(profile, job, prefs)
        return job, result, local.usage

    failed = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for fut in as_completed([pool.submit(one, j) for j in todo]):
            job, result, usage = fut.result()
            if result is None:
                failed += 1
                print("x", end="", flush=True)
                continue
            cache[str(job["job_id"])] = {
                "anchors": result.anchors,
                "evidence": result.evidence,
                "posted_pay": asdict(result.posted_pay) if result.posted_pay else None,
                "usage": usage,
            }
            print(".", end="", flush=True)
    print(f"  ({failed} failed; re-run to retry them)")


def rubric_scores(jobs, cache: dict) -> dict:
    from src.matching.rubric import Pay, score_rubric
    out = {}
    for j in jobs:
        hit = cache.get(str(j["job_id"]))
        if not hit:
            continue
        pay = Pay(**hit["posted_pay"]) if hit.get("posted_pay") else None
        out[j["job_id"]] = score_rubric(hit["anchors"], j["location"], j["salary"], j["company"],
                                        posted_pay=pay)
    return out


def alert_cutoff(pairs, beta: float = 0.5) -> float:
    """The cut-off with the best F-beta for apply+ (beta 0.5 weights precision).

    An alert is an interruption, so a wrong one costs more than a missed one:
    Youden's J, used by evaluate(), picks a recall-heavy cut-off that alerts on
    half the sample. Candidates are multiples of 5: the rubric's totals take few
    distinct values, and a cut-off fitted between two of them on 60 jobs is noise.
    """
    from src.matching.calibration import POSITIVE
    positives = sum(1 for _, label in pairs if label in POSITIVE)
    best = (CURRENT_THRESHOLD, -1.0)
    for cut in range(50, 100, 5):
        alerted = [label for s, label in pairs if s >= cut]
        hits = sum(1 for label in alerted if label in POSITIVE)
        if not hits:
            continue
        p, r = hits / len(alerted), hits / positives
        f = (1 + beta ** 2) * p * r / (beta ** 2 * p + r)
        if f > best[1]:
            best = (cut, f)
    return best[0]


def call_cost(usage: dict, model: str):
    """USD for one call; thinking tokens bill at the output rate."""
    rates = MODEL_RATES.get(model)
    if not usage or not rates:
        return None
    return (usage["prompt"] * rates[0] + (usage["output"] + usage["thinking"]) * rates[1]) / 1e6


def cache_key(version: str, model, tag) -> str:
    """'rubric-2' for the default model (the original runs), else 'rubric-2@model', plus '#tag'."""
    key = version if not model or model == DEFAULT_MODEL else f"{version}@{model}"
    return f"{key}#{tag}" if tag else key


def compare(jobs, all_cache: dict, keys) -> None:
    """One row per cache key: quality on the ratings, failures, tokens and cost."""
    from src.matching.calibration import POSITIVE, evaluate, would_apply

    base = all_cache.get(keys[0], {})
    print(f"\n{'run':42} {'n':>4} {'pairwise':>8} {'b2':>6} {'role':>6} | "
          f"{'alerts@80':>9} {'apply+ caught':>13} {'strong missed':>13} | "
          f"{'agree':>5} | {'$/call':>8} {'$/month':>8}")
    for key in keys:
        cache = all_cache.get(key, {})
        scores = rubric_scores(jobs, cache)
        sub = [j for j in jobs if j["job_id"] in scores]
        if not sub:
            print(f"{key:42} no scores")
            continue

        def lab(j):
            return would_apply(j["label"], j["location_fit"])
        pw = evaluate([(scores[j["job_id"]].total, lab(j)) for j in sub], 85)["pairwise_accuracy"]
        b2 = [j for j in sub if j["batch"] == 2]
        pw2 = evaluate([(scores[j["job_id"]].total, lab(j)) for j in b2], 85)["pairwise_accuracy"]
        role = evaluate([(scores[j["job_id"]].role_score, j["label"]) for j in sub], 85)["pairwise_accuracy"]
        alerted = [j for j in sub if scores[j["job_id"]].total >= RUBRIC_THRESHOLD]
        hits = sum(1 for j in alerted if lab(j) in POSITIVE)
        positives = sum(1 for j in sub if lab(j) in POSITIVE)
        strong = [j for j in sub if lab(j) == "strong_apply"]
        missed = sum(1 for j in strong if scores[j["job_id"]].total < RUBRIC_THRESHOLD)
        # Share of model-chosen anchors identical to the first run's, over shared jobs.
        same = total = 0
        for jid, hit in cache.items():
            ref = base.get(jid)
            if ref:
                for c, a in hit["anchors"].items():
                    total += 1
                    same += a == ref["anchors"].get(c)
        model = key.split("@")[1].split("#")[0] if "@" in key else DEFAULT_MODEL
        costs = [c for c in (call_cost(h.get("usage"), model) for h in cache.values()) if c is not None]
        per_call = sum(costs) / len(costs) if costs else None
        money = (f"{per_call:8.5f} {per_call * CALLS_PER_MONTH:8.2f}" if per_call is not None
                 else f"{'-':>8} {'-':>8}")
        print(f"{key:42} {len(sub):4} {pw!s:>8} {pw2!s:>6} {role!s:>6} | "
              f"{hits:>4}/{len(alerted):<4} {hits:>6}/{positives:<6} {missed:>6}/{len(strong):<6} | "
              f"{(same / total if total else 0):5.2f} | {money}")


def report(jobs, scores: dict, cutoff=None) -> None:
    from src.matching.calibration import evaluate, would_apply

    jobs = [j for j in jobs if j["job_id"] in scores]
    batches = {"all": jobs, "batch 1": [j for j in jobs if j["batch"] == 1],
               "batch 2": [j for j in jobs if j["batch"] == 2]}

    # The rubric's alert cut-off is chosen on batch 1 only, then applied everywhere.
    if cutoff is not None:
        cut = cutoff
        print(f"\nrubric alert cut-off (given): {cut}")
    else:
        cut = alert_cutoff([(scores[j["job_id"]].total, would_apply(j["label"], j["location_fit"]))
                            for j in (batches["batch 1"] or jobs)])
        print(f"\nrubric alert cut-off (best F0.5 on batch 1, would-apply): {cut}")

    rows = []
    for name, subset in batches.items():
        if not subset:
            continue
        for view in ("role", "would_apply"):
            def label(j):
                return j["label"] if view == "role" else would_apply(j["label"], j["location_fit"])
            cur = evaluate([(j["score"], label(j)) for j in subset], CURRENT_THRESHOLD)
            rub = evaluate([((scores[j["job_id"]].role_score if view == "role"
                              else scores[j["job_id"]].total), label(j)) for j in subset], cut)
            rows.append((name, view, cur, rub))

    print(f"\n{'set':8} {'view':12} | {'pairwise':>17} | {'alert precision':>23} | {'strong missed':>15}")
    print(f"{'':8} {'':12} | {'current':>8} {'rubric':>8} | {'current':>11} {'rubric':>11} | {'cur':>7} {'rub':>7}")
    for name, view, cur, rub in rows:
        def prec(r):
            return f"{r['alert_precision']}({r['alerted']})" if r["alert_precision"] is not None else "-"
        print(f"{name:8} {view:12} | {cur['pairwise_accuracy']!s:>8} {rub['pairwise_accuracy']!s:>8} | "
              f"{prec(cur):>11} {prec(rub):>11} | {cur['strong_miss_rate']!s:>7} {rub['strong_miss_rate']!s:>7}")

    print("\nrubric total by would-apply label (median):")
    by = defaultdict(list)
    for j in jobs:
        by[would_apply(j["label"], j["location_fit"])].append(scores[j["job_id"]].total)
    for lab in ("strong_apply", "apply", "maybe", "skip"):
        v = sorted(by[lab])
        if v:
            print(f"  {lab:12} n={len(v):3} median {v[len(v) // 2]:5.1f}  range {v[0]:.1f}-{v[-1]:.1f}")

    print("\nper-category check: jobs the user tagged with a reason, and how the rubric saw them")
    for reason, (category, expected) in REASON_CATEGORY.items():
        tagged = [j for j in jobs if reason in (j.get("reasons") or [])]
        if not tagged:
            continue
        seen = Counter(scores[j["job_id"]].anchors.get(category) for j in tagged)
        agree = sum(n for a, n in seen.items() if a in expected)
        print(f"  {reason:20} n={len(tagged):2}  {category:15} agrees {agree}/{len(tagged)}  {dict(seen)}")

    print("\nlocation gate vs the user's location answer:")
    grid = Counter((j["location_fit"] or "unanswered", "gated" if "location" in scores[j["job_id"]].gates
                    else "open") for j in jobs)
    for fit in ("ok", "not_ok", "unanswered"):
        print(f"  {fit:10} gated {grid[(fit, 'gated')]:3}  open {grid[(fit, 'open')]:3}")
    misses = [j for j in jobs if j["location_fit"] == "ok" and "location" in scores[j["job_id"]].gates]
    leaks = [j for j in jobs if j["location_fit"] == "not_ok" and "location" not in scores[j["job_id"]].gates]
    for title, group in (("gated but rated OK", misses), ("rated not OK but open", leaks)):
        for j in group[:12]:
            s = scores[j["job_id"]]
            print(f"    {title}: {j['title'][:40]} | {j['location']} | {s.anchors.get('work_arrangement')}")


def main() -> int:
    from src.matching.rubric_prompt import RUBRIC_PROMPT_VERSION

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--fetch", metavar="BASE_URL", help="download the dataset from the app first")
    ap.add_argument("--dataset", default=str(DATA_DIR / "dataset.json"))
    ap.add_argument("--cache", default=str(DATA_DIR / "anchors.json"))
    ap.add_argument("--resume", default="data/resumes/resume_2026.json")
    ap.add_argument("--limit", type=int, help="score only the first N jobs (a cheap trial)")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--cutoff", type=float, help="rubric alert cut-off (default: tuned on batch 1)")
    ap.add_argument("--model", help=f"score with this model instead of {DEFAULT_MODEL}")
    ap.add_argument("--tag", help="a separate cache slot, e.g. to re-run the same model for noise")
    ap.add_argument("--compare", help="comma-separated cache keys to compare; no Gemini calls")
    ap.add_argument("--no-score", action="store_true", help="report from the cache, no Gemini calls")
    args = ap.parse_args()

    dataset = Path(args.dataset)
    if args.fetch:
        fetch_dataset(args.fetch, dataset)
    jobs = json.loads(dataset.read_text())["jobs"]
    if args.limit:
        jobs = jobs[: args.limit]

    cache_path = Path(args.cache)
    all_cache = json.loads(cache_path.read_text()) if cache_path.exists() else {}
    if args.compare:
        compare(jobs, all_cache, [k.strip() for k in args.compare.split(",") if k.strip()])
        return 0
    # The model a plain run would use: --model, else the configured rubric model
    # (MATCHING_RUBRIC_MODEL under `railway run`), else the matching model.
    from src.config import get_config
    config = get_config()
    model = (args.model or config.get("matching.rubric.model")
             or config.get("gemini.matcher.model", DEFAULT_MODEL))
    key = cache_key(RUBRIC_PROMPT_VERSION, model, args.tag)
    cache = all_cache.setdefault(key, {})
    if not args.no_score:
        try:
            score_missing(jobs, cache, load_profile(PROJECT_ROOT / args.resume), args.workers,
                          model)
        finally:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(json.dumps(all_cache, indent=1))

    scores = rubric_scores(jobs, cache)
    print(f"{key}: {len(scores)} of {len(jobs)} jobs scored")
    if scores:
        report(jobs, scores, args.cutoff)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
