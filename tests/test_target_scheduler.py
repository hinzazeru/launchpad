"""Target-company checks are registered from config: board feeds at every check
time, the paid Bright Data fallback only at the first."""

from unittest.mock import patch

import pytest

from backend.services import webapp_scheduler as mod


class FakeConfig:
    def __init__(self, **values):
        self.values = values

    def get(self, key, default=None):
        return self.values.get(key, default)


@pytest.fixture
def scheduler():
    return mod.WebAppScheduler()


def target_jobs(scheduler):
    return sorted((j for j in scheduler._scheduler.get_jobs() if j.id.startswith(mod.TARGET_JOB_PREFIX)),
                  key=lambda j: j.id)


def register(scheduler, **values):
    with patch("src.config.get_config", return_value=FakeConfig(**values)):
        return scheduler.register_target_jobs()


def test_disabled_registers_nothing(scheduler):
    assert register(scheduler) == 0
    assert target_jobs(scheduler) == []


def test_enabled_registers_default_times_with_brightdata_only_first(scheduler):
    assert register(scheduler, **{"target_companies.enabled": True}) == 5
    jobs = target_jobs(scheduler)
    assert [j.name for j in jobs] == [f"Target companies @ {t}" for t in mod.DEFAULT_TARGET_CHECK_TIMES]
    assert [j.kwargs["include_brightdata"] for j in jobs] == [True, False, False, False, False]


def test_re_registering_replaces_rather_than_duplicates(scheduler):
    register(scheduler, **{"target_companies.enabled": True})
    register(scheduler, **{"target_companies.enabled": True, "target_companies.check_times": ["09:00", "21:00"]})
    assert [j.name for j in target_jobs(scheduler)] == ["Target companies @ 09:00", "Target companies @ 21:00"]
    register(scheduler, **{"target_companies.enabled": False})
    assert target_jobs(scheduler) == []


def test_env_style_comma_string_and_bad_entries(scheduler):
    register(scheduler, **{"target_companies.enabled": True,
                           "target_companies.check_times": "19:00, nonsense, 08:30, 25:00"})
    jobs = target_jobs(scheduler)
    assert [j.name for j in jobs] == ["Target companies @ 08:30", "Target companies @ 19:00"]
    assert jobs[0].kwargs["include_brightdata"] is True


def test_all_bad_times_fall_back_to_defaults(scheduler):
    assert register(scheduler, **{"target_companies.enabled": True, "target_companies.check_times": ["x"]}) == 5
