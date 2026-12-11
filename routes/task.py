from fastapi import APIRouter, HTTPException, BackgroundTasks, Depends
from pydantic import BaseModel
from typing import Any, Literal, Optional
from datetime import date, datetime, timezone
import logging
import pandas as pd
from fastapi import UploadFile, File, Form
from fastapi.responses import Response
from fpdf import FPDF
from sqlalchemy import or_
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from database import get_db
from models import Client, Project, Task, TaskAttachment, TaskDailyReport, User
from routes.profile import get_current_uid
from services.user_serializer import user_to_api_dict
import io
import uuid
from services.mailer import send_task_assignment_email
from services.task_relations import related_tasks
from services.file_storage import delete_file, read_upload, write_file

router_projects = APIRouter(prefix="/api/projects", tags=["Projects"])
router_clients = APIRouter(prefix="/api/clients", tags=["Clients"])
router = APIRouter(prefix="/api/tasks", tags=["Task Management"])
logger = logging.getLogger(__name__)


def get_leader_identity(
    uid: str = Depends(get_current_uid),
    db: Session = Depends(get_db),
) -> dict[str, str]:
    user = db.query(User).filter(or_(User.id == uid, User.uid == uid)).first()
    if user is None:
        raise HTTPException(status_code=403, detail="Akun tidak memiliki profil pengguna.")

    profile = user.extra_data or {}
    role = str(user.role or "").strip().lower().replace("_", "-")
    if role not in {"leader", "lead", "lead-department", "hr", "admin"}:
        raise HTTPException(status_code=403, detail="Aksi ini hanya tersedia untuk Leader atau HR.")

    return {
        "uid": uid,
        "role": role,
        "email": str(user.email or "").strip().lower(),
        "name": str(user.full_name or user.email or "Leader").strip(),
        "departmentId": str(
            user.department_id
            or profile.get("departmentId")
            or profile.get("department")
            or ""
        ).strip(),
    }


class LeaderTaskAssignmentRequest(BaseModel):
    title: str
    description: str
    projectId: str
    assignmentType: Literal["department", "employee"]
    detailTask: Optional[str] = ""
    mandays: Optional[str] = ""
    endpointApi: Optional[str] = ""
    projectName: Optional[str] = ""
    clientName: Optional[str] = ""
    internalProduct: Optional[str] = ""
    departmentId: Optional[str] = ""
    departmentName: Optional[str] = ""
    departmentLeadId: Optional[str] = ""
    assignedToId: Optional[str] = ""
    assignedToName: Optional[str] = ""
    assignedToEmail: Optional[str] = ""
    assignedEmployeeIds: Optional[list[str]] = None
    userName: Optional[str] = ""
    userEmail: Optional[str] = ""
    priority: Optional[Literal["LOW", "MEDIUM", "HIGH"]] = "MEDIUM"
    startDate: Optional[str] = ""
    deadline: Optional[str] = ""
    relatedTaskId: Optional[str] = ""
    relatedTaskTitle: Optional[str] = ""
    # Legacy clients used hierarchy fields for a task relation.
    parentTaskId: Optional[str] = ""
    parentTaskTitle: Optional[str] = ""
    rootTaskId: Optional[str] = ""


def _date_value(value: Optional[str], field_name: str) -> Optional[date]:
    if not value:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError as error:
        raise HTTPException(status_code=400, detail=f"Tanggal {field_name} tidak valid.") from error


def _task_to_api(task: Task) -> dict[str, Any]:
    data = dict(task.extra_data or {})
    data.update(
        {
            "id": task.id,
            "title": task.title or "",
            "description": task.description or "",
            "detailTask": task.detail_task or "",
            "status": task.status or "",
            "priority": task.priority or "",
            "startDate": task.start_date.isoformat() if task.start_date else "",
            "deadline": task.deadline.isoformat() if task.deadline else "",
            "mandays": str(task.mandays) if task.mandays is not None else "",
            "endpointApi": task.endpoint_api or "",
            "internalProduct": task.internal_product or "",
            "isSharedTask": bool(task.is_shared_task),
            "projectId": task.project_id or "",
            "projectName": task.project_name or "",
            "clientName": task.client_name or "",
            "departmentId": task.department_id or "",
            "departmentName": task.department_name or "",
            "createdByUid": task.created_by_uid or "",
            "createdByEmail": task.created_by_email or "",
            "createdByRole": task.created_by_role or "",
            "assignedByUid": task.assigned_by_uid or "",
            "assignedByEmail": task.assigned_by_email or "",
            "assignedToId": task.assigned_to_id or "",
            "assignedToEmail": task.assigned_to_email or "",
            "assignedToName": task.assigned_to_name or "",
            "userId": task.user_id or "",
            "userEmail": task.user_email or "",
            "userName": task.user_name or "",
            "parentTaskId": task.parent_task_id or "",
            "parentTaskTitle": task.parent_task_title or "",
            "relatedTaskId": task.related_task_id or "",
            "relatedTaskTitle": task.related_task_title or "",
            "rootTaskId": task.root_task_id or "",
            "sharedTaskGroupId": task.shared_task_group_id or "",
            "sourceTaskId": task.source_task_id or "",
            "sourceLeaderEmail": task.source_leader_email or "",
            "attachments": task.attachments or [],
            "sharedAssigneeIds": task.shared_assignee_ids or [],
            "sharedAssignees": task.shared_assignees or [],
            "createdAt": task.created_at.isoformat() if task.created_at else "",
        }
    )
    return data


def _task_from_api(task_id: str, data: dict[str, Any]) -> Task:
    mapped_fields = {
        "title", "description", "detailTask", "status", "priority", "startDate",
        "deadline", "mandays", "endpointApi", "internalProduct", "isSharedTask",
        "projectId", "projectName", "clientName", "departmentId", "departmentName",
        "createdByUid", "createdByEmail", "createdByRole", "assignedByUid",
        "assignedByEmail", "assignedToId", "assignedToEmail", "assignedToName",
        "userId", "userEmail", "userName", "parentTaskId", "parentTaskTitle",
        "relatedTaskId", "relatedTaskTitle", "rootTaskId", "sharedTaskGroupId",
        "sourceTaskId", "sourceLeaderEmail", "attachments", "sharedAssigneeIds",
        "sharedAssignees", "createdAt", "id",
    }
    mandays = data.get("mandays")
    try:
        parsed_mandays = int(mandays) if mandays not in (None, "") else None
    except (TypeError, ValueError) as error:
        raise HTTPException(status_code=400, detail="Nilai mandays tidak valid.") from error

    return Task(
        id=task_id,
        title=data.get("title"),
        description=data.get("description"),
        detail_task=data.get("detailTask"),
        status=data.get("status"),
        priority=data.get("priority"),
        start_date=_date_value(data.get("startDate"), "mulai"),
        deadline=_date_value(data.get("deadline"), "deadline"),
        mandays=parsed_mandays,
        endpoint_api=data.get("endpointApi"),
        internal_product=data.get("internalProduct"),
        is_shared_task=bool(data.get("isSharedTask")),
        project_id=data.get("projectId"),
        project_name=data.get("projectName"),
        client_name=data.get("clientName"),
        department_id=data.get("departmentId"),
        department_name=data.get("departmentName"),
        created_by_uid=data.get("createdByUid"),
        created_by_email=data.get("createdByEmail"),
        created_by_role=data.get("createdByRole"),
        assigned_by_uid=data.get("assignedByUid"),
        assigned_by_email=data.get("assignedByEmail"),
        assigned_to_id=data.get("assignedToId"),
        assigned_to_email=data.get("assignedToEmail"),
        assigned_to_name=data.get("assignedToName"),
        user_id=data.get("userId"),
        user_email=data.get("userEmail"),
        user_name=data.get("userName"),
        parent_task_id=data.get("parentTaskId"),
        parent_task_title=data.get("parentTaskTitle"),
        related_task_id=data.get("relatedTaskId"),
        related_task_title=data.get("relatedTaskTitle"),
        root_task_id=data.get("rootTaskId"),
        shared_task_group_id=data.get("sharedTaskGroupId"),
        source_task_id=data.get("sourceTaskId"),
        source_leader_email=data.get("sourceLeaderEmail"),
        attachments=data.get("attachments") or [],
        shared_assignee_ids=data.get("sharedAssigneeIds") or [],
        shared_assignees=data.get("sharedAssignees") or [],
        created_at=datetime.now(timezone.utc),
        extra_data={key: value for key, value in data.items() if key not in mapped_fields},
    )


def _project_to_api(project: Project) -> dict[str, Any]:
    data = dict(project.extra_data or {})
    data.update(
        {
            "id": project.id,
            "name": project.name or "",
            "clientId": project.client_id or "",
            "clientName": project.client_name or "",
            "internalProduct": project.internal_product or "",
            "picName": project.pic_name or "",
            "status": project.status or "",
            "startDate": project.start_date.isoformat() if project.start_date else "",
            "deadline": project.deadline.isoformat() if project.deadline else "",
            "createdAt": project.created_at.isoformat() if project.created_at else "",
        }
    )
    return data


def _client_to_api(client: Client) -> dict[str, Any]:
    data = dict(client.extra_data or {})
    data.update(
        {
            "id": client.id,
            "name": client.name or "",
            "company": client.company or "",
            "createdAt": client.created_at.isoformat() if client.created_at else "",
        }
    )
    return data


def _daily_report_to_api(report: TaskDailyReport) -> dict[str, Any]:
    data = dict(report.extra_data or {})
    data.update(
        {
            "id": report.id,
            "taskId": report.task_id or "",
            "rootTaskId": report.root_task_id or "",
            "taskTitle": report.task_title or "",
            "projectId": report.project_id or "",
            "projectName": report.project_name or "",
            "employeeId": report.employee_id or "",
            "employeeName": report.employee_name or "",
            "employeeEmail": report.employee_email or "",
            "workDate": report.work_date.isoformat() if report.work_date else "",
            "description": report.description or "",
            "submittedAt": report.submitted_at.isoformat() if report.submitted_at else "",
        }
    )
    return data


def _find_user(db: Session, user_id: str) -> Optional[User]:
    return db.query(User).filter(or_(User.id == user_id, User.uid == user_id)).first()


def _commit_or_503(db: Session, message: str) -> None:
    try:
        db.commit()
    except SQLAlchemyError as error:
        db.rollback()
        logger.exception("PostgreSQL task operation failed.")
        raise HTTPException(status_code=503, detail=message) from error


def collect_task_tree(db: Session, initial_tasks: list[Task]) -> list[Task]:
    task_docs: dict[str, Task] = {}
    pending = list(initial_tasks)

    while pending:
        task = pending.pop()
        if task.id in task_docs:
            continue
        task_docs[task.id] = task
        pending.extend(
            child
            for child in db.query(Task).filter(
                or_(Task.parent_task_id == task.id, Task.root_task_id == task.id)
            ).all()
            if child.id not in task_docs
        )

    return list(task_docs.values())


def archive_task_docs(db: Session, task_docs: list[Task], identity: dict[str, str]) -> int:
    active_docs = [
        task
        for task in task_docs
        if not (task.extra_data or {}).get("isArchived")
    ]
    for task in active_docs:
        extra_data = dict(task.extra_data or {})
        extra_data.update(
            {
                "isArchived": True,
                "archivedAt": datetime.now(timezone.utc).isoformat(),
                "archivedByUid": identity["uid"],
                "archivedByEmail": identity["email"],
                "archivedByName": identity["name"],
            }
        )
        task.extra_data = extra_data
    return len(active_docs)


def validate_task_archive_scope(task_docs: list[Task], identity: dict[str, str]) -> None:
    if identity["role"] in {"admin", "hr", "leader"}:
        return
    department_id = identity["departmentId"]
    if not department_id or any(task.department_id != department_id for task in task_docs):
        raise HTTPException(status_code=403, detail="Task hanya dapat diarsipkan dalam departemen Anda.")


@router.post("/leader-assignment")
def create_leader_assignment(
    req: LeaderTaskAssignmentRequest,
    identity: dict[str, str] = Depends(get_leader_identity),
    db: Session = Depends(get_db),
):
    if not req.title.strip() or not req.description.strip() or not req.projectId.strip():
        raise HTTPException(status_code=400, detail="Judul, brief, dan project wajib diisi.")

    project_record = db.query(Project).filter(Project.id == req.projectId.strip()).first()
    if project_record is None or (project_record.extra_data or {}).get("isArchived"):
        raise HTTPException(status_code=404, detail="Project tidak ditemukan atau sudah diarsipkan.")

    department_id = (req.departmentId or "").strip()
    department_lead_id = ""
    assigned_to_id = (req.assignedToId or "").strip()
    assigned_to_email = (req.assignedToEmail or "").strip().lower()
    employee = None
    employees = []
    department_lead = None
    if req.assignmentType == "employee":
        employee_ids = list(dict.fromkeys(
            employee_id.strip()
            for employee_id in (req.assignedEmployeeIds or [assigned_to_id])
            if employee_id and employee_id.strip()
        ))
        if not employee_ids:
            raise HTTPException(status_code=400, detail="Penerima employee belum lengkap.")
        if assigned_to_id and assigned_to_id != employee_ids[0]:
            raise HTTPException(status_code=400, detail="Penerima utama harus menjadi employee pertama dalam daftar.")
        assigned_to_id = employee_ids[0]
        for employee_id in employee_ids:
            assigned_user = _find_user(db, employee_id)
            assigned_employee = user_to_api_dict(assigned_user) if assigned_user else None
            employee_role = str((assigned_employee or {}).get("role") or "").strip().lower().replace("_", "-")
            employee_email = str((assigned_employee or {}).get("email") or "").strip().lower()
            if employee_role not in {"employee", "karyawan", "staff"} or not employee_email:
                raise HTTPException(status_code=400, detail="Semua penerima harus merupakan employee terdaftar dengan email.")
            if employee_id == assigned_to_id and assigned_to_email and employee_email != assigned_to_email:
                raise HTTPException(status_code=400, detail="Email penerima utama tidak sesuai dengan data employee.")
            employee_department_id = str(
                (assigned_employee or {}).get("departmentId")
                or (assigned_employee or {}).get("department")
                or (assigned_employee or {}).get("departmentName")
                or ""
            ).strip()
            if employee_id == assigned_to_id:
                department_id = employee_department_id or department_id
            employees.append({
                "id": employee_id,
                "fullName": str((assigned_employee or {}).get("fullName") or (assigned_employee or {}).get("name") or employee_email).strip(),
                "email": employee_email,
                "departmentId": employee_department_id,
                "departmentName": str(
                    (assigned_employee or {}).get("departmentName")
                    or (assigned_employee or {}).get("department")
                    or employee_department_id
                ).strip(),
            })
        employee_user = _find_user(db, assigned_to_id)
        employee = user_to_api_dict(employee_user) if employee_user else {}
        assigned_to_email = str(employee.get("email") or "").strip().lower()
        department_lead_id = (req.departmentLeadId or "").strip()
        if department_lead_id:
            lead_user = _find_user(db, department_lead_id)
            department_lead = user_to_api_dict(lead_user) if lead_user else None
            lead_role = str((department_lead or {}).get("role") or "").strip().lower().replace("_", "-")
            if lead_role not in {"leader", "lead", "lead-department"}:
                raise HTTPException(status_code=400, detail="Penerima harus merupakan akun Leader atau Lead Department terdaftar.")
            if not department_id:
                department_id = str(
                    (department_lead or {}).get("departmentId")
                    or (department_lead or {}).get("department")
                    or (department_lead or {}).get("departmentName")
                    or ""
                ).strip()
    else:
        department_lead_id = (req.departmentLeadId or "").strip()
        if not department_lead_id:
            raise HTTPException(status_code=400, detail="Penerima Lead Department atau Leader wajib dipilih.")
        lead_user = _find_user(db, department_lead_id)
        department_lead = user_to_api_dict(lead_user) if lead_user else None
        lead_role = str((department_lead or {}).get("role") or "").strip().lower().replace("_", "-")
        if lead_role not in {"leader", "lead", "lead-department"}:
            raise HTTPException(status_code=400, detail="Penerima harus merupakan akun Leader atau Lead Department terdaftar.")
        lead_department_id = str(
            (department_lead or {}).get("departmentId")
            or (department_lead or {}).get("department")
            or (department_lead or {}).get("departmentName")
            or ""
        ).strip()
        if department_id and lead_department_id and department_id != lead_department_id:
            raise HTTPException(status_code=400, detail="Department tujuan tidak sesuai dengan Lead yang dipilih.")
        department_id = lead_department_id or department_id
        if lead_role != "leader" and not department_id:
            raise HTTPException(status_code=400, detail="Department tujuan wajib dipilih.")

    if identity["role"] == "lead-department":
        own_department = identity["departmentId"]
        if not own_department or department_id != own_department:
            raise HTTPException(status_code=403, detail="Task hanya dapat dibuat untuk department Anda.")
        if req.assignmentType == "employee" and not department_id:
            raise HTTPException(status_code=403, detail="Employee tujuan belum terdaftar di department Anda.")
        if req.assignmentType == "employee" and any(
            assigned_employee["departmentId"] != own_department for assigned_employee in employees
        ):
            raise HTTPException(status_code=403, detail="Semua employee tujuan harus berasal dari department Anda.")
    if len(employees) > 5:
        raise HTTPException(status_code=400, detail="Maksimal 5 employee dapat menerima satu task.")

    project = _project_to_api(project_record)
    task_id = uuid.uuid4().hex
    task_data = {
        "title": req.title.strip(),
        "detailTask": (req.detailTask or "").strip(),
        "mandays": (req.mandays or "").strip(),
        "endpointApi": (req.endpointApi or "").strip(),
        "description": req.description.strip(),
        "projectId": req.projectId.strip(),
        "projectName": project.get("name") or req.projectName or "",
        "clientName": project.get("clientName") or req.clientName or "",
        "internalProduct": project.get("internalProduct") or req.internalProduct or "",
        "assignmentType": req.assignmentType,
        "departmentId": department_id,
        "departmentName": str(
            (employee or {}).get("departmentName")
            or (employee or {}).get("department")
            or (department_lead or {}).get("departmentName")
            or (department_lead or {}).get("department")
            or req.departmentName
            or ""
        ).strip(),
        "departmentLeadId": department_lead_id,
        "priority": req.priority or "MEDIUM",
        "startDate": (req.startDate or "").strip(),
        "deadline": (req.deadline or "").strip(),
        "status": "PENDING",
        "createdByRole": identity["role"],
        "createdByUid": identity["uid"],
        "createdByEmail": identity["email"],
        "assignedByUid": identity["uid"],
        "assignedByEmail": identity["email"],
        "sourceLeaderEmail": identity["email"],
        "attachments": [],
        "createdAt": datetime.now(timezone.utc).isoformat(),
    }
    if req.assignmentType == "employee":
        task_data.update({
            "assignedToId": assigned_to_id,
            "userId": assigned_to_id,
            "assignedToName": str((employee or {}).get("fullName") or (employee or {}).get("name") or req.assignedToName or req.userName or "").strip(),
            "assignedToEmail": assigned_to_email,
            "userName": str((employee or {}).get("fullName") or (employee or {}).get("name") or req.userName or req.assignedToName or "").strip(),
            "userEmail": assigned_to_email,
            "assignedEmployees": employees,
            "assignedEmployeeIds": [assigned_employee["id"] for assigned_employee in employees],
            "rootTaskId": task_id,
        })
    else:
        task_data["departmentLeadEmail"] = str((department_lead or {}).get("email") or "").strip().lower()

    related_task_id = (req.relatedTaskId or req.parentTaskId or "").strip()
    if related_task_id:
        related_task = db.query(Task).filter(Task.id == related_task_id).first()
        if related_task is None or (related_task.extra_data or {}).get("isArchived"):
            raise HTTPException(status_code=404, detail="Task yang direlasikan tidak ditemukan atau sudah diarsipkan.")
        if (
            identity["role"] == "lead-department"
            and related_task.department_id != identity["departmentId"]
        ):
            raise HTTPException(status_code=403, detail="Task terkait harus berasal dari departemen Anda.")
        task_data["relatedTaskId"] = related_task_id
        task_data["relatedTaskTitle"] = str(
            related_task.title or req.relatedTaskTitle or req.parentTaskTitle or ""
        ).strip()

    employee_task_ids = []
    if req.assignmentType == "employee":
        is_shared_task = len(employees) > 1
        shared_assignees = [
            {
                "id": assigned_employee["id"],
                "fullName": assigned_employee["fullName"],
                "email": assigned_employee["email"],
            }
            for assigned_employee in employees
        ]
        shared_assignee_ids = [assigned_employee["id"] for assigned_employee in employees]
        if is_shared_task:
            task_data.update({
                "isSharedTask": True,
                "sharedTaskGroupId": task_id,
                "sharedAssignees": shared_assignees,
                "sharedAssigneeIds": shared_assignee_ids,
            })
        employee_task_ids.append({"employeeId": employees[0]["id"], "taskId": task_id})
        if is_shared_task:
            db.add(_task_from_api(task_id, task_data))
            for assigned_employee in employees[1:]:
                employee_task_id = uuid.uuid4().hex
                employee_task_data = dict(task_data)
                employee_task_data.pop("assignmentType", None)
                employee_task_data.update({
                    "assignedToId": assigned_employee["id"],
                    "userId": assigned_employee["id"],
                    "assignedToName": assigned_employee["fullName"],
                    "assignedToEmail": assigned_employee["email"],
                    "userName": assigned_employee["fullName"],
                    "userEmail": assigned_employee["email"],
                    "assignedEmployees": [assigned_employee],
                    "departmentId": assigned_employee["departmentId"],
                    "departmentName": assigned_employee["departmentName"],
                    "parentTaskId": task_id,
                    "parentTaskTitle": task_data["title"],
                    "rootTaskId": task_id,
                    "sourceTaskId": task_id,
                    "isSharedTask": True,
                    "sharedTaskGroupId": task_id,
                    "sharedAssignees": shared_assignees,
                    "sharedAssigneeIds": shared_assignee_ids,
                })
                db.add(_task_from_api(employee_task_id, employee_task_data))
                employee_task_ids.append({
                    "employeeId": assigned_employee["id"],
                    "taskId": employee_task_id,
                })
        else:
            db.add(_task_from_api(task_id, task_data))
        _commit_or_503(db, "Task belum dapat disimpan ke PostgreSQL.")
        return {
            "status": "success",
            "taskId": task_id,
            "employeeTaskIds": employee_task_ids,
        }

    db.add(_task_from_api(task_id, task_data))
    _commit_or_503(db, "Task belum dapat disimpan ke PostgreSQL.")
    return {"status": "success", "taskId": task_id}


@router_projects.patch("/{project_id}/archive")
def archive_project(
    project_id: str,
    identity: dict[str, str] = Depends(get_leader_identity),
    db: Session = Depends(get_db),
):
    project = db.query(Project).filter(Project.id == project_id).first()
    if project is None:
        raise HTTPException(status_code=404, detail="Project tidak ditemukan.")
    if (project.extra_data or {}).get("isArchived"):
        return {"status": "success", "archivedTaskCount": 0}

    project_tasks = db.query(Task).filter(Task.project_id == project_id).all()
    task_docs = collect_task_tree(db, project_tasks)
    archived_task_count = archive_task_docs(db, task_docs, identity)
    extra_data = dict(project.extra_data or {})
    extra_data.update(
        {
            "isArchived": True,
            "archivedAt": datetime.now(timezone.utc).isoformat(),
            "archivedByUid": identity["uid"],
            "archivedByEmail": identity["email"],
            "archivedByName": identity["name"],
        }
    )
    project.extra_data = extra_data
    _commit_or_503(db, "Project belum dapat diarsipkan.")
    return {"status": "success", "archivedTaskCount": archived_task_count}


@router.patch("/{task_id}/archive")
def archive_task(
    task_id: str,
    identity: dict[str, str] = Depends(get_leader_identity),
    db: Session = Depends(get_db),
):
    task = db.query(Task).filter(Task.id == task_id).first()
    if task is None:
        raise HTTPException(status_code=404, detail="Task tidak ditemukan.")

    task_docs = collect_task_tree(db, [task])
    validate_task_archive_scope(task_docs, identity)
    archived_task_count = archive_task_docs(db, task_docs, identity)
    _commit_or_503(db, "Task belum dapat diarsipkan.")
    return {"status": "success", "archivedTaskCount": archived_task_count}

# --- Pydantic Schemas ---
class CreateClientRequest(BaseModel):
    name: str
    company: str

class CreateProjectRequest(BaseModel):
    name: str
    clientId: str
    clientName: str
    internalProduct: str
    picName: str
    startDate: Optional[str] = ""
    deadline: str
    status: Optional[str] = "PLANNING"

class CreateTaskRequest(BaseModel):
    title: str
    description: str
    userEmail: str
    userId: Optional[str] = None
    userName: Optional[str] = "Karyawan"

class UpdateTaskStatusRequest(BaseModel):
    status: str  # PENDING | IN_PROGRESS | COMPLETED | REVISION
    startTime: Optional[str] = None
    endTime: Optional[str] = None
    durationMinutes: Optional[int] = None


# --- Endpoints ---

@router_clients.post("/create")
def create_client(
    req: CreateClientRequest,
    identity: dict[str, str] = Depends(get_leader_identity),
    db: Session = Depends(get_db),
):
    if not req.name.strip() or not req.company.strip():
        raise HTTPException(status_code=400, detail="Nama PIC dan nama perusahaan wajib diisi.")

    client_id = uuid.uuid4().hex
    db.add(
        Client(
            id=client_id,
            name=req.name.strip(),
            company=req.company.strip(),
            created_at=datetime.now(timezone.utc),
        )
    )
    _commit_or_503(db, "Client belum dapat disimpan ke PostgreSQL.")

    return {
        "status": "success",
        "message": "Client baru berhasil dibuat.",
        "clientId": client_id,
    }

@router_clients.delete("/{client_id}")
def delete_client(
    client_id: str,
    identity: dict[str, str] = Depends(get_leader_identity),
    db: Session = Depends(get_db),
):
    client = db.query(Client).filter(Client.id == client_id).first()
    if client is None:
        raise HTTPException(status_code=404, detail="Client tidak ditemukan.")

    active_projects = db.query(Project).filter(Project.client_id == client_id).all()
    active_projects = [
        project for project in active_projects
        if not (project.extra_data or {}).get("isArchived")
    ]
    if active_projects:
        raise HTTPException(
            status_code=409,
            detail=f"Client masih digunakan oleh {len(active_projects)} project aktif.",
        )

    db.delete(client)
    _commit_or_503(db, "Client belum dapat dihapus dari PostgreSQL.")
    return {"status": "success", "message": "Client berhasil dihapus."}

@router_projects.post("/create")
def create_project(
    req: CreateProjectRequest,
    identity: dict[str, str] = Depends(get_leader_identity),
    db: Session = Depends(get_db),
):
    if not req.name.strip() or not req.clientId.strip() or not req.deadline.strip():
        raise HTTPException(status_code=400, detail="Nama project, client, dan deadline wajib diisi.")

    start_date = _date_value(req.startDate, "mulai") if req.startDate else None
    deadline = _date_value(req.deadline, "deadline")
    project_id = uuid.uuid4().hex
    db.add(
        Project(
            id=project_id,
            name=req.name.strip(),
            client_id=req.clientId.strip(),
            client_name=req.clientName.strip(),
            internal_product=req.internalProduct.strip(),
            pic_name=req.picName.strip(),
            start_date=start_date,
            deadline=deadline,
            status=req.status or "PLANNING",
            created_at=datetime.now(timezone.utc),
        )
    )
    _commit_or_503(db, "Project belum dapat disimpan ke PostgreSQL.")

    return {
        "status": "success",
        "message": "Project baru berhasil dibuat.",
        "projectId": project_id,
    }

@router.post("/create")
def create_task(
    req: CreateTaskRequest,
    background_tasks: BackgroundTasks,
    uid: str = Depends(get_current_uid),
    db: Session = Depends(get_db),
):
    """
    Endpoint untuk Karyawan mendaftarkan tugas baru di hari itu
    """
    if not req.title.strip() or not req.description.strip():
        raise HTTPException(status_code=400, detail="Judul dan deskripsi tugas wajib diisi.")

    user = _find_user(db, uid)
    if user is None:
        raise HTTPException(status_code=403, detail="Akun tidak memiliki profil pengguna.")
    if req.userId and req.userId not in {uid, user.id, user.uid}:
        raise HTTPException(status_code=403, detail="Task hanya dapat dibuat untuk akun Anda.")

    task_id = uuid.uuid4().hex
    created_at = datetime.now(timezone.utc)
    db.add(
        Task(
            id=task_id,
            title=req.title.strip(),
            description=req.description.strip(),
            user_email=str(user.email or "").lower().strip(),
            user_id=uid,
            user_name=user.full_name or req.userName,
            status="PENDING",
            created_at=created_at,
            extra_data={
                "date": created_at.date().isoformat(),
                "startTime": None,
                "endTime": None,
                "durationMinutes": 0,
            },
        )
    )
    _commit_or_503(db, "Task belum dapat disimpan ke PostgreSQL.")

    if user.email and "@" in user.email:
        background_tasks.add_task(
            send_task_assignment_email,
            task_id=task_id,
            task_title=req.title.strip(),
            task_description=req.description.strip(),
            assigned_to_email=user.email.lower().strip(),
            assigned_to_name=user.full_name or req.userName or "Karyawan",
            assigned_by_name="Leader",
        )

    return {
        "status": "success",
        "message": "Tugas berhasil dibuat!",
        "taskId": task_id
    }


@router.patch("/{task_id}/status")
def update_task_status(
    task_id: str,
    req: UpdateTaskStatusRequest,
    uid: str = Depends(get_current_uid),
    db: Session = Depends(get_db),
):
    """
    Endpoint untuk mengupdate status pengerjaan beserta rentang waktu (startTime / endTime)
    """
    valid_statuses = ["PENDING", "IN_PROGRESS", "REVISION", "COMPLETED"]
    if req.status not in valid_statuses:
        raise HTTPException(
            status_code=400, 
            detail=f"Status tidak valid. Pilih salah satu dari: {', '.join(valid_statuses)}"
        )

    task = db.query(Task).filter(Task.id == task_id).first()
    if task is None:
        raise HTTPException(status_code=404, detail="Tugas tidak ditemukan.")
    actor = _find_user(db, uid)
    if actor is None:
        raise HTTPException(status_code=403, detail="Akun tidak memiliki profil pengguna.")
    role = str(actor.role or "").strip().lower().replace("_", "-")
    if role in {"admin", "hr"}:
        pass
    elif role in {"leader", "lead", "lead-department"}:
        if not actor.department_id or actor.department_id != task.department_id:
            raise HTTPException(status_code=403, detail="Task hanya dapat diperbarui dalam departemen Anda.")
    elif uid not in {
        task.user_id,
        task.assigned_to_id,
        task.created_by_uid,
        task.assigned_by_uid,
        *(task.shared_assignee_ids or []),
    } and (actor.email or "").lower() not in {
        (task.user_email or "").lower(),
        (task.assigned_to_email or "").lower(),
    }:
        raise HTTPException(status_code=403, detail="Anda tidak memiliki akses ke task ini.")

    task.status = req.status
    extra_data = dict(task.extra_data or {})
    extra_data["updatedAt"] = datetime.now(timezone.utc).isoformat()
    if req.startTime:
        extra_data["startTime"] = req.startTime
    if req.endTime:
        extra_data["endTime"] = req.endTime
    if req.durationMinutes is not None:
        extra_data["durationMinutes"] = req.durationMinutes
    task.extra_data = extra_data
    if req.status == "COMPLETED":
        for related_task in related_tasks(task, db):
            if related_task.id != task.id:
                related_task.status = "COMPLETED"
                related_extra_data = dict(related_task.extra_data or {})
                related_extra_data["updatedAt"] = extra_data["updatedAt"]
                related_task.extra_data = related_extra_data
    _commit_or_503(db, "Status task belum dapat diperbarui.")

    return {
        "status": "success",
        "message": f"Status tugas berhasil diperbarui menjadi {req.status}."
    }

@router_projects.post("/upload-attachment")
async def upload_attachment(
    task_id: str = Form(...),
    file: UploadFile = File(...),
    uid: str = Depends(get_current_uid),
    db: Session = Depends(get_db),
):
    if not task_id.strip() or not file.filename:
        raise HTTPException(status_code=400, detail="Task dan file wajib diisi.")

    task = db.query(Task).filter(Task.id == task_id.strip()).first()
    if task is None:
        raise HTTPException(status_code=404, detail="Task tidak ditemukan.")
    actor = _find_user(db, uid)
    if actor is None:
        raise HTTPException(status_code=403, detail="Akun tidak memiliki profil pengguna.")
    role = str(actor.role or "").strip().lower().replace("_", "-")
    if role not in {"admin", "hr"} and (
        uid not in {
            task.user_id,
            task.assigned_to_id,
            task.created_by_uid,
            task.assigned_by_uid,
            *(task.shared_assignee_ids or []),
        }
        and (actor.email or "").lower() not in {
            (task.user_email or "").lower(),
            (task.assigned_to_email or "").lower(),
        }
    ):
        raise HTTPException(status_code=403, detail="Anda tidak memiliki akses ke task ini.")
    content = await read_upload(file)
    last_order = db.query(TaskAttachment.sort_order).filter(
        TaskAttachment.task_id == task.id
    ).order_by(TaskAttachment.sort_order.desc()).first()
    attachment_id = uuid.uuid4().hex
    file_url = f"/api/task-attachments/{attachment_id}"
    mime_type = file.content_type or "application/octet-stream"
    attachment = TaskAttachment(
        id=attachment_id,
        task_id=task.id,
        sort_order=(last_order[0] if last_order else 0) + 1,
        name=file.filename[:255],
        mime_type=mime_type,
        url=file_url,
        size_bytes=len(content),
        added_by=(actor.email or uid),
        created_at=datetime.now(timezone.utc),
    )
    write_file(attachment_id, content)
    attachments = list(task.attachments or [])
    attachments.append(
        {
            "attachmentId": attachment_id,
            "name": file.filename,
            "mimeType": mime_type,
            "sizeBytes": len(content),
            "url": file_url,
            "downloadUrl": file_url,
        }
    )
    task.attachments = attachments
    db.add(attachment)
    try:
        _commit_or_503(db, "Metadata lampiran belum dapat disimpan ke PostgreSQL.")
    except Exception:
        delete_file(attachment_id)
        raise
    return {"status": "success", "fileUrl": file_url, "fileName": file.filename}

@router_projects.get("/export/csv")
def export_tasks_csv(
    identity: dict[str, str] = Depends(get_leader_identity),
    db: Session = Depends(get_db),
):
    tasks = [_task_to_api(task) for task in db.query(Task).all()]
    daily_reports = [_daily_report_to_api(report) for report in db.query(TaskDailyReport).all()]

    export_rows = []

    for task in tasks:
        assert task is not None
        export_rows.append({
            "source": "task",
            "taskId": task.get("id") or task.get("taskId") or "",
            "rootTaskId": task.get("rootTaskId") or "",
            "projectId": task.get("projectId") or "",
            "projectName": task.get("projectName") or "",
            "title": task.get("title") or "",
            "description": task.get("description") or "",
            "status": task.get("status") or "",
            "employeeName": task.get("userName") or task.get("assignedToName") or task.get("employeeName") or "",
            "employeeEmail": task.get("userEmail") or task.get("assignedToEmail") or task.get("employeeEmail") or "",
            "workDate": task.get("workDate") or task.get("date") or "",
            "submittedAt": task.get("submittedAt") or "",
            "reportDescription": "",
        })

    for report in daily_reports:
        assert report is not None
        export_rows.append({
            "source": "daily_report",
            "taskId": report.get("taskId") or "",
            "rootTaskId": report.get("rootTaskId") or report.get("taskId") or "",
            "projectId": report.get("projectId") or "",
            "projectName": report.get("projectName") or "",
            "title": report.get("taskTitle") or "",
            "description": report.get("description") or report.get("taskTitle") or "",
            "status": "DAILY_REPORT",
            "employeeName": report.get("employeeName") or "",
            "employeeEmail": report.get("employeeEmail") or "",
            "workDate": report.get("workDate") or "",
            "submittedAt": report.get("submittedAt") or "",
            "reportDescription": report.get("description") or "",
        })

    if not export_rows:
        raise HTTPException(status_code=404, detail="Tidak ada data tugas atau daily report.")

    df = pd.DataFrame(export_rows)
    csv_data = df.to_csv(index=False)

    return Response(
        content=csv_data,
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=Laporan_Tugas.csv"}
    )

def _pdf_safe_text(value: object) -> str:
    text = str(value or "")
    for src, dst in (
        ("\u2014", "-"),
        ("\u2013", "-"),
        ("\u2018", "'"),
        ("\u2019", "'"),
        ("\u201c", '"'),
        ("\u201d", '"'),
        ("\u2022", "*"),
        ("\u00a0", " "),
    ):
        text = text.replace(src, dst)
    return text.encode("latin-1", "replace").decode("latin-1")


class _ReportPDF(FPDF):
    def header(self):
        self.set_line_width(0.6)
        self.rect(7, 7, 196, 283)
        self.set_line_width(0.2)
        self.rect(8.5, 8.5, 193, 280)
        self.set_y(13)


def _draw_pdf_table(pdf: FPDF, caption: str, headers: list[tuple[str, int, str]], rows: list[list[str]]) -> None:
    if pdf.get_y() > 250:
        pdf.add_page()
    pdf.set_font("Arial", "B", size=10)
    pdf.cell(0, 7, txt=_pdf_safe_text(caption), ln=True)  # type: ignore

    def render_header():
        pdf.set_fill_color(242, 245, 249)
        pdf.set_font("Arial", "B", size=8)
        for title, width, _ in headers:
            pdf.cell(width, 7, txt=_pdf_safe_text(title), border=1, align="C", fill=True)  # type: ignore
        pdf.ln()

    render_header()
    pdf.set_font("Arial", size=8)
    line_h = 5
    for row in rows:
        col_lines: list[list[str]] = []
        for idx, (_, width, _) in enumerate(headers):
            text = _pdf_safe_text(row[idx] if idx < len(row) else "-")
            max_chars = max(4, int((width - 3) / 1.85))
            words = (text or "-").split()
            lines: list[str] = []
            cur = ""
            for w in words:
                if not cur:
                    cur = w[:max_chars]
                elif len(cur) + 1 + len(w) <= max_chars:
                    cur = f"{cur} {w}"
                else:
                    lines.append(cur)
                    cur = w[:max_chars]
            if cur:
                lines.append(cur)
            col_lines.append(lines or ["-"])

        row_h = max(len(ls) for ls in col_lines) * line_h + 2
        if pdf.get_y() + row_h > 278:
            pdf.add_page()
            render_header()
            pdf.set_font("Arial", size=8)

        x_start = pdf.get_x()
        y_start = pdf.get_y()
        cur_x = x_start
        for idx, (_, width, align) in enumerate(headers):
            pdf.rect(cur_x, y_start, width, row_h)
            for l_idx, line in enumerate(col_lines[idx]):
                pdf.set_xy(cur_x + 1, y_start + 1 + l_idx * line_h)
                pdf.cell(width - 2, line_h, txt=line, border=0, align=align)  # type: ignore
            cur_x += width
        pdf.set_xy(x_start, y_start + row_h)
    pdf.ln(4)


@router_projects.get("/export/pdf")
def export_tasks_pdf(
    identity: dict[str, str] = Depends(get_leader_identity),
    db: Session = Depends(get_db),
):
    projects = {
        project.id: project.name or project.id
        for project in db.query(Project).all()
    }
    tasks = [_task_to_api(task) for task in db.query(Task).all()]
    daily_reports = [_daily_report_to_api(report) for report in db.query(TaskDailyReport).all()]

    pdf = _ReportPDF()
    pdf.set_margins(12, 13, 12)
    pdf.set_auto_page_break(auto=True, margin=15)
    pdf.add_page()
    pdf.set_font("Arial", "B", size=13)
    pdf.cell(0, 8, txt="LAPORAN STATUS PROYEK & TUGAS", ln=True, align="C")  # type: ignore
    pdf.ln(3)

    task_rows = []
    idx = 1
    for task in tasks:
        if task.get("isArchived"):
            continue
        project_label = task.get("projectName") or projects.get(task.get("projectId", ""), "N/A")
        assignee = task.get("assignedToName") or task.get("departmentName") or "-"
        task_rows.append([
            f"{idx}.",
            str(project_label),
            str(task.get("title") or "-"),
            str(assignee),
            str(task.get("status") or "-"),
        ])
        idx += 1

    _draw_pdf_table(
        pdf,
        "Tabel 1. Daftar Proyek & Tugas",
        [("No.", 10, "C"), ("Proyek", 42, "L"), ("Judul Task", 68, "L"), ("Penerima", 38, "L"), ("Status", 28, "C")],
        task_rows or [["-", "Belum ada data", "-", "-", "-"]],
    )

    if daily_reports:
        report_rows = [
            [
                f"{i + 1}.",
                str(r.get("employeeName") or "Unknown"),
                str(r.get("taskTitle") or r.get("title") or "-"),
                str(r.get("workDate") or "-"),
            ]
            for i, r in enumerate(daily_reports)
        ]
        _draw_pdf_table(
            pdf,
            "Tabel 2. Daily Reports",
            [("No.", 10, "C"), ("Employee", 46, "L"), ("Task", 96, "L"), ("Tanggal", 34, "C")],
            report_rows,
        )

    raw_pdf = pdf.output(dest="S")  # type: ignore
    pdf_bytes = bytes(raw_pdf) if isinstance(raw_pdf, (bytes, bytearray)) else str(raw_pdf).encode("latin-1", "replace")

    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": "attachment; filename=Laporan_Tugas.pdf"}
    )