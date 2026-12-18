from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from auth import current_user, owned_profile
from db import get_db
from models import Report, new_id
from schemas import ReportIn
from services.shape import parse_date, report_out

router = APIRouter(tags=["reports"])


@router.get("/patients/{pid}/reports")
def list_reports(pid: str, user=Depends(current_user), db: Session = Depends(get_db)):
    owned_profile(db, user, pid)
    return [report_out(r) for r in db.query(Report).filter_by(patient_id=pid).order_by(Report.report_date.desc(), Report.created_at.desc())]


@router.post("/patients/{pid}/reports")
def add_report(pid: str, body: ReportIn, user=Depends(current_user), db: Session = Depends(get_db)):
    owned_profile(db, user, pid)
    when = parse_date(body.date)
    if when is None:
        raise HTTPException(422, "date must be YYYY-MM-DD")
    r = Report(id=new_id("rep"), patient_id=pid, type=body.type, title=body.title, hospital_name=body.hospital, report_date=when,
               image_url=body.imageUrl, notes=body.notes, extracted_values=[v.model_dump() for v in body.values])
    db.add(r)
    db.commit()
    return report_out(r)
