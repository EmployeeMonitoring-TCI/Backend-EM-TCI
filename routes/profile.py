from typing import Optional
import re
import uuid

from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import FileResponse
from firebase_admin import auth
from pydantic import BaseModel, Field
from sqlalchemy import or_
from sqlalchemy.orm import Session

from database import get_db
from models import User
from services.file_storage import decode_image, delete_file, file_path, write_file
from services.user_serializer import user_to_api_dict
router = APIRouter(prefix="/api/profile", tags=["Profile"])
legacy_router = APIRouter(prefix="/profile", tags=["Profile"])


class ProfileUpdate(BaseModel):
    fullName: Optional[str] = Field(default=None, max_length=120)
    phone: Optional[str] = Field(default=None, max_length=30)
    departmentId: Optional[str] = Field(default=None, max_length=120)
    photoURL: Optional[str] = None


class EmailResolutionRequest(BaseModel):
    emails: list[str] = Field(default_factory=list, max_length=200)


def get_current_uid(authorization: Optional[str] = Header(default=None)) -> str:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Token autentikasi diperlukan.")

    token = authorization.split(" ", 1)[1].strip()
    if not token:
        raise HTTPException(status_code=401, detail="Token autentikasi kosong.")
    try:
        decoded_token = auth.verify_id_token(token, clock_skew_seconds=60)
        return decoded_token["uid"]
    except auth.ExpiredIdTokenError as error:
        raise HTTPException(status_code=401, detail="Token autentikasi sudah kadaluarsa.") from error
    except auth.RevokedIdTokenError as error:
        raise HTTPException(status_code=401, detail="Token autentikasi sudah dicabut.") from error
    except auth.InvalidIdTokenError as error:
        print(f"[AUTH] Invalid Firebase ID token: {error}")
        raise HTTPException(status_code=401, detail="Token Firebase tidak valid atau berasal dari project berbeda.") from error
    except Exception as error:
        print(f"[AUTH] Firebase token verification failed: {type(error).__name__}: {error}")
        raise HTTPException(status_code=401, detail="Token autentikasi tidak dapat diverifikasi oleh server.") from error


@router.get("/me")
@legacy_router.get("/me")
def get_my_profile(
    uid: str = Depends(get_current_uid),
    db: Session = Depends(get_db),
):
    user = db.query(User).filter(or_(User.id == uid, User.uid == uid)).first()
    if user is None:
        raise HTTPException(status_code=404, detail="Profil pengguna tidak ditemukan.")

    return {"status": "success", "data": user_to_api_dict(user)}


@router.patch("/me")
@legacy_router.patch("/me")
def update_my_profile(
    payload: ProfileUpdate,
    uid: str = Depends(get_current_uid),
    db: Session = Depends(get_db),
):
    updates = payload.model_dump(exclude_unset=True)
    if "fullName" in updates and (
        not isinstance(updates["fullName"], str)
        or not updates["fullName"].strip()
    ):
        raise HTTPException(status_code=400, detail="Nama lengkap tidak boleh kosong.")

    if not updates:
        raise HTTPException(status_code=400, detail="Tidak ada data profil yang diubah.")

    user = db.query(User).filter(or_(User.id == uid, User.uid == uid)).first()
    if user is None:
        raise HTTPException(status_code=404, detail="Profil pengguna tidak ditemukan.")

    if "fullName" in updates:
        updates["fullName"] = updates["fullName"].strip()
        try:
            auth.update_user(uid, display_name=updates["fullName"])
        except Exception as error:
            raise HTTPException(
                status_code=502,
                detail="Gagal memperbarui nama pada layanan autentikasi.",
            ) from error
        user.full_name = updates["fullName"]
    if "phone" in updates:
        user.phone = updates["phone"].strip() if updates["phone"] is not None else None
    if "departmentId" in updates:
        user.department_id = (
            updates["departmentId"].strip()
            if updates["departmentId"] is not None
            else None
        )
    new_photo_file_id = None
    old_photo_file_id = None
    if "photoURL" in updates:
        extra_data = dict(user.extra_data or {})
        photo_url = updates["photoURL"]
        if isinstance(photo_url, str) and photo_url.startswith("data:"):
            new_photo_file_id = uuid.uuid4().hex
            write_file(new_photo_file_id, decode_image(photo_url))
            photo_url = f"/api/profile/photos/{uid}/{new_photo_file_id}"
            extra_data["photoMimeType"] = "image/jpeg"
        elif photo_url and not str(photo_url).startswith(f"/api/profile/photos/{uid}/"):
            raise HTTPException(
                status_code=400,
                detail="Foto profil harus diunggah melalui endpoint file aplikasi.",
            )
        previous_photo_url = extra_data.get("photoURL")
        if isinstance(previous_photo_url, str):
            old_match = re.fullmatch(r"/api/profile/photos/[^/]+/([A-Za-z0-9_-]+)", previous_photo_url)
            if old_match:
                old_photo_file_id = old_match.group(1)
        extra_data["photoURL"] = photo_url
        user.extra_data = extra_data

    try:
        db.commit()
    except Exception:
        db.rollback()
        if new_photo_file_id:
            delete_file(new_photo_file_id)
        raise
    if old_photo_file_id and old_photo_file_id != new_photo_file_id:
        delete_file(old_photo_file_id)
    db.refresh(user)
    return {"status": "success", "data": user_to_api_dict(user)}


@router.get("/photos/{user_id}/{file_id}")
def get_profile_photo(user_id: str, file_id: str, db: Session = Depends(get_db)):
    photo_url = f"/api/profile/photos/{user_id}/{file_id}"
    user = db.query(User).filter(or_(User.id == user_id, User.uid == user_id)).first()
    if user is None or (user.extra_data or {}).get("photoURL") != photo_url:
        raise HTTPException(status_code=404, detail="Foto profil tidak ditemukan.")
    if not file_path(file_id).is_file():
        raise HTTPException(status_code=404, detail="File foto profil tidak ditemukan pada penyimpanan.")
    return FileResponse(
        file_path(file_id),
        media_type="image/jpeg",
        filename="profile.jpg",
    )


@router.post("/sync-email")
@legacy_router.post("/sync-email")
def sync_verified_email(
    uid: str = Depends(get_current_uid),
    db: Session = Depends(get_db),
):
    try:
        firebase_user = auth.get_user(uid)
    except Exception as error:
        raise HTTPException(status_code=401, detail="Akun Firebase tidak dapat diverifikasi.") from error

    email = str(firebase_user.email or "").strip().lower()
    if not email or not firebase_user.email_verified:
        raise HTTPException(status_code=403, detail="Verifikasi email Firebase diperlukan.")

    user = db.query(User).filter(or_(User.id == uid, User.uid == uid)).first()
    if user is None:
        raise HTTPException(status_code=404, detail="Profil pengguna tidak ditemukan.")
    existing = db.query(User).filter(User.email == email).first()
    if existing is not None and (existing.uid or existing.id) != uid:
        raise HTTPException(status_code=409, detail="Email sudah digunakan oleh akun lain.")

    old_email = str(user.email or "").strip().lower()
    extra_data = dict(user.extra_data or {})
    existing_aliases = extra_data.get("previousEmails")
    if not isinstance(existing_aliases, list):
        existing_aliases = []
    previous_emails = [
        str(value).strip().lower()
        for value in existing_aliases
        if isinstance(value, str) and value.strip()
    ]
    if old_email and old_email != email and old_email not in previous_emails:
        previous_emails.append(old_email)
    extra_data["previousEmails"] = previous_emails
    user.email = email
    user.extra_data = extra_data
    db.commit()
    return {"status": "success", "email": email, "previousEmails": previous_emails}


@router.post("/resolve-emails")
@legacy_router.post("/resolve-emails")
def resolve_email_aliases(
    payload: EmailResolutionRequest,
    uid: str = Depends(get_current_uid),
    db: Session = Depends(get_db),
):
    del uid
    alias_to_email: dict[str, str] = {}
    for user in db.query(User).all():
        latest = str(user.email or "").strip().lower()
        if not latest:
            continue
        previous = (user.extra_data or {}).get("previousEmails") or []
        if isinstance(previous, list):
            for alias in previous:
                clean_alias = str(alias or "").strip().lower()
                if clean_alias:
                    alias_to_email.setdefault(clean_alias, latest)

    data = []
    for raw_email in payload.emails:
        email = raw_email.strip().lower()
        data.append({
            "email": raw_email,
            "resolvedEmail": alias_to_email.get(email, email),
        })
    return {"status": "success", "data": data}