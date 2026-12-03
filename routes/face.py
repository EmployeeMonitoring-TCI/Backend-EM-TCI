import datetime
import io
import logging
import re
import secrets
import uuid

import numpy as np
import face_recognition
from PIL import Image, ImageEnhance, ImageOps
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, EmailStr
from typing import Optional

from firebase_admin import auth as firebase_auth
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from database import get_db
from models import OtpCode, User
from routes.profile import get_current_uid
from services.file_storage import decode_image, delete_file, encode_jpeg, file_path, write_file
from services.whatsapp import send_whatsapp_message

router = APIRouter(prefix="/api/face", tags=["Face Management"])
logger = logging.getLogger(__name__)


# --- Pydantic Schemas ---
class RegisterFaceRequest(BaseModel):
    email: EmailStr
    photoBase64: str
    uid: Optional[str] = None

class RegistrationRequest(BaseModel):
    fullName: str
    email: EmailStr
    password: str
    countryCode: str = "+62"  # Contoh: +62, +1, +65
    phone: str               # Nomor WhatsApp wajib untuk OTP
    departmentId: str
    photoBase64: str
    role: Optional[str] = "employee"


# --- Utility Functions ---
def convert_and_resize_base64(base64_str: str) -> Image.Image:
    if not base64_str:
        raise HTTPException(status_code=400, detail="Data foto tidak ditemukan.")
    try:
        image_bytes = decode_image(base64_str)
        pil_image = ImageOps.exif_transpose(Image.open(io.BytesIO(image_bytes))).convert('RGB')

        max_size = 1200
        if pil_image.width > max_size or pil_image.height > max_size:
            pil_image.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)
        return pil_image
    except Exception as e:
        print(f"[RESIZE ERROR]: {str(e)}")
        raise HTTPException(status_code=400, detail="Format foto tidak valid.")

def detect_and_encode_face(pil_image: Image.Image):
    """Memproses deteksi biometrik wajah & mengekstrak vektor 128-digit."""
    enhancer = ImageEnhance.Contrast(pil_image)
    pil_image = enhancer.enhance(1.1)
    image_np = np.array(pil_image)

    face_locations = face_recognition.face_locations(
        image_np, number_of_times_to_upsample=2, model="hog"
    )

    if not face_locations:
        return None, "Wajah tidak terdeteksi. Pastikan pencahayaan cukup dan wajah menghadap lurus."

    encodings = face_recognition.face_encodings(image_np, face_locations)
    if not encodings:
        return None, "Gagal mengekstrak fitur biometrik wajah."

    return encodings[0].tolist(), None



def generate_auto_employee_id(db: Session) -> str:
    next_number = db.query(User).count() + 1
    return f"TCI-{next_number:02d}"


# --- Endpoints ---

@router.post("/request-registration")
def request_registration(req: RegistrationRequest, db: Session = Depends(get_db)):
    """
    1. Registrasi Akun Firebase Auth & PostgreSQL
    2. Ekstraksi Biometrik Wajah (Face Encoding)
    3. Generasi Kode OTP WhatsApp (Status awal: 'unverified')
    """
    clean_email = req.email.lower().strip()
    role = (req.role or "employee").strip().lower().replace("_", "-")
    if role not in {"employee", "lead-department"}:
        raise HTTPException(status_code=400, detail="Role pendaftaran tidak valid.")
    clean_phone = req.phone.strip().replace(" ", "").replace("-", "").lstrip("0")
    full_phone = f"{req.countryCode.strip()}{clean_phone}"
    
    existing_user = db.query(User.id).filter(User.email == clean_email).first()
    if existing_user:
        raise HTTPException(
            status_code=400, 
            detail="Email sudah pernah diajukan atau terdaftar."
        )

    # 2. Ekstrak Biometrik Wajah
    pil_image = convert_and_resize_base64(req.photoBase64)
    encoding_list, error_msg = detect_and_encode_face(pil_image)
    if error_msg:
        raise HTTPException(status_code=400, detail=error_msg)

    # 3. Generate Auto Employee ID (TCI-01, TCI-02, dst)
    auto_emp_id = generate_auto_employee_id(db)

    # 4. Generate OTP WhatsApp & Tanggal Expired (5 Menit)
    otp_code = str(secrets.randbelow(900000) + 100000)
    now = datetime.datetime.now(datetime.timezone.utc)
    expires_at = now + datetime.timedelta(minutes=5)

    # 5. Firebase Auth remains the identity provider.
    try:
        user_record = firebase_auth.create_user(
            email=clean_email,
            password=req.password,
            display_name=req.fullName,
            disabled=False
        )
        user_uid = user_record.uid
    except firebase_auth.EmailAlreadyExistsError:
        raise HTTPException(status_code=400, detail="Email tersebut sudah terdaftar di Firebase Auth.")
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Gagal membuat akun autentikasi: {str(e)}")

    face_file_id = uuid.uuid4().hex
    face_photo_url = f"/api/face/photos/{user_uid}/{face_file_id}"
    try:
        write_file(face_file_id, encode_jpeg(pil_image))
    except Exception:
        try:
            firebase_auth.delete_user(user_uid)
        except Exception:
            logger.exception("Could not roll back Firebase Auth account after face photo storage failed.")
        raise

    registered_user = User(
            id=user_uid,
            uid=user_uid,
            full_name=req.fullName.strip(),
            employee_id=auto_emp_id,
            email=clean_email,
            phone=full_phone,
            department_id=req.departmentId,
            role=role,
            status="unverified",
            is_phone_verified=False,
            otp_code=otp_code,
            otp_expires_at=expires_at,
            face_encoding=encoding_list,
            face_registered=True,
            created_at=now,
            extra_data={"facePhotoURL": face_photo_url},
        )
    db.add(registered_user)
    db.add(
        OtpCode(
            id=user_uid,
            user_id=user_uid,
            phone_number=full_phone,
            otp_code=otp_code,
            created_at=now,
            expires_at=expires_at,
        )
    )
    try:
        db.commit()
    except SQLAlchemyError as error:
        db.rollback()
        delete_file(face_file_id)
        try:
            firebase_auth.delete_user(user_uid)
        except Exception:
            logger.exception(
                "Could not roll back Firebase Auth account after PostgreSQL registration failed."
            )
        logger.exception("Could not save registration records to PostgreSQL.")
        raise HTTPException(
            status_code=503,
            detail="Data registrasi belum dapat disimpan. Silakan coba kembali.",
        ) from error

    # 7. Kirim Pesan OTP via WhatsApp Fonnte Gateway
    wa_response = send_whatsapp_message(full_phone, otp_code)

    return {
        "status": "success",
        "userId": user_uid,
        "employeeId": auto_emp_id,
        "phoneNumber": full_phone,
        "whatsappSent": bool(wa_response and wa_response.get("status") is True),
        "message": f"Pengajuan akun berhasil! Kode OTP WhatsApp telah dikirimkan ke {full_phone}.",
        "gateway_response": wa_response
    }


@router.post("/register-self-master")
def register_self_master_face(
    req: RegisterFaceRequest,
    uid: str = Depends(get_current_uid),
    db: Session = Depends(get_db),
):
    """
    Endpoint tambahan untuk update ulang/pendaftaran ulang wajah pengguna yang sudah ada
    """
    clean_email = req.email.lower().strip()
    pil_image = convert_and_resize_base64(req.photoBase64)
    encoding_list, error_msg = detect_and_encode_face(pil_image)

    if error_msg:
        raise HTTPException(status_code=400, detail=error_msg)

    user_query = db.query(User)
    if req.uid:
        user_query = user_query.filter((User.id == req.uid) | (User.uid == req.uid))
    else:
        user_query = user_query.filter(User.email == clean_email)
    user = user_query.first()
    if user is None:
        raise HTTPException(status_code=404, detail="Data akun pengguna belum tersedia.")
    actor = db.query(User).filter((User.id == uid) | (User.uid == uid)).first()
    actor_role = str(actor.role if actor else "").strip().lower().replace("_", "-")
    if user.id != uid and user.uid != uid and actor_role not in {"admin", "hr"}:
        raise HTTPException(status_code=403, detail="Anda tidak memiliki akses untuk memperbarui foto wajah ini.")

    face_file_id = uuid.uuid4().hex
    face_photo_url = f"/api/face/photos/{user.uid or user.id}/{face_file_id}"
    write_file(face_file_id, encode_jpeg(pil_image))
    extra_data = dict(user.extra_data or {})
    old_photo_url = extra_data.get("facePhotoURL")
    user.extra_data = {**extra_data, "facePhotoURL": face_photo_url}
    user.face_encoding = encoding_list
    user.face_registered = True
    try:
        db.commit()
    except SQLAlchemyError as error:
        db.rollback()
        delete_file(face_file_id)
        logger.exception("Could not save face registration in PostgreSQL.")
        raise HTTPException(
            status_code=503,
            detail="Data biometrik belum dapat disimpan.",
        ) from error
    if isinstance(old_photo_url, str):
        old_match = re.fullmatch(r"/api/face/photos/[^/]+/([A-Za-z0-9_-]+)", old_photo_url)
        if old_match and old_match.group(1) != face_file_id:
            delete_file(old_match.group(1))

    return {
        "status": "success",
        "message": "Pembaruan biometrik wajah berhasil!"
    }


@router.get("/photos/{user_id}/{file_id}")
def get_registered_face_photo(
    user_id: str,
    file_id: str,
    uid: str = Depends(get_current_uid),
    db: Session = Depends(get_db),
):
    user = db.query(User).filter((User.id == user_id) | (User.uid == user_id)).first()
    if user is None or (user.extra_data or {}).get("facePhotoURL") != f"/api/face/photos/{user_id}/{file_id}":
        raise HTTPException(status_code=404, detail="Foto registrasi wajah tidak ditemukan.")
    actor = db.query(User).filter((User.id == uid) | (User.uid == uid)).first()
    actor_role = str(actor.role if actor else "").strip().lower().replace("_", "-")
    if user.id != uid and user.uid != uid and actor_role not in {"admin", "hr"}:
        raise HTTPException(status_code=403, detail="Anda tidak memiliki akses ke foto registrasi wajah ini.")
    if not file_path(file_id).is_file():
        raise HTTPException(status_code=404, detail="File foto registrasi tidak ditemukan pada penyimpanan.")
    return FileResponse(file_path(file_id), media_type="image/jpeg", filename="face-registration.jpg")