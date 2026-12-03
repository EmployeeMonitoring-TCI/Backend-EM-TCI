import argparse
import base64
import hashlib
import json
import urllib.request
from urllib.parse import urlparse
import sys
from pathlib import Path

from sqlalchemy import text

BACKEND_ROOT = Path(__file__).resolve().parents[2]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from database import engine
from services.file_storage import (
    MAX_FILE_BYTES,
    decode_base64_payload,
    decode_image,
    file_path,
    write_file,
)


def _stable_id(kind, record_id, index=""):
    value = f"{kind}:{record_id}:{index}".encode("utf-8")
    return hashlib.md5(value).hexdigest()


def _validate_remote_url(value):
    parsed = urlparse(value)
    hostname = (parsed.hostname or "").lower()
    allowed_host = (
        hostname == "firebasestorage.googleapis.com"
        or hostname == "storage.googleapis.com"
        or hostname.endswith(".firebasestorage.app")
        or hostname.endswith(".googleusercontent.com")
    )
    if parsed.scheme != "https" or not allowed_host:
        raise ValueError("File URL lama bukan URL HTTPS storage yang diizinkan.")


class _StorageRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        _validate_remote_url(new_url)
        return super().redirect_request(request, response, code, message, headers, new_url)


def _download_remote_file(value):
    _validate_remote_url(value)
    opener = urllib.request.build_opener(_StorageRedirectHandler())
    request = urllib.request.Request(value, headers={"User-Agent": "TriCiptaIntegra-file-migration"})
    with opener.open(request, timeout=30) as response:
        _validate_remote_url(response.geturl())
        content = response.read(MAX_FILE_BYTES + 1)
        mime_type = response.headers.get_content_type()
    if not content:
        raise ValueError("File lama kosong.")
    if len(content) > MAX_FILE_BYTES:
        raise ValueError("Ukuran file lama melebihi batas 10 MB.")
    return mime_type, content


def _decode_payload(value, fallback_mime="application/octet-stream"):
    if isinstance(value, bytes):
        if not value:
            raise ValueError("File lama kosong.")
        if len(value) > MAX_FILE_BYTES:
            raise ValueError("Ukuran file lama melebihi batas 10 MB.")
        return fallback_mime, value
    if not isinstance(value, str) or not value:
        return None, None
    if value.startswith("/api/"):
        return None, None
    if value.startswith("https://"):
        return _download_remote_file(value)
    if value.startswith("http://"):
        raise ValueError("URL file lama harus menggunakan HTTPS.")
    mime_type, content = decode_base64_payload(value, fallback_mime)
    return mime_type, content


def _store(file_id, value, mime_type="application/octet-stream", image=False, dry_run=False):
    source_mime = mime_type
    if value is not None:
        source_mime, content = _decode_payload(value, mime_type)
    else:
        content = None
    if content is None:
        return None, source_mime
    if image:
        content = decode_image(
            "data:{};base64,{}".format(
                source_mime or "image/jpeg",
                base64.b64encode(content).decode("ascii"),
            )
        )
        source_mime = "image/jpeg"
    if not dry_run:
        write_file(file_id, content)
    return len(content), source_mime


def _load_attachments(connection):
    rows = connection.execute(
        text(
            """
            SELECT id, task_id, sort_order, name, mime_type, content, url,
                   size_bytes, added_by, created_at, extra_data
            FROM task_attachments
            """
        )
    ).mappings()
    return {str(row["id"]): dict(row) for row in rows}


def _backfill_task_rows(connection, rows, dry_run, counts):
    for row in rows.values():
        file_id = str(row["id"])
        payload = row.get("content")
        if payload is None and row.get("url") and not str(row["url"]).startswith("/api/task-attachments/"):
            payload = row["url"]
        if payload is None:
            if not file_path(file_id).is_file():
                counts["files_missing"] += 1
            continue
        size, mime_type = _store(
            file_id,
            payload,
            row.get("mime_type") or "application/octet-stream",
            dry_run=dry_run,
        )
        counts["files_to_store"] += 1
        if not dry_run:
            connection.execute(
                text(
                    """
                    UPDATE task_attachments
                    SET url = :url, size_bytes = :size, mime_type = :mime,
                        content = NULL
                    WHERE id = :id
                    """
                ),
                {
                    "id": file_id,
                    "url": f"/api/task-attachments/{file_id}",
                    "size": size,
                    "mime": mime_type,
                },
            )
            row["url"] = f"/api/task-attachments/{file_id}"
            row["size_bytes"] = size
            row["mime_type"] = mime_type
            row["content"] = None


def _task_metadata(connection, task_id, attachment, sort_order, rows, dry_run, counts):
    if not isinstance(attachment, dict):
        raise ValueError("Metadata lampiran task lama tidak valid.")
    item = dict(attachment)
    file_id = str(item.get("attachmentId") or _stable_id("task", task_id, sort_order))
    payload = item.get("dataUri") or item.get("base64") or item.get("fileUrl")
    if payload is None and str(item.get("url") or "").startswith(("data:", "https://", "http://")):
        payload = item["url"]

    row = rows.get(file_id)
    mime_type = item.get("mimeType") or (row or {}).get("mime_type") or "application/octet-stream"
    if payload is not None:
        _, mime_type = _store(file_id, payload, mime_type, dry_run=dry_run)
        counts["files_to_store"] += 1
        url = f"/api/task-attachments/{file_id}"
        if not dry_run:
            connection.execute(
                text(
                    """
                    INSERT INTO task_attachments
                        (id, task_id, sort_order, name, mime_type, url, size_bytes,
                         added_by, created_at, extra_data)
                    VALUES
                        (:id, :task_id, :sort_order, :name, :mime, :url, :size,
                         :added_by, :created_at, CAST(:extra AS jsonb))
                    ON CONFLICT (id) DO UPDATE SET
                        name = EXCLUDED.name, mime_type = EXCLUDED.mime_type,
                        url = EXCLUDED.url, size_bytes = EXCLUDED.size_bytes,
                        added_by = EXCLUDED.added_by, created_at = EXCLUDED.created_at,
                        extra_data = EXCLUDED.extra_data, content = NULL
                    """
                ),
                {
                    "id": file_id,
                    "task_id": task_id,
                    "sort_order": sort_order,
                    "name": item.get("name") or "attachment",
                    "mime": mime_type,
                    "url": url,
                    "size": size,
                    "added_by": item.get("addedBy"),
                    "created_at": item.get("createdAt"),
                    "extra": json.dumps({}),
                },
            )
            rows[file_id] = {
                "id": file_id,
                "task_id": task_id,
                "sort_order": sort_order,
                "name": item.get("name") or "attachment",
                "mime_type": mime_type,
                "url": url,
                "size_bytes": size,
                "added_by": item.get("addedBy"),
                "created_at": item.get("createdAt"),
                "extra_data": {},
                "content": None,
            }
    elif row:
        size = row.get("size_bytes")
        url = f"/api/task-attachments/{file_id}"
        if row.get("content") is None and not file_path(file_id).is_file():
            counts["files_missing"] += 1
    else:
        existing_url = item.get("url")
        if existing_url and str(existing_url).startswith(("/api/task-attachments/",)):
            url = existing_url
            size = item.get("sizeBytes") or item.get("size")
        elif existing_url or item.get("attachmentId"):
            raise ValueError("Metadata task menunjuk file yang tidak ada pada filesystem.")
        else:
            raise ValueError("Lampiran task tidak memiliki konten atau URL file.")

    for key in ("dataUri", "base64", "fileUrl"):
        item.pop(key, None)
    item["attachmentId"] = file_id
    item["url"] = url
    item["downloadUrl"] = url
    item["mimeType"] = mime_type
    if size is not None:
        item["sizeBytes"] = size
    return item


def _backfill_tasks(connection, rows, dry_run, counts):
    tasks = connection.execute(text("SELECT id, attachments FROM tasks")).mappings()
    for task in tasks:
        attachments = task["attachments"] or []
        if not isinstance(attachments, list):
            continue
        updated = [
            _task_metadata(connection, str(task["id"]), item, index, rows, dry_run, counts)
            for index, item in enumerate(attachments)
        ]
        if not dry_run and updated != attachments:
            connection.execute(
                text("UPDATE tasks SET attachments = CAST(:attachments AS jsonb) WHERE id = :id"),
                {"id": task["id"], "attachments": json.dumps(updated)},
            )


def _load_trip_attachments(connection):
    rows = connection.execute(
        text(
            """
            SELECT id, claim_id, user_id, name, mime_type, base64, content, url, extra_data
            FROM business_trip_attachments
            """
        )
    ).mappings()
    return {str(row["id"]): dict(row) for row in rows}


def _backfill_trip_rows(connection, rows, dry_run, counts):
    for row in rows.values():
        file_id = str(row["id"])
        payload = row.get("content") or row.get("base64")
        if payload is None and row.get("url") and not str(row["url"]).startswith("/api/business-trip/attachments/"):
            payload = row["url"]
        if payload is None:
            if not file_path(file_id).is_file():
                counts["files_missing"] += 1
            continue
        _, mime_type = _store(
            file_id,
            payload,
            row.get("mime_type") or "application/octet-stream",
            dry_run=dry_run,
        )
        counts["files_to_store"] += 1
        if not dry_run:
            connection.execute(
                text(
                    """
                    UPDATE business_trip_attachments
                    SET url = :url, mime_type = :mime, base64 = NULL, content = NULL
                    WHERE id = :id
                    """
                ),
                {
                    "id": file_id,
                    "url": f"/api/business-trip/attachments/{file_id}",
                    "mime": mime_type,
                },
            )
            row["url"] = f"/api/business-trip/attachments/{file_id}"
            row["base64"] = None
            row["content"] = None


def _trip_metadata(connection, claim_id, receipt, sort_order, rows, dry_run, counts):
    if not isinstance(receipt, dict):
        raise ValueError("Metadata lampiran perjalanan lama tidak valid.")
    item = dict(receipt)
    file_id = str(item.get("attachmentId") or "")
    payload = item.get("base64") or item.get("dataUri") or item.get("fileUrl")
    if payload is None and str(item.get("url") or "").startswith(("data:", "https://", "http://")):
        payload = item["url"]

    row = rows.get(file_id) if file_id else None
    if not file_id:
        file_id = _stable_id("trip", claim_id, sort_order)
    mime_type = item.get("mimeType") or (row or {}).get("mime_type") or "application/octet-stream"
    if payload is not None:
        _, mime_type = _store(file_id, payload, mime_type, dry_run=dry_run)
        counts["files_to_store"] += 1
        url = f"/api/business-trip/attachments/{file_id}"
        if not dry_run:
            connection.execute(
                text(
                    """
                    INSERT INTO business_trip_attachments
                        (id, claim_id, user_id, name, mime_type, url, extra_data)
                    VALUES
                        (:id, :claim_id, :user_id, :name, :mime, :url, CAST(:extra AS jsonb))
                    ON CONFLICT (id) DO UPDATE SET
                        name = EXCLUDED.name, mime_type = EXCLUDED.mime_type,
                        url = EXCLUDED.url, extra_data = EXCLUDED.extra_data,
                        content = NULL, base64 = NULL
                    """
                ),
                {
                    "id": file_id,
                    "claim_id": claim_id,
                    "user_id": item.get("userId") or (row or {}).get("user_id"),
                    "name": item.get("name") or "attachment",
                    "mime": mime_type,
                    "url": url,
                    "extra": json.dumps({}),
                },
            )
            rows[file_id] = {
                "id": file_id,
                "claim_id": claim_id,
                "user_id": item.get("userId") or (row or {}).get("user_id"),
                "name": item.get("name") or "attachment",
                "mime_type": mime_type,
                "url": url,
                "content": None,
                "base64": None,
            }
    elif row:
        url = f"/api/business-trip/attachments/{file_id}"
        if (row.get("content") is None and row.get("base64") is None) and not file_path(file_id).is_file():
            counts["files_missing"] += 1
    else:
        existing_url = item.get("url")
        if existing_url and str(existing_url).startswith("/api/business-trip/attachments/"):
            url = existing_url
        else:
            raise ValueError("Lampiran perjalanan tidak memiliki konten atau file pada filesystem.")

    for key in ("base64", "dataUri", "fileUrl"):
        item.pop(key, None)
    item["attachmentId"] = file_id
    item["url"] = url
    item["mimeType"] = mime_type
    return item


def _backfill_trips(connection, rows, dry_run, counts):
    trips = connection.execute(text("SELECT id, receipts FROM business_trips")).mappings()
    for trip in trips:
        receipts = trip["receipts"] or []
        if not isinstance(receipts, list):
            continue
        updated = [
            _trip_metadata(connection, str(trip["id"]), item, index, rows, dry_run, counts)
            for index, item in enumerate(receipts)
        ]
        if not dry_run and updated != receipts:
            connection.execute(
                text("UPDATE business_trips SET receipts = CAST(:receipts AS jsonb) WHERE id = :id"),
                {"id": trip["id"], "receipts": json.dumps(updated)},
            )


def _backfill_leave_certificates(connection, dry_run, counts):
    rows = connection.execute(
        text("SELECT id, doctor_certificate FROM leave_requests WHERE doctor_certificate IS NOT NULL")
    ).mappings()
    for row in rows:
        value = row["doctor_certificate"]
        try:
            certificate = json.loads(value)
        except (TypeError, json.JSONDecodeError):
            certificate = value
        if isinstance(certificate, str):
            if certificate.startswith("/api/"):
                file_id = certificate.rsplit("/", 1)[-1]
                if not file_path(file_id).is_file():
                    counts["files_missing"] += 1
                continue
            certificate = {"dataUri": certificate}
        if not isinstance(certificate, dict):
            continue
        payload = certificate.get("dataUri") or certificate.get("base64") or certificate.get("url")
        if not payload:
            continue
        if isinstance(payload, str) and payload.startswith("/api/"):
            file_id = payload.rsplit("/", 1)[-1]
            if not file_path(file_id).is_file():
                counts["files_missing"] += 1
            continue
        file_id = str(certificate.get("attachmentId") or _stable_id("leave", row["id"]))
        _, mime_type = _store(file_id, payload, certificate.get("mimeType") or "application/octet-stream", dry_run=dry_run)
        counts["files_to_store"] += 1
        normalized = {
            "name": certificate.get("name") or "surat-dokter",
            "mimeType": mime_type,
            "url": f"/api/leave-requests/{row['id']}/attachments/{file_id}",
        }
        if not dry_run:
            connection.execute(
                text("UPDATE leave_requests SET doctor_certificate = :certificate WHERE id = :id"),
                {"id": row["id"], "certificate": json.dumps(normalized)},
            )


def _backfill_user_images(connection, dry_run, counts):
    rows = connection.execute(text("SELECT id, uid, extra_data FROM users")).mappings()
    for row in rows:
        extra = dict(row["extra_data"] or {})
        changed = False
        owner_id = str(row["uid"] or row["id"])
        for field, route in (
            ("photoURL", "profile"),
            ("facePhotoURL", "face"),
        ):
            value = extra.get(field)
            if not isinstance(value, str) or not value:
                continue
            if value.startswith("/api/"):
                file_id = value.rsplit("/", 1)[-1]
                if not file_path(file_id).is_file():
                    counts["files_missing"] += 1
                continue
            file_id = _stable_id(route, owner_id)
            endpoint = f"/api/{route}/photos/{owner_id}/{file_id}"
            if route == "profile":
                endpoint = f"/api/profile/photos/{owner_id}/{file_id}"
            _store(file_id, value, "image/jpeg", image=True, dry_run=dry_run)
            extra[field] = endpoint
            changed = True
            counts["files_to_store"] += 1
        if changed and not dry_run:
            connection.execute(
                text("UPDATE users SET extra_data = CAST(:extra AS jsonb) WHERE id = :id"),
                {"id": row["id"], "extra": json.dumps(extra)},
            )


def _backfill_attendance_images(connection, dry_run, counts):
    rows = connection.execute(text("SELECT id, extra_data FROM attendances")).mappings()
    image_fields = ("photoURL", "selfieURL", "imageURL", "facePhotoURL")
    for row in rows:
        extra = dict(row["extra_data"] or {})
        changed = False
        for field in image_fields:
            value = extra.get(field)
            if not isinstance(value, str) or not value:
                continue
            file_id = str(row["id"])
            if value.startswith("/api/"):
                stored_id = value.rsplit("/", 1)[-1]
                if not file_path(stored_id).is_file():
                    counts["files_missing"] += 1
                continue
            _store(file_id, value, "image/jpeg", image=True, dry_run=dry_run)
            extra[field] = f"/api/attendance/photos/{file_id}"
            changed = True
            counts["files_to_store"] += 1
        if changed and not dry_run:
            connection.execute(
                text("UPDATE attendances SET extra_data = CAST(:extra AS jsonb) WHERE id = :id"),
                {"id": row["id"], "extra": json.dumps(extra)},
            )


def _remaining_payload_count(connection):
    query = text(
        """
        SELECT
            (SELECT COUNT(*) FROM task_attachments WHERE content IS NOT NULL)
          + (SELECT COUNT(*) FROM business_trip_attachments
             WHERE content IS NOT NULL OR base64 IS NOT NULL)
          + (SELECT COUNT(*) FROM tasks
             WHERE lower(COALESCE(attachments::text, '')) LIKE '%data:%')
          + (SELECT COUNT(*) FROM business_trips
             WHERE lower(COALESCE(receipts::text, '')) LIKE '%data:%')
          + (SELECT COUNT(*) FROM leave_requests
             WHERE lower(COALESCE(doctor_certificate, '')) LIKE '%data:%')
          + (SELECT COUNT(*) FROM users
             WHERE lower(COALESCE(extra_data::text, '')) LIKE '%data:%')
          + (SELECT COUNT(*) FROM attendances
             WHERE lower(COALESCE(extra_data::text, '')) LIKE '%data:%')
        """
    )
    return int(connection.execute(query).scalar_one())


def run(dry_run):
    counts = {"files_to_store": 0, "files_missing": 0}
    with engine.connect() as connection:
        transaction = connection.begin()
        try:
            if dry_run:
                connection.execute(text("SET TRANSACTION READ ONLY"))
            task_rows = _load_attachments(connection)
            trip_rows = _load_trip_attachments(connection)
            _backfill_task_rows(connection, task_rows, dry_run, counts)
            _backfill_tasks(connection, task_rows, dry_run, counts)
            _backfill_trip_rows(connection, trip_rows, dry_run, counts)
            _backfill_trips(connection, trip_rows, dry_run, counts)
            _backfill_leave_certificates(connection, dry_run, counts)
            _backfill_user_images(connection, dry_run, counts)
            _backfill_attendance_images(connection, dry_run, counts)
            counts["remaining_payload_rows"] = _remaining_payload_count(connection)
            if counts["files_missing"]:
                raise RuntimeError(
                    f"{counts['files_missing']} file metadata records point to files missing from storage."
                )
            if not dry_run and counts["remaining_payload_rows"]:
                raise RuntimeError(
                    f"{counts['remaining_payload_rows']} rows still contain data URI or binary payloads."
                )
            if dry_run:
                transaction.rollback()
            else:
                transaction.commit()
        except Exception:
            transaction.rollback()
            raise
    return counts


def main():
    parser = argparse.ArgumentParser(
        description="Backfill PostgreSQL attachment payloads to persistent filesystem storage."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Inspect and validate without writes (default).")
    mode.add_argument("--apply", action="store_true", help="Write files and replace database payloads with URLs.")
    args = parser.parse_args()
    result = run(dry_run=not args.apply)
    label = "DRY RUN" if not args.apply else "APPLY"
    print(f"{label} selesai: {result}")


if __name__ == "__main__":
    main()
