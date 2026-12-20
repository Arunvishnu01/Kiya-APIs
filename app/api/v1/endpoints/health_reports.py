import uuid
from datetime import datetime, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo
from pathlib import PurePosixPath

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_current_user, get_admin_user
from app.core.database import get_db
from app.models.health_report import HealthReport
from app.models.notification import Notification
from app.models.progress import WeightLogEntry
from app.models.user import User, UserProfile

router = APIRouter()
MAX_REPORT_BYTES = 10 * 1024 * 1024


def report_json(report: HealthReport, user_name=None):
    return {
        "id": str(report.id),
        "title": report.title,
        "filename": report.filename,
        "content_type": report.content_type,
        "status": report.status,
        "suggestions": report.suggestions,
        "created_at": report.created_at,
        "reviewed_at": report.reviewed_at,
        "user_name": user_name,
    }


@router.get("/me/bmi")
async def get_bmi(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    profile = await db.get(UserProfile, user.id)
    weight = (await db.execute(
        select(WeightLogEntry).where(WeightLogEntry.user_id == user.id)
        .order_by(WeightLogEntry.measured_on.desc()).limit(1)
    )).scalar_one_or_none()
    height_cm = float(profile.height_cm) if profile and profile.height_cm else None
    weight_kg = float(weight.weight_kg) if weight else None
    bmi = round(weight_kg / (height_cm / 100) ** 2, 1) if height_cm and weight_kg else None
    return {"height_cm": height_cm, "weight_kg": weight_kg, "bmi": bmi,
            "measured_on": weight.measured_on if weight else None}


class BmiUpdate(BaseModel):
    height_cm: float = Field(gt=0, lt=300, allow_inf_nan=False)
    weight_kg: float = Field(gt=0, le=500, allow_inf_nan=False)


@router.put("/me/bmi")
async def update_bmi(payload: BmiUpdate, user: User = Depends(get_current_user),
                     db: AsyncSession = Depends(get_db)):
    profile = await db.get(UserProfile, user.id)
    if not profile:
        raise HTTPException(404, "Complete your profile first.")
    profile.height_cm = Decimal(str(payload.height_cm))
    today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
    entry = (await db.execute(select(WeightLogEntry).where(
        WeightLogEntry.user_id == user.id, WeightLogEntry.measured_on == today
    ))).scalar_one_or_none()
    if entry is None:
        entry = WeightLogEntry(user_id=user.id, measured_on=today)
        db.add(entry)
    entry.weight_kg = Decimal(str(payload.weight_kg))
    entry.recorded_at = datetime.now(timezone.utc)
    await db.commit()
    return {"height_cm": payload.height_cm, "weight_kg": payload.weight_kg,
            "bmi": round(payload.weight_kg / (payload.height_cm / 100) ** 2, 1),
            "measured_on": today}


@router.post("/health-reports", status_code=201)
async def submit_report(title: str = Form(..., min_length=1, max_length=150),
                        file: UploadFile = File(...),
                        user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    content_type = file.content_type or ""
    data = await file.read(MAX_REPORT_BYTES + 1)
    if not data or len(data) > MAX_REPORT_BYTES:
        raise HTTPException(422, "Choose a nonempty file up to 10 MB.")
    if content_type == "application/octet-stream":
        if data.startswith(b"%PDF-"):
            content_type = "application/pdf"
        elif data.startswith(b"\xff\xd8\xff"):
            content_type = "image/jpeg"
        elif data.startswith(b"\x89PNG\r\n\x1a\n"):
            content_type = "image/png"
    signatures = {
        "application/pdf": data.startswith(b"%PDF-"),
        "image/jpeg": data.startswith(b"\xff\xd8\xff"),
        "image/png": data.startswith(b"\x89PNG\r\n\x1a\n"),
    }
    if not signatures.get(content_type, False):
        raise HTTPException(415, "Choose a PDF, JPEG or PNG file.")
    title = title.strip()
    if not title:
        raise HTTPException(422, "Enter a report title.")
    filename = PurePosixPath((file.filename or "report").replace("\\", "/")).name[:200]
    report = HealthReport(user_id=user.id, title=title, filename=filename,
                          content_type=content_type, file_data=data)
    db.add(report)
    await db.commit()
    await db.refresh(report)
    return report_json(report)


@router.get("/health-reports")
async def my_reports(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    reports = (await db.execute(select(HealthReport).where(HealthReport.user_id == user.id)
               .order_by(HealthReport.created_at.desc()))).scalars().all()
    return {"reports": [report_json(report) for report in reports]}


@router.get("/admin/health-reports")
async def review_queue(admin: User = Depends(get_admin_user), db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(select(HealthReport, UserProfile.full_name)
            .outerjoin(UserProfile, UserProfile.user_id == HealthReport.user_id)
            .where(HealthReport.status == "PENDING")
            .order_by(HealthReport.created_at.desc()))).all()
    return {"reports": [report_json(report, name) for report, name in rows]}


@router.get("/admin/health-reports/{report_id}/file")
async def view_report(report_id: uuid.UUID, admin: User = Depends(get_admin_user),
                      db: AsyncSession = Depends(get_db)):
    row = (await db.execute(select(HealthReport.file_data, HealthReport.content_type)
            .where(HealthReport.id == report_id))).first()
    if not row:
        raise HTTPException(404, "Report not found.")
    return Response(content=row[0], media_type=row[1], headers={"Cache-Control": "no-store"})


class ReportReview(BaseModel):
    suggestions: str = Field(min_length=1, max_length=5000)


@router.post("/admin/health-reports/{report_id}/review")
async def review_report(report_id: uuid.UUID, payload: ReportReview,
                        admin: User = Depends(get_admin_user), db: AsyncSession = Depends(get_db)):
    report = (await db.execute(select(HealthReport).where(HealthReport.id == report_id)
              .with_for_update())).scalar_one_or_none()
    if not report:
        raise HTTPException(404, "Report not found.")
    if report.status != "PENDING":
        raise HTTPException(409, "This report has already been reviewed.")
    suggestions = payload.suggestions.strip()
    if not suggestions:
        raise HTTPException(422, "Enter suggestions for the user.")
    report.status = "REVIEWED"
    report.suggestions = suggestions
    report.reviewer_id = admin.id
    report.reviewed_at = datetime.now(timezone.utc)
    db.add(Notification(recipient_user_id=report.user_id, type="REPORT_REVIEW",
                        title="Your report has been reviewed",
                        body="Open Meal Plan > Reports to read your suggestions."))
    await db.commit()
    return report_json(report)
