import datetime
from email.mime.text import MIMEText
import logging
import os
import secrets
import smtplib
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, EmailStr
from firebase_admin import auth
from typing import Optional
import requests
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from dotenv import load_dotenv

from database import get_db
from models import OtpCode
from services.whatsapp import send_whatsapp_message
load_dotenv()

logger = logging.getLogger(__name__)
SENDER_EMAIL = os.getenv("SMTP_SENDER_EMAIL", "")
GMAIL_APP_PASSWORD = os.getenv("GMAIL_APP_PASSWORD", "")

router = APIRouter(prefix="/api/auth", tags=["Authentication"])

# ==========================================
# MODEL SCHEMAS
# ==========================================
class SendOTPRequest(BaseModel):
    identifier: Optional[str] = None  # Bisa Email atau Nomor Telepon/WhatsApp
    email: Optional[str] = None  # Kompatibilitas client versi lama

class VerifyOTPRequest(BaseModel):
    identifier: str  # Email atau Nomor WhatsApp
    otp: str
    role: str = "employee"  # Pilihan role: 'employee' atau 'lead'

class ResetPasswordRequest(BaseModel):
    email: EmailStr
    otp: str
    newPassword: str


class VerifyLoginRecaptchaRequest(BaseModel):
    token: str


def verify_recaptcha_v3(token: str, expected_action: str) -> None:
    secret_key = os.getenv("RECAPTCHA_V3_SECRET_KEY", "").strip()
    if not secret_key:
        raise HTTPException(
            status_code=503,
            detail="Secret key reCAPTCHA belum diatur pada backend/.env.",
        )
    if not token.strip():
        raise HTTPException(status_code=400, detail="Token reCAPTCHA wajib dikirim.")

    try:
        response = requests.post(
            "https://www.google.com/recaptcha/api/siteverify",
            data={"secret": secret_key, "response": token},
            timeout=5,
        )
        response.raise_for_status()
        verification = response.json()
    except (requests.RequestException, ValueError) as error:
        logger.exception("Google reCAPTCHA verification request failed.")
        raise HTTPException(
            status_code=502,
            detail="Layanan Google reCAPTCHA tidak dapat diverifikasi. Silakan coba lagi.",
        ) from error

    if not isinstance(verification, dict) or verification.get("success") is not True:
        errors = verification.get("error-codes", []) if isinstance(verification, dict) else []
        logger.warning(f"Google reCAPTCHA verification rejected: {errors}")
        raise HTTPException(status_code=403, detail="Verifikasi reCAPTCHA gagal.")

    action = verification.get("action")
    if action and action != expected_action:
        logger.warning(f"Google reCAPTCHA action mismatch: expected '{expected_action}', got '{action}'")
        raise HTTPException(status_code=403, detail="Action reCAPTCHA tidak sesuai.")

    if "score" in verification:
        try:
            score = float(verification.get("score", 0))
        except (TypeError, ValueError) as error:
            raise HTTPException(status_code=403, detail="Skor reCAPTCHA tidak valid.") from error
        if score < 0.5:
            logger.warning(f"Google reCAPTCHA score too low: {score}")
            raise HTTPException(status_code=403, detail="Skor reCAPTCHA terlalu rendah. Silakan coba lagi.")


@router.post("/verify-login-recaptcha")
def verify_login_recaptcha(req: VerifyLoginRecaptchaRequest):
    verify_recaptcha_v3(req.token, "login")
    return {"status": "success"}


# ==========================================
# HELPER: KIRIM OTP EMAIL SMTP
# ==========================================
def send_email_otp(to_email: str, otp_code: str):
    if not SENDER_EMAIL or not GMAIL_APP_PASSWORD:
        print("⚠️ Warning: SMTP_SENDER_EMAIL atau GMAIL_APP_PASSWORD belum dikonfigurasi di .env")
        return False

    msg = MIMEText(
        f"Kode Verifikasi Akun PT Tri Cipta Integra Anda adalah: {otp_code}\n\n"
        f"Kode ini berlaku selama 5 menit. Jangan bagikan kode ini kepada siapapun."
    )
    msg["Subject"] = "Kode OTP Verifikasi Akun"
    msg["From"] = SENDER_EMAIL
    msg["To"] = to_email

    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
            server.login(SENDER_EMAIL, GMAIL_APP_PASSWORD)
            server.sendmail(SENDER_EMAIL, [to_email], msg.as_string())
        return True
    except Exception as e:
        print(f"❌ Error SMTP Email: {str(e)}")
        return False


# ==========================================
# 1. ENDPOINT SEND OTP (WHATSAPP & EMAIL)
# ==========================================
@router.post("/send-otp")
def send_otp(req: SendOTPRequest, db: Session = Depends(get_db)):
    raw_identifier = req.identifier or req.email or ""
    clean_identifier = raw_identifier.strip().lower().replace(" ", "").replace("-", "")
    if not clean_identifier:
        raise HTTPException(status_code=400, detail="Identifier (Email / No HP) tidak boleh kosong.")

    is_email = "@" in clean_identifier
    otp_code = str(secrets.randbelow(900000) + 100000)
    
    now = datetime.datetime.now(datetime.timezone.utc)
    expires_at = now + datetime.timedelta(minutes=5)

    otp = db.query(OtpCode).filter(OtpCode.id == clean_identifier).one_or_none()
    if otp is None:
        otp = OtpCode(id=clean_identifier)
        db.add(otp)
    otp.user_id = clean_identifier
    otp.phone_number = None if is_email else clean_identifier
    otp.otp_code = otp_code
    otp.created_at = now
    otp.expires_at = expires_at
    otp.extra_data = {"identifier": clean_identifier}
    try:
        db.commit()
    except SQLAlchemyError as db_error:
        db.rollback()
        logger.exception("Could not save OTP in PostgreSQL.")
        raise HTTPException(
            status_code=503,
            detail="Layanan verifikasi OTP sementara tidak tersedia.",
        ) from db_error

    # Dispatch pengiriman berdasarkan jenis identifier (Email atau WhatsApp)
    gateway_response = None
    if is_email:
        email_sent = send_email_otp(clean_identifier, otp_code)
        if not email_sent:
            logger.warning("OTP email delivery failed for %s.", clean_identifier)
    else:
        gateway_response = send_whatsapp_message(clean_identifier, otp_code)

    return {
        "status": "success",
        "message": f"Kode Verifikasi berhasil diproses untuk {clean_identifier}.",
        "gateway_response": gateway_response
    }


# ==========================================
# 2. ENDPOINT VERIFY OTP
# ==========================================
@router.post("/verify-otp")
def verify_otp(req: VerifyOTPRequest, db: Session = Depends(get_db)):
    clean_identifier = req.identifier.strip().lower().replace(" ", "").replace("-", "")
    
    otp = db.query(OtpCode).filter(OtpCode.id == clean_identifier).one_or_none()

    if otp is None or not otp.otp_code or not otp.expires_at:
        raise HTTPException(status_code=400, detail="Kode Verifikasi tidak ditemukan atau belum diminta.")

    # Perbaikan pengecekan waktu kadaluarsa (Handling Timezone UTC offset-aware)
    expires_at = otp.expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=datetime.timezone.utc)
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    
    if now_utc > expires_at:
        raise HTTPException(status_code=400, detail="Kode Verifikasi sudah kadaluarsa. Silakan minta ulang.")

    # Cek Kesesuaian Kode Verifikasi
    if otp.otp_code != req.otp.strip():
        raise HTTPException(status_code=400, detail="Kode Verifikasi yang Anda masukkan salah.")

    return {
        "status": "success",
        "message": "Verifikasi Verifikasi berhasil!",
        "role": req.role
    }


# ==========================================
# 3. ENDPOINT RESET PASSWORD VIA OTP
# ==========================================
@router.post("/reset-password-otp")
def reset_password(req: ResetPasswordRequest, db: Session = Depends(get_db)):
    clean_email = req.email.lower().strip()

    otp = db.query(OtpCode).filter(OtpCode.id == clean_email).one_or_none()

    if otp is None or not otp.otp_code or not otp.expires_at:
        raise HTTPException(status_code=400, detail="Sesi verifikasi Verifikasi tidak ditemukan atau expired.")

    if otp.otp_code != req.otp.strip():
        raise HTTPException(status_code=400, detail="Kode Verifikasi salah.")
    expires_at = otp.expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=datetime.timezone.utc)
    if datetime.datetime.now(datetime.timezone.utc) > expires_at:
        raise HTTPException(status_code=400, detail="Kode Verifikasi sudah kadaluarsa. Silakan minta ulang.")

    try:
        user = auth.get_user_by_email(clean_email)
        auth.update_user(user.uid, password=req.newPassword)
        
        db.delete(otp)
        db.commit()
        
        return {"status": "success", "message": "Kata sandi berhasil diperbarui."}
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=str(e))