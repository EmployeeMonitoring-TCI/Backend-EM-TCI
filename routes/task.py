from fastapi import APIRouter, HTTPException, BackgroundTasks, Depends
from pydantic import BaseModel
from typing import Any, Literal, Optional
from datetime import datetime
import firebase_admin
from firebase_admin import firestore
from firebase_admin import storage
from google.cloud import firestore as google_firestore
import pandas as pd
from fastapi import UploadFile, File, Form
from fastapi.responses import Response
from fpdf import FPDF
from firestore_db import get_db
from routes.profile import get_current_uid
import io
import uuid
from services.mailer import send_task_assignment_email

router_projects = APIRouter(prefix="/api/projects", tags=["Projects"])
router_clients = APIRouter(prefix="/api/clients", tags=["Clients"])
router = APIRouter(prefix="/api/tasks", tags=["Task Management"])

def get_db():
    app = firebase_admin.get_app()
    return firestore.client(app=app)


def get_leader_identity(uid: str = Depends(get_current_uid)) -> dict[str, str]:
    snapshot = get_db().collection("users").document(uid).get()
    if not snapshot.exists:
        raise HTTPException(status_code=403, detail="Akun tidak memiliki profil pengguna.")

    profile = snapshot.to_dict() or {}
    role = str(profile.get("role") or "").strip().lower().replace("_", "-")
    if role not in {"leader", "lead", "lead-department", "hr", "admin"}:
        raise HTTPException(status_code=403, detail="Aksi ini hanya tersedia untuk Leader atau HR.")

    return {
        "uid": uid,
        "role": role,
        "email": str(profile.get("email") or "").strip().lower(),
        "name": str(profile.get("fullName") or profile.get("name") or profile.get("email") or "Leader").strip(),
        "departmentId": str(
            profile.get("departmentId")
            or profile.get("department")
            or profile.get("departmentName")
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


def collect_task_tree(db: Any, initial_tasks: list[Any]) -> list[Any]:
    task_docs: dict[str, Any] = {}
    pending = list(initial_tasks)

    while pending:
        task_doc = pending.pop()
        if task_doc.id in task_docs:
            continue
        task_docs[task_doc.id] = task_doc
        for field in ("parentTaskId", "rootTaskId"):
            pending.extend(
                child
                for child in db.collection("tasks").where(field, "==", task_doc.id).stream()
                if child.id not in task_docs
            )

    return list(task_docs.values())


def archive_task_docs(db: Any, task_docs: list[Any], identity: dict[str, str]) -> int:
    active_docs = [
        task_doc
        for task_doc in task_docs
        if not (task_doc.to_dict() or {}).get("isArchived")
    ]
    for offset in range(0, len(active_docs), 450):
        batch = db.batch()
        for task_doc in active_docs[offset : offset + 450]:
            batch.update(task_doc.reference, {
                "isArchived": True,
                "archivedAt": google_firestore.SERVER_TIMESTAMP,
                "archivedByUid": identity["uid"],
                "archivedByEmail": identity["email"],
                "archivedByName": identity["name"],
            })
        batch.commit()
    return len(active_docs)


@router.post("/leader-assignment")
def create_leader_assignment(
    req: LeaderTaskAssignmentRequest,
    identity: dict[str, str] = Depends(get_leader_identity),
):
    if not req.title.strip() or not req.description.strip() or not req.projectId.strip():
        raise HTTPException(status_code=400, detail="Judul, brief, dan project wajib diisi.")

    db = get_db()
    project_ref = db.collection("projects").document(req.projectId.strip())
    project_snapshot = project_ref.get()
    if not project_snapshot.exists or (project_snapshot.to_dict() or {}).get("isArchived"):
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
            employee_snapshot = db.collection("users").document(employee_id).get()
            assigned_employee = employee_snapshot.to_dict() if employee_snapshot.exists else None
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
                if department_id and department_id != employee_department_id:
                    raise HTTPException(status_code=400, detail="Department assignment tidak sesuai dengan data employee.")
                department_id = employee_department_id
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
        employee = db.collection("users").document(assigned_to_id).get().to_dict() or {}
        assigned_to_email = str(employee.get("email") or "").strip().lower()
    else:
        department_lead_id = (req.departmentLeadId or "").strip()
        if not department_lead_id:
            raise HTTPException(status_code=400, detail="Penerima Lead Department atau Leader wajib dipilih.")
        lead_snapshot = db.collection("users").document(department_lead_id).get()
        department_lead = lead_snapshot.to_dict() if lead_snapshot.exists else None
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

    project = project_snapshot.to_dict() or {}
    task_ref = db.collection("tasks").document()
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
        "createdAt": google_firestore.SERVER_TIMESTAMP,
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
            "rootTaskId": task_ref.id,
        })
    else:
        task_data["departmentLeadEmail"] = str((department_lead or {}).get("email") or "").strip().lower()

    related_task_id = (req.relatedTaskId or req.parentTaskId or "").strip()
    if related_task_id:
        related_snapshot = db.collection("tasks").document(related_task_id).get()
        if not related_snapshot.exists or (related_snapshot.to_dict() or {}).get("isArchived"):
            raise HTTPException(status_code=404, detail="Task yang direlasikan tidak ditemukan atau sudah diarsipkan.")
        related_task = related_snapshot.to_dict() or {}
        task_data["relatedTaskId"] = related_task_id
        task_data["relatedTaskTitle"] = str(
            related_task.get("title") or req.relatedTaskTitle or req.parentTaskTitle or ""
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
                "sharedTaskGroupId": task_ref.id,
                "sharedAssignees": shared_assignees,
                "sharedAssigneeIds": shared_assignee_ids,
            })
        employee_task_ids.append({"employeeId": employees[0]["id"], "taskId": task_ref.id})
        if is_shared_task:
            batch = db.batch()
            batch.set(task_ref, task_data)
            for assigned_employee in employees[1:]:
                employee_task_ref = db.collection("tasks").document()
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
                    "parentTaskId": task_ref.id,
                    "parentTaskTitle": task_data["title"],
                    "rootTaskId": task_ref.id,
                    "sourceTaskId": task_ref.id,
                    "isSharedTask": True,
                    "sharedTaskGroupId": task_ref.id,
                    "sharedAssignees": shared_assignees,
                    "sharedAssigneeIds": shared_assignee_ids,
                })
                batch.set(employee_task_ref, employee_task_data)
                employee_task_ids.append({
                    "employeeId": assigned_employee["id"],
                    "taskId": employee_task_ref.id,
                })
            batch.commit()
        else:
            task_ref.set(task_data)
        return {
            "status": "success",
            "taskId": task_ref.id,
            "employeeTaskIds": employee_task_ids,
        }

    task_ref.set(task_data)
    return {"status": "success", "taskId": task_ref.id}


@router_projects.patch("/{project_id}/archive")
def archive_project(
    project_id: str,
    identity: dict[str, str] = Depends(get_leader_identity),
):
    db = get_db()
    project_ref = db.collection("projects").document(project_id)
    project_snapshot = project_ref.get()
    if not project_snapshot.exists:
        raise HTTPException(status_code=404, detail="Project tidak ditemukan.")
    if (project_snapshot.to_dict() or {}).get("isArchived"):
        return {"status": "success", "archivedTaskCount": 0}

    project_tasks = list(db.collection("tasks").where("projectId", "==", project_id).stream())
    task_docs = collect_task_tree(db, project_tasks)
    archived_task_count = archive_task_docs(db, task_docs, identity)
    project_ref.update({
        "isArchived": True,
        "archivedAt": google_firestore.SERVER_TIMESTAMP,
        "archivedByUid": identity["uid"],
        "archivedByEmail": identity["email"],
        "archivedByName": identity["name"],
    })
    return {"status": "success", "archivedTaskCount": archived_task_count}


@router.patch("/{task_id}/archive")
def archive_task(
    task_id: str,
    identity: dict[str, str] = Depends(get_leader_identity),
):
    db = get_db()
    task_snapshot = db.collection("tasks").document(task_id).get()
    if not task_snapshot.exists:
        raise HTTPException(status_code=404, detail="Task tidak ditemukan.")

    task_docs = collect_task_tree(db, [task_snapshot])
    archived_task_count = archive_task_docs(db, task_docs, identity)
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
def create_client(req: CreateClientRequest):
    if not req.name.strip() or not req.company.strip():
        raise HTTPException(status_code=400, detail="Nama PIC dan nama perusahaan wajib diisi.")

    db = get_db()
    client_ref = db.collection("clients").document()
    client_ref.set({
        "name": req.name.strip(),
        "company": req.company.strip(),
        "createdAt": google_firestore.SERVER_TIMESTAMP,
    })

    return {
        "status": "success",
        "message": "Client baru berhasil dibuat.",
        "clientId": client_ref.id,
    }

@router_clients.delete("/{client_id}")
def delete_client(
    client_id: str,
    identity: dict[str, str] = Depends(get_leader_identity),
):
    db = get_db()
    client_ref = db.collection("clients").document(client_id)
    if not client_ref.get().exists:
        raise HTTPException(status_code=404, detail="Client tidak ditemukan.")

    active_projects = [
        project
        for project in db.collection("projects").where("clientId", "==", client_id).stream()
        if not (project.to_dict() or {}).get("isArchived")
    ]
    if active_projects:
        raise HTTPException(
            status_code=409,
            detail=f"Client masih digunakan oleh {len(active_projects)} project aktif.",
        )

    client_ref.delete()
    return {"status": "success", "message": "Client berhasil dihapus."}

@router_projects.post("/create")
def create_project(req: CreateProjectRequest):
    if not req.name.strip() or not req.clientId.strip() or not req.deadline.strip():
        raise HTTPException(status_code=400, detail="Nama project, client, dan deadline wajib diisi.")

    db = get_db()
    project_ref = db.collection("projects").document()
    project_ref.set({
        "name": req.name.strip(),
        "clientId": req.clientId.strip(),
        "clientName": req.clientName.strip(),
        "internalProduct": req.internalProduct.strip(),
        "picName": req.picName.strip(),
        "startDate": req.startDate.strip() if req.startDate else "",
        "deadline": req.deadline.strip(),
        "status": req.status or "PLANNING",
        "createdAt": google_firestore.SERVER_TIMESTAMP,
    })

    return {
        "status": "success",
        "message": "Project baru berhasil dibuat.",
        "projectId": project_ref.id,
    }

@router.post("/create")
def create_task(req: CreateTaskRequest, background_tasks: BackgroundTasks):
    """
    Endpoint untuk Karyawan mendaftarkan tugas baru di hari itu
    """
    if not req.title.strip() or not req.description.strip():
        raise HTTPException(status_code=400, detail="Judul dan deskripsi tugas wajib diisi.")

    db = get_db()
    task_ref = db.collection("tasks").document()
    
    # Format tanggal hari ini (YYYY-MM-DD)
    today_str = datetime.now().strftime("%Y-%m-%d")
    
    task_data = {
        "title": req.title.strip(),
        "description": req.description.strip(),
        "userEmail": req.userEmail.lower().strip(),
        "userId": req.userId,
        "userName": req.userName,
        "date": today_str,
        "status": "PENDING",  # Status awal: PENDING (Belum Dimulai)
        "startTime": None,
        "endTime": None,
        "durationMinutes": 0,
        "createdAt": google_firestore.SERVER_TIMESTAMP,
    }
    
    task_ref.set(task_data)

    if req.userEmail and "@" in req.userEmail:
        background_tasks.add_task(
            send_task_assignment_email,
            task_id=task_ref.id,
            task_title=req.title.strip(),
            task_description=req.description.strip(),
            assigned_to_email=req.userEmail.lower().strip(),
            assigned_to_name=req.userName or "Karyawan",
            assigned_by_name="Leader",
        )

    return {
        "status": "success",
        "message": "Tugas berhasil dibuat!",
        "taskId": task_ref.id
    }


@router.patch("/{task_id}/status")
def update_task_status(task_id: str, req: UpdateTaskStatusRequest):
    """
    Endpoint untuk mengupdate status pengerjaan beserta rentang waktu (startTime / endTime)
    """
    valid_statuses = ["PENDING", "IN_PROGRESS", "REVISION", "COMPLETED"]
    if req.status not in valid_statuses:
        raise HTTPException(
            status_code=400, 
            detail=f"Status tidak valid. Pilih salah satu dari: {', '.join(valid_statuses)}"
        )

    db = get_db()
    task_ref = db.collection("tasks").document(task_id)
    task_doc = task_ref.get()

    if not task_doc.exists:
        raise HTTPException(status_code=404, detail="Tugas tidak ditemukan.")

    update_payload = {
        "status": req.status,
        "updatedAt": google_firestore.SERVER_TIMESTAMP
    }

    if req.startTime:
        update_payload["startTime"] = req.startTime
    if req.endTime:
        update_payload["endTime"] = req.endTime
    if req.durationMinutes is not None:
        update_payload["durationMinutes"] = req.durationMinutes

    task_ref.update(update_payload)

    return {
        "status": "success",
        "message": f"Status tugas berhasil diperbarui menjadi {req.status}."
    }

@router_projects.post("/upload-attachment")
async def upload_attachment(
    task_id: str = Form(...),
    file: UploadFile = File(...),
):
    if not task_id.strip() or not file.filename:
        raise HTTPException(status_code=400, detail="Task dan file wajib diisi.")

    try:
        bucket = storage.bucket()
        safe_name = "".join(char if char.isalnum() or char in ".-_" else "_" for char in file.filename)
        object_path = f"tasks/{task_id}/{uuid.uuid4().hex}_{safe_name}"
        blob = bucket.blob(object_path)
        blob.upload_from_file(
            file.file,
            content_type=file.content_type or "application/octet-stream",
        )

        download_token = uuid.uuid4().hex
        blob.metadata = {"firebaseStorageDownloadTokens": download_token}
        blob.patch()

        file_url = (
            f"https://firebasestorage.googleapis.com/v0/b/{bucket.name}/o/"
            f"{object_path.replace('/', '%2F')}?alt=media&token={download_token}"
        )
        return {"status": "success", "fileUrl": file_url, "fileName": file.filename}
    except Exception as error:
        raise HTTPException(status_code=500, detail=f"Upload Firebase gagal: {error}") from error

@router_projects.get("/export/csv")
def export_tasks_csv():
    db = get_db()
    tasks = [doc.to_dict() for doc in db.collection("tasks").stream()]
    daily_reports = [doc.to_dict() for doc in db.collection("task_daily_reports").stream()]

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
def export_tasks_pdf():
    db = get_db()
    projects = {
        doc.id: (doc.to_dict() or {}).get("name", doc.id)
        for doc in db.collection("projects").stream()
    }
    tasks = [doc.to_dict() or {} for doc in db.collection("tasks").stream()]
    daily_reports = [doc.to_dict() or {} for doc in db.collection("task_daily_reports").stream()]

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