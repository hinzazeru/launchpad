"""Readers for public careers-board feeds (Greenhouse, Ashby, SmartRecruiters, Rippling).

Listing a board is one cheap request (SmartRecruiters pages through 100 at a
time). Descriptions are fetched separately, and only for postings that pass the
title and location filters, so a 742-job board like Stripe's costs one request
per check rather than 742.

Any failure raises BoardFetchError, never returns []: an empty list would read
as "every posting closed".
"""

import html
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

import requests

logger = logging.getLogger(__name__)

BOARD_SOURCES = ("greenhouse", "ashby", "smartrecruiters", "rippling")
REQUEST_TIMEOUT_SECONDS = 20
SMARTRECRUITERS_PAGE_SIZE = 100
# A ceiling on SmartRecruiters paging, so a misbehaving offset can't loop forever.
SMARTRECRUITERS_MAX_PAGES = 30
USER_AGENT = "LaunchPad job watcher"


class BoardFetchError(RuntimeError):
    """A board could not be read (HTTP error, timeout, bad JSON, unexpected shape)."""


@dataclass
class BoardPosting:
    external_id: str
    title: str
    location: str
    url: str
    published_at: Optional[datetime] = None
    description: Optional[str] = None  # filled by fetch_description unless the list includes it


def _get_json(url: str, params: Optional[Dict[str, Any]] = None) -> Any:
    try:
        resp = requests.get(url, params=params, timeout=REQUEST_TIMEOUT_SECONDS,
                            headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    except requests.RequestException as e:
        raise BoardFetchError(f"request failed: {e}") from e
    if resp.status_code != 200:
        raise BoardFetchError(f"HTTP {resp.status_code} from {url}")
    try:
        return resp.json()
    except ValueError as e:
        raise BoardFetchError(f"invalid JSON from {url}") from e


def html_to_text(raw: Optional[str]) -> str:
    """Plain text from an HTML fragment: block tags become line breaks, entities decoded."""
    if not raw:
        return ""
    text = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", raw)
    text = re.sub(r"(?i)<br\s*/?>|</(p|div|li|h[1-6]|tr|ul|ol)>", "\n", text)
    text = re.sub(r"(?i)<li\b[^>]*>", "- ", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def parse_datetime(value: Optional[str]) -> Optional[datetime]:
    """Naive UTC datetime from an ISO 8601 string, or None."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _shape_error(source: str, board: str, e: Exception) -> BoardFetchError:
    return BoardFetchError(f"unexpected {source} response for {board!r}: {e!r}")


# ---------------------------------------------------------------------------
# Greenhouse
# ---------------------------------------------------------------------------

def list_greenhouse(board: str) -> List[BoardPosting]:
    data = _get_json(f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs")
    try:
        return [
            BoardPosting(
                external_id=str(j["id"]),
                title=j["title"].strip(),
                location=((j.get("location") or {}).get("name") or "").strip(),
                url=j.get("absolute_url") or "",
                # Not updated_at: an edit would make an old posting look new
                published_at=parse_datetime(j.get("first_published")),
            )
            for j in data["jobs"]
        ]
    except (KeyError, TypeError, AttributeError) as e:
        raise _shape_error("greenhouse", board, e)


def describe_greenhouse(board: str, posting: BoardPosting) -> str:
    data = _get_json(f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs/{posting.external_id}")
    # Greenhouse double-encodes: the content is HTML with its tags entity-escaped.
    return html_to_text(html.unescape(data.get("content") or ""))


# ---------------------------------------------------------------------------
# Ashby
# ---------------------------------------------------------------------------

def _ashby_location(job: Dict) -> str:
    places = [job.get("location") or ""]
    places += [s.get("location") or "" for s in job.get("secondaryLocations") or []]
    text = "; ".join(p.strip() for p in places if p and p.strip())
    if job.get("workplaceType") == "Remote" and "remote" not in text.lower():
        text = f"{text} (Remote)" if text else "Remote"
    return text


def list_ashby(board: str) -> List[BoardPosting]:
    data = _get_json(f"https://api.ashbyhq.com/posting-api/job-board/{board}")
    try:
        return [
            BoardPosting(
                external_id=str(j["id"]),
                title=j["title"].strip(),
                location=_ashby_location(j),
                url=j.get("jobUrl") or "",
                published_at=parse_datetime(j.get("publishedAt")),
                description=(j.get("descriptionPlain") or html_to_text(j.get("descriptionHtml"))).strip() or None,
            )
            for j in data["jobs"]
            if j.get("isListed", True)
        ]
    except (KeyError, TypeError, AttributeError) as e:
        raise _shape_error("ashby", board, e)


# ---------------------------------------------------------------------------
# SmartRecruiters
# ---------------------------------------------------------------------------

def _smartrecruiters_location(loc: Dict) -> str:
    full = loc.get("fullLocation") or ", ".join(
        p for p in (loc.get("city"), loc.get("region"), loc.get("country")) if p)
    text = ", ".join(p.strip() for p in full.split(",") if p.strip())
    if loc.get("remote") and "remote" not in text.lower():
        text = f"{text} (Remote)" if text else "Remote"
    return text


def list_smartrecruiters(board: str) -> List[BoardPosting]:
    base = f"https://api.smartrecruiters.com/v1/companies/{board}/postings"
    postings: List[BoardPosting] = []
    offset = 0
    try:
        for _ in range(SMARTRECRUITERS_MAX_PAGES):
            data = _get_json(base, params={"limit": SMARTRECRUITERS_PAGE_SIZE, "offset": offset})
            content = data["content"]
            for p in content:
                postings.append(BoardPosting(
                    external_id=str(p["id"]),
                    title=p["name"].strip(),
                    location=_smartrecruiters_location(p.get("location") or {}),
                    url=f"https://jobs.smartrecruiters.com/{board}/{p['id']}",
                    published_at=parse_datetime(p.get("releasedDate")),
                ))
            offset += len(content)
            if not content or offset >= int(data.get("totalFound") or 0):
                break
    except (KeyError, TypeError, AttributeError, ValueError) as e:
        raise _shape_error("smartrecruiters", board, e)
    return postings


def describe_smartrecruiters(board: str, posting: BoardPosting) -> str:
    data = _get_json(f"https://api.smartrecruiters.com/v1/companies/{board}/postings/{posting.external_id}")
    if data.get("postingUrl"):
        posting.url = data["postingUrl"]
    sections = ((data.get("jobAd") or {}).get("sections") or {})
    parts = []
    for key in ("jobDescription", "qualifications", "additionalInformation", "companyDescription"):
        section = sections.get(key) or {}
        if section.get("text"):
            title = section.get("title") or ""
            parts.append(f"{title}\n{html_to_text(section['text'])}".strip())
    return "\n\n".join(parts)


# ---------------------------------------------------------------------------
# Rippling
# ---------------------------------------------------------------------------

def list_rippling(board: str) -> List[BoardPosting]:
    data = _get_json(f"https://api.rippling.com/platform/api/ats/v1/board/{board}/jobs")
    try:
        jobs = data if isinstance(data, list) else data["jobs"]
        return [
            BoardPosting(
                external_id=str(j["uuid"]),
                title=j["name"].strip(),
                location=((j.get("workLocation") or {}).get("label") or "").strip(),
                url=j.get("url") or f"https://ats.rippling.com/{board}/jobs/{j['uuid']}",
            )
            for j in jobs
        ]
    except (KeyError, TypeError, AttributeError) as e:
        raise _shape_error("rippling", board, e)


def describe_rippling(board: str, posting: BoardPosting) -> str:
    data = _get_json(f"https://api.rippling.com/platform/api/ats/v1/board/{board}/jobs/{posting.external_id}")
    if posting.published_at is None:
        posting.published_at = parse_datetime(data.get("createdOn"))
    locations = data.get("workLocations")
    if isinstance(locations, list) and locations:
        posting.location = "; ".join(str(x) for x in locations)
    desc = data.get("description")
    if isinstance(desc, dict):
        return "\n\n".join(html_to_text(desc.get(k)) for k in ("role", "company") if desc.get(k))
    return html_to_text(desc if isinstance(desc, str) else "")


# ---------------------------------------------------------------------------

_LISTERS: Dict[str, Callable[[str], List[BoardPosting]]] = {
    "greenhouse": list_greenhouse,
    "ashby": list_ashby,
    "smartrecruiters": list_smartrecruiters,
    "rippling": list_rippling,
}
_DESCRIBERS: Dict[str, Callable[[str, BoardPosting], str]] = {
    "greenhouse": describe_greenhouse,
    "smartrecruiters": describe_smartrecruiters,
    "rippling": describe_rippling,
}


def list_board(source: str, board: str) -> List[BoardPosting]:
    """Every posting currently on the board."""
    if source not in _LISTERS:
        raise ValueError(f"unknown board source {source!r}")
    return _LISTERS[source](board)


def fetch_description(source: str, board: str, posting: BoardPosting) -> str:
    """The posting's description as plain text, fetched if the listing didn't include it.

    May also fill in the URL, location or date where the detail has better ones.
    """
    if posting.description:
        return posting.description
    describer = _DESCRIBERS.get(source)
    posting.description = describer(board, posting) if describer else ""
    return posting.description
