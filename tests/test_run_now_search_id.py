"""Tests that a run-now search is recorded under the ID run-now returns.

What this guards: POST /schedules/{id}/run-now returned a freshly minted UUID
while the pipeline's PerformanceLogger minted a different one for the history
row. Anything polling the returned ID hung on a 404 forever. The ID now flows
router -> execute_scheduled_search -> _run_search_pipeline -> PerformanceLogger;
cron and retry runs pass nothing and keep minting their own.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from src.database.db import Base
from src.database.models import ScheduledSearch


@pytest.fixture
def session_factory():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    s = factory()
    s.add(ScheduledSearch(id=1, name="SPM - Canada Only", keyword="Senior Product Manager",
                          resume_filename="resume.md", enabled=True))
    s.commit()
    s.close()
    return factory


@pytest.fixture
def scheduler(session_factory):
    """A real WebAppScheduler bound to an in-memory DB, never started."""
    from backend.services import webapp_scheduler as mod

    with patch.object(mod, "SessionLocal", session_factory):
        sched = mod.WebAppScheduler()
        sched._update_next_run = MagicMock()
        sched._send_notification = AsyncMock()
        yield sched


def _run_with_stub_pipeline(scheduler, **kwargs):
    pipeline = AsyncMock(return_value={"success": True})
    scheduler._run_search_pipeline = pipeline
    asyncio.run(scheduler.execute_scheduled_search(1, **kwargs))
    return pipeline


def test_run_now_id_reaches_pipeline(scheduler):
    pipeline = _run_with_stub_pipeline(scheduler, search_id="run-now-id")
    assert pipeline.call_args.kwargs["search_id"] == "run-now-id"


def test_cron_run_passes_no_id(scheduler):
    # Cron and retry jobs call with schedule_id only; the logger mints the ID.
    pipeline = _run_with_stub_pipeline(scheduler)
    assert pipeline.call_args.kwargs["search_id"] is None


class _StopAfterLogger(Exception):
    pass


def test_pipeline_records_under_given_id(scheduler, session_factory):
    # Stop the pipeline at the PerformanceLogger constructor: that call is the
    # whole contract, and everything after it needs live providers.
    logger_cls = MagicMock(side_effect=_StopAfterLogger)
    db = session_factory()
    schedule = db.query(ScheduledSearch).get(1)
    with patch("src.services.performance_logger.PerformanceLogger", logger_cls):
        with pytest.raises(_StopAfterLogger):
            asyncio.run(scheduler._run_search_pipeline(db=db, schedule=schedule,
                                                       search_id="run-now-id"))
    db.close()
    assert logger_cls.call_args.kwargs == {"search_id": "run-now-id"}
