from datetime import date, datetime, timedelta
from typing import Optional
import threading
import logging
import os
import time
from fastapi import APIRouter, Depends, HTTPException, Query, UploadFile, File
from sqlalchemy.orm import Session
from sqlalchemy import desc, func

from app.config import STATIC_DIR
from app.database import get_db
from app.models import Employee, AttendancePunch, Device, DeletedEmployee, AttendanceOverride
from app.schemas import EmployeeCreate, EmployeeUpdate
from app.attendance_service import format_duration
from app.monthly_service import get_monthly_attendance_matrix
from app.zk_service import delete_user_from_all_devices

logger = logging.getLogger("essl.employees")

router = APIRouter(prefix="/api/employees", tags=["Employees"])


@router.get("")
def list_employees(
    department: Optional[str] = None,
    search: Optional[str] = None,
    db: Session = Depends(get_db)
):
    """List all employees with optional filtering."""
    query = db.query(Employee)
    if department and department != "ALL":
        query = query.filter(Employee.department == department)
    if search:
        p = f"%{search.strip()}%"
        query = query.filter((Employee.emp_code.ilike(p)) | (Employee.name.ilike(p)))

    employees = query.order_by(func.lower(Employee.name).asc(), Employee.emp_code.asc()).all()

    # Get distinct departments for filter dropdown
    depts = [d[0] for d in db.query(Employee.department).distinct().all() if d[0]]

    return {
        "total": len(employees),
        "departments": depts,
        "employees": [e.to_dict() for e in employees]
    }


@router.post("")
def create_employee(payload: EmployeeCreate, db: Session = Depends(get_db)):
    """Add a new employee."""
    emp_code_clean = payload.emp_code.strip()
    existing = db.query(Employee).filter(Employee.emp_code == emp_code_clean).first()
    if existing:
        raise HTTPException(status_code=400, detail=f"Employee code '{payload.emp_code}' already exists")

    # If this employee code was previously marked deleted, un-blacklist it
    db.query(DeletedEmployee).filter(DeletedEmployee.emp_code == emp_code_clean).delete()

    emp = Employee(
        emp_code=emp_code_clean,
        name=payload.name.strip(),
        department=payload.department.strip() if payload.department else "General",
        designation=payload.designation.strip() if payload.designation else "Staff",
        email=payload.email.strip() if payload.email else None,
        phone=payload.phone.strip() if payload.phone else None,
        shift_code=payload.shift_code or "SHIFT_9_6",
        shift_name=payload.shift_name or "Standard Shift (09:00 AM - 06:00 PM)",
        shift_start=payload.shift_start or "09:00",
        shift_end=payload.shift_end or "18:00",
        card_number=payload.card_number,
        joining_date=payload.joining_date.strip() if payload.joining_date else date.today().strftime("%Y-%m-%d"),
        photo_url=payload.photo_url.strip() if payload.photo_url else None,
        is_active=payload.is_active
    )
    db.add(emp)
    db.commit()
    db.refresh(emp)
    return {"message": "Employee created successfully", "employee": emp.to_dict()}



def _compute_tenure_text(joining_date_str: Optional[str]) -> str:
    """Computes human-readable tenure from YYYY-MM-DD joining date."""
    if not joining_date_str:
        return "--"
    try:
        j_dt = datetime.strptime(joining_date_str[:10], "%Y-%m-%d").date()
        today = date.today()
        if j_dt > today:
            return "Upcoming"
        months = (today.year - j_dt.year) * 12 + (today.month - j_dt.month)
        if today.day < j_dt.day:
            months = max(0, months - 1)
        years, rem_months = divmod(months, 12)
        if years > 0 and rem_months > 0:
            return f"{years} yr{'s' if years > 1 else ''} {rem_months} mo{'s' if rem_months > 1 else ''}"
        if years > 0:
            return f"{years} yr{'s' if years > 1 else ''}"
        if rem_months > 0:
            return f"{rem_months} mo{'s' if rem_months > 1 else ''}"
        days = (today - j_dt).days
        return f"{days} day{'s' if days != 1 else ''}"
    except Exception:
        return "--"


@router.get("/{emp_code}")
def get_employee_profile(
    emp_code: str,
    year: Optional[int] = Query(default=None),
    month: Optional[int] = Query(default=None),
    db: Session = Depends(get_db)
):
    """
    Get detailed employee profile including joining info, monthly working/leave breakdown,
    and attendance punch history for the last 30 days.
    """
    emp = db.query(Employee).filter(Employee.emp_code == emp_code).first()
    if not emp:
        raise HTTPException(status_code=404, detail="Employee not found")

    today = date.today()
    target_year = year or today.year
    target_month = month or today.month
    thirty_days_ago = today - timedelta(days=30)

    # Monthly working & leave breakdown for selected month
    matrix = get_monthly_attendance_matrix(target_year, target_month, db, shift_filter="ALL", search_query=emp_code)
    emp_month_rec = next((r for r in matrix.get("records", []) if r.get("emp_code") == emp_code), None)
    monthly_details = {
        "year": target_year,
        "month": target_month,
        "month_name": matrix.get("month_name", ""),
        "num_days": matrix.get("num_days", 0),
        "working_days": matrix.get("working_days", 0),
        "days_meta": matrix.get("days_meta", []),
        "present_count": emp_month_rec.get("present_count", 0) if emp_month_rec else 0,
        "absent_count": emp_month_rec.get("absent_count", 0) if emp_month_rec else 0,
        "wfh_count": emp_month_rec.get("wfh_count", 0) if emp_month_rec else 0,
        "wfh_fn_count": emp_month_rec.get("wfh_fn_count", 0) if emp_month_rec else 0,
        "wfh_an_count": emp_month_rec.get("wfh_an_count", 0) if emp_month_rec else 0,
        "wo_count": emp_month_rec.get("wo_count", 0) if emp_month_rec else 0,
        "late_count": emp_month_rec.get("late_count", 0) if emp_month_rec else 0,
        "total_late_mins": emp_month_rec.get("total_late_mins", 0) if emp_month_rec else 0,
        "attendance_rate": emp_month_rec.get("attendance_rate", 0.0) if emp_month_rec else 0.0,
        "days": emp_month_rec.get("days", {}) if emp_month_rec else {},
    }

    # Get all punches in last 30 days
    punches = db.query(AttendancePunch).filter(
        AttendancePunch.emp_code == emp_code,
        AttendancePunch.timestamp >= thirty_days_ago
    ).order_by(desc(AttendancePunch.timestamp)).all()

    devices = {d.ip_address: d.device_name for d in db.query(Device).all()}

    # Group punches by date
    punches_by_date = {}
    for p in punches:
        d_str = p.timestamp.strftime("%Y-%m-%d")
        if d_str not in punches_by_date:
            punches_by_date[d_str] = []
        punches_by_date[d_str].append(p)

    history = []
    days_present = 0
    total_seconds_worked = 0

    for d_str, day_punches in sorted(punches_by_date.items(), reverse=True):
        day_punches.sort(key=lambda x: x.timestamp)
        first_in = day_punches[0]
        last_out = day_punches[-1] if len(day_punches) > 1 else None

        dur_sec = (last_out.timestamp - first_in.timestamp).total_seconds() if last_out else 0
        total_seconds_worked += dur_sec
        days_present += 1

        history.append({
            "date": d_str,
            "total_punches": len(day_punches),
            "first_in": first_in.timestamp.strftime("%H:%M:%S"),
            "first_in_device": devices.get(first_in.device_ip, first_in.device_ip),
            "last_out": last_out.timestamp.strftime("%H:%M:%S") if last_out else "--",
            "last_out_device": devices.get(last_out.device_ip, last_out.device_ip) if last_out else "--",
            "duration": format_duration(dur_sec)["text"]
        })

    avg_hours = round((total_seconds_worked / 3600.0) / max(1, days_present), 1)
    effective_join = emp.joining_date or (emp.created_at.strftime("%Y-%m-%d") if emp.created_at else "")

    return {
        "employee": emp.to_dict(),
        "tenure_text": _compute_tenure_text(effective_join),
        "monthly": monthly_details,
        "stats": {
            "days_present_last_30": days_present,
            "total_punches_last_30": len(punches),
            "avg_daily_hours": avg_hours,
        },
        "history": history
    }


@router.put("/{emp_code}")
def update_employee(emp_code: str, payload: EmployeeUpdate, db: Session = Depends(get_db)):
    """Update employee details."""
    emp = db.query(Employee).filter(Employee.emp_code == emp_code).first()
    if not emp:
        raise HTTPException(status_code=404, detail="Employee not found")

    if payload.name is not None:
        emp.name = payload.name.strip()
    if payload.department is not None:
        emp.department = payload.department.strip()
    if payload.designation is not None:
        emp.designation = payload.designation.strip()
    if payload.email is not None:
        emp.email = payload.email.strip()
    if payload.phone is not None:
        emp.phone = payload.phone.strip()
    if payload.shift_code is not None:
        emp.shift_code = payload.shift_code.strip()
    if payload.shift_name is not None:
        emp.shift_name = payload.shift_name.strip()
    if payload.shift_start is not None:
        emp.shift_start = payload.shift_start.strip()
    if payload.shift_end is not None:
        emp.shift_end = payload.shift_end.strip()
    if payload.card_number is not None:
        emp.card_number = payload.card_number.strip()
    if payload.joining_date is not None:
        emp.joining_date = payload.joining_date.strip()
    if payload.photo_url is not None:
        emp.photo_url = payload.photo_url.strip()
    if payload.is_active is not None:
        emp.is_active = payload.is_active

    db.commit()
    db.refresh(emp)
    return {"message": "Employee updated successfully", "employee": emp.to_dict()}


@router.post("/{emp_code}/photo")
async def upload_employee_photo(
    emp_code: str,
    file: UploadFile = File(...),
    db: Session = Depends(get_db)
):
    """Upload and save a profile photo for an employee."""
    emp = db.query(Employee).filter(Employee.emp_code == emp_code).first()
    if not emp:
        raise HTTPException(status_code=404, detail="Employee not found")

    ext = os.path.splitext(file.filename or "")[1].lower()
    if ext not in (".jpg", ".jpeg", ".png", ".webp", ".gif"):
        raise HTTPException(status_code=400, detail="Only JPG, PNG, WEBP, or GIF images are allowed")

    contents = await file.read()
    if len(contents) > 5 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="Photo file size must be under 5 MB")

    upload_dir = STATIC_DIR / "uploads" / "employees"
    upload_dir.mkdir(parents=True, exist_ok=True)
    safe_code = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in emp_code)
    filename = f"emp_{safe_code}_{int(time.time())}{ext}"
    file_path = upload_dir / filename

    with open(file_path, "wb") as f:
        f.write(contents)

    emp.photo_url = f"/static/uploads/employees/{filename}"
    db.commit()
    db.refresh(emp)
    return {"message": "Photo uploaded successfully", "photo_url": emp.photo_url, "employee": emp.to_dict()}


@router.delete("/{emp_code}/photo")
def reset_employee_photo(emp_code: str, db: Session = Depends(get_db)):
    """Reset an employee's profile photo back to the default avatar."""
    emp = db.query(Employee).filter(Employee.emp_code == emp_code).first()
    if not emp:
        raise HTTPException(status_code=404, detail="Employee not found")

    if emp.photo_url and emp.photo_url.startswith("/static/uploads/employees/"):
        filename = os.path.basename(emp.photo_url)
        file_path = STATIC_DIR / "uploads" / "employees" / filename
        try:
            if file_path.exists():
                file_path.unlink()
        except Exception as e:
            logger.warning(f"Could not delete old photo file {file_path}: {e}")

    emp.photo_url = None
    db.commit()
    db.refresh(emp)
    return {"message": "Employee photo reset to default", "employee": emp.to_dict()}


@router.delete("/{emp_code}")
def delete_employee(emp_code: str, db: Session = Depends(get_db)):
    """Permanently delete employee, purge punches/overrides, and prevent biometric device resurrection."""
    emp_code_clean = emp_code.strip()
    emp = db.query(Employee).filter(Employee.emp_code == emp_code_clean).first()
    if not emp:
        raise HTTPException(status_code=404, detail="Employee not found")

    emp_name = emp.name

    # 1. Record in DeletedEmployee to permanently prevent auto-resurrection on background sync
    existing_del = db.query(DeletedEmployee).filter(DeletedEmployee.emp_code == emp_code_clean).first()
    if not existing_del:
        db.add(DeletedEmployee(emp_code=emp_code_clean, name=emp_name))

    # 2. Delete employee punches and overrides
    db.query(AttendancePunch).filter(AttendancePunch.emp_code == emp_code_clean).delete()
    db.query(AttendanceOverride).filter(AttendanceOverride.emp_code == emp_code_clean).delete()

    # 3. Delete employee record
    db.delete(emp)
    db.commit()

    # 4. Asynchronously remove the user from physical eSSL devices so hardware doesn't hold it
    try:
        threading.Thread(target=delete_user_from_all_devices, args=(emp_code_clean,), daemon=True).start()
    except Exception as e:
        logger.warning(f"Could not launch device delete thread for {emp_code_clean}: {e}")

    return {"message": f"Employee {emp_code_clean} ({emp_name}) permanently deleted"}


