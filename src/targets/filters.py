"""Title and location filters for target-company postings.

Both run before any Gemini call. Careers boards list every job at a company
(Stripe's has 742), so these decide which few are worth matching. Each returns
(keep, reason); the reason is stored on TargetPosting.filter_reason.
"""

import re
from typing import Optional, Tuple

from src.matching.rubric import parse_location, _CA_ABBR, _CA_PROVINCES, _US_STATE_NAMES, _US_STATES

# --- title ---------------------------------------------------------------------

# The PM job itself: kept whatever team follows ("Senior Product Manager -
# Product Analytics"). "Product Marketing Manager" doesn't match.
_CORE_PM = re.compile(r"\bproduct\s+(?:manag(?:er|ement)|owner)\b", re.I)
# Other Product roles and product leadership; checked after the adjacent-function test.
_PRODUCT_ROLE = re.compile(
    r"\bproduct\s+(?:lead|director)\b"
    # "Head of Product", "Director, Product", "VP Product", "Chief Product Officer";
    # not "Head of Global Partnerships and Ecosystem Product"
    r"|\b(?:head|director|vp|svp|evp|vice\s+president|chief)(?:\s+of|,)?\s+product\b"
    r"|\b(?:senior|sr\.?|staff|principal|group|lead|technical)\s+pm\b"
    r"|\bcpo\b",
    re.I,
)
# A function sitting next to "product" that makes it a different job:
# "Head of Product Design", "Director, Product Marketing".
_ADJACENT_FUNCTION = re.compile(
    r"\bproduct\s+(marketing|marketer|design|designer|analyst|analytics|engineer|engineering|"
    r"sales|support|compliance|counsel|legal|security|research|researcher|content|copy|"
    r"copywriter|policy|data|specialist|education|training|quality)\b",
    re.I,
)
_PRODUCT_OPS = re.compile(r"\bproduct\s+op(?:eration)?s\b", re.I)
# The user wants senior Product Operations roles only.
_SENIOR = re.compile(r"\b(senior|sr\.?|staff|principal|lead|head|director|vp|vice\s+president|chief)\b", re.I)
_TRAINEE = re.compile(r"\b(intern|internship|co-?op|apprentice|working\s+student)\b", re.I)


def is_product_role(title: Optional[str]) -> Tuple[bool, str]:
    """True for Product Manager roles and senior Product Operations roles."""
    text = (title or "").strip()
    if not text:
        return False, "no title"
    if _TRAINEE.search(text):
        return False, "internship"
    if _PRODUCT_OPS.search(text):
        if _SENIOR.search(text):
            return True, "senior product operations"
        return False, "product operations below senior"
    if _CORE_PM.search(text):
        return True, "product role"
    adjacent = _ADJACENT_FUNCTION.search(text)
    if adjacent:
        return False, f"product {adjacent.group(1).lower()}"
    if _PRODUCT_ROLE.search(text):
        return True, "product role"
    return False, "not a product role"


# --- location ------------------------------------------------------------------

_REMOTE = re.compile(r"\b(remote|anywhere|distributed|work from home|wfh)\b", re.I)
# Words that name North America as a whole, or a country in it.
_NORTH_AMERICA = re.compile(r"\b(north america|americas|canada|canadian|united states|usa|u\.s\.a?\.?|us)\b", re.I)
# Canadian cities boards often list without a province.
_CA_CITIES = ("toronto", "vancouver", "montreal", "montréal", "ottawa", "calgary", "edmonton",
              "waterloo", "kitchener", "winnipeg", "halifax", "quebec city", "victoria, bc")
# What's left of a remote location once these are removed says where the remote is.
_FILLER = re.compile(r"\b(remote|anywhere|distributed|work from home|wfh|within|only|or|and|in|"
                     r"first|friendly|based|hybrid|time ?zones?|tz|us-based|worldwide|global|globally|"
                     r"international|everywhere)\b|[^\w\s]", re.I)


def _segments(location: str):
    parts = re.split(r";|\||\s+/\s+|\bor\b", location, flags=re.I)
    return [p.strip(" ,-") for p in parts if p.strip(" ,-")]


def _is_canada(text: str) -> bool:
    low = text.lower()
    return parse_location(text).country == "Canada" or any(c in low for c in _CA_CITIES)


def _names_north_america(text: str) -> bool:
    if _NORTH_AMERICA.search(text):
        return True
    low = text.lower()
    tokens = {t.strip(".") for t in re.split(r"[\s,()\-]+", text)}
    return (any(t in _US_STATES or t in _CA_ABBR for t in tokens if t.isupper())
            or any(name in low for name in _US_STATE_NAMES)
            or any(name in low for name in _CA_PROVINCES))


def is_wanted_location(location: Optional[str]) -> Tuple[bool, str]:
    """Canada in any arrangement, or remote in Canada or the US (the current searches' rule)."""
    text = (location or "").strip()
    if not text:
        return False, "no location"
    if _is_canada(text) or any(_is_canada(s) for s in _segments(text)):
        return True, "canada"
    if _REMOTE.search(text):
        if _names_north_america(text) or parse_location(text).country == "US":
            return True, "remote north america"
        rest = _FILLER.sub(" ", text).strip()
        if not rest:
            return True, "remote"
        return False, "remote outside north america"
    if re.search(r"\bnorth america\b", text, re.I):
        return True, "north america"
    if parse_location(text).country == "US":
        return False, "us not remote"
    return False, "outside canada"
