from __future__ import annotations

import argparse
import logging
import os
from datetime import datetime, timezone
from uuid import NAMESPACE_URL, uuid5

from firebase_admin import auth, firestore
import psycopg
from psycopg.types.json import Jsonb

if __package__:
    from .migration_common import initialize_firebase
else:
    from migration_common import initialize_firebase

logger = logging.getLogger("migrate_firestore_notifications")


def _created_at(data, fallback):
    value = data.get("createdAt", data.get("timestamp", fallback))
    if hasattr(value, "to_datetime"):
        value = value.to_datetime()
    if isinstance(value, (int, float)):
        if value > 100_000_000_000:
            value /= 1000
        value = datetime.fromtimestamp(value, tz=timezone.utc)
    if not isinstance(value, datetime):
        raise ValueError("Dokumen tidak memiliki timestamp yang valid.")
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value


def _recipient_uid(data):
    uid = data.get("recipientUid") or data.get("uid") or data.get("userId")
    if uid:
        return str(uid)
    email = data.get("recipientEmail") or data.get("email")
    if email:
        return auth.get_user_by_email(str(email).strip().lower()).uid
    raise ValueError("Dokumen tidak memiliki UID atau email penerima.")


def migrate(
    collection_name: str,
    apply_changes: bool,
    expected_project_id: str | None = None,
) -> tuple[int, int]:
    if apply_changes and not expected_project_id:
        raise RuntimeError("Mode --apply memerlukan --firebase-project atau FIREBASE_PROJECT_ID.")

    app, project_id = initialize_firebase(expected_project_id)
    documents = firestore.client(app=app).collection(collection_name).stream()
    migrated = 0
    skipped = 0
    connection = None
    if apply_changes:
        database_url = os.getenv("DATABASE_URL")
        if not database_url:
            raise RuntimeError("DATABASE_URL belum dikonfigurasi.")
        database_url = database_url.replace("postgresql+psycopg://", "postgresql://", 1)
        connection = psycopg.connect(database_url)

    try:
        for document in documents:
            data = document.to_dict() or {}
            try:
                recipient_uid = _recipient_uid(data)
                recipient_email = str(
                    data.get("recipientEmail") or data.get("email") or ""
                ).strip().lower()
                notification_id = uuid5(NAMESPACE_URL, f"firestore-notification:{document.id}")
                created_at = _created_at(data, document.create_time)
                values = (
                    notification_id,
                    recipient_uid,
                    recipient_email,
                    str(data.get("title") or "Notifikasi"),
                    str(data.get("body") or data.get("message") or ""),
                    str(data.get("category") or "Informasi"),
                    Jsonb(data.get("data") if isinstance(data.get("data"), dict) else {}),
                    created_at,
                    bool(data.get("isRead", data.get("read", False))),
                )
                if apply_changes:
                    assert connection is not None
                    with connection.transaction():
                        connection.execute(
                            """
                            INSERT INTO in_app_notifications
                                (id, recipient_uid, recipient_email, title, body, category,
                                 data, created_at, is_read)
                            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                            ON CONFLICT (id) DO NOTHING
                            """,
                            values,
                        )
                migrated += 1
            except Exception:
                skipped += 1
                logger.exception("Skipping Firestore notification document %s.", document.id)
    finally:
        if connection is not None:
            connection.close()

    logger.info(
        "Firebase project %s; migration %s. Documents eligible: %s; skipped: %s.",
        project_id,
        "applied" if apply_changes else "dry run",
        migrated,
        skipped,
    )
    return migrated, skipped


def main():
    parser = argparse.ArgumentParser(
        description="Import legacy Firestore inbox notifications into PostgreSQL."
    )
    parser.add_argument("--collection", default="notifications")
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Write notifications to PostgreSQL. Without this flag, only validate.",
    )
    parser.add_argument(
        "--firebase-project",
        default=os.getenv("FIREBASE_PROJECT_ID"),
        help="Expected Firebase project ID (or set FIREBASE_PROJECT_ID).",
    )
    args = parser.parse_args()
    if args.apply and not args.firebase_project:
        parser.error("--apply requires --firebase-project or FIREBASE_PROJECT_ID.")
    logging.basicConfig(level=logging.INFO)
    migrate(args.collection, args.apply, args.firebase_project)


if __name__ == "__main__":
    main()
