"""Calibration: the user's ratings of jobs, the ground truth for the matching rubric.

See tasks/tasks-matching-rubric.md, Phase A. The items endpoint deliberately
returns neither the match score nor the score band: rating with the score in
view anchors the rating to it, which would make the ratings measure the score
against itself.
"""

import logging
from datetime import datetime
from typing import List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from backend.limiter import limiter
from src.database.db import get_db
from src.database.models import LOCATION_FITS, MATCH_LABELS, CalibrationSample, JobPosting, MatchLabel
from src.matching import calibration

logger = logging.getLogger(__name__)

router = APIRouter()

Label = Literal["strong_apply", "apply", "maybe", "skip"]
assert set(Label.__args__) == set(MATCH_LABELS), "keep Label in step with MATCH_LABELS"
LocationFit = Literal["ok", "not_ok"]
assert set(LocationFit.__args__) == set(LOCATION_FITS), "keep LocationFit in step with LOCATION_FITS"


class CalibrationItem(BaseModel):
    job_id: int
    title: str
    company: str
    location: Optional[str] = None
    salary: Optional[str] = None
    url: Optional[str] = None
    summary: Optional[str] = None
    posting_date: Optional[datetime] = None
    label: Optional[str] = None
    location_fit: Optional[str] = None
    note: Optional[str] = None


class CalibrationItems(BaseModel):
    items: List[CalibrationItem]
    total: int
    rated: int


class SampleRequest(BaseModel):
    size: int = Field(60, ge=6, le=200)
    days: int = Field(180, ge=7, le=730)
    seed: Optional[int] = None
    extend: bool = False  # add a batch to the existing sample instead of a 409


class LabelRequest(BaseModel):
    label: Label  # the role, assuming the location worked
    # Omitted = keep what's stored; explicit null = clear it.
    location_fit: Optional[LocationFit] = None
    note: Optional[str] = Field(None, max_length=1000)


@router.get("/items", response_model=CalibrationItems)
@limiter.limit("120/minute")
def list_items(request: Request, db: Session = Depends(get_db)):
    """The sample in its fixed order, each with the user's label if given."""
    rows = (
        db.query(CalibrationSample, JobPosting, MatchLabel)
        .join(JobPosting, JobPosting.id == CalibrationSample.job_id)
        .outerjoin(MatchLabel, MatchLabel.job_id == CalibrationSample.job_id)
        .order_by(CalibrationSample.position)
        .all()
    )
    items = [
        CalibrationItem(
            job_id=job.id, title=job.title, company=job.company, location=job.location,
            salary=job.salary, url=job.url, summary=job.summary, posting_date=job.posting_date,
            label=label.label if label else None,
            location_fit=label.location_fit if label else None,
            note=label.note if label else None,
        )
        for _sample, job, label in rows
    ]
    return CalibrationItems(items=items, total=len(items),
                            rated=sum(1 for i in items if i.label))


@router.get("/report")
@limiter.limit("30/minute")
def report(request: Request, batch: Optional[int] = None, db: Session = Depends(get_db)):
    """How the current scorer agrees with the ratings given so far (Task A.4).

    API-only on purpose: it carries scores, so no screen shows it while rating.
    `?batch=N` limits it to one draw.
    """
    return calibration.sample_report(db, batch=batch)


@router.post("/sample", status_code=201)
@limiter.limit("10/minute")
def create_sample(request: Request, body: SampleRequest, db: Session = Depends(get_db)):
    try:
        counts = calibration.draw_sample(db, size=body.size, days=body.days, seed=body.seed,
                                         extend=body.extend)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    if not sum(counts.values()):
        detail = (f"No unsampled companies with matched PM jobs in the last {body.days} days"
                  if body.extend else f"No matched PM jobs in the last {body.days} days")
        raise HTTPException(status_code=422, detail=detail)
    return {"counts": counts, "total": sum(counts.values())}


@router.delete("/sample", status_code=204)
@limiter.limit("10/minute")
def delete_sample(request: Request, db: Session = Depends(get_db)):
    """Clear the sample so a new one can be drawn. Ratings are kept."""
    calibration.reset_sample(db)
    return Response(status_code=204)


@router.put("/labels/{job_id}")
@limiter.limit("120/minute")
def set_label(request: Request, job_id: int, body: LabelRequest, db: Session = Depends(get_db)):
    if not db.get(JobPosting, job_id):
        raise HTTPException(status_code=404, detail="Job not found")
    row = db.query(MatchLabel).filter(MatchLabel.job_id == job_id).first()
    if not row:
        row = MatchLabel(job_id=job_id)
        db.add(row)
    row.label, row.note = body.label, body.note
    if "location_fit" in body.model_fields_set:
        row.location_fit = body.location_fit
    db.commit()
    return {"job_id": job_id, "label": row.label, "location_fit": row.location_fit, "note": row.note}


@router.delete("/labels/{job_id}", status_code=204)
@limiter.limit("120/minute")
def clear_label(request: Request, job_id: int, db: Session = Depends(get_db)):
    db.query(MatchLabel).filter(MatchLabel.job_id == job_id).delete()
    db.commit()
    return Response(status_code=204)
