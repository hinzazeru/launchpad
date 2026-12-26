"""Matching rubric: fixed categories, anchored points, total computed in code.

See tasks/tasks-matching-rubric.md. The model picks one anchor label per
category (with a line of evidence); it never produces a number. Everything
here is a pure function of those labels, the job's own fields and the user's
preferences (data/match_preferences.json), so weights and gates can be tuned
offline against the user's ratings without another Gemini call.

Two scores, because the user rates two things:
- `role_score`: the role alone, as if its location worked. Judged against the
  role rating. Contract roles are gated here: the user skips them as roles.
- `total`: the role plus location, with the "never US on-site, never outside
  North America" gate. Judged
  against "would apply", and what alerts are driven by.
"""

import json
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Dict, List, Optional, Tuple

PREFERENCES_PATH = Path(__file__).resolve().parent.parent.parent / "data" / "match_preferences.json"

# Points per anchor. The model chooses the label; these numbers are ours.
ROLE_CATEGORIES: Dict[str, Dict[str, int]] = {
    "domain": {"core": 25, "pursue": 20, "neutral": 10, "avoid": 0},
    "level": {"target": 20, "one_off": 8, "poor": 0},
    "requirements": {"met": 20, "one_stretch": 12, "gap": 4, "unmet": 0},
    "pm_type": {"fit": 15, "adjacent": 8, "wrong": 0},
    "company_stage": {"established": 10, "scaleup": 7, "unclear": 7, "startup": 0},
}
# Decided in code from the posting, not by the model.
PAY_POINTS = {"above_floor": 10, "straddles_floor": 7, "not_posted": 6, "below_floor": 0}
LOCATION_POINTS = {"preferred": 10, "acceptable": 6, "other": 2}

# Labels the model must return for these, though they score nothing directly:
# they feed the location and contract gates.
GATE_FIELDS: Dict[str, Tuple[str, ...]] = {
    "work_arrangement": ("remote", "hybrid", "onsite", "unclear"),
    "employment_type": ("permanent", "contract", "unclear"),
}

# A gated job keeps its relative order (so a gated great role still ranks above
# a gated poor one) but can never come near an alert.
GATE_FACTOR = 0.2

def grade_cutoffs(alert: float):
    """Grade cut-offs on `total`, anchored on the alert threshold (0-100).

    strong_apply is exactly what alerts, so a card's grade and the alert agree.
    apply starts 15 below it, which is where the weekly digest starts too: that
    band held 9-10 Apply/Maybe ratings of 14-15 jobs for both models tested
    (tasks/tasks-matching-rubric.md). maybe, 30 below, is still a placeholder.
    """
    return (("strong_apply", alert), ("apply", alert - 15.0), ("maybe", alert - 30.0))


# For gemini-3-flash-preview, alerting at 80 (24 of 30 alerts apply+ on the 120
# ratings). gemini-3.1-flash-lite runs lower and alerts at 75; the engine passes
# grade_cutoffs(configured threshold), so this default only serves direct callers.
GRADES = grade_cutoffs(80.0)


@lru_cache(maxsize=1)
def load_preferences(path: Optional[str] = None) -> Dict:
    return json.loads(Path(path or PREFERENCES_PATH).read_text())


# --- location ------------------------------------------------------------------

_US_STATES = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA", "HI", "ID", "IL", "IN", "IA",
    "KS", "KY", "LA", "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ",
    "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT",
    "VA", "WA", "WV", "WI", "WY", "DC",
}
_US_STATE_NAMES = {
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado", "connecticut",
    "delaware", "florida", "georgia", "hawaii", "idaho", "illinois", "indiana", "iowa",
    "kansas", "kentucky", "louisiana", "maine", "maryland", "massachusetts", "michigan",
    "minnesota", "mississippi", "missouri", "montana", "nebraska", "nevada", "new hampshire",
    "new jersey", "new mexico", "new york", "north carolina", "north dakota", "ohio",
    "oklahoma", "oregon", "pennsylvania", "rhode island", "south carolina", "south dakota",
    "tennessee", "texas", "utah", "vermont", "virginia", "washington", "west virginia",
    "wisconsin", "wyoming",
}
# Metro names LinkedIn uses without a state ("San Francisco Bay Area").
_US_METROS = ("san francisco bay area", "los angeles metropolitan", "new york city metropolitan",
              "greater seattle", "greater boston", "greater chicago", "dallas-fort worth",
              "washington dc-baltimore", "atlanta metropolitan", "denver metropolitan",
              "miami-fort lauderdale", "minneapolis-st. paul", "greater philadelphia",
              "greater houston", "greater phoenix", "austin, texas metropolitan", "greater san diego",
              "portland, oregon metropolitan", "greater detroit", "greater pittsburgh",
              "raleigh-durham", "nashville metropolitan", "charlotte metro", "salt lake city metropolitan",
              "kansas city metropolitan", "greater st. louis", "tampa bay", "greater orlando",
              "columbus, ohio metropolitan", "greater cleveland", "cincinnati metropolitan",
              "indianapolis metropolitan", "sacramento metropolitan", "las vegas metropolitan",
              "baltimore metropolitan", "new york metropolitan")
# And the Canadian ones, which don't say "Canada" either.
_CA_METROS = {"greater toronto": "Ontario", "greater ottawa": "Ontario", "greater montreal": "Quebec",
              "greater quebec": "Quebec", "greater vancouver": "British Columbia",
              "greater victoria": "British Columbia", "greater calgary": "Alberta",
              "greater edmonton": "Alberta", "greater winnipeg": "Manitoba", "greater halifax": "Nova Scotia"}
# Countries outside North America, matched as a whole comma-separated part
# ("Mexico City, Mexico", "Dominican Republic"). Georgia is left out: it's a state too.
_OTHER_COUNTRIES = {
    "mexico", "brazil", "argentina", "colombia", "chile", "peru", "uruguay", "costa rica",
    "guatemala", "dominican republic", "united kingdom", "uk", "england", "scotland", "wales",
    "ireland", "germany", "france", "spain", "portugal", "netherlands", "belgium", "switzerland",
    "austria", "italy", "poland", "sweden", "norway", "denmark", "finland", "czechia",
    "czech republic", "romania", "bulgaria", "hungary", "greece", "serbia", "croatia", "ukraine",
    "estonia", "latvia", "lithuania", "turkey", "türkiye", "israel", "united arab emirates",
    "saudi arabia", "egypt", "nigeria", "kenya", "south africa", "india", "pakistan", "singapore",
    "philippines", "vietnam", "indonesia", "malaysia", "thailand", "japan", "south korea",
    "taiwan", "hong kong", "china", "australia", "new zealand",
}
_CA_PROVINCES = {
    "ontario": "Ontario", "quebec": "Quebec", "québec": "Quebec", "british columbia": "British Columbia",
    "alberta": "Alberta", "manitoba": "Manitoba", "saskatchewan": "Saskatchewan",
    "nova scotia": "Nova Scotia", "new brunswick": "New Brunswick",
    "newfoundland": "Newfoundland and Labrador", "prince edward island": "Prince Edward Island",
}
_CA_ABBR = {"ON": "Ontario", "QC": "Quebec", "BC": "British Columbia", "AB": "Alberta",
            "MB": "Manitoba", "SK": "Saskatchewan", "NS": "Nova Scotia", "NB": "New Brunswick",
            "NL": "Newfoundland and Labrador", "PE": "Prince Edward Island"}


@dataclass
class Place:
    country: Optional[str]  # "US", "Canada", "Other" (outside North America), or None when the string doesn't say
    region: Optional[str] = None  # province, for Canada
    country_only: bool = False  # "United States" / "Canada" with no city: often remote


def parse_location(location: Optional[str]) -> Place:
    """Country (and Canadian province) from a LinkedIn-style location string."""
    text = (location or "").strip()
    low = text.lower()
    if not low:
        return Place(None)
    if "canada" in low:
        region = next((name for key, name in _CA_PROVINCES.items() if key in low), None)
        return Place("Canada", region, country_only=low in ("canada", "remote, canada"))
    for key, name in _CA_PROVINCES.items():
        if key in low:
            return Place("Canada", name)
    for key, name in _CA_METROS.items():
        if key in low:
            return Place("Canada", name)
    if low in ("united states", "usa", "us", "remote, united states") or "united states" in low:
        return Place("US", country_only=low in ("united states", "usa", "us"))
    parts = [p.strip() for p in text.split(",")]
    if len(parts) >= 2:
        tail = parts[-1]
        if tail in _US_STATES:
            return Place("US")
        if tail in _CA_ABBR:
            return Place("Canada", _CA_ABBR[tail])
    if any(p.lower() in _US_STATE_NAMES for p in parts) or any(m in low for m in _US_METROS):
        return Place("US")
    if any(p.lower() in _OTHER_COUNTRIES for p in parts):
        return Place("Other")
    return Place(None)


def location_gate(place: Place, arrangement: str) -> bool:
    """True when the job is excluded: outside North America, or US and not remote.

    Outside North America is gated even when remote: a "Remote, Mexico" role
    hires in Mexico (the user rated both Mexico jobs in the 120 as not OK).
    "Unclear" counts as on-site for a US city (most are) but not for a bare
    "United States", which LinkedIn mostly uses for remote roles.
    """
    if place.country == "Other":
        return True
    if place.country != "US":
        return False
    if arrangement == "remote":
        return False
    if arrangement == "unclear" and place.country_only:
        return False
    return True


def location_anchor(place: Place, arrangement: str, prefs: Dict) -> str:
    loc = prefs.get("location", {})
    if place.country == loc.get("home_country", "Canada"):
        if arrangement == "remote" or place.region in loc.get("preferred_regions", []):
            return "preferred"
        if place.country_only:
            return "preferred"  # "Canada" alone: national or remote
        return "acceptable"
    if place.country == "US" and arrangement == "remote":
        return "acceptable"
    return "other"


# --- pay -------------------------------------------------------------------------

_AMOUNT = re.compile(r"(?P<cur>CA\$|C\$|CAD|US\$|USD|\$)?\s*(?P<num>\d[\d,]*(?:\.\d+)?)\s*(?P<k>[kK])?")


@dataclass
class Pay:
    low: Optional[float]
    high: Optional[float]
    currency: Optional[str]  # "CAD", "USD", or None when the posting doesn't say
    hourly: bool = False


def parse_salary(salary: Optional[str]) -> Optional[Pay]:
    """A posted range like "$120,800-$170,800", "CA$70,000.00/yr - CA$110,000.00/yr", "$105K"."""
    if not salary or re.search(r"[€£¥₹]|\b(EUR|GBP|INR|AUD|JPY)\b", salary):
        return None  # a currency we don't convert: not posted, rather than a guess
    if re.search(r"CA\$|C\$|\bCAD\b", salary, re.I):
        currency = "CAD"
    elif re.search(r"US\$|\bUSD\b", salary, re.I):
        currency = "USD"
    else:
        currency = None
    amounts = []
    any_k = bool(re.search(r"\d\s*[kK]\b", salary))
    for m in _AMOUNT.finditer(salary):
        num = float(m.group("num").replace(",", ""))
        if m.group("k") or (any_k and num < 1000):  # "$120-150K": the K covers both
            num *= 1000
        if num < 10:  # stray digits, not money
            continue
        amounts.append(num)
    if not amounts:
        return None
    hourly = bool(re.search(r"/\s*h(ou)?r|per hour|hourly", salary, re.I)) or max(amounts) < 500
    return Pay(min(amounts), max(amounts), currency, hourly)


def pay_anchor(pay: Optional[Pay], place: Place, prefs: Dict) -> str:
    """Compare a posted range to the floor, in CAD, with `floor_margin` of give.

    A bare "$" takes the currency of the job's country; with no country either,
    it's not guessed and the pay counts as not posted.
    """
    if not pay or pay.high is None:
        return "not_posted"
    p = prefs.get("pay", {})
    currency = pay.currency or {"US": "USD", "Canada": "CAD"}.get(place.country or "")
    if not currency:
        return "not_posted"
    rate = p.get("usd_to_cad", 1.37) if currency == "USD" else 1.0
    yearly = p.get("hours_per_year", 2080) if pay.hourly else 1
    low, high = pay.low * rate * yearly, pay.high * rate * yearly
    floor = p.get("floor_cad", 0)
    # Soft floor: a range ending just under it (Varicent's $164,200 against $165K)
    # is a negotiation, not a no.
    if high < floor * (1 - p.get("floor_margin", 0)):
        return "below_floor"
    if low >= floor:
        return "above_floor"
    return "straddles_floor"


# --- company list ------------------------------------------------------------------

def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9&]+", " ", name.lower()).strip()


def is_core_company(company: Optional[str], prefs: Dict) -> bool:
    """Company on the user's "serves financial firms" list: exact name or its first words."""
    name = _norm(company or "")
    for entry in prefs.get("domains", {}).get("core_companies", []):
        e = _norm(entry)
        if e and (name == e or name.startswith(e + " ")):
            return True
    return False


# --- scoring -----------------------------------------------------------------------

@dataclass
class RubricScore:
    total: float  # 0-100, role plus location, gates applied: what alerts use
    role_score: float  # 0-100, the role alone: what the role rating is judged by
    grade: str
    anchors: Dict[str, str]  # every category's anchor, code-decided ones included
    points: Dict[str, int]
    gates: List[str] = field(default_factory=list)  # "location", "contract"


GRADE_LABELS = {"strong_apply": "Strong apply", "apply": "Apply", "maybe": "Maybe", "skip": "Skip"}

# The model-judged categories, whose evidence explains a match in a sentence.
EVIDENCE_CATEGORIES = ("domain", "level", "pm_type", "requirements")


def rubric_highlights(rubric: Optional[Dict], n: int = 2) -> List[str]:
    """The evidence lines of the `n` best-scoring categories, for an alert.

    Ranked by points as a share of the category's maximum, so a strong domain
    match leads; ties keep EVIDENCE_CATEGORIES order.
    """
    if not rubric:
        return []
    points, evidence = rubric.get("points") or {}, rubric.get("evidence") or {}
    ranked = sorted(
        (c for c in EVIDENCE_CATEGORIES if evidence.get(c)),
        key=lambda c: -points.get(c, 0) / max(ROLE_CATEGORIES[c].values()),
    )
    return [evidence[c] for c in ranked[:n]]


def grade(total: float, cutoffs=GRADES) -> str:
    for label, cut in cutoffs:
        if total >= cut:
            return label
    return "skip"


def score_rubric(
    anchors: Dict[str, str],
    job_location: Optional[str],
    job_salary: Optional[str],
    company: Optional[str],
    prefs: Optional[Dict] = None,
    posted_pay: Optional[Pay] = None,
    weights: Optional[Dict[str, Dict[str, int]]] = None,
    gate_factor: float = GATE_FACTOR,
    cutoffs=GRADES,
) -> RubricScore:
    """Total, role score and grade from the model's anchors plus the job's own fields.

    `anchors` holds a label for each ROLE_CATEGORIES key and each GATE_FIELDS
    key. `posted_pay` is the model's reading of pay from the description, used
    only when the salary field is empty. `weights` overrides ROLE_CATEGORIES
    for offline tuning.
    """
    prefs = prefs if prefs is not None else load_preferences()
    weights = weights or ROLE_CATEGORIES
    place = parse_location(job_location)
    arrangement = anchors.get("work_arrangement", "unclear")

    all_anchors = dict(anchors)
    if all_anchors.get("domain") in ("pursue", "neutral") and is_core_company(company, prefs):
        all_anchors["domain"] = "core"  # the list lifts a domain, never overrides "avoid"
    all_anchors["pay"] = pay_anchor(parse_salary(job_salary) or posted_pay, place, prefs)
    all_anchors["location"] = location_anchor(place, arrangement, prefs)

    points = {c: weights[c][all_anchors[c]] for c in weights}
    points["pay"] = PAY_POINTS[all_anchors["pay"]]
    points["location"] = LOCATION_POINTS[all_anchors["location"]]

    role_max = sum(max(v.values()) for v in weights.values()) + max(PAY_POINTS.values())
    role_points = sum(points[c] for c in weights) + points["pay"]
    role_score = 100.0 * role_points / role_max
    total = 100.0 * (role_points + points["location"]) / (role_max + max(LOCATION_POINTS.values()))

    gates = []
    if anchors.get("employment_type") == "contract" and prefs.get("contract_roles") == "exclude":
        gates.append("contract")
        role_score *= gate_factor
        total *= gate_factor
    if location_gate(place, arrangement):
        gates.append("location")
        total *= gate_factor

    total, role_score = round(total, 1), round(role_score, 1)
    return RubricScore(total=total, role_score=role_score, grade=grade(total, cutoffs),
                       anchors=all_anchors, points=points, gates=gates)
