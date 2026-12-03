import argparse
from datetime import datetime, timezone
import getpass
import logging
import os

import firebase_admin
from firebase_admin import auth, credentials
from sqlalchemy import or_
from sqlalchemy.exc import SQLAlchemyError

from database import SessionLocal
from models import User

logger = logging.getLogger(__name__)


def create_hr_account(email: str, password: str, full_name: str) -> str:
    clean_email = email.lower().strip()
    if not clean_email or "@" not in clean_email:
        raise ValueError("Alamat email HR tidak valid.")
    if not full_name.strip():
        raise ValueError("Nama HR tidak boleh kosong.")

    try:
        firebase_admin.get_app()
    except ValueError:
        cred_path = os.getenv("GOOGLE_APPLICATION_CREDENTIALS", "serviceAccountKey.json")
        if os.path.exists(cred_path):
            firebase_admin.initialize_app(credentials.Certificate(cred_path))
        else:
            raise FileNotFoundError(
                f"File kredensial Firebase '{cred_path}' tidak ditemukan. "
                "Pastikan serviceAccountKey.json tersedia secara lokal atau set GOOGLE_APPLICATION_CREDENTIALS."
            )

    created_auth_user = False
    try:
        try:
            user_record = auth.get_user_by_email(clean_email)
        except auth.UserNotFoundError:
            if not password:
                raise ValueError("Password wajib diberikan untuk akun Firebase Auth baru.")
            user_record = auth.create_user(
                email=clean_email,
                password=password,
                display_name=full_name.strip(),
            )
            created_auth_user = True

        with SessionLocal() as db:
            user = db.query(User).filter(
                or_(User.id == user_record.uid, User.email == clean_email)
            ).first()
            if user is None:
                user = User(id=user_record.uid, uid=user_record.uid)
                db.add(user)
            user.full_name = full_name.strip()
            user.email = clean_email
            user.role = "hr"
            user.department_id = "hr"
            user.status = "approved"
            user.created_at = user.created_at or datetime.now(timezone.utc)
            db.commit()
        return user_record.uid
    except SQLAlchemyError:
        if created_auth_user:
            try:
                auth.delete_user(user_record.uid)
            except Exception:
                logger.exception("Could not remove the newly created Auth account after DB failure.")
        logger.exception("Could not save HR profile in PostgreSQL.")
        raise


def main():
    parser = argparse.ArgumentParser(description="Create or synchronize an HR account.")
    parser.add_argument("--email", required=True)
    parser.add_argument("--full-name", required=True)
    args = parser.parse_args()

    password = os.getenv("HR_INITIAL_PASSWORD", "")
    if not password:
        password = getpass.getpass("Password untuk akun Auth baru (kosongkan untuk akun existing): ")
    uid = create_hr_account(args.email, password, args.full_name)
    print(f"Profil HR tersimpan di PostgreSQL. UID: {uid}")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main()