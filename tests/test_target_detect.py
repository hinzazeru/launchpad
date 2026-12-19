"""Working out a target's careers board from a URL."""

from pathlib import Path
from unittest.mock import patch

import pytest

from src.targets import detect
from src.targets.detect import UnsafeURLError, detect_board, find_board_in_html, parse_board_url

FIXTURES = Path(__file__).parent / "fixtures" / "boards"


@pytest.mark.parametrize("url,expected", [
    # The URLs the user pasted on 2026-12-17
    ("https://job-boards.greenhouse.io/mercury?error=true&departments%5B%5D=4050839004", ("greenhouse", "mercury")),
    ("https://jobs.ashbyhq.com/wealthsimple?departmentId=968afbd2-8dc6-4307-a497-66d022962590", ("ashby", "wealthsimple")),
    ("https://ats.rippling.com/en-AU/jacobi/jobs", ("rippling", "jacobi")),
    # Other shapes of the same systems
    ("https://boards.greenhouse.io/stripe/jobs/123", ("greenhouse", "stripe")),
    ("https://boards.greenhouse.io/embed/job_board?for=rimestechnologies", ("greenhouse", "rimestechnologies")),
    ("https://boards-api.greenhouse.io/v1/boards/mercury/jobs", ("greenhouse", "mercury")),
    ("https://api.ashbyhq.com/posting-api/job-board/relayfi", ("ashby", "relayfi")),
    ("https://jobs.smartrecruiters.com/Wise/744000167797168-automation", ("smartrecruiters", "Wise")),
    ("https://ats.rippling.com/jacobi/jobs/a9284bc7", ("rippling", "jacobi")),
    ("jobs.ashbyhq.com/relayfi", ("ashby", "relayfi")),
])
def test_board_urls(url, expected):
    assert parse_board_url(url) == expected


@pytest.mark.parametrize("url", [
    "https://wise.jobs/jobs?options=481",
    "https://www.revolut.com/careers/?team=Product+%26+Design",
    "https://stripe.com/careers/search?teams=Products",
    "https://jobs.ashbyhq.com/",
])
def test_company_pages_are_not_board_urls(url):
    assert parse_board_url(url) is None


def test_finds_greenhouse_board_linked_from_rimes_careers_page():
    page = (FIXTURES / "rimes_careers_snippet.html").read_text()
    assert find_board_in_html(page) == ("greenhouse", "rimestechnologies")


def test_finds_ashby_embed_on_float_careers_page():
    page = (FIXTURES / "float_careers_snippet.html").read_text()
    assert find_board_in_html(page) == ("ashby", "float")


def test_page_without_board_links():
    assert find_board_in_html("<html><a href='/jobs'>Jobs</a></html>") is None


def test_detect_scans_the_page_for_non_board_urls():
    page = (FIXTURES / "rimes_careers_snippet.html").read_text()
    with patch.object(detect, "fetch_page", return_value=page) as fetch:
        assert detect_board("https://www.rimes.com/careers/job-opportunities/") == (
            ("greenhouse", "rimestechnologies"), "linked from the page")
    fetch.assert_called_once()


def test_detect_does_not_fetch_board_urls():
    with patch.object(detect, "fetch_page") as fetch:
        assert detect_board("https://jobs.ashbyhq.com/relayfi")[0] == ("ashby", "relayfi")
    fetch.assert_not_called()


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/",
    "http://localhost:8000/admin",
    "http://169.254.169.254/latest/meta-data/",
    "http://10.0.0.5/",
    "http://[::1]/",
    "file:///etc/passwd",
    "ftp://example.com/",
])
def test_unsafe_urls_are_refused(url):
    with pytest.raises(UnsafeURLError):
        detect.fetch_page(url)


def test_redirect_to_a_private_address_is_refused():
    class Redirect:
        status_code, is_redirect, headers = 302, True, {"Location": "http://127.0.0.1/secret"}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    with patch.object(detect, "_check_public", side_effect=[None, UnsafeURLError("private")]), \
         patch.object(detect.requests, "get", return_value=Redirect()):
        with pytest.raises(UnsafeURLError):
            detect.fetch_page("https://example.com/careers")


@pytest.mark.parametrize("address,public", [
    ("::ffff:127.0.0.1", False),   # IPv4-mapped loopback
    ("::127.0.0.1", False),        # IPv4-compatible loopback
    ("2002:7f00:1::", False),      # 6to4 wrapping 127.0.0.1
    ("64:ff9b::a9fe:a9fe", False), # NAT64 wrapping 169.254.169.254
    ("::ffff:8.8.8.8", True),
    ("2606:4700:4700::1111", True),
    ("8.8.8.8", True),
    ("10.1.2.3", False),
])
def test_embedded_ipv4_addresses_are_judged_by_the_ipv4_address(address, public):
    import ipaddress
    assert detect._is_public(ipaddress.ip_address(address)) is public
