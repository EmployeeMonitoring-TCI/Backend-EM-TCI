import asyncio
import os
import re
import uuid
import json
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Optional

from fastapi import APIRouter, BackgroundTasks, Body, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from database import get_db
from models import (
    BusinessTrip,
    BusinessTripAttachment,
    Client,
    LeaveRequest,
    Project,
    Task,
    TaskAttachment,
    TaskBacklog,
    TaskBacklogHistory,
    TaskDailyReport,
    User,
)
from routes.profile import get_current_uid
from services import in_app_notifications
from services.task_relations import (
    conversation_task_groups,
    conversation_group_id,
    conversation_root_id,
    conversation_tasks,
    related_task_groups,
    related_tasks,
)
from services.file_storage import (
    decode_base64_payload,
    file_path,
    read_upload,
    write_file,
    delete_file,
)

router = APIRouter(tags=["PostgreSQL domain API"])

MODELS = {
    "tasks": Task,
    "projects": Project,
    "clients": Client,
    "task-daily-reports": TaskDailyReport,
    "task-backlogs": TaskBacklog,
    "task-backlog-history": TaskBacklogHistory,
    "leave-requests": LeaveRequest,
    "business-trips": BusinessTrip,
}

ALIASES = {
    "detailTask": "detail_task",
    "endpointApi": "endpoint_api",
    "isSharedTask": "is_shared_task",
    "projectId": "project_id",
    "projectName": "project_name",
    "clientId": "client_id",
    "clientName": "client_name",
    "internalProduct": "internal_product",
    "picName": "pic_name",
    "startDate": "start_date",
    "endDate": "end_date",
    "workDate": "work_date",
    "submittedAt": "submitted_at",
    "employeeId": "employee_id",
    "employeeName": "employee_name",
    "employeeEmail": "employee_email",
    "rootTaskId": "root_task_id",
    "taskId": "task_id",
    "taskTitle": "task_title",
    "senderUid": "sender_uid",
    "senderName": "sender_name",
    "senderEmail": "sender_email",
    "senderRole": "sender_role",
    "readBy": "read_by",
    "backlogId": "backlog_id",
    "actorUid": "actor_uid",
    "actorName": "actor_name",
    "actorEmail": "actor_email",
    "actorRole": "actor_role",
    "userId": "user_id",
    "userName": "user_name",
    "userEmail": "user_email",
    "leaveCategory": "leave_category",
    "doctorCertificate": "doctor_certificate",
    "approverNotes": "approver_notes",
    "transportType": "transport_type",
    "claimDate": "claim_date",
    "clientIds": "client_ids",
    "clientNames": "client_names",
    "createdAt": "created_at",
    "createdByUid": "created_by_uid",
    "createdByEmail": "created_by_email",
    "createdByRole": "created_by_role",
    "assignedByUid": "assigned_by_uid",
    "assignedByEmail": "assigned_by_email",
    "assignedToId": "assigned_to_id",
    "assignedToEmail": "assigned_to_email",
    "assignedToName": "assigned_to_name",
    "userId": "user_id",
    "userEmail": "user_email",
    "userName": "user_name",
    "parentTaskId": "parent_task_id",
    "parentTaskTitle": "parent_task_title",
    "relatedTaskId": "related_task_id",
    "relatedTaskTitle": "related_task_title",
    "sharedTaskGroupId": "shared_task_group_id",
    "sourceTaskId": "source_task_id",
    "sourceLeaderEmail": "source_leader_email",
    "sharedAssigneeIds": "shared_assignee_ids",
    "sharedAssignees": "shared_assignees",
    "departmentId": "department_id",
    "departmentName": "department_name",
    "startDate": "start_date",
    "deadline": "deadline",
    "mandays": "mandays",
    "isSharedTask": "is_shared_task",
    "extraData": "extra_data",
}


def _camel(name: str) -> str:
    parts = name.split("_")
    return parts[0] + "".join(part.title() for part in parts[1:])


def _context(db: Session, uid: str) -> dict[str, Any]:
    user = db.query(User).filter(or_(User.id == uid, User.uid == uid)).first()
    if user is None:
        raise HTTPException(status_code=403, detail="Akun tidak memiliki profil pengguna.")
    role = str(user.role or "").strip().lower().replace("_", "-")
    extra = user.extra_data or {}
    department_id = str(
        user.department_id or extra.get("departmentId") or extra.get("department") or ""
    ).strip()
    return {
        "uid": uid,
        "email": str(user.email or "").strip().lower(),
        "name": str(user.full_name or user.email or "User").strip(),
        "role": role,
        "department_id": department_id,
        "user": user,
    }


def _is_admin(ctx: dict[str, Any]) -> bool:
    return ctx["role"] in {"admin", "hr"}


def _is_leader(ctx: dict[str, Any]) -> bool:
    return ctx["role"] in {"leader", "lead", "lead-department"}


def _is_company_leader(ctx: dict[str, Any]) -> bool:
    return ctx["role"] == "leader"


def _is_manager(ctx: dict[str, Any]) -> bool:
    return _is_admin(ctx) or _is_leader(ctx)


def _task_visible(task: Task, ctx: dict[str, Any]) -> bool:
    if _is_admin(ctx) or _is_company_leader(ctx):
        return True
    if _is_leader(ctx):
        return bool(ctx["department_id"]) and task.department_id == ctx["department_id"]
    keys = (
        task.user_id,
        task.assigned_to_id,
        task.created_by_uid,
        task.assigned_by_uid,
    )
    emails = (
        (task.user_email or "").lower(),
        (task.assigned_to_email or "").lower(),
        (task.created_by_email or "").lower(),
        (task.assigned_by_email or "").lower(),
    )
    assignees = task.shared_assignee_ids or []
    return ctx["uid"] in keys or ctx["uid"] in assignees or (
        bool(ctx["email"]) and ctx["email"] in emails
    )


def _task_data_event_recipients(
    task_id: str,
    db: Session,
) -> tuple[set[str], str | None, tuple[str, ...]]:
    task = db.query(Task).filter(Task.id == task_id).first()
    if task is None:
        return set(), None, ()

    conversation_group = conversation_tasks(task, db)
    identities: set[str] = set()
    emails: set[str] = set()
    for member in conversation_group:
        identities.update(
            str(value).strip()
            for value in (
                member.user_id,
                member.assigned_to_id,
                member.created_by_uid,
                member.assigned_by_uid,
                *(member.shared_assignee_ids or []),
            )
            if value and str(value).strip()
        )
        emails.update(
            str(value).strip().lower()
            for value in (
                member.user_email,
                member.assigned_to_email,
                member.created_by_email,
                member.assigned_by_email,
            )
            if value and str(value).strip()
        )

    candidate_filters = [
        func.lower(User.role).in_(
            ("admin", "hr", "leader", "lead", "lead-department", "lead_department")
        )
    ]
    if identities:
        candidate_filters.extend((User.id.in_(identities), User.uid.in_(identities)))
    if emails:
        candidate_filters.append(func.lower(User.email).in_(emails))

    recipients: set[str] = set()
    candidates = db.query(User).filter(or_(*candidate_filters)).all()
    for user in candidates:
        uid = str(user.uid or user.id or "").strip()
        if not uid:
            continue
        extra = user.extra_data or {}
        role = str(user.role or "").strip().lower().replace("_", "-")
        ctx = {
            "uid": uid,
            "email": str(user.email or "").strip().lower(),
            "role": role,
            "department_id": str(
                user.department_id
                or extra.get("departmentId")
                or extra.get("department")
                or ""
            ).strip(),
        }
        if any(_task_visible(member, ctx) for member in conversation_group):
            recipients.add(uid)

    root_task_id = (
        min(member.id for member in conversation_group)
        if len(conversation_group) > 1
        else task.root_task_id or task.parent_task_id or task.id
    )
    return recipients, str(root_task_id), tuple(member.id for member in conversation_group)


def _queue_task_data_events(
    background_tasks: BackgroundTasks,
    collection: str,
    task_id: str,
    db: Session,
    backlog_id: str | None = None,
    include_history: bool = False,
) -> None:
    recipients, root_task_id, task_ids = _task_data_event_recipients(task_id, db)
    if not recipients or not root_task_id:
        return

    event = {
        "type": "task-data-changed",
        "collection": collection,
        "taskId": task_id,
        "taskIds": task_ids,
        "rootTaskId": root_task_id,
        "backlogId": backlog_id,
    }
    events = [event]
    if include_history and collection == "task-backlogs":
        events.append({**event, "collection": "task-backlog-history"})
    background_tasks.add_task(
        _publish_task_data_events,
        tuple(recipients),
        tuple(events),
    )


async def _publish_task_data_events(
    recipients: tuple[str, ...],
    events: tuple[dict[str, Any], ...],
) -> None:
    for event in events:
        await asyncio.gather(
            *(in_app_notifications.publish(uid, event) for uid in recipients)
        )


def _require_task(task_id: str, ctx: dict[str, Any], db: Session) -> Task:
    task = db.query(Task).filter(Task.id == task_id).first()
    if task is None:
        raise HTTPException(status_code=404, detail="Task tidak ditemukan.")
    if not _task_visible(task, ctx):
        raise HTTPException(status_code=403, detail="Anda tidak memiliki akses ke task ini.")
    return task


def _validate_leader_assignment(values: dict[str, Any], extra: dict[str, Any], ctx: dict[str, Any], db: Session) -> None:
    if not _is_leader(ctx):
        return
    is_company_leader = _is_company_leader(ctx)
    requested_department = values.get("department_id")
    if not is_company_leader and requested_department and requested_department != ctx["department_id"]:
        raise HTTPException(status_code=403, detail="Task hanya dapat dibuat untuk departemen Anda.")
    target_ids = {
        str(value).strip()
        for value in (
            values.get("assigned_to_id"),
            values.get("user_id"),
            *(values.get("shared_assignee_ids") or []),
            *(extra.get("assignedEmployeeIds") or []),
        )
        if value and str(value).strip()
    }
    for target_id in target_ids:
        target = db.query(User).filter(or_(User.id == target_id, User.uid == target_id)).first()
        if target is None:
            raise HTTPException(status_code=403, detail="Semua penerima harus berasal dari departemen Anda.")
        target_department = str(
            target.department_id
            or (target.extra_data or {}).get("departmentId")
            or (target.extra_data or {}).get("department")
            or ""
        ).strip()
        if not is_company_leader and target_department != ctx["department_id"]:
            raise HTTPException(status_code=403, detail="Semua penerima harus berasal dari departemen Anda.")


def _record_owner(record: Any) -> str:
    return str(getattr(record, "user_id", "") or "")


def _manager_can_access_owner(db: Session, owner_id: str, ctx: dict[str, Any]) -> bool:
    if _is_admin(ctx):
        return True
    if not _is_leader(ctx) or not ctx["department_id"]:
        return False
    owner = db.query(User).filter(or_(User.id == owner_id, User.uid == owner_id)).first()
    owner_department = str(
        (owner.department_id if owner else "")
        or ((owner.extra_data or {}).get("departmentId") if owner else "")
        or ((owner.extra_data or {}).get("department") if owner else "")
        or ""
    ).strip()
    return bool(owner and owner_department == ctx["department_id"])


def _conversation_members(
    task: Task,
    db: Session,
    conversation_groups: Optional[dict[str, list[Task]]] = None,
) -> list[Task]:
    if conversation_groups is not None:
        return conversation_groups.get(task.id, [task])
    return conversation_tasks(task, db)


def _visible(
    model_key: str,
    record: Any,
    ctx: dict[str, Any],
    db: Session,
    task_by_id: Optional[dict[str, Task]] = None,
    conversation_groups: Optional[dict[str, list[Task]]] = None,
) -> bool:
    if model_key == "tasks":
        return _task_visible(record, ctx)
    if model_key == "projects" or model_key == "clients":
        return True
    if model_key == "task-daily-reports":
        task = (
            task_by_id.get(record.task_id)
            if task_by_id is not None and record.task_id
            else db.query(Task).filter(Task.id == record.task_id).first() if record.task_id else None
        )
        related_task_is_visible = task is not None and any(
            _task_visible(candidate, ctx)
            for candidate in _conversation_members(task, db, conversation_groups)
        )
        return (
            _is_admin(ctx)
            or (_is_leader(ctx) and related_task_is_visible)
            or record.employee_id in {ctx["uid"], ctx["user"].employee_id}
            or (ctx["email"] and (record.employee_email or "").lower() == ctx["email"])
            or related_task_is_visible
        )
    if model_key in {"task-backlogs", "task-backlog-history"}:
        task_id = record.task_id
        task = (
            task_by_id.get(task_id)
            if task_by_id is not None and task_id
            else db.query(Task).filter(Task.id == task_id).first() if task_id else None
        )
        return task is not None and any(
            _task_visible(candidate, ctx)
            for candidate in _conversation_members(task, db, conversation_groups)
        )
    if model_key in {"leave-requests", "business-trips"}:
        if _is_admin(ctx) or _is_company_leader(ctx):
            return True
        owner_id = _record_owner(record)
        if owner_id == ctx["uid"] or (
            ctx["email"] and (getattr(record, "user_email", "") or "").lower() == ctx["email"]
        ):
            return True
        return _manager_can_access_owner(db, owner_id, ctx)
    return _is_admin(ctx)


def _serialize(
    model_key: str,
    record: Any,
    db: Optional[Session] = None,
    related_groups: Optional[dict[str, list[Task]]] = None,
    conversation_groups: Optional[dict[str, list[Task]]] = None,
    task_by_id: Optional[dict[str, Task]] = None,
) -> dict[str, Any]:
    data = dict(record.extra_data or {}) if hasattr(record, "extra_data") else {}
    for column in record.__table__.columns:
        name = column.name
        if name == "extra_data":
            continue
        value = getattr(record, name)
        if value is None:
            continue
        if isinstance(value, (date, datetime)):
            value = value.isoformat()
        elif isinstance(value, Decimal):
            value = float(value)
        data[_camel(name)] = value
    data["id"] = record.id
    if model_key == "tasks":
        data.setdefault("attachments", [])
        data.setdefault("sharedAssigneeIds", [])
        data.setdefault("sharedAssignees", [])
        if db is not None:
            if related_groups is None or conversation_groups is None:
                task_rows = db.query(Task).all()
                if related_groups is None:
                    related_groups = related_task_groups(task_rows)
                if conversation_groups is None:
                    conversation_groups = conversation_task_groups(task_rows)
            group = (
                related_groups.get(record.id, [record])
                if related_groups is not None
                else related_tasks(record, db)
            )
            if len(group) > 1:
                data["relatedTaskIds"] = [item.id for item in group if item.id != record.id]
                data["relationGroupId"] = min(item.id for item in group)
                data["relatedTasks"] = [
                    {
                        "id": item.id,
                        "title": item.title or "",
                        "description": item.description or "",
                        "detailTask": item.detail_task or "",
                        "status": item.status or "PENDING",
                        "priority": item.priority or "",
                        "startDate": item.start_date.isoformat() if item.start_date else "",
                        "deadline": item.deadline.isoformat() if item.deadline else "",
                        "projectName": item.project_name or "",
                        "departmentName": item.department_name or "",
                        "assignedToName": item.assigned_to_name or item.user_name or "",
                        "assignedToEmail": item.assigned_to_email or item.user_email or "",
                        "sharedAssignees": item.shared_assignees or [],
                    }
                    for item in sorted(group, key=lambda candidate: candidate.id)
                    if item.id != record.id
                ]
            conversation_group = (
                conversation_groups.get(record.id, [record])
                if conversation_groups is not None
                else conversation_tasks(record, db)
            )
            conversation_id = (
                min(item.id for item in conversation_group)
                if len(conversation_group) > 1
                else None
            )
            if conversation_id:
                data["conversationGroupId"] = conversation_id
    elif model_key in {"task-daily-reports", "task-backlogs", "task-backlog-history"} and db is not None:
        if task_by_id is None or conversation_groups is None:
            task_rows = db.query(Task).all()
            if task_by_id is None:
                task_by_id = {candidate.id: candidate for candidate in task_rows}
            if conversation_groups is None:
                conversation_groups = conversation_task_groups(task_rows)
        task = task_by_id.get(getattr(record, "task_id", None))
        if task is not None:
            group = conversation_groups.get(task.id, [task])
            if len(group) > 1:
                group_id = min(item.id for item in group)
                data["rootTaskId"] = group_id
    return data


def _safe_mime_type(value: Optional[str]) -> str:
    mime_type = str(value or "")
    if re.fullmatch(r"[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+", mime_type):
        return mime_type
    return "application/octet-stream"


def _attachment_metadata(attachment: Any, prefix: str) -> dict[str, Any]:
    result = {
        "id": attachment.id,
        "name": attachment.name or "attachment",
        "mimeType": _safe_mime_type(attachment.mime_type),
        "url": attachment.url or f"{prefix}/{attachment.id}",
        "downloadUrl": attachment.url or f"{prefix}/{attachment.id}",
    }
    if getattr(attachment, "task_id", None):
        result["taskId"] = attachment.task_id
    if getattr(attachment, "claim_id", None):
        result["claimId"] = attachment.claim_id
    if getattr(attachment, "size_bytes", None) is not None:
        result["sizeBytes"] = attachment.size_bytes
    elif (attachment.extra_data or {}).get("sizeBytes") is not None:
        result["sizeBytes"] = attachment.extra_data["sizeBytes"]
    return result


def _values(model: Any, payload: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    columns = set(model.__table__.columns.keys())
    values: dict[str, Any] = {}
    extra = dict(payload.get("extraData") or {})
    for key, value in payload.items():
        if key in {"id", "extraData", "extra_data"}:
            continue
        name = ALIASES.get(key, key if key in columns else "")
        if not name:
            snake = re.sub(r"(?<!^)(?=[A-Z])", "_", key).lower()
            name = snake if snake in columns else ""
        if name and name in columns:
            if name in {"start_date", "end_date", "deadline", "work_date", "claim_date"}:
                if isinstance(value, str) and not value.strip():
                    value = None
                elif value is not None:
                    try:
                        value = date.fromisoformat(str(value)[:10])
                    except ValueError as error:
                        raise HTTPException(status_code=400, detail=f"Tanggal {key} tidak valid.") from error
            values[name] = value
        elif key not in {"extraData", "extra_data"}:
            extra[key] = value
    if "extra_data" in columns:
        values["extra_data"] = extra
    return values, extra


def _check_write(model_key: str, record: Any, ctx: dict[str, Any], db: Session) -> None:
    if model_key in {"clients", "projects"}:
        if not _is_manager(ctx):
            raise HTTPException(status_code=403, detail="Aksi ini hanya tersedia untuk Leader atau HR.")
    elif model_key == "tasks":
        if record is None:
            if not _is_manager(ctx) and ctx["role"] not in {"employee", "staff", "karyawan"}:
                raise HTTPException(status_code=403, detail="Anda tidak dapat membuat task.")
        elif not _task_visible(record, ctx) or (not _is_manager(ctx) and not _task_visible(record, ctx)):
            raise HTTPException(status_code=403, detail="Anda tidak memiliki akses untuk mengubah task ini.")
    elif model_key in {"task-daily-reports", "task-backlogs"}:
        if record is not None and not _visible(model_key, record, ctx, db):
            raise HTTPException(status_code=403, detail="Anda tidak memiliki akses ke data ini.")
    elif model_key in {"leave-requests", "business-trips"}:
        if record is not None and not _visible(model_key, record, ctx, db):
            raise HTTPException(status_code=403, detail="Anda tidak memiliki akses ke data ini.")


def _commit(db: Session) -> None:
    try:
        db.commit()
    except Exception:
        db.rollback()
        raise


def _normalize_leave_certificate(value: Any, record_id: str) -> tuple[Any, Optional[str]]:
    if not value:
        return value, None

    certificate = value
    if isinstance(value, str):
        try:
            certificate = json.loads(value)
        except json.JSONDecodeError:
            if not value.startswith("data:"):
                return value, None
            certificate = {"dataUri": value}
    if not isinstance(certificate, dict):
        raise HTTPException(status_code=400, detail="Metadata surat dokter tidak valid.")

    data_uri = certificate.get("dataUri") or certificate.get("base64")
    if not data_uri:
        existing_url = certificate.get("url")
        if isinstance(existing_url, str) and existing_url.startswith(
            f"/api/leave-requests/{record_id}/attachments/"
        ):
            return json.dumps(certificate), None
        if existing_url:
            raise HTTPException(
                status_code=400,
                detail="Surat dokter harus diunggah melalui endpoint file aplikasi.",
            )
        return json.dumps(certificate), None
    mime_type, content = decode_base64_payload(
        str(data_uri),
        str(certificate.get("mimeType") or "application/octet-stream"),
    )
    file_id = uuid.uuid4().hex
    file_url = f"/api/leave-requests/{record_id}/attachments/{file_id}"
    write_file(file_id, content)
    normalized = {
        "name": str(certificate.get("name") or "surat-dokter")[:255],
        "mimeType": _safe_mime_type(certificate.get("mimeType") or mime_type),
        "url": file_url,
    }
    return json.dumps(normalized), file_id


def _validated_task_attachment_metadata(
    task: Task,
    requested: Any,
    ctx: dict[str, Any],
    db: Session,
) -> list[dict[str, Any]]:
    if not isinstance(requested, list):
        raise HTTPException(status_code=400, detail="Daftar lampiran task tidak valid.")

    existing = task.attachments or []
    uploaded_rows = db.query(TaskAttachment).filter(
        TaskAttachment.task_id == task.id
    ).all()
    uploaded_by_id = {attachment.id: attachment for attachment in uploaded_rows}
    result: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for item in requested:
        if not isinstance(item, dict):
            raise HTTPException(status_code=400, detail="Metadata lampiran task tidak valid.")
        attachment_id = str(item.get("attachmentId") or "").strip()
        if not attachment_id:
            if item not in existing:
                raise HTTPException(status_code=400, detail="Lampiran baru harus diunggah terlebih dahulu.")
            result.append(item)
            continue
        if attachment_id in seen_ids:
            raise HTTPException(status_code=400, detail="Lampiran task duplikat tidak diizinkan.")
        attachment = uploaded_by_id.get(attachment_id)
        if attachment is None:
            raise HTTPException(status_code=400, detail="Lampiran tidak terikat pada task ini.")
        seen_ids.add(attachment_id)
        created_at = attachment.created_at
        result.append({
            "attachmentId": attachment.id,
            "name": attachment.name or "attachment",
            "mimeType": _safe_mime_type(attachment.mime_type),
            "sizeBytes": attachment.size_bytes,
            "url": attachment.url or f"/api/task-attachments/{attachment.id}",
            "downloadUrl": f"/api/task-attachments/{attachment.id}",
            "addedBy": attachment.added_by or ctx["name"],
            "createdAt": created_at.isoformat() if created_at else None,
        })
    return result


def _list_records(
    model_key: str,
    uid: str,
    db: Session,
    task_id: Optional[str] = None,
    root_task_id: Optional[str] = None,
    employee_id: Optional[str] = None,
    status: Optional[str] = None,
    limit: int = 500,
    backlog_id: Optional[str] = None,
) -> dict[str, Any]:
    ctx = _context(db, uid)
    model = MODELS[model_key]
    query = db.query(model)
    task_rows_for_context: Optional[list[Task]] = None
    scoped_task_ids: Optional[set[str]] = None
    if task_id and model_key in {"task-daily-reports", "task-backlogs", "task-backlog-history"}:
        task_rows_for_context = db.query(Task).all()
        group = conversation_task_groups(task_rows_for_context).get(task_id, [])
        scoped_task_ids = {task.id for task in group} or {task_id}
    if task_id and hasattr(model, "task_id") and scoped_task_ids is not None:
        task_filter = model.task_id.in_(scoped_task_ids)
        if model_key in {"task-backlogs", "task-backlog-history"}:
            query = query.filter(or_(task_filter, model.root_task_id.in_(scoped_task_ids)))
        else:
            query = query.filter(task_filter)
    elif task_id and hasattr(model, "task_id"):
        query = query.filter(model.task_id == task_id)
    if root_task_id and hasattr(model, "root_task_id"):
        query = query.filter(model.root_task_id == root_task_id)
    if backlog_id and model_key == "task-backlog-history":
        query = query.filter(model.backlog_id == backlog_id)
    if employee_id and model_key == "task-daily-reports":
        query = query.filter(model.employee_id == employee_id)
    if status and hasattr(model, "status"):
        query = query.filter(model.status == status)
    rows = query.all()
    max_items = min(max(limit, 1), 500)
    uses_task_context = model_key in {
        "tasks",
        "task-daily-reports",
        "task-backlogs",
        "task-backlog-history",
    }
    if model_key == "tasks":
        task_rows = rows
    elif task_rows_for_context is not None:
        task_rows = task_rows_for_context
    elif uses_task_context:
        task_rows = db.query(Task).all()
    else:
        task_rows = None
    task_by_id = (
        {task.id: task for task in task_rows}
        if task_rows is not None
        else None
    )
    related_groups = related_task_groups(task_rows) if model_key == "tasks" else None
    conversation_groups = conversation_task_groups(task_rows) if task_rows is not None else None
    visible_rows = [
        row for row in rows
        if _visible(model_key, row, ctx, db, task_by_id, conversation_groups)
    ]
    return {
        "data": [
            _serialize(
                model_key,
                row,
                db,
                related_groups=related_groups,
                conversation_groups=conversation_groups,
                task_by_id=task_by_id,
            )
            for row in visible_rows[:max_items]
        ]
    }


def _create(model_key: str, payload: dict[str, Any], uid: str, db: Session) -> dict[str, Any]:
    ctx = _context(db, uid)
    model = MODELS[model_key]
    if model_key == "task-backlog-history":
        raise HTTPException(status_code=405, detail="Riwayat backlog hanya dapat dibuat melalui aksi pesan.")
    _check_write(model_key, None, ctx, db)
    values, extra = _values(model, payload)
    record_id = str(payload.get("id") or uuid.uuid4().hex)
    values["id"] = record_id
    created_file_id: Optional[str] = None

    if model_key == "tasks":
        related_id = values.get("related_task_id")
        if related_id:
            if str(related_id) == record_id:
                raise HTTPException(status_code=400, detail="Task tidak dapat direlasikan dengan dirinya sendiri.")
            related_task = db.query(Task).filter(Task.id == related_id).first()
            if related_task is None:
                raise HTTPException(status_code=404, detail="Task terkait tidak ditemukan.")
            if not _task_visible(related_task, ctx):
                raise HTTPException(status_code=403, detail="Anda tidak memiliki akses ke task terkait.")
        if not _is_manager(ctx):
            for field in ("user_id", "assigned_to_id"):
                if values.get(field) and values[field] != uid:
                    raise HTTPException(status_code=403, detail="Task hanya dapat dibuat untuk akun Anda.")
            values["user_id"] = uid
            values["user_email"] = ctx["email"]
            values["user_name"] = ctx["name"]
            values["assigned_to_id"] = uid
            values["assigned_to_email"] = ctx["email"]
            values["assigned_to_name"] = ctx["name"]
            values["department_id"] = ctx["department_id"] or None
            values["created_by_uid"] = uid
            values["created_by_email"] = ctx["email"]
            values["created_by_role"] = ctx["role"]
            values["assigned_by_uid"] = uid
            values["assigned_by_email"] = ctx["email"]
        if _is_leader(ctx):
            _validate_leader_assignment(values, extra, ctx, db)
            if not _is_company_leader(ctx):
                values["department_id"] = ctx["department_id"]
            values.setdefault("created_by_uid", uid)
            values.setdefault("created_by_email", ctx["email"])
            values.setdefault("created_by_role", ctx["role"])
            values.setdefault("assigned_by_uid", uid)
            values.setdefault("assigned_by_email", ctx["email"])
        values.setdefault("status", "PENDING")
        values.setdefault("created_at", datetime.now(timezone.utc))
    elif model_key == "task-daily-reports":
        task_id = str(values.get("task_id") or "")
        task = _require_task(task_id, ctx, db)
        if _is_leader(ctx):
            raise HTTPException(status_code=403, detail="Daily report hanya dapat dikirim oleh employee.")
        values.update(
            employee_id=uid,
            employee_name=ctx["name"],
            employee_email=ctx["email"],
            task_id=task.id,
            root_task_id=(
                conversation_group_id(task, db)
                or values.get("root_task_id")
                or conversation_root_id(task, db)
            ),
            task_title=values.get("task_title") or task.title,
            project_id=values.get("project_id") or task.project_id,
            project_name=values.get("project_name") or task.project_name,
            submitted_at=datetime.now(timezone.utc),
        )
    elif model_key == "task-backlogs":
        task = _require_task(str(values.get("task_id") or ""), ctx, db)
        values.update(
            sender_uid=uid,
            sender_name=ctx["name"],
            sender_email=ctx["email"],
            sender_role=ctx["role"],
            root_task_id=(
                conversation_group_id(task, db)
                or values.get("root_task_id")
                or conversation_root_id(task, db)
            ),
            created_at=datetime.now(timezone.utc),
            read_by=values.get("read_by") or [],
        )
    elif model_key == "leave-requests":
        if "doctor_certificate" in values:
            values["doctor_certificate"], created_file_id = _normalize_leave_certificate(
                values["doctor_certificate"], record_id
            )
        values.update(
            user_id=uid,
            user_name=ctx["name"],
            user_email=ctx["email"],
            status="PENDING",
            created_at=datetime.now(timezone.utc),
        )
    elif model_key == "business-trips":
        values.update(
            user_id=uid,
            user_name=ctx["name"],
            user_email=ctx["email"],
            status="PENDING_FINANCE",
            created_at=datetime.now(timezone.utc),
        )
    record = model(**values)
    db.add(record)
    try:
        _commit(db)
    except Exception:
        if created_file_id:
            delete_file(created_file_id)
        raise
    return {"status": "success", "data": _serialize(model_key, record, db), "id": record_id}


def _update(
    model_key: str, record_id: str, payload: dict[str, Any], uid: str, db: Session
) -> dict[str, Any]:
    ctx = _context(db, uid)
    model = MODELS[model_key]
    record = db.query(model).filter(model.id == record_id).first()
    if record is None:
        raise HTTPException(status_code=404, detail="Data tidak ditemukan.")
    if model_key == "task-backlog-history":
        raise HTTPException(status_code=405, detail="Riwayat backlog bersifat hanya-baca.")
    _check_write(model_key, record, ctx, db)
    values, extra = _values(model, payload)

    if model_key == "tasks":
        related_id = values.get("related_task_id")
        if related_id:
            if str(related_id) == record_id:
                raise HTTPException(status_code=400, detail="Task tidak dapat direlasikan dengan dirinya sendiri.")
            related_task = db.query(Task).filter(Task.id == related_id).first()
            if related_task is None:
                raise HTTPException(status_code=404, detail="Task terkait tidak ditemukan.")
            if not _task_visible(related_task, ctx):
                raise HTTPException(status_code=403, detail="Anda tidak memiliki akses ke task terkait.")
        if "attachments" in payload:
            if set(payload) - {"attachments", "extraData", "extra_data"}:
                raise HTTPException(status_code=400, detail="Lampiran task harus diperbarui terpisah.")
            values = {
                "attachments": _validated_task_attachment_metadata(
                    record, payload["attachments"], ctx, db
                )
            }
        elif not _is_manager(ctx):
            editable = {"status"}
            values = {key: value for key, value in values.items() if key in editable}
            requested_status = str(payload.get("status") or "").upper()
            if requested_status not in {"PENDING", "IN_PROGRESS", "REVISION", "COMPLETED"}:
                raise HTTPException(status_code=400, detail="Status task tidak valid.")
            values["status"] = requested_status
        elif _is_leader(ctx):
            assignment_values = dict(values)
            assignment_values.setdefault("department_id", record.department_id)
            assignment_values.setdefault("assigned_to_id", record.assigned_to_id)
            assignment_values.setdefault("user_id", record.user_id)
            assignment_values.setdefault("shared_assignee_ids", record.shared_assignee_ids)
            _validate_leader_assignment(assignment_values, extra, ctx, db)
    elif model_key == "task-backlogs":
        if "readBy" in payload and "message" not in payload:
            readers = list(record.read_by or [])
            if uid not in readers:
                readers.append(uid)
            record.read_by = readers
            _commit(db)
            return {"status": "success", "data": _serialize(model_key, record, db)}
        if record.sender_uid != uid:
            raise HTTPException(status_code=403, detail="Anda hanya dapat mengubah pesan backlog yang Anda kirim.")
        if (record.extra_data or {}).get("isDeleted"):
            raise HTTPException(status_code=409, detail="Pesan yang sudah dihapus tidak dapat diubah.")
        message = payload.get("message")
        if not isinstance(message, str) or not message.strip():
            raise HTTPException(status_code=400, detail="Pesan tidak boleh kosong.")
        old_message = record.message or ""
        values = {"message": message.strip()}
        extra = dict(record.extra_data or {})
        extra.update(
            lastEditedAt=datetime.now(timezone.utc).isoformat(),
            lastEditedByUid=uid,
            lastEditedByName=ctx["name"],
            lastEditedByEmail=ctx["email"],
            updatedAt=datetime.now(timezone.utc).isoformat(),
        )
        values["extra_data"] = extra
        db.add(
            TaskBacklogHistory(
                id=uuid.uuid4().hex,
                task_id=record.task_id,
                root_task_id=record.root_task_id,
                backlog_id=record.id,
                action="edited",
                actor_uid=uid,
                actor_name=ctx["name"],
                actor_email=ctx["email"],
                actor_role=ctx["role"],
                message=old_message,
                created_at=datetime.now(timezone.utc),
                extra_data={"oldMessage": old_message, "newMessage": message.strip()},
            )
        )
    elif model_key == "leave-requests":
        requested_status = str(payload.get("status") or "").upper()
        if record.user_id == uid:
            if record.status != "PENDING" or requested_status != "CANCELLED":
                raise HTTPException(status_code=403, detail="Hanya pengajuan PENDING Anda yang dapat dibatalkan.")
            values = {"status": "CANCELLED"}
            extra = dict(record.extra_data or {})
            extra["cancelledAt"] = datetime.now(timezone.utc).isoformat()
            values["extra_data"] = extra
        else:
            if not _is_manager(ctx) or requested_status not in {"APPROVED", "REJECTED"}:
                raise HTTPException(status_code=403, detail="Hanya Leader atau HR yang dapat memproses pengajuan.")
            values = {"status": requested_status}
            if "approverNotes" in payload:
                values["approver_notes"] = str(payload["approverNotes"] or "")
    elif model_key == "business-trips":
        if "receipts" in payload:
            if set(payload) != {"receipts"}:
                raise HTTPException(status_code=400, detail="Metadata lampiran harus diperbarui terpisah.")
            if record.user_id != uid:
                raise HTTPException(status_code=403, detail="Hanya pemilik pengajuan yang dapat menyimpan lampiran.")
            requested_receipts = payload["receipts"]
            if not isinstance(requested_receipts, list):
                raise HTTPException(status_code=400, detail="Daftar lampiran tidak valid.")
            attachments = db.query(BusinessTripAttachment).filter(
                BusinessTripAttachment.claim_id == record.id
            ).all()
            attachment_by_id = {attachment.id: attachment for attachment in attachments}
            receipt_ids = [
                str(item.get("attachmentId") or "").strip()
                for item in requested_receipts
                if isinstance(item, dict)
            ]
            if len(receipt_ids) != len(requested_receipts) or any(
                not attachment_id for attachment_id in receipt_ids
            ):
                raise HTTPException(status_code=400, detail="ID lampiran tidak valid.")
            if len(receipt_ids) != len(set(receipt_ids)):
                raise HTTPException(status_code=400, detail="Lampiran duplikat tidak diizinkan.")
            if any(attachment_id not in attachment_by_id for attachment_id in receipt_ids):
                raise HTTPException(status_code=400, detail="Lampiran tidak terikat pada pengajuan ini.")
            values = {
                "receipts": [
                    {
                        "attachmentId": attachment_id,
                        "name": attachment_by_id[attachment_id].name or "attachment",
                        "mimeType": _safe_mime_type(attachment_by_id[attachment_id].mime_type),
                        "url": attachment_by_id[attachment_id].url
                        or f"/api/business-trip/attachments/{attachment_id}",
                    }
                    for attachment_id in receipt_ids
                ]
            }
        else:
            requested_status = str(payload.get("status") or "").upper()
            if record.user_id == uid:
                raise HTTPException(status_code=403, detail="Pengajuan perjalanan tidak dapat diubah setelah dikirim.")
            if not _is_manager(ctx) or requested_status not in {"APPROVED", "REJECTED"}:
                raise HTTPException(status_code=403, detail="Hanya Leader atau HR yang dapat memproses klaim.")
            values = {"status": requested_status}
            extra = dict(record.extra_data or {})
            extra["auditedAt"] = datetime.now(timezone.utc).isoformat()
            values["extra_data"] = extra

    complete_related_tasks = (
        model_key == "tasks"
        and "status" in payload
        and str(payload.get("status") or "").upper() == "COMPLETED"
    )
    for key, value in values.items():
        setattr(record, key, value)
    if complete_related_tasks:
        now = datetime.now(timezone.utc).isoformat()
        for related_task in related_tasks(record, db):
            if related_task.id == record.id:
                continue
            related_task.status = "COMPLETED"
            extra_data = dict(related_task.extra_data or {})
            extra_data["updatedAt"] = now
            related_task.extra_data = extra_data
    _commit(db)
    return {"status": "success", "data": _serialize(model_key, record, db)}


def _delete(model_key: str, record_id: str, uid: str, db: Session) -> dict[str, str]:
    ctx = _context(db, uid)
    model = MODELS[model_key]
    record = db.query(model).filter(model.id == record_id).first()
    if record is None:
        raise HTTPException(status_code=404, detail="Data tidak ditemukan.")
    if model_key == "task-backlog-history":
        raise HTTPException(status_code=405, detail="Riwayat backlog bersifat hanya-baca.")
    _check_write(model_key, record, ctx, db)
    if model_key == "task-backlogs":
        if record.sender_uid != uid:
            raise HTTPException(status_code=403, detail="Anda hanya dapat menghapus pesan backlog yang Anda kirim.")
        if (record.extra_data or {}).get("isDeleted"):
            return {"status": "success"}
        old_message = record.message or ""
        extra = dict(record.extra_data or {})
        extra.update(
            isDeleted=True,
            deletedAt=datetime.now(timezone.utc).isoformat(),
            deletedByUid=uid,
            deletedByName=ctx["name"],
            deletedByEmail=ctx["email"],
        )
        record.extra_data = extra
        db.add(
            TaskBacklogHistory(
                id=uuid.uuid4().hex,
                task_id=record.task_id,
                root_task_id=record.root_task_id,
                backlog_id=record.id,
                action="deleted",
                actor_uid=uid,
                actor_name=ctx["name"],
                actor_email=ctx["email"],
                actor_role=ctx["role"],
                message=old_message,
                created_at=datetime.now(timezone.utc),
                extra_data={"oldMessage": old_message},
            )
        )
        _commit(db)
        return {"status": "success"}
    elif model_key in {"leave-requests", "business-trips"}:
        raise HTTPException(status_code=405, detail="Gunakan endpoint status untuk mengubah pengajuan.")
    elif model_key == "tasks" and not _is_manager(ctx):
        raise HTTPException(status_code=403, detail="Hanya Leader atau HR yang dapat menghapus task.")
    elif model_key in {"clients", "projects"} and not _is_manager(ctx):
        raise HTTPException(status_code=403, detail="Aksi ini hanya tersedia untuk Leader atau HR.")
    elif model_key == "clients":
        active_projects = db.query(Project).filter(Project.client_id == record_id).all()
        if any(not (project.extra_data or {}).get("isArchived") for project in active_projects):
            raise HTTPException(status_code=409, detail="Client masih digunakan oleh project aktif.")
    elif model_key == "projects":
        if db.query(Task).filter(Task.project_id == record_id).first() is not None:
            raise HTTPException(status_code=409, detail="Project masih digunakan oleh task.")
    db.delete(record)
    _commit(db)
    return {"status": "success"}


def _attach_crud(model_key: str, prefix: str) -> None:
    @router.get(prefix)
    def list_items(
        task_id: Optional[str] = Query(default=None, alias="taskId"),
        root_task_id: Optional[str] = Query(default=None, alias="rootTaskId"),
        employee_id: Optional[str] = Query(default=None, alias="employeeId"),
        backlog_id: Optional[str] = Query(default=None, alias="backlogId"),
        status: Optional[str] = None,
        limit: int = 500,
        uid: str = Depends(get_current_uid),
        db: Session = Depends(get_db),
    ):
        return _list_records(
            model_key,
            uid,
            db,
            task_id,
            root_task_id,
            employee_id,
            status,
            limit,
            backlog_id,
        )

    @router.post(prefix)
    def create_item(
        background_tasks: BackgroundTasks,
        payload: dict[str, Any] = Body(...),
        uid: str = Depends(get_current_uid),
        db: Session = Depends(get_db),
    ):
        result = _create(model_key, payload, uid, db)
        if model_key in {"task-backlogs", "task-daily-reports"}:
            data = result.get("data") or {}
            task_id = str(data.get("taskId") or "")
            if task_id:
                _queue_task_data_events(
                    background_tasks,
                    model_key,
                    task_id,
                    db,
                    backlog_id=str(data.get("id") or "") or None,
                )
        return result

    @router.get(f"{prefix}/{{record_id}}")
    def get_item(
        record_id: str,
        uid: str = Depends(get_current_uid),
        db: Session = Depends(get_db),
    ):
        ctx = _context(db, uid)
        record = db.query(MODELS[model_key]).filter(MODELS[model_key].id == record_id).first()
        if record is None:
            raise HTTPException(status_code=404, detail="Data tidak ditemukan.")
        if not _visible(model_key, record, ctx, db):
            raise HTTPException(status_code=403, detail="Anda tidak memiliki akses ke data ini.")
        return _serialize(model_key, record, db)

    @router.patch(f"{prefix}/{{record_id}}")
    def patch_item(
        background_tasks: BackgroundTasks,
        record_id: str,
        payload: dict[str, Any] = Body(...),
        uid: str = Depends(get_current_uid),
        db: Session = Depends(get_db),
    ):
        result = _update(model_key, record_id, payload, uid, db)
        if model_key in {"task-backlogs", "task-daily-reports"} and not (
            model_key == "task-backlogs" and "readBy" in payload and "message" not in payload
        ):
            data = result.get("data") or {}
            task_id = str(data.get("taskId") or "")
            if task_id:
                _queue_task_data_events(
                    background_tasks,
                    model_key,
                    task_id,
                    db,
                    backlog_id=record_id if model_key == "task-backlogs" else None,
                    include_history=model_key == "task-backlogs" and "message" in payload,
                )
        return result

    @router.delete(f"{prefix}/{{record_id}}")
    def delete_item(
        background_tasks: BackgroundTasks,
        record_id: str,
        uid: str = Depends(get_current_uid),
        db: Session = Depends(get_db),
    ):
        record = None
        if model_key == "task-backlogs":
            record = db.query(MODELS[model_key]).filter(MODELS[model_key].id == record_id).first()
        result = _delete(model_key, record_id, uid, db)
        if model_key == "task-backlogs" and record is not None and record.task_id:
            _queue_task_data_events(
                background_tasks,
                model_key,
                str(record.task_id or ""),
                db,
                backlog_id=record_id,
                include_history=True,
            )
        return result


for _key, _prefix in (
    ("tasks", "/api/tasks"),
    ("projects", "/api/projects"),
    ("clients", "/api/clients"),
    ("task-daily-reports", "/api/task-daily-reports"),
    ("task-backlogs", "/api/task-backlogs"),
    ("task-backlog-history", "/api/task-backlog-history"),
    ("leave-requests", "/api/leave-requests"),
    ("business-trips", "/api/business-trip"),
):
    _attach_crud(_key, _prefix)


@router.get("/api/leave-requests/{record_id}/attachments/{attachment_id}")
def download_leave_certificate(
    record_id: str,
    attachment_id: str,
    uid: str = Depends(get_current_uid),
    db: Session = Depends(get_db),
):
    ctx = _context(db, uid)
    record = db.query(LeaveRequest).filter(LeaveRequest.id == record_id).first()
    if record is None:
        raise HTTPException(status_code=404, detail="Pengajuan cuti tidak ditemukan.")
    if not _visible("leave-requests", record, ctx, db):
        raise HTTPException(status_code=403, detail="Anda tidak memiliki akses ke surat dokter ini.")

    try:
        certificate = json.loads(record.doctor_certificate or "{}")
    except json.JSONDecodeError:
        certificate = {}
    expected_url = f"/api/leave-requests/{record_id}/attachments/{attachment_id}"
    if not isinstance(certificate, dict) or certificate.get("url") != expected_url:
        raise HTTPException(status_code=404, detail="Lampiran surat dokter tidak ditemukan.")
    if not file_path(attachment_id).is_file():
        raise HTTPException(status_code=404, detail="File surat dokter tidak ditemukan pada penyimpanan.")
    filename = re.sub(
        r"[^A-Za-z0-9._-]",
        "_",
        os.path.basename(str(certificate.get("name") or "surat-dokter")),
    )[:150] or "surat-dokter"
    return FileResponse(
        file_path(attachment_id),
        media_type=_safe_mime_type(certificate.get("mimeType")),
        filename=filename,
    )


@router.post("/api/task-attachments")
async def upload_task_attachment(
    task_id: Optional[str] = Form(default=None),
    taskId: Optional[str] = Form(default=None),
    file: UploadFile = File(...),
    uid: str = Depends(get_current_uid),
    db: Session = Depends(get_db),
):
    ctx = _context(db, uid)
    target_task_id = (taskId or task_id or "").strip()
    if not target_task_id:
        raise HTTPException(status_code=400, detail="Task wajib diisi.")
    task = _require_task(target_task_id, ctx, db)
    content = await read_upload(file)
    last_order = db.query(func.max(TaskAttachment.sort_order)).filter(
        TaskAttachment.task_id == task.id
    ).scalar()
    name = os.path.basename((file.filename or "attachment").replace("\\", "/"))
    attachment_id = uuid.uuid4().hex
    attachment = TaskAttachment(
        id=attachment_id,
        task_id=task.id,
        sort_order=int(last_order or 0) + 1,
        name=name[:255],
        mime_type=_safe_mime_type(file.content_type),
        url=f"/api/task-attachments/{attachment_id}",
        size_bytes=len(content),
        added_by=ctx["email"] or uid,
        created_at=datetime.now(timezone.utc),
    )
    write_file(attachment_id, content)
    db.add(attachment)
    try:
        _commit(db)
    except Exception:
        delete_file(attachment_id)
        raise
    return {
        "id": attachment.id,
        "taskId": attachment.task_id,
        "name": attachment.name,
        "mimeType": attachment.mime_type,
        "sizeBytes": attachment.size_bytes,
        "url": attachment.url,
        "downloadUrl": attachment.url,
    }


@router.get("/api/task-attachments")
def list_task_attachments(
    taskId: Optional[str] = Query(default=None),
    task_id: Optional[str] = Query(default=None),
    uid: str = Depends(get_current_uid),
    db: Session = Depends(get_db),
):
    ctx = _context(db, uid)
    target_task_id = (taskId or task_id or "").strip()
    if not target_task_id:
        raise HTTPException(status_code=400, detail="Task wajib diisi.")
    task = _require_task(target_task_id, ctx, db)
    group_ids = [item.id for item in conversation_tasks(task, db)] or [task.id]
    rows = db.query(TaskAttachment).filter(TaskAttachment.task_id.in_(group_ids)).all()
    return {
        "data": [
            _attachment_metadata(row, "/api/task-attachments")
            for row in rows
        ]
    }


@router.get("/api/task-attachments/{attachment_id}")
def download_task_attachment(
    attachment_id: str,
    uid: str = Depends(get_current_uid),
    db: Session = Depends(get_db),
):
    ctx = _context(db, uid)
    attachment = db.query(TaskAttachment).filter(TaskAttachment.id == attachment_id).first()
    if attachment is None:
        raise HTTPException(status_code=404, detail="Lampiran tidak ditemukan.")
    task = db.query(Task).filter(Task.id == attachment.task_id).first()
    if task is None:
        raise HTTPException(status_code=404, detail="Task tidak ditemukan.")
    if not any(_task_visible(candidate, ctx) for candidate in conversation_tasks(task, db)):
        raise HTTPException(status_code=403, detail="Anda tidak memiliki akses ke lampiran ini.")
    if not file_path(attachment.id).is_file():
        raise HTTPException(status_code=404, detail="File lampiran tidak ditemukan pada penyimpanan.")
    name = os.path.basename((attachment.name or "attachment").replace("\\", "/"))
    safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", name)[:150] or "attachment"
    return FileResponse(
        file_path(attachment.id),
        media_type=_safe_mime_type(attachment.mime_type),
        filename=safe_name,
    )


@router.delete("/api/task-attachments/{attachment_id}")
def delete_task_attachment(
    attachment_id: str,
    uid: str = Depends(get_current_uid),
    db: Session = Depends(get_db),
):
    ctx = _context(db, uid)
    attachment = db.query(TaskAttachment).filter(TaskAttachment.id == attachment_id).first()
    if attachment is None:
        raise HTTPException(status_code=404, detail="Lampiran tidak ditemukan.")
    task = _require_task(attachment.task_id, ctx, db)
    if not _is_manager(ctx) and task.user_id != uid and task.assigned_to_id != uid:
        raise HTTPException(status_code=403, detail="Anda tidak dapat menghapus lampiran ini.")
    attachment_id = attachment.id
    db.delete(attachment)
    _commit(db)
    delete_file(attachment_id)
    return {"status": "success"}


@router.post("/api/business-trip/attachments")
async def upload_business_trip_attachment(
    claim_id: Optional[str] = Form(default=None),
    claimId: Optional[str] = Form(default=None),
    file: UploadFile = File(...),
    uid: str = Depends(get_current_uid),
    db: Session = Depends(get_db),
):
    ctx = _context(db, uid)
    target_claim_id = (claimId or claim_id or "").strip()
    if not target_claim_id:
        raise HTTPException(status_code=400, detail="Pengajuan perjalanan wajib diisi.")
    claim = db.query(BusinessTrip).filter(BusinessTrip.id == target_claim_id).first()
    if claim is None:
        raise HTTPException(status_code=404, detail="Pengajuan perjalanan tidak ditemukan.")
    if not _visible("business-trips", claim, ctx, db):
        raise HTTPException(status_code=403, detail="Anda tidak memiliki akses ke pengajuan ini.")
    content = await read_upload(file)
    name = os.path.basename((file.filename or "attachment").replace("\\", "/"))
    attachment_id = uuid.uuid4().hex
    attachment = BusinessTripAttachment(
        id=attachment_id,
        claim_id=claim.id,
        user_id=claim.user_id,
        name=name[:255],
        mime_type=_safe_mime_type(file.content_type),
        url=f"/api/business-trip/attachments/{attachment_id}",
        extra_data={"sizeBytes": len(content)},
    )
    write_file(attachment_id, content)
    db.add(attachment)
    try:
        _commit(db)
    except Exception:
        delete_file(attachment_id)
        raise
    return {
        "attachmentId": attachment.id,
        "name": attachment.name,
        "mimeType": attachment.mime_type,
        "sizeBytes": len(content),
        "url": attachment.url,
        "downloadUrl": attachment.url,
    }


@router.get("/api/business-trip/attachments")
def list_business_trip_attachments(
    claimId: Optional[str] = Query(default=None),
    claim_id: Optional[str] = Query(default=None),
    uid: str = Depends(get_current_uid),
    db: Session = Depends(get_db),
):
    ctx = _context(db, uid)
    target_claim_id = (claimId or claim_id or "").strip()
    if not target_claim_id:
        raise HTTPException(status_code=400, detail="Pengajuan perjalanan wajib diisi.")
    claim = db.query(BusinessTrip).filter(BusinessTrip.id == target_claim_id).first()
    if claim is None:
        raise HTTPException(status_code=404, detail="Pengajuan perjalanan tidak ditemukan.")
    if not _visible("business-trips", claim, ctx, db):
        raise HTTPException(status_code=403, detail="Anda tidak memiliki akses ke pengajuan ini.")
    rows = db.query(BusinessTripAttachment).filter(
        BusinessTripAttachment.claim_id == claim.id
    ).all()
    return {
        "data": [
            _attachment_metadata(row, "/api/business-trip/attachments")
            for row in rows
        ]
    }


@router.get("/api/business-trip/attachments/{attachment_id}")
def download_business_trip_attachment(
    attachment_id: str,
    uid: str = Depends(get_current_uid),
    db: Session = Depends(get_db),
):
    ctx = _context(db, uid)
    attachment = db.query(BusinessTripAttachment).filter(
        BusinessTripAttachment.id == attachment_id
    ).first()
    if attachment is None:
        raise HTTPException(status_code=404, detail="Lampiran tidak ditemukan.")
    claim = db.query(BusinessTrip).filter(BusinessTrip.id == attachment.claim_id).first()
    if claim is None or not _visible("business-trips", claim, ctx, db):
        raise HTTPException(status_code=403, detail="Anda tidak memiliki akses ke lampiran ini.")
    if not file_path(attachment.id).is_file():
        raise HTTPException(status_code=404, detail="File lampiran tidak ditemukan pada penyimpanan.")
    name = os.path.basename((attachment.name or "attachment").replace("\\", "/"))
    safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", name)[:150] or "attachment"
    return FileResponse(
        file_path(attachment.id),
        media_type=_safe_mime_type(attachment.mime_type),
        filename=safe_name,
    )
