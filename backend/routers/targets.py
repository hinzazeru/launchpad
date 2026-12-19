"""Target companies: manage the list and see what each company's board has open.

Protected by require_auth in backend/main.py like every /api route.
"""

import asyncio
import logging
from datetime import datetime, timezone
from typing import List, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.limiter import limiter
from src.database.db import get_db
from src.database.models import TargetCompany, TargetPosting
from src.targets.boards import BOARD_SOURCES, BoardFetchError, list_board
from src.targets.detect import UnsafeURLError, detect_board
from src.targets.filters import is_product_role, is_wanted_location

logger = logging.getLogger(__name__)

router = APIRouter()

SOURCES = BOARD_SOURCES + ("brightdata",)
PREVIEW_SAMPLE = 8
# Statuses of postings that went through the filters as Product roles
PRODUCT_STATUSES = {"new", "known", "below_bar", "matched", "alerted"}


class TargetResponse(BaseModel):
    id: int
    name: str
    linkedin_name: Optional[str] = None
    source: str
    board: str
    careers_url: Optional[str] = None
    enabled: bool
    created_at: Optional[datetime] = None
    baselined_at: Optional[datetime] = None
    last_checked_at: Optional[datetime] = None
    last_status: Optional[str] = None
    last_error: Optional[str] = None
    consecutive_failures: int = 0
    total_jobs: Optional[int] = None  # on the board at the last read
    open_product_roles: int = 0


class TargetCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    source: str
    board: str = Field(..., min_length=1, max_length=200)
    linkedin_name: Optional[str] = Field(None, max_length=255)
    careers_url: Optional[str] = Field(None, max_length=500)


class TargetUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=100)
    linkedin_name: Optional[str] = Field(None, max_length=255)
    enabled: Optional[bool] = None


class DetectRequest(BaseModel):
    url: str = Field(..., min_length=3, max_length=500)


class PreviewRole(BaseModel):
    title: str
    location: str
    wanted: bool  # passes the Canada/remote filter


class DetectResponse(BaseModel):
    source: Optional[str] = None
    board: Optional[str] = None
    note: Optional[str] = None
    total_jobs: Optional[int] = None
    product_roles: int = 0
    wanted_roles: int = 0
    sample: List[PreviewRole] = []
    sample_titles: List[str] = []  # any titles, to recognise the company when there are no Product roles
    error: Optional[str] = None


class PostingResponse(BaseModel):
    id: int
    title: str
    location: Optional[str] = None
    url: Optional[str] = None
    status: str
    filter_reason: Optional[str] = None
    match_score: Optional[float] = None
    job_posting_id: Optional[int] = None
    first_seen_at: Optional[datetime] = None
    published_at: Optional[datetime] = None
    closed_at: Optional[datetime] = None


def _is_product_posting(tp: TargetPosting) -> bool:
    if tp.status in PRODUCT_STATUSES:
        return True
    # Baselined postings never went through the filters
    return tp.status == "baseline" and is_product_role(tp.title)[0]


def _to_response(target: TargetCompany) -> TargetResponse:
    open_roles = sum(1 for tp in target.postings if tp.closed_at is None and _is_product_posting(tp))
    return TargetResponse(
        id=target.id, name=target.name, linkedin_name=target.linkedin_name, source=target.source,
        board=target.board, careers_url=target.careers_url, enabled=target.enabled,
        created_at=target.created_at, baselined_at=target.baselined_at,
        last_checked_at=target.last_checked_at, last_status=target.last_status,
        last_error=target.last_error, consecutive_failures=target.consecutive_failures or 0,
        total_jobs=target.last_job_count, open_product_roles=open_roles,
    )


def _get_target(db: Session, target_id: int) -> TargetCompany:
    target = db.query(TargetCompany).filter(TargetCompany.id == target_id).first()
    if not target:
        raise HTTPException(status_code=404, detail="Target company not found")
    return target


class WatchSettings(BaseModel):
    enabled: bool  # scheduled checks on; "Check now" works either way
    check_times: List[str]  # America/Toronto; Bright Data targets only at the first
    alert_min_score: float


@router.get("/settings", response_model=WatchSettings)
@limiter.limit("200/minute")
async def watch_settings(request: Request):
    from backend.services.target_watch import get_alert_min_score
    from backend.services.webapp_scheduler import WebAppScheduler
    from src.config import get_config

    config = get_config()
    return WatchSettings(
        enabled=bool(config.get("target_companies.enabled", False)),
        check_times=[f"{h:02d}:{m:02d}" for h, m in WebAppScheduler._target_check_times()],
        alert_min_score=get_alert_min_score(config),
    )


@router.get("", response_model=List[TargetResponse])
@limiter.limit("200/minute")
async def list_targets(request: Request, db: Session = Depends(get_db)):
    targets = db.query(TargetCompany).order_by(TargetCompany.name).all()
    return [_to_response(t) for t in targets]


@router.post("/detect", response_model=DetectResponse)
@limiter.limit("30/minute")
async def detect(request: Request, body: DetectRequest):
    """Which board a careers URL points to, with a preview to confirm it's the right company."""
    try:
        found, note = await asyncio.to_thread(detect_board, body.url)
    except UnsafeURLError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not found:
        return DetectResponse(note=note)
    source, board = found
    response = DetectResponse(source=source, board=board, note=note)
    try:
        postings = await asyncio.to_thread(list_board, source, board)
    except BoardFetchError as e:
        response.error = f"Found a {source} board named {board!r} but couldn't read it: {e}"
        return response
    response.total_jobs = len(postings)
    response.sample_titles = [p.title for p in postings[:5]]
    product = [p for p in postings if is_product_role(p.title)[0]]
    response.product_roles = len(product)
    response.wanted_roles = sum(1 for p in product if is_wanted_location(p.location)[0])
    response.sample = [
        PreviewRole(title=p.title, location=p.location, wanted=is_wanted_location(p.location)[0])
        for p in product[:PREVIEW_SAMPLE]
    ]
    return response


@router.post("", response_model=TargetResponse, status_code=201)
@limiter.limit("60/minute")
async def create_target(request: Request, body: TargetCreate, db: Session = Depends(get_db)):
    if body.source not in SOURCES:
        raise HTTPException(status_code=422, detail=f"source must be one of {', '.join(SOURCES)}")
    target = TargetCompany(
        name=body.name.strip(), source=body.source, board=body.board.strip(),
        linkedin_name=(body.linkedin_name or "").strip() or None,
        careers_url=(body.careers_url or "").strip() or None, enabled=True,
    )
    db.add(target)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail=f"{body.source} board {body.board!r} is already a target")
    db.refresh(target)
    logger.info("Target company added: %s (%s/%s)", target.name, target.source, target.board)
    return _to_response(target)


@router.patch("/{target_id}", response_model=TargetResponse)
@limiter.limit("60/minute")
async def update_target(request: Request, target_id: int, body: TargetUpdate, db: Session = Depends(get_db)):
    target = _get_target(db, target_id)
    if body.name is not None:
        target.name = body.name.strip()
    if body.linkedin_name is not None:
        target.linkedin_name = body.linkedin_name.strip() or None
    if body.enabled is not None:
        if body.enabled and not target.enabled:
            # Resumed: roles posted while paused are recorded silently on the next
            # check, the way a newly added company's are
            target.baselined_at = None
            target.watch_from = datetime.now(timezone.utc).replace(tzinfo=None)
        target.enabled = body.enabled
    db.commit()
    db.refresh(target)
    return _to_response(target)


@router.delete("/{target_id}", status_code=204)
@limiter.limit("60/minute")
async def delete_target(request: Request, target_id: int, db: Session = Depends(get_db)):
    """Remove the company and its posting history. Jobs and matches it created stay."""
    target = _get_target(db, target_id)
    db.delete(target)
    db.commit()
    logger.info("Target company removed: %s", target.name)


@router.get("/{target_id}/postings", response_model=List[PostingResponse])
@limiter.limit("200/minute")
async def list_postings(
    request: Request,
    target_id: int,
    include_closed: bool = Query(True),
    db: Session = Depends(get_db),
):
    """This company's Product postings, newest first. Non-Product postings aren't listed."""
    _get_target(db, target_id)
    query = db.query(TargetPosting).filter(TargetPosting.target_company_id == target_id)
    if not include_closed:
        query = query.filter(TargetPosting.closed_at.is_(None))
    postings = [tp for tp in query.order_by(TargetPosting.first_seen_at.desc(), TargetPosting.id.desc())
                if _is_product_posting(tp)]
    return [PostingResponse.model_validate(tp, from_attributes=True) for tp in postings]


@router.post("/check-now")
@limiter.limit("6/minute")
async def check_now(
    request: Request,
    background_tasks: BackgroundTasks,
    include_brightdata: bool = Query(False, description="Also run the paid Bright Data searches"),
):
    """Run a full check in the background (works even while the scheduled checks are switched off)."""
    from backend.services.target_watch import run_target_watch

    async def run():
        try:
            await run_target_watch(include_brightdata=include_brightdata)
        except Exception as e:
            logger.error(f"Target companies check failed: {e}", exc_info=True)

    background_tasks.add_task(run)
    return {"status": "started", "include_brightdata": include_brightdata}
