from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import json
import os
import re
import uuid
import urllib.request
from urllib.parse import urlparse
from datetime import date, datetime, timezone
from decimal import Decimal
from io import BytesIO
from typing import Any

from firebase_admin import firestore
import psycopg
from PIL import Image, ImageOps

if __package__:
    from .migration_common import initialize_firebase
else:
    from migration_common import initialize_firebase

TARGET_TABLES = (
    "users",
    "clients",
    "offices",
    "projects",
    "tasks",
    "task_attachments",
    "task_daily_reports",
    "task_backlogs",
    "task_backlog_history",
    "attendances",
    "leave_requests",
    "business_trips",
    "business_trip_attachments",
    "approval_history",
    "otp_codes",
)

db: Any = None
conn: Any = None
cursor: Any = None
DRY_RUN = False
MAX_MIGRATION_FILE_BYTES = 10 * 1024 * 1024

JSONB_COLUMNS = {
    "attachments",
    "client_ids",
    "client_names",
    "extra_data",
    "receipts",
    "shared_assignees",
}


class DryRunCursor:
    _insert_statement = re.compile(
        r"\bINSERT\s+INTO\s+([a-z_][a-z0-9_]*)\s*\((.*?)\)\s*VALUES",
        re.IGNORECASE | re.DOTALL,
    )
    _update_columns = re.compile(
        r"\bON\s+CONFLICT\b.*?\bDO\s+UPDATE\s+SET(.*?);",
        re.IGNORECASE | re.DOTALL,
    )

    def __init__(
        self,
        existing_ids: dict[str, set[str]],
        row_reader=None,
        conflict_policy: str | None = None,
    ):
        self.existing_ids = existing_ids
        self.row_reader = row_reader
        self.conflict_policy = conflict_policy
        self.seen_ids: dict[str, set[str]] = {}
        self.counts: dict[str, dict[str, int]] = {}
        self.field_differences: dict[str, dict[str, int]] = {}
        self.conflict_update_columns: dict[str, set[str]] = {}

    def execute(self, query: str, params: tuple[Any, ...]) -> None:
        match = self._insert_statement.search(query)
        if match is None:
            raise ValueError("Dry-run menolak query selain INSERT yang dikenal.")

        table = match.group(1).lower()
        columns = [column.strip().lower() for column in match.group(2).split(",")]
        if table not in self.existing_ids:
            raise ValueError(f"Tabel target {table!r} tidak termasuk daftar migrasi.")
        if query.count("%s") != len(params) or len(columns) != len(params):
            raise ValueError(f"Jumlah parameter tidak cocok untuk tabel {table!r}.")

        for column in columns:
            if not re.fullmatch(r"[a-z_][a-z0-9_]*", column):
                raise ValueError(f"Nama kolom tidak valid dalam dry-run: {column!r}.")

        metrics = self.counts.setdefault(
            table,
            {"source": 0, "would_insert": 0, "would_upsert": 0, "duplicate_source_id": 0},
        )
        metrics["source"] += 1
        document_id = str(params[0])
        seen_ids = self.seen_ids.setdefault(table, set())
        if document_id in seen_ids:
            metrics["duplicate_source_id"] += 1
            return

        seen_ids.add(document_id)
        if document_id in self.existing_ids[table]:
            metrics["would_upsert"] += 1
            self._compare_existing_row(table, columns, params, query, document_id)
        else:
            metrics["would_insert"] += 1

    def _compare_existing_row(
        self,
        table: str,
        columns: list[str],
        params: tuple[Any, ...],
        query: str,
        document_id: str,
    ) -> None:
        if self.row_reader is None:
            return

        target_row = self.row_reader(table, columns, document_id)
        if target_row is None:
            raise RuntimeError(f"Target ID {document_id!r} hilang saat dry-run.")

        update_match = self._update_columns.search(query)
        if self.conflict_policy == "insert-only":
            update_columns = set()
        elif self.conflict_policy == "firestore-wins":
            update_columns = set(columns) - {"id"}
        else:
            update_columns = (
                set(
                    re.findall(
                        r"(?m)^\s*([a-z_][a-z0-9_]*)\s*=",
                        update_match.group(1),
                    )
                )
                if update_match
                else set()
            )
        self.conflict_update_columns[table] = update_columns
        table_differences = self.field_differences.setdefault(table, {})

        for column, source_value in zip(columns, params):
            if column == "id" or column not in target_row:
                continue
            target_value = target_row[column]
            if _comparison_value(column, source_value) != _comparison_value(
                column, target_value
            ):
                table_differences[column] = table_differences.get(column, 0) + 1

    def close(self) -> None:
        pass


def _comparison_value(column: str, value: Any) -> Any:
    if column in JSONB_COLUMNS and isinstance(value, str):
        value = json.loads(value)
    return _normalize_nested_value(value)


def _normalize_nested_value(value: Any) -> Any:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        return Decimal(str(value))
    if isinstance(value, list):
        return tuple(_normalize_nested_value(item) for item in value)
    if isinstance(value, dict):
        return {
            key: _normalize_nested_value(item)
            for key, item in value.items()
        }
    return value


class DryRunConnection:
    def commit(self) -> None:
        pass

    def rollback(self) -> None:
        pass

    def close(self) -> None:
        pass


class ApplyCursor:
    def __init__(self, cursor, conflict_policy: str):
        self.cursor = cursor
        self.conflict_policy = conflict_policy

    def execute(self, query: str, params: tuple[Any, ...]):
        return self.cursor.execute(
            _apply_conflict_policy(query, self.conflict_policy),
            params,
        )

    def close(self) -> None:
        self.cursor.close()


def _apply_conflict_policy(query: str, conflict_policy: str) -> str:
    clause = re.search(
        r"(?P<prefix>\bON\s+CONFLICT\s*(?:\([^)]*\))?\s*)"
        r"DO\s+UPDATE\s+SET.*?;",
        query,
        re.IGNORECASE | re.DOTALL,
    )
    if clause is None:
        return query
    if conflict_policy == "insert-only":
        replacement = clause.group("prefix") + "DO NOTHING;"
    elif conflict_policy == "firestore-wins":
        insert = DryRunCursor._insert_statement.search(query)
        if insert is None:
            raise ValueError("Cannot determine inserted columns for conflict handling.")
        columns = [column.strip().lower() for column in insert.group(2).split(",")]
        update_columns = [column for column in columns if column != "id"]
        assignments = ",\n".join(
            f"        {column} = EXCLUDED.{column}" for column in update_columns
        )
        replacement = clause.group("prefix") + f"DO UPDATE SET\n{assignments};"
    else:
        raise ValueError(f"Unknown conflict policy: {conflict_policy!r}.")
    return query[: clause.start()] + replacement + query[clause.end() :]


def _normalize_database_url(database_url: str) -> str:
    return database_url.replace("postgresql+psycopg://", "postgresql://", 1)


class ReadOnlyTarget:
    def __init__(self, database_url: str):
        self.connection = psycopg.connect(
            _normalize_database_url(database_url),
            options="-c default_transaction_read_only=on",
        )
        self.existing_ids: dict[str, set[str]] = {}
        self.columns_by_table: dict[str, dict[str, str]] = {}
        self.schema_gaps: set[str] = set()
        for table in TARGET_TABLES:
            with self.connection.cursor() as read_cursor:
                read_cursor.execute(
                    """
                    SELECT column_name, data_type
                    FROM information_schema.columns
                    WHERE table_schema = current_schema() AND table_name = %s
                    """,
                    (table,),
                )
                self.columns_by_table[table] = {
                    row[0]: row[1] for row in read_cursor.fetchall()
                }

            if not self.columns_by_table[table]:
                if table == "task_attachments":
                    self.schema_gaps.add(table)
                    self.existing_ids[table] = set()
                    continue
                raise RuntimeError(f"Tabel target PostgreSQL tidak ditemukan: {table}.")

            with self.connection.cursor() as read_cursor:
                read_cursor.execute(f"SELECT id FROM {table}")
                self.existing_ids[table] = {str(row[0]) for row in read_cursor}

        if self.columns_by_table["business_trip_attachments"].get("url") != "text":
            self.schema_gaps.add("business_trip_attachments.url TEXT")

    def read_row(self, table: str, columns: list[str], document_id: str):
        available_columns = [
            column for column in columns if column in self.columns_by_table[table]
        ]
        if not available_columns:
            return None
        column_list = ", ".join(available_columns)
        with self.connection.cursor() as read_cursor:
            read_cursor.execute(
                f"SELECT {column_list} FROM {table} WHERE id = %s",
                (document_id,),
            )
            row = read_cursor.fetchone()
        return dict(zip(available_columns, row)) if row is not None else None

    def close(self) -> None:
        self.connection.close()


def _report_collection(index: int, name: str, count: int) -> None:
    action = "terbaca (dry-run)" if DRY_RUN else "ditulis"
    print(f"[{index:02}/14] {name}: {count} dokumen {action}.")


def _validate_legacy_storage_url(value: str) -> None:
    parsed = urlparse(value)
    hostname = (parsed.hostname or "").lower()
    allowed_host = (
        hostname == "firebasestorage.googleapis.com"
        or hostname == "storage.googleapis.com"
        or hostname.endswith(".firebasestorage.app")
        or hostname.endswith(".googleusercontent.com")
    )
    if parsed.scheme != "https" or not allowed_host:
        raise ValueError("Legacy file URL is not from an approved HTTPS storage host.")


class _StorageRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        _validate_legacy_storage_url(new_url)
        return super().redirect_request(request, response, code, message, headers, new_url)


def _download_legacy_storage_file(value: str) -> tuple[bytes, str | None]:
    _validate_legacy_storage_url(value)
    opener = urllib.request.build_opener(_StorageRedirectHandler())
    request = urllib.request.Request(value, headers={"User-Agent": "TriCiptaIntegra-file-migration"})
    with opener.open(request, timeout=30) as response:
        _validate_legacy_storage_url(response.geturl())
        content = response.read(MAX_MIGRATION_FILE_BYTES + 1)
        mime_type = response.headers.get_content_type()
    if len(content) > MAX_MIGRATION_FILE_BYTES:
        raise ValueError("Attachment exceeds the 10 MB filesystem storage limit.")
    if not content:
        raise ValueError("Downloaded attachment is empty.")
    return content, mime_type


def decode_attachment_payload(value):
    if value is None or value == "":
        return None, None
    if not isinstance(value, str):
        raise TypeError(f"Unsupported attachment payload type: {type(value).__name__}.")

    mime_type = None
    payload = value
    if value.startswith("data:"):
        header, separator, payload = value.partition(",")
        if not separator or ";base64" not in header:
            raise ValueError("Invalid base64 data URI in attachment.")
        mime_type = header[5:].split(";", 1)[0] or None
    elif value.startswith("https://"):
        return _download_legacy_storage_file(value)
    elif value.startswith("http://"):
        raise ValueError("Legacy file URL must use HTTPS.")

    try:
        content = base64.b64decode("".join(payload.split()), validate=True)
    except (binascii.Error, ValueError) as error:
        raise ValueError("Invalid base64 attachment payload.") from error
    if len(content) > MAX_MIGRATION_FILE_BYTES:
        raise ValueError("Attachment exceeds the 10 MB filesystem storage limit.")
    return content, mime_type


def _migration_file_path(file_id: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", file_id):
        raise ValueError("Invalid generated attachment ID.")
    configured = os.getenv("APP_FILE_STORAGE_DIR")
    root = (
        os.path.abspath(os.path.expanduser(configured))
        if configured
        else os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "uploads"))
    )
    os.makedirs(root, exist_ok=True)
    return os.path.join(root, file_id)


def _store_migration_file(file_id: str, content: bytes) -> None:
    destination = _migration_file_path(file_id)
    temporary = destination + "." + uuid.uuid4().hex + ".tmp"
    try:
        with open(temporary, "wb") as file:
            file.write(content)
        os.replace(temporary, destination)
    except OSError:
        if os.path.exists(temporary):
            os.remove(temporary)
        raise


def _migrate_image_value(value: Any, file_id: str, file_url: str) -> str:
    if not isinstance(value, str) or not value:
        return clean_str(value)
    if value.startswith("/api/"):
        return value
    content, _ = decode_attachment_payload(value)
    if content is None:
        return clean_str(value)
    try:
        with Image.open(BytesIO(content)) as image:
            if image.width * image.height > 25_000_000:
                raise ValueError("Image resolution exceeds the migration limit.")
            image = ImageOps.exif_transpose(image).convert("RGB")
            output = BytesIO()
            image.save(output, format="JPEG", quality=85, optimize=True)
            normalized = output.getvalue()
    except (OSError, ValueError) as error:
        raise ValueError("Legacy image payload is invalid.") from error
    if len(normalized) > MAX_MIGRATION_FILE_BYTES:
        raise ValueError("Image exceeds the 10 MB filesystem storage limit.")
    if not DRY_RUN:
        _store_migration_file(file_id, normalized)
    return file_url


def _migrate_leave_certificate(value: Any, record_id: str) -> str | None:
    if not value:
        return None
    if isinstance(value, str):
        try:
            certificate = json.loads(value)
        except json.JSONDecodeError:
            certificate = value
    else:
        certificate = value
    if isinstance(certificate, str):
        if certificate.startswith("/api/"):
            return certificate
        certificate = {"dataUri": certificate}
    if not isinstance(certificate, dict):
        raise ValueError("Leave certificate metadata must be an object or URL.")
    payload = certificate.get("dataUri") or certificate.get("base64") or certificate.get("url")
    if not payload:
        return json.dumps(certificate, default=str)
    if isinstance(payload, str) and payload.startswith("/api/"):
        return json.dumps(certificate, default=str)
    file_id = hashlib.md5(f"leave-certificate:{record_id}".encode("utf-8")).hexdigest()
    url = f"/api/leave-requests/{record_id}/attachments/{file_id}"
    content, mime_type = decode_attachment_payload(payload)
    if content and not DRY_RUN:
        _store_migration_file(file_id, content)
    normalized = {
        "name": clean_str(certificate.get("name")) or "surat-dokter",
        "mimeType": clean_str(certificate.get("mimeType") or mime_type) or "application/octet-stream",
        "url": url,
    }
    return json.dumps(normalized, default=str)


def _stable_task_attachment_id(task_id: str, sort_order: int) -> str:
    return hashlib.md5(f"{task_id}:{sort_order}".encode("utf-8")).hexdigest()


def _stable_inline_trip_attachment_id(claim_id: str, sort_order: int) -> str:
    return hashlib.md5(f"trip-inline:{claim_id}:{sort_order}".encode("utf-8")).hexdigest()


def _verify_attachment_schema(connection) -> None:
    required = {
        "business_trip_attachments": {
            "url": "text",
        },
        "task_attachments": {
            "id": "character varying",
            "task_id": "character varying",
            "sort_order": "integer",
            "name": "character varying",
            "mime_type": "character varying",
            "url": "text",
            "size_bytes": "integer",
            "added_by": "character varying",
            "created_at": "timestamp with time zone",
            "extra_data": "jsonb",
        },
    }
    missing = []
    with connection.cursor() as schema_cursor:
        for table, columns in required.items():
            schema_cursor.execute(
                """
                SELECT column_name, data_type
                FROM information_schema.columns
                WHERE table_schema = current_schema() AND table_name = %s
                """,
                (table,),
            )
            actual = {row[0]: row[1] for row in schema_cursor.fetchall()}
            for column, expected_type in columns.items():
                if actual.get(column) != expected_type:
                    missing.append(f"{table}.{column} ({expected_type})")
    if missing:
        raise RuntimeError(
            "Skema penyimpanan lampiran berbasis URL belum siap; belum ada data "
            "yang ditulis. Kolom belum sesuai: " + ", ".join(missing)
        )

# ==============================================================================
# 2. FUNGSI HELPER KONVERSI TIPE DATA
# ==============================================================================
def parse_timestamp(val):
    if not val or val == "":
        return None
    if isinstance(val, datetime):
        return val
    if isinstance(val, str):
        try:
            return datetime.fromisoformat(val)
        except ValueError as error:
            raise ValueError("Invalid timestamp string in Firestore data.") from error
    raise TypeError(f"Unsupported timestamp type: {type(val).__name__}.")

def parse_date(val):
    if not val or val == "":
        return None
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    if isinstance(val, str):
        try:
            return datetime.strptime(val[:10], "%Y-%m-%d").date()
        except ValueError as error:
            raise ValueError("Invalid date string in Firestore data.") from error
    raise TypeError(f"Unsupported date type: {type(val).__name__}.")

def parse_int(val, default=None):
    if val is None or val == "":
        return default
    try:
        return int(val)
    except (ValueError, TypeError) as error:
        raise ValueError(f"Invalid integer type: {type(val).__name__}.") from error

def parse_float(val, default=None):
    if val is None or val == "":
        return default
    try:
        return float(val)
    except (ValueError, TypeError) as error:
        raise ValueError(f"Invalid numeric type: {type(val).__name__}.") from error

def clean_str(val):
    return None if val == "" else val

def parse_bool(val, default=False):
    if val is None or val == "":
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        normalized = val.strip().lower()
        if normalized in {"true", "1"}:
            return True
        if normalized in {"false", "0"}:
            return False
    if isinstance(val, int) and val in (0, 1):
        return bool(val)
    raise ValueError(f"Invalid boolean type: {type(val).__name__}.")

def parse_float_array(val):
    if val is None:
        return None
    if not isinstance(val, list):
        raise TypeError(f"Expected list for float array, got {type(val).__name__}.")
    if any(item is None or item == "" for item in val):
        raise ValueError("Float arrays cannot contain empty values.")
    return [parse_float(item) for item in val]

def parse_text_array(val, default=None):
    if val is None:
        return [] if default is None else default
    if not isinstance(val, list) or not all(isinstance(item, str) for item in val):
        raise TypeError(f"Expected list of strings, got {type(val).__name__}.")
    return val

def prepare_task_attachments(task_id, raw_attachments, persist_files=False):
    if raw_attachments is None:
        return [], []
    if not isinstance(raw_attachments, list):
        raise TypeError("Task attachments must be a list.")

    metadata_items = []
    insert_values = []
    for sort_order, raw_attachment in enumerate(raw_attachments):
        if not isinstance(raw_attachment, dict):
            raise TypeError("Task attachment entry must be an object.")

        attachment = dict(raw_attachment)
        payload = (
            attachment.get("dataUri")
            or attachment.get("base64")
            or (
                attachment.get("fileUrl")
                if str(attachment.get("fileUrl") or "").startswith(("data:", "https://", "http://"))
                else (
                    attachment.get("url")
                    if str(attachment.get("url") or "").startswith(("https://", "http://"))
                    else None
                )
            )
        )
        content, data_uri_mime = decode_attachment_payload(
            payload
        )
        attachment_id = clean_str(attachment.get("attachmentId"))
        if not attachment_id:
            attachment_id = _stable_task_attachment_id(task_id, sort_order)

        mime_type = clean_str(attachment.get("mimeType") or data_uri_mime)
        size_bytes = parse_int(attachment.get("size"), default=None)
        created_at = parse_timestamp(attachment.get("createdAt"))
        url = f"/api/task-attachments/{attachment_id}" if content else clean_str(attachment.get("url"))
        if url and not url.startswith("/api/task-attachments/"):
            raise ValueError("Task attachment URL is not stored in the application filesystem.")
        if content and persist_files:
            _store_migration_file(attachment_id, content)

        metadata = dict(attachment)
        metadata.pop("dataUri", None)
        metadata.pop("base64", None)
        metadata.pop("fileUrl", None)
        metadata["attachmentId"] = attachment_id
        if url:
            metadata["url"] = url
            metadata["downloadUrl"] = url
        if mime_type:
            metadata["mimeType"] = mime_type
        metadata_items.append(metadata)

        extra_data = {
            key: value
            for key, value in attachment.items()
            if key
            not in {
                "attachmentId",
                "dataUri",
                "base64",
                "fileUrl",
                "name",
                "mimeType",
                "size",
                "addedBy",
                "createdAt",
                "url",
            }
        }
        insert_values.append(
            (
                attachment_id,
                task_id,
                sort_order,
                clean_str(attachment.get("name")),
                mime_type,
                url,
                size_bytes,
                clean_str(attachment.get("addedBy")),
                created_at,
                json.dumps(extra_data, default=str),
            )
        )

    return metadata_items, insert_values


def prepare_business_trip_receipts(claim_id, user_id, raw_receipts, persist_files=False):
    if raw_receipts is None:
        return [], []
    if not isinstance(raw_receipts, list):
        raise TypeError("Business trip receipts must be a list.")

    metadata_items = []
    insert_values = []
    for sort_order, raw_receipt in enumerate(raw_receipts):
        if not isinstance(raw_receipt, dict):
            raise TypeError("Business trip receipt entry must be an object.")

        receipt = dict(raw_receipt)
        payload = (
            receipt.get("base64")
            or receipt.get("dataUri")
            or (
                receipt.get("fileUrl")
                if str(receipt.get("fileUrl") or "").startswith(("data:", "https://", "http://"))
                else (
                    receipt.get("url")
                    if str(receipt.get("url") or "").startswith(("https://", "http://"))
                    else None
                )
            )
        )
        url = clean_str(receipt.get("url"))
        content, data_uri_mime = decode_attachment_payload(payload)
        attachment_id = clean_str(receipt.get("attachmentId"))
        has_payload = payload not in (None, "")
        should_store = has_payload or bool(attachment_id and url)
        if should_store and not attachment_id:
            attachment_id = _stable_inline_trip_attachment_id(claim_id, sort_order)

        if should_store:
            mime_type = clean_str(receipt.get("mimeType") or data_uri_mime)
            url = f"/api/business-trip/attachments/{attachment_id}" if content else url
            if not url or not url.startswith("/api/business-trip/attachments/"):
                raise ValueError("Business trip attachment URL is not stored in the application filesystem.")
            if content and persist_files:
                _store_migration_file(attachment_id, content)
            extra_data = {
                key: value
                for key, value in receipt.items()
                if key
                not in {
                    "attachmentId",
                    "base64",
                    "dataUri",
                    "fileUrl",
                    "name",
                    "mimeType",
                    "url",
                }
            }
            insert_values.append(
                (
                    attachment_id,
                    claim_id,
                    user_id,
                    clean_str(receipt.get("name")),
                    mime_type,
                    url,
                    json.dumps(extra_data, default=str),
                )
            )
        else:
            mime_type = clean_str(receipt.get("mimeType"))

        metadata = dict(receipt)
        metadata.pop("base64", None)
        metadata.pop("dataUri", None)
        metadata.pop("fileUrl", None)
        if attachment_id:
            metadata["attachmentId"] = attachment_id
        if url:
            metadata["url"] = url
            metadata["downloadUrl"] = url
        if mime_type:
            metadata["mimeType"] = mime_type
        metadata_items.append(metadata)

    return metadata_items, insert_values


BUSINESS_TRIP_ATTACHMENT_QUERY = """
INSERT INTO business_trip_attachments (
    id, claim_id, user_id, name, mime_type, url, extra_data
) VALUES (%s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (id) DO UPDATE SET
    name = EXCLUDED.name,
    mime_type = EXCLUDED.mime_type,
    url = EXCLUDED.url,
    extra_data = EXCLUDED.extra_data;
"""

# ==============================================================================
# 3. FUNGSI MIGRASI MASING-MASING KOLEKSI
# ==============================================================================

def migrate_users():
    docs = db.collection("users").stream()
    query = """
    INSERT INTO users (
        id, uid, employee_id, full_name, email, phone, role, department_id,
        status, face_registered, face_encoding, is_phone_verified, otp_code,
        otp_expires_at, approved_at, verified_at, created_at, extra_data
    ) VALUES (
        %s, %s, %s, %s, %s, %s, %s, %s,
        %s, %s, %s, %s, %s,
        %s, %s, %s, %s, %s
    )
    ON CONFLICT (id) DO UPDATE SET
        full_name = EXCLUDED.full_name,
        email = EXCLUDED.email,
        phone = EXCLUDED.phone,
        role = EXCLUDED.role,
        department_id = EXCLUDED.department_id,
        status = EXCLUDED.status,
        face_registered = EXCLUDED.face_registered,
        face_encoding = EXCLUDED.face_encoding,
        extra_data = EXCLUDED.extra_data;
    """
    count = 0
    for doc in docs:
        d = doc.to_dict()
        user_uid = clean_str(d.get("uid", doc.id)) or doc.id
        if d.get("photoURL"):
            photo_id = hashlib.md5(f"profile-photo:{user_uid}".encode("utf-8")).hexdigest()
            d["photoURL"] = _migrate_image_value(
                d["photoURL"],
                photo_id,
                f"/api/profile/photos/{user_uid}/{photo_id}",
            )
        if d.get("facePhotoURL"):
            face_photo_id = hashlib.md5(f"face-photo:{user_uid}".encode("utf-8")).hexdigest()
            d["facePhotoURL"] = _migrate_image_value(
                d["facePhotoURL"],
                face_photo_id,
                f"/api/face/photos/{user_uid}/{face_photo_id}",
            )
        cursor.execute(query, (
            doc.id,
            clean_str(d.pop("uid", doc.id)),
            clean_str(d.pop("employeeId", None)),
            clean_str(d.pop("fullName", None)),
            clean_str(d.pop("email", None)),
            clean_str(d.pop("phone", None)),
            clean_str(d.pop("role", None)),
            clean_str(d.pop("departmentId", None)),
            clean_str(d.pop("status", None)),
            parse_bool(d.pop("face_registered", False)),
            parse_float_array(d.pop("face_encoding", None)),
            parse_bool(d.pop("isPhoneVerified", False)),
            clean_str(d.pop("otpCode", None)),
            parse_timestamp(d.pop("otpExpiresAt", None)),
            parse_timestamp(d.pop("approvedAt", None)),
            parse_timestamp(d.pop("verifiedAt", None)),
            parse_timestamp(d.pop("createdAt", None)),
            json.dumps(d, default=str)
        ))
        count += 1
    conn.commit()
    _report_collection(1, "users", count)

def migrate_clients():
    docs = db.collection("clients").stream()
    query = """
    INSERT INTO clients (id, name, company, created_at, extra_data)
    VALUES (%s, %s, %s, %s, %s)
    ON CONFLICT (id) DO UPDATE SET
        name = EXCLUDED.name,
        company = EXCLUDED.company,
        extra_data = EXCLUDED.extra_data;
    """
    count = 0
    for doc in docs:
        d = doc.to_dict()
        cursor.execute(query, (
            doc.id,
            clean_str(d.pop("name", None)),
            clean_str(d.pop("company", None)),
            parse_timestamp(d.pop("createdAt", None)),
            json.dumps(d, default=str)
        ))
        count += 1
    conn.commit()
    _report_collection(2, "clients", count)

def migrate_offices():
    docs = db.collection("offices").stream()
    query = """
    INSERT INTO offices (
        id, name, latitude, longitude, radius_meters, created_at, extra_data
    ) VALUES (%s, %s, %s, %s, %s, %s, %s)
    ON CONFLICT (id) DO UPDATE SET
        name = EXCLUDED.name,
        latitude = EXCLUDED.latitude,
        longitude = EXCLUDED.longitude,
        radius_meters = EXCLUDED.radius_meters,
        extra_data = EXCLUDED.extra_data;
    """
    count = 0
    for doc in docs:
        d = doc.to_dict()
        geo = d.pop("maps", None)
        lat = geo.latitude if hasattr(geo, "latitude") else None
        lng = geo.longitude if hasattr(geo, "longitude") else None

        cursor.execute(query, (
            doc.id,
            clean_str(d.pop("name", None)),
            lat,
            lng,
            parse_int(d.pop("radius_meters", None)),
            parse_timestamp(d.pop("createdAt", None)),
            json.dumps(d, default=str)
        ))
        count += 1
    conn.commit()
    _report_collection(3, "offices", count)

def migrate_projects():
    docs = db.collection("projects").stream()
    query = """
    INSERT INTO projects (
        id, name, client_id, client_name, internal_product,
        pic_name, status, start_date, deadline, created_at, extra_data
    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    ON CONFLICT (id) DO UPDATE SET
        name = EXCLUDED.name,
        status = EXCLUDED.status,
        deadline = EXCLUDED.deadline,
        extra_data = EXCLUDED.extra_data;
    """
    count = 0
    for doc in docs:
        d = doc.to_dict()
        cursor.execute(query, (
            doc.id,
            clean_str(d.pop("name", None)),
            clean_str(d.pop("clientId", None)),
            clean_str(d.pop("clientName", None)),
            clean_str(d.pop("internalProduct", None)),
            clean_str(d.pop("picName", None)),
            clean_str(d.pop("status", None)),
            parse_date(d.pop("startDate", None)),
            parse_date(d.pop("deadline", None)),
            parse_timestamp(d.pop("createdAt", None)),
            json.dumps(d, default=str)
        ))
        count += 1
    conn.commit()
    _report_collection(4, "projects", count)

def migrate_tasks():
    docs = db.collection("tasks").stream()
    attachment_query = """
    INSERT INTO task_attachments (
        id, task_id, sort_order, name, mime_type, url,
        size_bytes, added_by, created_at, extra_data
    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    ON CONFLICT (id) DO UPDATE SET
        name = EXCLUDED.name,
        mime_type = EXCLUDED.mime_type,
        url = EXCLUDED.url,
        size_bytes = EXCLUDED.size_bytes,
        added_by = EXCLUDED.added_by,
        created_at = EXCLUDED.created_at,
        extra_data = EXCLUDED.extra_data;
    """
    query = """
    INSERT INTO tasks (
        id, title, description, detail_task, status, priority,
        start_date, deadline, mandays, endpoint_api, internal_product, is_shared_task,
        project_id, project_name, client_name, department_id, department_name,
        created_by_uid, created_by_email, created_by_role,
        assigned_by_uid, assigned_by_email, assigned_to_id, assigned_to_email, assigned_to_name,
        user_id, user_email, user_name,
        parent_task_id, parent_task_title, related_task_id, related_task_title,
        root_task_id, shared_task_group_id, source_task_id, source_leader_email,
        attachments, shared_assignee_ids, shared_assignees, created_at, extra_data
    ) VALUES (
        %s, %s, %s, %s, %s, %s,
        %s, %s, %s, %s, %s, %s,
        %s, %s, %s, %s, %s,
        %s, %s, %s,
        %s, %s, %s, %s, %s,
        %s, %s, %s,
        %s, %s, %s, %s,
        %s, %s, %s, %s,
        %s, %s, %s, %s, %s
    )
    ON CONFLICT (id) DO UPDATE SET
        title = EXCLUDED.title,
        status = EXCLUDED.status,
        priority = EXCLUDED.priority,
        deadline = EXCLUDED.deadline,
        attachments = EXCLUDED.attachments,
        shared_assignees = EXCLUDED.shared_assignees,
        extra_data = EXCLUDED.extra_data;
    """
    count = 0
    for doc in docs:
        d = doc.to_dict()
        attachment_metadata, attachment_values = prepare_task_attachments(
            doc.id,
            d.pop("attachments", []),
            persist_files=not DRY_RUN,
        )
        cursor.execute(query, (
            doc.id,
            clean_str(d.pop("title", None)),
            clean_str(d.pop("description", None)),
            clean_str(d.pop("detailTask", None)),
            clean_str(d.pop("status", None)),
            clean_str(d.pop("priority", None)),
            parse_date(d.pop("startDate", None)),
            parse_date(d.pop("deadline", None)),
            parse_int(d.pop("mandays", None)),
            clean_str(d.pop("endpointApi", None)),
            clean_str(d.pop("internalProduct", None)),
            parse_bool(d.pop("isSharedTask", False)),
            clean_str(d.pop("projectId", None)),
            clean_str(d.pop("projectName", None)),
            clean_str(d.pop("clientName", None)),
            clean_str(d.pop("departmentId", None)),
            clean_str(d.pop("departmentName", None)),
            clean_str(d.pop("createdByUid", None)),
            clean_str(d.pop("createdByEmail", None)),
            clean_str(d.pop("createdByRole", None)),
            clean_str(d.pop("assignedByUid", None)),
            clean_str(d.pop("assignedByEmail", None)),
            clean_str(d.pop("assignedToId", None)),
            clean_str(d.pop("assignedToEmail", None)),
            clean_str(d.pop("assignedToName", None)),
            clean_str(d.pop("userId", None)),
            clean_str(d.pop("userEmail", None)),
            clean_str(d.pop("userName", None)),
            clean_str(d.pop("parentTaskId", None)),
            clean_str(d.pop("parentTaskTitle", None)),
            clean_str(d.pop("relatedTaskId", None)),
            clean_str(d.pop("relatedTaskTitle", None)),
            clean_str(d.pop("rootTaskId", None)),
            clean_str(d.pop("sharedTaskGroupId", None)),
            clean_str(d.pop("sourceTaskId", None)),
            clean_str(d.pop("sourceLeaderEmail", None)),
            json.dumps(attachment_metadata, default=str),
            parse_text_array(d.pop("sharedAssigneeIds", [])),
            json.dumps(d.pop("sharedAssignees", []), default=str),
            parse_timestamp(d.pop("createdAt", None)),
            json.dumps(d, default=str)
        ))
        for values in attachment_values:
            cursor.execute(attachment_query, values)
        count += 1
    conn.commit()
    _report_collection(5, "tasks", count)

def migrate_task_daily_reports():
    docs = db.collection("task_daily_reports").stream()
    query = """
    INSERT INTO task_daily_reports (
        id, task_id, root_task_id, task_title, project_id, project_name,
        employee_id, employee_name, employee_email, work_date,
        description, submitted_at, extra_data
    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    ON CONFLICT (id) DO UPDATE SET
        description = EXCLUDED.description,
        work_date = EXCLUDED.work_date,
        extra_data = EXCLUDED.extra_data;
    """
    count = 0
    for doc in docs:
        d = doc.to_dict()
        cursor.execute(query, (
            doc.id,
            clean_str(d.pop("taskId", None)),
            clean_str(d.pop("rootTaskId", None)),
            clean_str(d.pop("taskTitle", None)),
            clean_str(d.pop("projectId", None)),
            clean_str(d.pop("projectName", None)),
            clean_str(d.pop("employeeId", None)),
            clean_str(d.pop("employeeName", None)),
            clean_str(d.pop("employeeEmail", None)),
            parse_date(d.pop("workDate", None)),
            clean_str(d.pop("description", None)),
            parse_timestamp(d.pop("submittedAt", None)),
            json.dumps(d, default=str)
        ))
        count += 1
    conn.commit()
    _report_collection(6, "task_daily_reports", count)

def migrate_task_backlogs():
    docs = db.collection("task_backlogs").stream()
    query = """
    INSERT INTO task_backlogs (
        id, task_id, root_task_id, sender_uid, sender_name,
        sender_email, sender_role, message, read_by, created_at, extra_data
    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    ON CONFLICT (id) DO UPDATE SET
        message = EXCLUDED.message,
        read_by = EXCLUDED.read_by,
        extra_data = EXCLUDED.extra_data;
    """
    count = 0
    for doc in docs:
        d = doc.to_dict()
        cursor.execute(query, (
            doc.id,
            clean_str(d.pop("taskId", None)),
            clean_str(d.pop("rootTaskId", None)),
            clean_str(d.pop("senderUid", None)),
            clean_str(d.pop("senderName", None)),
            clean_str(d.pop("senderEmail", None)),
            clean_str(d.pop("senderRole", None)),
            clean_str(d.pop("message", None)),
            parse_text_array(d.pop("readBy", [])),
            parse_timestamp(d.pop("createdAt", None)),
            json.dumps(d, default=str)
        ))
        count += 1
    conn.commit()
    _report_collection(7, "task_backlogs", count)

def migrate_task_backlog_history():
    docs = db.collection("task_backlog_history").stream()
    query = """
    INSERT INTO task_backlog_history (
        id, task_id, root_task_id, backlog_id, action,
        actor_uid, actor_name, actor_email, actor_role,
        message, created_at, extra_data
    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    ON CONFLICT (id) DO UPDATE SET
        message = EXCLUDED.message,
        extra_data = EXCLUDED.extra_data;
    """
    count = 0
    for doc in docs:
        d = doc.to_dict()
        cursor.execute(query, (
            doc.id,
            clean_str(d.pop("taskId", None)),
            clean_str(d.pop("rootTaskId", None)),
            clean_str(d.pop("backlogId", None)),
            clean_str(d.pop("action", None)),
            clean_str(d.pop("actorUid", d.pop("senderUid", None))),
            clean_str(d.pop("actorName", d.pop("senderName", None))),
            clean_str(d.pop("actorEmail", d.pop("senderEmail", None))),
            clean_str(d.pop("actorRole", d.pop("senderRole", None))),
            clean_str(d.pop("message", None)),
            parse_timestamp(d.pop("createdAt", None)),
            json.dumps(d, default=str)
        ))
        count += 1
    conn.commit()
    _report_collection(8, "task_backlog_history", count)

def migrate_attendances():
    docs = db.collection("attendances").stream()
    query = """
    INSERT INTO attendances (
        id, uid, email, type, status, face_verified, is_late,
        late_minutes, distance_meters, latitude, longitude, timestamp, extra_data
    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    ON CONFLICT (id) DO UPDATE SET
        status = EXCLUDED.status,
        extra_data = EXCLUDED.extra_data;
    """
    count = 0
    for doc in docs:
        d = doc.to_dict()
        if d.get("photoURL"):
            photo_id = hashlib.md5(f"attendance-photo:{doc.id}".encode("utf-8")).hexdigest()
            d["photoURL"] = _migrate_image_value(
                d["photoURL"],
                photo_id,
                f"/api/attendance/photos/{photo_id}",
            )
        cursor.execute(query, (
            doc.id,
            clean_str(d.pop("uid", None)),
            clean_str(d.pop("email", None)),
            clean_str(d.pop("type", None)),
            clean_str(d.pop("status", None)),
            parse_bool(d.pop("face_verified", False)),
            parse_bool(d.pop("isLate", False)),
            parse_int(d.pop("lateMinutes", 0), default=0),
            parse_float(d.pop("distance_meters", None)),
            parse_float(d.pop("latitude", None)),
            parse_float(d.pop("longitude", None)),
            parse_timestamp(d.pop("timestamp", None)),
            json.dumps(d, default=str)
        ))
        count += 1
    conn.commit()
    _report_collection(9, "attendances", count)

def migrate_leave_requests():
    docs = db.collection("leave_requests").stream()
    query = """
    INSERT INTO leave_requests (
        id, user_id, user_name, user_email, type, leave_category,
        start_date, end_date, reason, doctor_certificate,
        status, approver_notes, created_at, extra_data
    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    ON CONFLICT (id) DO UPDATE SET
        status = EXCLUDED.status,
        approver_notes = EXCLUDED.approver_notes,
        extra_data = EXCLUDED.extra_data;
    """
    count = 0
    for doc in docs:
        d = doc.to_dict()
        doctor_certificate = _migrate_leave_certificate(
            d.pop("doctorCertificate", None),
            doc.id,
        )
        cursor.execute(query, (
            doc.id,
            clean_str(d.pop("userId", None)),
            clean_str(d.pop("userName", None)),
            clean_str(d.pop("userEmail", None)),
            clean_str(d.pop("type", None)),
            clean_str(d.pop("leaveCategory", None)),
            parse_date(d.pop("startDate", None)),
            parse_date(d.pop("endDate", None)),
            clean_str(d.pop("reason", None)),
            clean_str(doctor_certificate),
            clean_str(d.pop("status", None)),
            clean_str(d.pop("approverNotes", None)),
            parse_timestamp(d.pop("createdAt", None)),
            json.dumps(d, default=str)
        ))
        count += 1
    conn.commit()
    _report_collection(10, "leave_requests", count)

def migrate_business_trips():
    docs = db.collection("business_trips").stream()
    query = """
    INSERT INTO business_trips (
        id, user_id, user_name, user_email, client_id, client_name,
        client_ids, client_names, type, transport_type, purpose,
        destination, claim_date, amount, status, receipts, created_at, extra_data
    ) VALUES (
        %s, %s, %s, %s, %s, %s,
        %s, %s, %s, %s, %s,
        %s, %s, %s, %s, %s, %s, %s
    )
    ON CONFLICT (id) DO UPDATE SET
        status = EXCLUDED.status,
        amount = EXCLUDED.amount,
        receipts = EXCLUDED.receipts,
        extra_data = EXCLUDED.extra_data;
    """
    count = 0
    for doc in docs:
        d = doc.to_dict()
        user_id = clean_str(d.pop("userId", None))
        receipts, receipt_values = prepare_business_trip_receipts(
            doc.id,
            user_id,
            d.pop("receipts", []),
            persist_files=not DRY_RUN,
        )
        client_ids_val = d.pop("clientIds", None)
        client_names_val = d.pop("clientNames", None)
        # Ambil clientName jika tersimpan di level root atau di dalam map clientIds
        client_name_root = d.pop("clientName", None)
        if not client_name_root and isinstance(client_ids_val, dict):
            client_name_root = client_ids_val.get("clientName")

        cursor.execute(query, (
            doc.id,
            user_id,
            clean_str(d.pop("userName", None)),
            clean_str(d.pop("userEmail", None)),
            clean_str(d.pop("clientId", None)),
            clean_str(client_name_root),
            json.dumps(client_ids_val, default=str) if client_ids_val is not None else None,
            json.dumps(client_names_val, default=str) if client_names_val is not None else None,
            clean_str(d.pop("type", None)),
            clean_str(d.pop("transportType", None)),
            clean_str(d.pop("purpose", None)),
            clean_str(d.pop("destination", None)),
            parse_date(d.pop("claimDate", None)),
            parse_float(d.pop("amount", 0), default=0),
            clean_str(d.pop("status", None)),
            json.dumps(receipts, default=str),
            parse_timestamp(d.pop("createdAt", None)),
            json.dumps(d, default=str)
        ))
        for values in receipt_values:
            cursor.execute(BUSINESS_TRIP_ATTACHMENT_QUERY, values)
        count += 1
    conn.commit()
    _report_collection(11, "business_trips", count)

def migrate_business_trip_attachments():
    docs = db.collection("business_trip_attachments").stream()
    count = 0
    for doc in docs:
        d = doc.to_dict()
        content, data_uri_mime = decode_attachment_payload(
            d.pop("base64", None) or d.pop("dataUri", None)
        )
        attachment_url = f"/api/business-trip/attachments/{doc.id}"
        source_url = clean_str(d.pop("url", None))
        if content is None and source_url and source_url.startswith(("https://", "http://")):
            content, source_mime = decode_attachment_payload(source_url)
            data_uri_mime = data_uri_mime or source_mime
        if content:
            if not DRY_RUN:
                _store_migration_file(doc.id, content)
        else:
            if source_url != attachment_url:
                raise ValueError(
                    "Business trip attachment has no inline file data or local filesystem URL."
                )
        cursor.execute(BUSINESS_TRIP_ATTACHMENT_QUERY, (
            doc.id,
            clean_str(d.pop("claimId", None)),
            clean_str(d.pop("userId", None)),
            clean_str(d.pop("name", None)),
            clean_str(d.pop("mimeType", None) or data_uri_mime),
            attachment_url,
            json.dumps(d, default=str)
        ))
        count += 1
    conn.commit()
    _report_collection(12, "business_trip_attachments", count)

def migrate_approval_history():
    docs = db.collection("approval_history").stream()
    query = """
    INSERT INTO approval_history (
        id, user_id, employee_id, full_name, email, role,
        department_id, status, processed_at, extra_data
    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    ON CONFLICT (id) DO UPDATE SET
        status = EXCLUDED.status,
        extra_data = EXCLUDED.extra_data;
    """
    count = 0
    for doc in docs:
        d = doc.to_dict()
        cursor.execute(query, (
            doc.id,
            clean_str(d.pop("userId", None)),
            clean_str(d.pop("employeeId", None)),
            clean_str(d.pop("fullName", None)),
            clean_str(d.pop("email", None)),
            clean_str(d.pop("role", None)),
            clean_str(d.pop("departmentId", None)),
            clean_str(d.pop("status", None)),
            parse_timestamp(d.pop("processedAt", None)),
            json.dumps(d, default=str)
        ))
        count += 1
    conn.commit()
    _report_collection(13, "approval_history", count)

def migrate_otp_codes():
    docs = db.collection("otp_codes").stream()
    query = """
    INSERT INTO otp_codes (
        id, user_id, phone_number, otp_code, created_at, expires_at, extra_data
    ) VALUES (%s, %s, %s, %s, %s, %s, %s)
    ON CONFLICT (id) DO UPDATE SET
        otp_code = EXCLUDED.otp_code,
        expires_at = EXCLUDED.expires_at,
        extra_data = EXCLUDED.extra_data;
    """
    count = 0
    for doc in docs:
        d = doc.to_dict()
        cursor.execute(query, (
            doc.id,
            clean_str(d.pop("userId", None)),
            clean_str(d.pop("phoneNumber", None)),
            clean_str(d.pop("otpCode", None)),
            parse_timestamp(d.pop("createdAt", None)),
            parse_timestamp(d.pop("expiresAt", None)),
            json.dumps(d, default=str)
        ))
        count += 1
    conn.commit()
    _report_collection(14, "otp_codes", count)

# ==============================================================================
# 4. EKSEKUSI UTAMA
# ==============================================================================
def main() -> None:
    parser = argparse.ArgumentParser(
        description="Audit or import the 14 Firestore collections into PostgreSQL."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "Read source documents and compare IDs/fields; this is the default and "
            "does not write."
        ),
    )
    mode.add_argument(
        "--apply",
        action="store_true",
        help=(
            "Apply inserts/upserts to PostgreSQL. Requires explicit Firebase project "
            "and conflict policy, the filesystem URL schema, and persistent file storage."
        ),
    )
    parser.add_argument(
        "--firebase-project",
        default=os.getenv("FIREBASE_PROJECT_ID"),
        help="Expected Firebase project ID (or set FIREBASE_PROJECT_ID).",
    )
    parser.add_argument(
        "--conflict-policy",
        choices=("insert-only", "firestore-wins"),
        help=(
            "How --apply handles existing IDs; required for --apply. "
            "Can also be used to preview conflict effects during dry-run."
        ),
    )
    args = parser.parse_args()

    if args.apply and not args.firebase_project:
        parser.error("--apply requires --firebase-project or FIREBASE_PROJECT_ID.")
    if args.apply and not args.conflict_policy:
        parser.error("--apply requires --conflict-policy.")

    global db, conn, cursor, DRY_RUN
    DRY_RUN = not args.apply
    read_only_target = None

    try:
        firebase_app, project_id = initialize_firebase(args.firebase_project)
        db = firestore.client(app=firebase_app)
        print(f"Firebase source project: {project_id}")

        database_url = os.getenv("DATABASE_URL")
        if not database_url:
            raise RuntimeError("DATABASE_URL harus diatur di backend/.env atau environment.")

        if DRY_RUN:
            policy_label = args.conflict_policy or "current SQL behavior"
            print(
                "Mode: DRY RUN. PostgreSQL read-only; tidak ada INSERT/UPDATE. "
                f"Conflict preview: {policy_label}."
            )
            read_only_target = ReadOnlyTarget(database_url)
            cursor = DryRunCursor(
                read_only_target.existing_ids,
                read_only_target.read_row,
                args.conflict_policy,
            )
            conn = DryRunConnection()
        else:
            print(
                f"Mode: APPLY. Conflict policy: {args.conflict_policy}. "
                "Data akan ditulis ke PostgreSQL."
            )
            normalized_url = _normalize_database_url(database_url)
            conn = psycopg.connect(normalized_url)
            _verify_attachment_schema(conn)
            cursor = ApplyCursor(conn.cursor(), args.conflict_policy)

        print("\nMemulai pemrosesan 14 koleksi Firestore...\n")
        migrate_users()
        migrate_clients()
        migrate_offices()
        migrate_projects()
        migrate_tasks()
        migrate_task_daily_reports()
        migrate_task_backlogs()
        migrate_task_backlog_history()
        migrate_attendances()
        migrate_leave_requests()
        migrate_business_trips()
        migrate_business_trip_attachments()
        migrate_approval_history()
        migrate_otp_codes()

        if DRY_RUN:
            print("\n[DRY RUN SELESAI] Perkiraan ID dan perbedaan field:")
            for table in TARGET_TABLES:
                metrics = cursor.counts.get(
                    table,
                    {
                        "source": 0,
                        "would_insert": 0,
                        "would_upsert": 0,
                        "duplicate_source_id": 0,
                    },
                )
                target_total = len(cursor.existing_ids[table])
                target_only = target_total - metrics["would_upsert"]
                print(
                    f"- {table}: sumber={metrics['source']}, "
                    f"baru={metrics['would_insert']}, "
                    f"ID cocok/upsert={metrics['would_upsert']}, "
                    f"ID target tanpa sumber={target_only}, "
                    f"duplikat sumber={metrics['duplicate_source_id']}"
                )
                if read_only_target.schema_gaps and table in read_only_target.schema_gaps:
                    print(f"  skema target belum tersedia: {table}")
                differences = cursor.field_differences.get(table, {})
                if differences:
                    update_columns = cursor.conflict_update_columns.get(table, set())
                    updated = {
                        column: count
                        for column, count in differences.items()
                        if column in update_columns
                    }
                    not_updated = {
                        column: count
                        for column, count in differences.items()
                        if column not in update_columns
                    }
                    if updated:
                        summary = ", ".join(
                            f"{column}={count}" for column, count in sorted(updated.items())
                        )
                        print(f"  berbeda dan akan di-upsert: {summary}")
                    if not_updated:
                        summary = ", ".join(
                            f"{column}={count}"
                            for column, count in sorted(not_updated.items())
                        )
                        print(f"  berbeda tetapi tidak diperbarui: {summary}")
            if read_only_target.schema_gaps:
                print(
                    "Skema lampiran belum siap untuk --apply: "
                    + ", ".join(sorted(read_only_target.schema_gaps))
                )
            print("Tidak ada perubahan data yang dilakukan.")
        else:
            print("\n[SELESAI] Pemrosesan 14 koleksi selesai.")
    except Exception as error:
        if conn is not None:
            conn.rollback()
        print(f"\n[ERROR] Migrasi dihentikan: {error}")
        raise
    finally:
        if cursor is not None:
            cursor.close()
        if conn is not None:
            conn.close()
        if read_only_target is not None:
            read_only_target.close()


if __name__ == "__main__":
    main()