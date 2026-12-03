from datetime import datetime, time, timedelta
import io
import math
from typing import Optional
from zoneinfo import ZoneInfo
from uuid import uuid4
import face_recognition
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse
import numpy as np
from PIL import Image, ImageOps
from pydantic import BaseModel, EmailStr
from sqlalchemy import or_
from sqlalchemy.orm import Session

from database import get_db
from models import Attendance, LeaveRequest, Office, User
from routes.profile import get_current_uid
from services.file_storage import decode_image, delete_file, file_path, write_file

router = APIRouter(prefix="/api/attendance", tags=["Attendance"])
legacy_router = APIRouter(prefix="/attendance", tags=["Attendance"])

JAKARTA_TZ = ZoneInfo("Asia/Jakarta")


@legacy_router.get("/history", include_in_schema=False)
@router.get("/history")
def get_attendance_history(
    uid: str = Depends(get_current_uid),
    db: Session = Depends(get_db),
):
    """Return attendance visible to the authenticated user."""
    user = db.query(User).filter(or_(User.id == uid, User.uid == uid)).first()
    user_role = str(user.role if user else "").strip().lower().replace("_", "-")

    if user_role in {"hr", "admin", "leader"}:
        records = db.query(Attendance).all()
    elif user_role == "lead-department":
        department_id = str(user.department_id if user else "").strip()
        if not department_id:
            raise HTTPException(
                status_code=403,
                detail="Lead department belum memiliki departemen yang ditetapkan.",
            )

        department_users = db.query(User.id, User.uid).filter(
            User.department_id == department_id
        ).all()
        department_uids = {
            value
            for member in department_users
            for value in (member.id, member.uid)
            if value
        }
        department_uids.add(uid)
        records = db.query(Attendance).filter(Attendance.uid.in_(department_uids)).all()
    else:
        records = db.query(Attendance).filter(Attendance.uid == uid).all()

    history = []
    for record in records:
        data = dict(record.extra_data or {})
        data.update(
            {
                "id": record.id,
                "uid": record.uid,
                "email": record.email,
                "type": record.type,
                "status": record.status,
                "face_verified": record.face_verified,
                "isLate": record.is_late,
                "lateMinutes": record.late_minutes,
                "distance_meters": record.distance_meters,
                "latitude": record.latitude,
                "longitude": record.longitude,
                "timestamp": record.timestamp.isoformat() if record.timestamp else None,
            }
        )
        history.append(data)
    history.sort(key=lambda item: item["timestamp"] or "", reverse=True)

    return {"status": "success", "data": history}


class AttendanceRequest(BaseModel):
    uid: str
    email: EmailStr
    latitude: float
    longitude: float
    photoBase64: Optional[str] = ""


class CheckInRequest(BaseModel):
    uid: str
    email: str
    photoBase64: str
    latitude: float
    longitude: float
    lateNote: Optional[str] = ""

def calculate_haversine_distance(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    R = 6371000.0
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    delta_phi = math.radians(lat2 - lat1)
    delta_lambda = math.radians(lon2 - lon1)

    a = math.sin(delta_phi / 2.0)**2 + math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda / 2.0)**2
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))
    
    return R * c

def has_already_attended(uid: str, attendance_type: str, db: Session) -> bool:
    today = datetime.now(JAKARTA_TZ).date()
    start_of_day = datetime.combine(today, time.min, tzinfo=JAKARTA_TZ)
    end_of_day = start_of_day + timedelta(days=1)

    return (
        db.query(Attendance.id)
        .filter(
            Attendance.uid == uid,
            Attendance.type == attendance_type,
            Attendance.timestamp >= start_of_day,
            Attendance.timestamp < end_of_day,
        )
        .first()
        is not None
    )


def has_approved_wfh_for_date(uid: str, target_date, db: Session) -> bool:
    return (
        db.query(LeaveRequest.id)
        .filter(
            LeaveRequest.user_id == uid,
            LeaveRequest.type == "wfh",
            LeaveRequest.status.ilike("approved"),
            LeaveRequest.start_date <= target_date,
            or_(LeaveRequest.end_date.is_(None), LeaveRequest.end_date >= target_date),
        )
        .first()
        is not None
    )


def get_attendance_location(
    uid: str,
    latitude: float,
    longitude: float,
    target_date,
    db: Session,
) -> tuple[float, bool]:
    office = db.query(Office).filter(Office.id == "main_office").first()
    if office:
        office_lat = float(office.latitude if office.latitude is not None else -6.4488101)
        office_lon = float(office.longitude if office.longitude is not None else 106.7342183)
        radius_limit = float(office.radius_meters if office.radius_meters is not None else 100.0)
    else:
        office_lat, office_lon, radius_limit = -6.4488101, 106.7342183, 100.0

    distance_meters = calculate_haversine_distance(latitude, longitude, office_lat, office_lon)
    is_wfh = has_approved_wfh_for_date(uid, target_date, db) or distance_meters > radius_limit
    return distance_meters, is_wfh


def verify_face_match(known_encoding_list: list, unknown_base64: str) -> bool:
    """Membandingkan foto selfie dengan face_encoding master di database."""
    try:
        image_data = decode_image(unknown_base64)
        pil_image = ImageOps.exif_transpose(Image.open(io.BytesIO(image_data))).convert('RGB')
        image_np = np.array(pil_image)

        face_locations = face_recognition.face_locations(
            image_np, number_of_times_to_upsample=2, model="hog"
        )
        unknown_encodings = face_recognition.face_encodings(image_np, face_locations)
        if not unknown_encodings:
            return False

        known_encoding = np.array(known_encoding_list)
        unknown_encoding = unknown_encodings[0]

        # Jarak euclidean antara 2 fitur wajah
        face_distances = face_recognition.face_distance([known_encoding], unknown_encoding)
        match_results = face_recognition.compare_faces([known_encoding], unknown_encoding, tolerance=0.55)

        print(f"[FACE MATCH LOG] Jarak Wajah: {face_distances[0]:.4f} | Cocok: {match_results[0]}")
        return match_results[0]
    except Exception as e:
        print(f"[VERIFY FACE ERROR]: {str(e)}")
        return False
@legacy_router.post("/check-in", include_in_schema=False)
@router.post("/check-in")
def check_in_attendance(req: CheckInRequest, db: Session = Depends(get_db)):
    clean_email = req.email.lower().strip()

    user = db.query(User).filter(or_(User.id == req.uid, User.uid == req.uid)).first()
    if user is None:
        raise HTTPException(status_code=404, detail="Data pengguna tidak ditemukan.")

    registered_email = str(user.email or "").lower().strip()
    if registered_email != clean_email:
        raise HTTPException(status_code=403, detail="Data pengguna tidak sesuai. Silakan buka ulang aplikasi agar email tersinkronisasi.")

    # 1. CEK APABILA SUDAH CHECK-IN HARI INI
    if has_already_attended(req.uid, "CHECK_IN", db):
        raise HTTPException(
            status_code=400,
            detail="Gagal Absen Masuk: Anda sudah melakukan presensi masuk untuk hari ini."
        )

    now = datetime.now(JAKARTA_TZ)
    current_time = now.time()

    # 2. Check-in opens at 07:00; check-ins after 09:00 are recorded as late.
    check_in_open_time = time(7, 0, 0)
    work_start_time = time(9, 0, 0)
    work_end_time = time(18, 0, 0)

    if not (check_in_open_time <= current_time < work_end_time):
        raise HTTPException(
            status_code=400,
            detail="Gagal Absen Masuk: Presensi masuk hanya dapat dilakukan pada jam 07:00 - 18:00 WIB."
        )

    is_late = current_time > work_start_time
    late_note = (req.lateNote or "").strip()
    if is_late and not late_note:
        raise HTTPException(status_code=400, detail="Catatan keterlambatan wajib diisi setelah pukul 09:00 WIB.")
    if len(late_note) > 500:
        raise HTTPException(status_code=400, detail="Catatan keterlambatan maksimal 500 karakter.")

    distance_meters, is_wfh = get_attendance_location(
        req.uid, req.latitude, req.longitude, now.date(), db
    )

    # 4. VERIFIKASI USER & WAJAH
    known_encoding = user.face_encoding
    if not user.face_registered or not known_encoding:
        raise HTTPException(status_code=400, detail="Wajah Anda belum terdaftar.")

    if not req.photoBase64 or not verify_face_match(known_encoding, req.photoBase64):
        raise HTTPException(status_code=400, detail="Gagal Absen Masuk: Wajah tidak sesuai dengan master data terdaftar.")
    
    # 5. CEK KETERLAMBATAN
    late_minutes = 0
    if is_late:
        today_start = datetime.combine(now.date(), work_start_time, tzinfo=JAKARTA_TZ)
        late_minutes = max(1, int((now - today_start).total_seconds() // 60))

    attendance_id = uuid4().hex
    photo_url = f"/api/attendance/photos/{attendance_id}"
    write_file(attendance_id, decode_image(req.photoBase64))
    attendance = Attendance(
        id=attendance_id,
        uid=req.uid,
        email=clean_email,
        status="SUCCESS",
        type="CHECK_IN",
        timestamp=now,
        latitude=req.latitude,
        longitude=req.longitude,
        distance_meters=round(distance_meters, 2),
        face_verified=True,
        is_late=is_late,
        late_minutes=late_minutes,
        extra_data={
            "locationName": "WFH (Lokasi Bebas)" if is_wfh else "Studio Integra, Parung",
            "isWfh": is_wfh,
            "attendanceMode": "WFH" if is_wfh else "IN_OFFICE",
            "userName": str(user.full_name or clean_email),
            "photoURL": photo_url,
            **({"lateNote": late_note} if is_late else {}),
        },
    )
    db.add(attendance)
    try:
        db.commit()
    except Exception:
        db.rollback()
        delete_file(attendance_id)
        raise

    if is_late:
        return {
            "status": "warning",
            "isLate": True,
            "lateMinutes": late_minutes,
            "isWfh": is_wfh,
            "attendanceMode": "WFH" if is_wfh else "IN_OFFICE",
            "message": f"Kamu terlambat {late_minutes} menit. Absensi tetap berhasil dicatat sebagai {'WFH' if is_wfh else 'IN OFFICE'}."
        }
    
    return {
        "status": "success",
        "isLate": False,
        "lateMinutes": 0,
        "isWfh": is_wfh,
        "attendanceMode": "WFH" if is_wfh else "IN_OFFICE",
        "message": f"Absensi tepat waktu berhasil dicatat sebagai {'WFH' if is_wfh else 'IN OFFICE'}."
    }


@legacy_router.post("/check-out", include_in_schema=False)
@router.post("/check-out")
def check_out_attendance(req: AttendanceRequest, db: Session = Depends(get_db)):
    clean_email = req.email.lower().strip()

    # 1. CEK DUA KONDISI PRASYARAT
    if not has_already_attended(req.uid, "CHECK_IN", db):
        raise HTTPException(
            status_code=400,
            detail="Gagal Absen Pulang: Anda belum melakukan presensi masuk hari ini."
        )

    if has_already_attended(req.uid, "CHECK_OUT", db):
        raise HTTPException(
            status_code=400,
            detail="Gagal Absen Pulang: Anda sudah melakukan presensi pulang hari ini."
        )

    now = datetime.now(JAKARTA_TZ)
    current_time = now.time()

    # 2. VALIDASI JAM PULANG (Sesudah 18:00 WIB)
    work_end_time = time(18, 0, 0)
    if current_time < work_end_time:
        raise HTTPException(
            status_code=400,
            detail="Gagal Absen Pulang: Presensi pulang belum dibuka. Absen pulang hanya dapat dilakukan setelah pukul 18:00 WIB."
        )

    # 3. USER VALIDATION AND WFH STATUS
    user = db.query(User).filter(or_(User.id == req.uid, User.uid == req.uid)).first()
    if user is None:
        raise HTTPException(status_code=404, detail="Data pengguna tidak ditemukan.")

    registered_email = str(user.email or "").lower().strip()
    if registered_email != clean_email:
        raise HTTPException(status_code=403, detail="Data pengguna tidak sesuai. Silakan buka ulang aplikasi agar email tersinkronisasi.")

    distance_meters, is_wfh = get_attendance_location(
        req.uid, req.latitude, req.longitude, now.date(), db
    )

    # 5. FACE VERIFICATION
    known_encoding = user.face_encoding
    if not user.face_registered or not known_encoding:
        raise HTTPException(status_code=400, detail="Wajah Anda belum terdaftar.")

    if not req.photoBase64 or not verify_face_match(known_encoding, req.photoBase64):
        raise HTTPException(status_code=400, detail="Gagal Absen Pulang: Wajah tidak sesuai dengan master data terdaftar.")

    # 6. SIMPAN RECORD CHECK_OUT
    attendance_id = uuid4().hex
    photo_url = f"/api/attendance/photos/{attendance_id}"
    write_file(attendance_id, decode_image(req.photoBase64 or ""))
    db.add(
        Attendance(
            id=attendance_id,
            uid=req.uid,
            email=clean_email,
            latitude=req.latitude,
            longitude=req.longitude,
            distance_meters=round(distance_meters, 2),
            face_verified=True,
            timestamp=now,
            type="CHECK_OUT",
            status="SUCCESS",
            extra_data={
                "locationName": "WFH (Lokasi Bebas)" if is_wfh else "Studio Integra, Parung",
                "isWfh": is_wfh,
                "attendanceMode": "WFH" if is_wfh else "IN_OFFICE",
                "userName": str(user.full_name or clean_email),
                "photoURL": photo_url,
            },
        )
    )
    try:
        db.commit()
    except Exception:
        db.rollback()
        delete_file(attendance_id)
        raise

    return {
        "status": "success",
        "message": "Absen pulang WFH berhasil dicatat." if is_wfh else f"Absen Pulang Berhasil! Jarak Anda ke kantor: {int(distance_meters)} meter.",
        "distance": round(distance_meters, 2),
        "isWfh": is_wfh,
        "attendanceMode": "WFH" if is_wfh else "IN_OFFICE"
    }


@router.get("/photos/{attendance_id}")
def get_attendance_photo(
    attendance_id: str,
    uid: str = Depends(get_current_uid),
    db: Session = Depends(get_db),
):
    record = db.query(Attendance).filter(Attendance.id == attendance_id).first()
    if record is None or (record.extra_data or {}).get("photoURL") != f"/api/attendance/photos/{attendance_id}":
        raise HTTPException(status_code=404, detail="Foto absensi tidak ditemukan.")
    actor = db.query(User).filter(or_(User.id == uid, User.uid == uid)).first()
    role = str(actor.role if actor else "").strip().lower().replace("_", "-")
    allowed = role in {"hr", "admin", "leader"} or record.uid == uid
    if role == "lead-department" and actor is not None:
        department_id = str(actor.department_id or "").strip()
        owner = db.query(User).filter(or_(User.id == record.uid, User.uid == record.uid)).first()
        allowed = bool(department_id and owner and owner.department_id == department_id)
    if not allowed:
        raise HTTPException(status_code=403, detail="Anda tidak memiliki akses ke foto absensi ini.")
    if not file_path(attendance_id).is_file():
        raise HTTPException(status_code=404, detail="File foto absensi tidak ditemukan pada penyimpanan.")
    return FileResponse(file_path(attendance_id), media_type="image/jpeg", filename="attendance.jpg")