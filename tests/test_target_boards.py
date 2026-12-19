"""Careers-board readers, against trimmed real responses saved on 2026-12-17."""

import json
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests

from src.targets import boards
from src.targets.boards import BoardFetchError, BoardPosting

FIXTURES = Path(__file__).parent / "fixtures" / "boards"


def fixture(name):
    return json.loads((FIXTURES / name).read_text())


def test_greenhouse_lists_postings():
    with patch.object(boards, "_get_json", return_value=fixture("greenhouse_list.json")) as get:
        postings = boards.list_board("greenhouse", "mercury")
    get.assert_called_once_with("https://boards-api.greenhouse.io/v1/boards/mercury/jobs")
    head = postings[0]
    assert head.title == "Head of Product - Business Banking"
    assert "Remote within Canada or United States" in head.location
    assert head.url.startswith("https://job-boards.greenhouse.io/mercury/jobs/")
    assert isinstance(head.published_at, datetime) and head.published_at.tzinfo is None
    assert head.description is None


def test_greenhouse_description_is_unescaped_plain_text():
    posting = BoardPosting("1", "Head of Product", "Remote", "u")
    with patch.object(boards, "_get_json", return_value=fixture("greenhouse_detail.json")):
        text = boards.fetch_description("greenhouse", "mercury", posting)
    # Double-encoded in the feed: "&amp;amp;" is a literal "&" in the posting
    assert text == "Mercury is building & shipping banking for startups.\n- Own the roadmap"
    assert "<" not in text


def test_ashby_includes_descriptions_and_skips_unlisted():
    with patch.object(boards, "_get_json", return_value=fixture("ashby.json")):
        postings = boards.list_board("ashby", "relayfi")
    titles = [p.title for p in postings]
    assert "Unlisted Product Manager" not in titles
    pm = postings[titles.index("Senior Product Manager")]
    assert pm.location.startswith("Toronto, ON")
    assert pm.url.startswith("https://jobs.ashbyhq.com/relayfi/")
    assert pm.description and "product manager" in pm.description
    with patch.object(boards, "_get_json") as get:
        boards.fetch_description("ashby", "relayfi", pm)
    get.assert_not_called()


def test_smartrecruiters_follows_pagination():
    pages = [fixture("smartrecruiters_page0.json"), fixture("smartrecruiters_page1.json")]
    with patch.object(boards, "_get_json", side_effect=pages) as get:
        postings = boards.list_board("smartrecruiters", "Wise")
    assert len(postings) == 3
    assert [c.kwargs["params"]["offset"] for c in get.call_args_list] == [0, 2]
    assert postings[0].location == "Singapore, Singapore"


def test_smartrecruiters_description_and_url_from_detail():
    posting = BoardPosting("744000167797168", "Automation Senior Analyst", "Singapore", "u")
    with patch.object(boards, "_get_json", return_value=fixture("smartrecruiters_detail.json")):
        text = boards.fetch_description("smartrecruiters", "Wise", posting)
    assert posting.url.startswith("https://jobs.smartrecruiters.com/Wise/744000167797168")
    assert text and "<" not in text


def test_smartrecruiters_remote_flag_is_kept_in_the_location():
    assert boards._smartrecruiters_location(
        {"city": "Ottawa", "country": "ca", "remote": True, "fullLocation": "Ottawa, , Canada"}
    ) == "Ottawa, Canada (Remote)"


def test_rippling_list_and_detail():
    with patch.object(boards, "_get_json", return_value=fixture("rippling_list.json")):
        (posting,) = boards.list_board("rippling", "jacobi")
    assert posting.title == "Full Stack Software Engineer (EMEA)"
    assert posting.location == "London, United Kingdom"
    with patch.object(boards, "_get_json", return_value=fixture("rippling_detail.json")):
        text = boards.fetch_description("rippling", "jacobi", posting)
    assert text.startswith("Build the platform.")
    assert posting.published_at is not None


@pytest.mark.parametrize("response", [
    MagicMock(status_code=500),
    MagicMock(status_code=200, json=MagicMock(side_effect=ValueError("bad json"))),
])
def test_http_and_json_failures_raise(response):
    with patch.object(boards.requests, "get", return_value=response):
        with pytest.raises(BoardFetchError):
            boards.list_board("greenhouse", "mercury")


def test_timeout_raises():
    with patch.object(boards.requests, "get", side_effect=requests.Timeout("slow")):
        with pytest.raises(BoardFetchError):
            boards.list_board("ashby", "relayfi")


def test_unexpected_shape_raises_not_empty():
    with patch.object(boards, "_get_json", return_value={"unexpected": True}):
        with pytest.raises(BoardFetchError):
            boards.list_board("greenhouse", "mercury")


def test_html_to_text_handles_entities_and_lists():
    assert boards.html_to_text("<p>A &amp; B</p><ul><li>One</li><li>Two</li></ul>") == "A & B\n- One\n- Two"


def test_greenhouse_ignores_updated_at_when_first_published_is_missing():
    data = {"jobs": [{"id": 1, "title": "Product Manager", "location": {"name": "Toronto"},
                      "absolute_url": "u", "updated_at": "2026-12-19T10:00:00-05:00"}]}
    with patch.object(boards, "_get_json", return_value=data):
        (posting,) = boards.list_board("greenhouse", "x")
    assert posting.published_at is None
