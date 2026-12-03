from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from pydantic import BaseModel
import secrets
from datetime import datetime, timedelta, timezone
from sqlalchemy import or_
from sqlalchemy.orm import Session
from database import get_db
from models import OtpCode, User
from services.whatsapp import send_whatsapp_message
from services.mailer import send_account_registration_submitted_email, SENDER_EMAIL

router = APIRouter(prefix="/api/otp", tags=["OTP Security"])

class RequestOTP(BaseModel):
    userId: str
    phoneNumber: str

class VerifyOTP(BaseModel):
    userId: str
    otpCode: str

@router.post("/send")
def request_otp(req: RequestOTP, db: Session = Depends(get_db)):
    """
    Membuat kode OTP 6 digit dan mengirimi pesan WhatsApp
    """
    # Generate 6 digit angka acak
    otp_code = str(secrets.randbelow(900000) + 100000)
    
    # Set waktu kadaluarsa 5 menit dari sekarang
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=5)

    otp = db.query(OtpCode).filter(OtpCode.id == req.userId).one_or_none()
    if otp is None:
        otp = OtpCode(id=req.userId)
        db.add(otp)
    otp.user_id = req.userId
    otp.phone_number = req.phoneNumber
    otp.otp_code = otp_code
    otp.created_at = datetime.now(timezone.utc)
    otp.expires_at = expires_at
    db.commit()

    # Kirim pesan via WhatsApp API
    wa_response = send_whatsapp_message(req.phoneNumber, otp_code)

    return {
        "status": "success",
        "whatsappSent": bool(wa_response and wa_response.get("status") is True),
        "message": f"Kode OTP telah dikirimkan via WhatsApp ke {req.phoneNumber}."
    }

@router.post("/verify")
def verify_otp(
    req: VerifyOTP,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    """
    Memvalidasi kode OTP yang diinputkan pengguna
    """
    otp = db.query(OtpCode).filter(OtpCode.id == req.userId).one_or_none()

    if otp is None or not otp.otp_code or not otp.expires_at:
        raise HTTPException(status_code=400, detail="Kode OTP tidak ditemukan atau belum diminta.")

    # 1. Cek Batas Waktu Expired
    expires_at = otp.expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if datetime.now(timezone.utc) > expires_at:
        raise HTTPException(status_code=400, detail="Kode OTP sudah kadaluarsa. Silakan minta kode baru.")

    # 2. Cek Kesesuaian Kode
    if otp.otp_code != req.otpCode.strip():
        raise HTTPException(status_code=400, detail="Kode OTP yang Anda masukkan salah.")

    # OTP hanya memverifikasi nomor. Akun tetap menunggu keputusan HR.
    user = db.query(User).filter(or_(User.id == req.userId, User.uid == req.userId)).first()
    if user is None:
        raise HTTPException(
            status_code=404,
            detail="Data akun tidak ditemukan. Silakan ulangi proses registrasi.",
        )

    try:
        user.status = "pending_approval"
        user.is_phone_verified = True
        user.verified_at = datetime.now(timezone.utc)

        # Notifikasi Email ke HRD/Admin bahwa ada akun baru yang menunggu approval
        emp_name = user.full_name or "Calon Karyawan"
        emp_email = user.email or ""
        emp_phone = user.phone or req.phoneNumber
        emp_dept = user.department_id or ""
        emp_id = user.employee_id or ""

        admin_emails = [SENDER_EMAIL] if SENDER_EMAIL else []
        admin_users = db.query(User).filter(User.role.in_(["hr", "admin"])).all()
        for admin_user in admin_users:
            email = (admin_user.email or "").strip().lower()
            if email and "@" in email and email not in admin_emails:
                admin_emails.append(email)

        if admin_emails and emp_email:
            background_tasks.add_task(
                send_account_registration_submitted_email,
                admin_emails=admin_emails,
                employee_name=emp_name,
                employee_email=emp_email,
                phone=emp_phone,
                department_id=emp_dept,
                employee_id=emp_id,
            )
        db.delete(otp)
        db.commit()
    except Exception as error:
        db.rollback()
        raise HTTPException(
            status_code=500,
            detail=f"Gagal memperbarui status akun: {error}",
        )

    return {
        "status": "success",
        "message": "Akun berhasil diverifikasi!"
    }