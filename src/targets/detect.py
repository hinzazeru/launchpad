"""Work out which careers board a careers URL points to.

Recognizes Greenhouse, Ashby, SmartRecruiters and Rippling URLs directly. For
any other page (a company's own careers page), fetches it and looks for links
to those boards: that's how rimes.com (Greenhouse) and floatfinancial.com
(Ashby) were found.

The page fetch takes a URL the user typed, so it only goes to public http(s)
addresses, re-checks every redirect, and stops after 10 seconds or 2 MB.
"""

import ipaddress
import re
import socket
from collections import Counter
from typing import Optional, Tuple
from urllib.parse import parse_qs, urljoin, urlparse

import requests

PAGE_TIMEOUT_SECONDS = 10
PAGE_MAX_BYTES = 2 * 1024 * 1024
MAX_REDIRECTS = 3
USER_AGENT = "Mozilla/5.0 (compatible; LaunchPad job watcher)"

Board = Tuple[str, str]  # (source, board)

_LOCALE = re.compile(r"^[a-z]{2}(-[A-Za-z]{2})?$")
_SLUG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
# Board links inside a page's HTML
_PAGE_PATTERNS = [
    ("greenhouse", re.compile(r"(?:job-)?boards(?:-api)?\.greenhouse\.io/(?:v1/boards/|embed/job_board\?for=)?([A-Za-z0-9_-]+)", re.I)),
    ("ashby", re.compile(r"jobs\.ashbyhq\.com/([A-Za-z0-9._-]+)", re.I)),
    ("ashby", re.compile(r"api\.ashbyhq\.com/posting-api/job-board/([A-Za-z0-9._-]+)", re.I)),
    ("smartrecruiters", re.compile(r"(?:jobs|careers)\.smartrecruiters\.com/([A-Za-z0-9_-]+)", re.I)),
    ("rippling", re.compile(r"ats\.rippling\.com/(?:[a-z]{2}(?:-[A-Za-z]{2})?/)?([A-Za-z0-9_-]+)/jobs", re.I)),
]
# Path words that are part of a board's URL scheme, never a board name
_NOT_BOARDS = {"embed", "v1", "api", "jobs", "job_board", "js", "static", "assets", "widget"}


class UnsafeURLError(ValueError):
    """The URL isn't a public http(s) address."""


def _slug(value: str) -> Optional[str]:
    value = (value or "").strip()
    if not _SLUG.match(value) or value.lower() in _NOT_BOARDS:
        return None
    return value


def parse_board_url(url: str) -> Optional[Board]:
    """(source, board) when the URL itself is a board URL, else None."""
    parsed = urlparse(url.strip() if "://" in url else f"https://{url.strip()}")
    host = (parsed.hostname or "").lower()
    parts = [p for p in parsed.path.split("/") if p]

    if host.endswith("greenhouse.io"):
        query_board = parse_qs(parsed.query).get("for")
        if query_board:
            board = _slug(query_board[0])
            return ("greenhouse", board) if board else None
        if parts[:2] == ["v1", "boards"] and len(parts) > 2:
            parts = parts[2:]
        board = _slug(parts[0]) if parts else None
        return ("greenhouse", board) if board else None
    if host == "jobs.ashbyhq.com" and parts:
        board = _slug(parts[0])
        return ("ashby", board) if board else None
    if host == "api.ashbyhq.com" and parts[:2] == ["posting-api", "job-board"] and len(parts) > 2:
        board = _slug(parts[2])
        return ("ashby", board) if board else None
    if host in ("jobs.smartrecruiters.com", "careers.smartrecruiters.com") and parts:
        board = _slug(parts[0])
        return ("smartrecruiters", board) if board else None
    if host == "ats.rippling.com" and parts:
        if _LOCALE.match(parts[0]) and len(parts) > 1:
            parts = parts[1:]
        board = _slug(parts[0])
        return ("rippling", board) if board else None
    return None


def find_board_in_html(page: str) -> Optional[Board]:
    """The board most often linked from a page's HTML, or None."""
    found: Counter = Counter()
    for source, pattern in _PAGE_PATTERNS:
        for match in pattern.finditer(page):
            board = _slug(match.group(1))
            if board:
                found[(source, board.lower() if source != "smartrecruiters" else board)] += 1
    if not found:
        return None
    return found.most_common(1)[0][0]


_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_IPV4_COMPATIBLE = ipaddress.ip_network("::/96")


def _is_public(address) -> bool:
    """Global unicast, judging IPv6 forms that embed an IPv4 address by that address."""
    if isinstance(address, ipaddress.IPv6Address):
        embedded = address.ipv4_mapped or address.sixtofour
        if embedded is None and (address in _NAT64 or address in _IPV4_COMPATIBLE):
            embedded = ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
        if embedded is not None:
            return _is_public(embedded)
    return address.is_global and not address.is_multicast


def _check_public(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise UnsafeURLError("only http(s) URLs can be checked")
    try:
        infos = socket.getaddrinfo(parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80))
    except socket.gaierror as e:
        raise UnsafeURLError(f"can't resolve {parsed.hostname}") from e
    # requests resolves the name again, so a hostile DNS server could answer
    # differently the second time. Acceptable here: the endpoint is behind login.
    for info in infos:
        address = ipaddress.ip_address(info[4][0].split("%")[0])
        if not _is_public(address):
            raise UnsafeURLError(f"{parsed.hostname} is not a public address")


def fetch_page(url: str) -> str:
    """A public page's HTML (first 2 MB), following up to 3 redirects, each re-checked."""
    for _ in range(MAX_REDIRECTS + 1):
        _check_public(url)
        with requests.get(url, timeout=PAGE_TIMEOUT_SECONDS, allow_redirects=False, stream=True,
                          headers={"User-Agent": USER_AGENT}) as resp:
            if resp.is_redirect or resp.status_code in (301, 302, 303, 307, 308):
                location = resp.headers.get("Location")
                if not location:
                    break
                url = urljoin(url, location)
                continue
            if resp.status_code != 200:
                raise requests.HTTPError(f"HTTP {resp.status_code}")
            body = b""
            for chunk in resp.iter_content(chunk_size=65536):
                body += chunk
                if len(body) >= PAGE_MAX_BYTES:
                    break
            return body[:PAGE_MAX_BYTES].decode(resp.encoding or "utf-8", errors="replace")
    raise requests.HTTPError("too many redirects")


def detect_board(url: str) -> Tuple[Optional[Board], Optional[str]]:
    """((source, board) or None, a note on how it was found or why not)."""
    url = url.strip()
    if "://" not in url:
        url = f"https://{url}"
    direct = parse_board_url(url)
    if direct:
        return direct, "board URL"
    try:
        page = fetch_page(url)
    except UnsafeURLError:
        raise
    except Exception as e:
        return None, f"couldn't read the page: {e}"
    found = find_board_in_html(page)
    if found:
        return found, "linked from the page"
    return None, "no Greenhouse, Ashby, SmartRecruiters or Rippling board found on the page"
