import logging
from datetime import datetime, timezone
from uuid import uuid4

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, EmailStr, Field
from services.whatsapp import send_whatsapp_message
from services.mailer import send_account_approval_decision_email
from typing import Literal, Optional
from firebase_admin import auth
from sqlalchemy import func, or_
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from database import get_db
from models import ApprovalHistory, User
from routes.profile import get_current_uid

router = APIRouter(prefix="/api/employees", tags=["Employee Management"])
approval_history_router = APIRouter(tags=["Approval History"])
bearer_scheme = HTTPBearer(auto_error=False)
logger = logging.getLogger(__name__)

class ApprovalDecision(BaseModel):
    status: str
    role: Optional[Literal["employee"]] = None

class AdminUserCreate(BaseModel):
    fullName: str = Field(min_length=1, max_length=120)
    email: EmailStr
    password: str = Field(min_length=6, max_length=128)
    role: str = "employee"
    departmentId: str = ""
    phone: str = ""
    joinDate: Optional[str] = None

class AdminUserUpdate(BaseModel):
    userId: Optional[str] = None
    fullName: str = Field(min_length=1, max_length=120)
    email: EmailStr
    role: Optional[str] = None
    departmentId: str = ""
    phone: str = ""
    password: Optional[str] = Field(default=None, min_length=6, max_length=128)
    joinDate: Optional[str] = None

class AdminUserDelete(BaseModel):
    userId: str = Field(min_length=1)

def require_admin(
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
    db: Session = Depends(get_db),
) -> str:
    if not credentials:
        raise HTTPException(status_code=401, detail="Token autentikasi wajib disertakan.")

    try:
        decoded_token = auth.verify_id_token(credentials.credentials)
    except Exception as error:
        raise HTTPException(status_code=401, detail="Token autentikasi tidak valid atau sudah kedaluwarsa.") from error

    user = db.query(User).filter(
        or_(User.id == decoded_token["uid"], User.uid == decoded_token["uid"])
    ).first()
    if user is None or user.role not in {"admin", "hr"}:
        raise HTTPException(status_code=403, detail="Hanya HR/Admin yang dapat mengelola akun pengguna.")
    return decoded_token["uid"]

def validate_role(role: str) -> str:
    normalized_role = role.strip().lower().replace("_", "-")
    if normalized_role not in {"employee", "lead-department", "admin"}:
        raise HTTPException(status_code=400, detail="Role tidak valid.")
    return normalized_role

@router.patch("/{user_id}/approval")
def decide_employee_account(
    user_id: str,
    decision: ApprovalDecision,
    background_tasks: BackgroundTasks,
    admin_uid: str = Depends(require_admin),
    db: Session = Depends(get_db),
):
    del admin_uid
    if decision.status not in {"approved", "rejected"}:
        raise HTTPException(status_code=400, detail="Status keputusan tidak valid.")

    user = db.query(User).filter(or_(User.id == user_id, User.uid == user_id)).first()
    if user is None:
        raise HTTPException(status_code=404, detail="Data pengguna tidak ditemukan.")

    user.status = decision.status
    if decision.status == "approved":
        user.role = decision.role or "employee"
    user.approved_at = datetime.now(timezone.utc)
    db.add(
        ApprovalHistory(
            id=uuid4().hex,
            user_id=user.uid or user.id,
            full_name=user.full_name,
            email=user.email,
            employee_id=user.employee_id,
            department_id=user.department_id,
            role=user.role or "employee",
            status=decision.status,
            processed_at=user.approved_at,
        )
    )
    try:
        db.commit()
    except SQLAlchemyError as error:
        db.rollback()
        logger.exception("Could not save employee approval in PostgreSQL.")
        raise HTTPException(
            status_code=503,
            detail="Layanan persetujuan akun sementara tidak tersedia.",
        ) from error

    phone = str(user.phone or "").strip()
    name = user.full_name or "Karyawan"
    user_email = str(user.email or "").strip().lower()

    if decision.status == "approved":
        message = (
            f"✅ *Akun Anda Disetujui*\n\n"
            f"Halo {name}, akun Employee Monitoring Anda telah disetujui oleh HR. "
            f"Silakan login menggunakan email dan kata sandi Anda."
        )
    else:
        message = (
            f"❌ *Pengajuan Akun Ditolak*\n\n"
            f"Halo {name}, pengajuan akun Employee Monitoring Anda ditolak oleh HR. "
            f"Silakan hubungi HR untuk informasi lebih lanjut."
        )

    # Kirim Notifikasi Email Otomatis ke Karyawan
    if user_email and "@" in user_email:
        background_tasks.add_task(
            send_account_approval_decision_email,
            employee_email=user_email,
            employee_name=name,
            status=decision.status,
        )

    whatsapp_response = send_whatsapp_message(phone, message) if phone else None
    return {
        "status": "success",
        "emailSent": bool(user_email and "@" in user_email),
        "whatsappSent": bool(whatsapp_response and whatsapp_response.get("status") is True),
    }

@router.post("/admin/users/create")
def create_user_by_admin(
    payload: AdminUserCreate,
    admin_uid: str = Depends(require_admin),
    db: Session = Depends(get_db),
):
    del admin_uid
    clean_email = payload.email.lower().strip()
    role = validate_role(payload.role)
    if payload.joinDate:
        try:
            datetime.strptime(payload.joinDate.strip(), "%Y-%m-%d")
        except ValueError as error:
            raise HTTPException(status_code=400, detail="Tanggal mulai kerja tidak valid.") from error

    try:
        user_record = auth.create_user(
            email=clean_email,
            password=payload.password,
            display_name=payload.fullName.strip(),
        )
    except auth.EmailAlreadyExistsError as error:
        raise HTTPException(status_code=409, detail="Email sudah digunakan oleh akun lain.") from error
    except Exception as error:
        raise HTTPException(status_code=400, detail=f"Gagal membuat akun: {error}") from error

    db.add(
        User(
            id=user_record.uid,
            uid=user_record.uid,
            full_name=payload.fullName.strip(),
            email=clean_email,
            role=role,
            department_id=payload.departmentId.strip(),
            phone=payload.phone.strip(),
            status="approved",
            created_at=datetime.now(timezone.utc),
            extra_data={
                "createdBy": "admin",
                **({"joinDate": payload.joinDate.strip()} if payload.joinDate else {}),
            },
        )
    )
    try:
        db.commit()
    except SQLAlchemyError as error:
        db.rollback()
        auth.delete_user(user_record.uid)
        logger.exception("Could not save an admin-created profile in PostgreSQL.")
        raise HTTPException(
            status_code=503,
            detail="Profil akun tidak dapat disimpan ke PostgreSQL.",
        ) from error

    return {"status": "success", "userId": user_record.uid}

@router.post("/admin/users")
def create_user_legacy(
    payload: AdminUserCreate,
    admin_uid: str = Depends(require_admin),
    db: Session = Depends(get_db),
):
    return create_user_by_admin(payload, admin_uid, db)

@router.patch("/admin/users/update")
def update_user_by_admin(
    payload: AdminUserUpdate,
    admin_uid: str = Depends(require_admin),
    db: Session = Depends(get_db),
):
    user_id = (payload.userId or "").strip()
    if not user_id:
        raise HTTPException(status_code=422, detail="userId wajib diisi untuk memperbarui akun.")
    if user_id == admin_uid:
        raise HTTPException(status_code=400, detail="Akun admin yang sedang digunakan tidak dapat diubah dari sini.")

    clean_email = payload.email.lower().strip()
    user = db.query(User).filter(or_(User.id == user_id, User.uid == user_id)).first()
    if user is None:
        raise HTTPException(status_code=404, detail="Data pengguna tidak ditemukan.")

    current_role = str(user.role or "employee")
    requested_role = (payload.role or current_role).strip().lower().replace("_", "-")
    current_role = current_role.strip().lower().replace("_", "-")
    role = requested_role if requested_role == current_role else validate_role(requested_role)
    join_date = payload.joinDate.strip() if payload.joinDate is not None else None
    if join_date:
        try:
            datetime.strptime(join_date, "%Y-%m-%d")
        except ValueError as error:
            raise HTTPException(status_code=400, detail="Tanggal mulai kerja tidak valid.") from error

    try:
        auth_updates = {"email": clean_email, "display_name": payload.fullName.strip()}
        if payload.password:
            auth_updates["password"] = payload.password
        auth.update_user(user_id, **auth_updates)
        user.full_name = payload.fullName.strip()
        user.email = clean_email
        user.role = role
        user.department_id = payload.departmentId.strip()
        user.phone = payload.phone.strip()
        extra_data = dict(user.extra_data or {})
        if payload.joinDate is not None:
            if join_date:
                extra_data["joinDate"] = join_date
            else:
                extra_data.pop("joinDate", None)
        extra_data["updatedAt"] = datetime.now(timezone.utc).isoformat()
        user.extra_data = extra_data
        db.commit()
    except auth.EmailAlreadyExistsError as error:
        db.rollback()
        raise HTTPException(status_code=409, detail="Email sudah digunakan oleh akun lain.") from error
    except SQLAlchemyError as error:
        db.rollback()
        logger.exception("Could not update employee profile in PostgreSQL.")
        raise HTTPException(
            status_code=503,
            detail="Profil akun tidak dapat diperbarui di PostgreSQL.",
        ) from error
    except Exception as error:
        db.rollback()
        raise HTTPException(status_code=400, detail=f"Gagal memperbarui akun: {error}") from error

    return {"status": "success"}

@router.patch("/admin/users/{user_id}")
def update_user_legacy(
    user_id: str,
    payload: AdminUserUpdate,
    admin_uid: str = Depends(require_admin),
    db: Session = Depends(get_db),
):
    payload.userId = user_id
    return update_user_by_admin(payload, admin_uid, db)

@router.post("/admin/users/delete")
def delete_user_by_admin(
    payload: AdminUserDelete,
    admin_uid: str = Depends(require_admin),
    db: Session = Depends(get_db),
):
    user_id = payload.userId
    if user_id == admin_uid:
        raise HTTPException(status_code=400, detail="Admin tidak dapat menghapus akun yang sedang digunakan.")

    user = db.query(User).filter(or_(User.id == user_id, User.uid == user_id)).first()
    if user is None:
        raise HTTPException(status_code=404, detail="Data pengguna tidak ditemukan.")

    try:
        auth.delete_user(user_id)
    except auth.UserNotFoundError:
        pass
    except Exception as error:
        raise HTTPException(status_code=400, detail=f"Gagal menghapus akun: {error}") from error

    db.delete(user)
    try:
        db.commit()
    except SQLAlchemyError as error:
        db.rollback()
        logger.exception("Could not delete employee profile from PostgreSQL.")
        raise HTTPException(
            status_code=503,
            detail="Profil akun tidak dapat dihapus dari PostgreSQL.",
        ) from error
    return {"status": "success"}

@router.delete("/admin/users/{user_id}")
def delete_user_legacy(
    user_id: str,
    admin_uid: str = Depends(require_admin),
    db: Session = Depends(get_db),
):
    return delete_user_by_admin(AdminUserDelete(userId=user_id), admin_uid, db)

@router.get("/list")
def get_employee_list(
    search: Optional[str] = None,
    department: Optional[str] = None,
    status: Optional[str] = None,
    role_filter: Optional[str] = Query(default=None, alias="role"),
    uid: str = Depends(get_current_uid),
    db: Session = Depends(get_db),
):
    """
    Endpoint untuk mengambil daftar karyawan aktif (approved)
    """
    try:
        requester = db.query(User).filter(or_(User.id == uid, User.uid == uid)).first()
        if requester is None:
            raise HTTPException(status_code=403, detail="Akun tidak memiliki profil pengguna.")
        role = str(requester.role or "").strip().lower().replace("_", "-")
        is_hr_admin = role in {"admin", "hr"}
        is_company_leader = role == "leader"
        requested_status = (status or "approved").strip().lower()
        if requested_status not in {"approved", "pending_approval", "all", "rejected"}:
            raise HTTPException(status_code=400, detail="Filter status tidak valid.")
        if not is_hr_admin and requested_status != "approved":
            raise HTTPException(status_code=403, detail="Hanya HR/Admin yang dapat melihat status pengguna tersebut.")

        query = db.query(User)
        if requested_status != "all":
            query = query.filter(User.status == requested_status)
        if not is_hr_admin:
            own_department = str(
                requester.department_id
                or (requester.extra_data or {}).get("departmentId")
                or (requester.extra_data or {}).get("department")
                or ""
            ).strip()
            requested_department = department.strip() if department else ""
            if (
                not is_company_leader
                and requested_department
                and requested_department.lower() not in {"semua", "all"}
            ):
                if requested_department != own_department:
                    raise HTTPException(status_code=403, detail="Daftar pengguna hanya tersedia untuk departemen Anda.")
            if not is_company_leader:
                if own_department:
                    query = query.filter(User.department_id == own_department)
                else:
                    query = query.filter(or_(User.id == uid, User.uid == uid))
            query = query.filter(
                func.replace(func.lower(User.role), "_", "-").notin_(("admin", "hr"))
            )

        requested_role = (role_filter or "").strip().lower().replace("_", "-")
        if requested_role and requested_role != "all":
            allowed_roles = {"employee", "staff", "karyawan", "leader", "lead", "lead-department", "hr", "admin"}
            if requested_role not in allowed_roles:
                raise HTTPException(status_code=400, detail="Filter role tidak valid.")
            if not is_hr_admin and requested_role in {"hr", "admin"}:
                raise HTTPException(status_code=403, detail="Anda tidak dapat melihat role tersebut.")
            query = query.filter(
                func.replace(func.lower(User.role), "_", "-") == requested_role
            )
        elif requested_role == "all" and not is_hr_admin:
            raise HTTPException(status_code=403, detail="Hanya HR/Admin yang dapat melihat semua role.")

        search_lower = search.strip() if search else ""
        if search_lower:
            escaped_search = search_lower.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            pattern = f"%{escaped_search}%"
            query = query.filter(
                or_(
                    User.full_name.ilike(pattern, escape="\\"),
                    User.email.ilike(pattern, escape="\\"),
                    User.employee_id.ilike(pattern, escape="\\"),
                )
            )
        dept_lower = (
            department.strip()
            if is_hr_admin and department and department.lower() not in {"semua", "all"}
            else ""
        )
        if dept_lower:
            query = query.filter(User.department_id.ilike(f"%{dept_lower}%"))

        users = query.order_by(User.full_name.asc()).all()
        employees = [
            {
                "id": user.id,
                "fullName": user.full_name or "",
                "email": user.email or "",
                "employeeId": user.employee_id or "",
                "departmentId": user.department_id or "",
                "role": user.role or "employee",
                "phone": user.phone or "",
                "status": user.status or "approved",
            }
            for user in users
        ]

        return {
            "status": "success",
            "total": len(employees),
            "data": employees
        }

    except SQLAlchemyError as error:
        logger.exception("Could not load employee records from PostgreSQL.")
        raise HTTPException(
            status_code=503,
            detail="Data karyawan sementara tidak tersedia.",
        ) from error


@approval_history_router.get("/api/approval-history")
def get_approval_history(
    uid: str = Depends(get_current_uid),
    db: Session = Depends(get_db),
):
    requester = db.query(User).filter(or_(User.id == uid, User.uid == uid)).first()
    role = str(requester.role if requester else "").strip().lower().replace("_", "-")
    if requester is None or role not in {"admin", "hr"}:
        raise HTTPException(status_code=403, detail="Hanya HR/Admin yang dapat melihat riwayat persetujuan.")
    try:
        rows = db.query(ApprovalHistory).order_by(ApprovalHistory.processed_at.desc()).all()
        data = []
        for row in rows:
            item = dict(row.extra_data or {})
            item.update({
                "id": row.id,
                "userId": row.user_id or "",
                "employeeId": row.employee_id or "",
                "fullName": row.full_name or "",
                "email": row.email or "",
                "role": row.role or "",
                "departmentId": row.department_id or "",
                "status": row.status or "",
                "processedAt": row.processed_at.isoformat() if row.processed_at else "",
            })
            data.append(item)
        return {"status": "success", "total": len(data), "data": data}
    except SQLAlchemyError as error:
        logger.exception("Could not load approval history from PostgreSQL.")
        raise HTTPException(
            status_code=503,
            detail="Riwayat persetujuan sementara tidak tersedia.",
        ) from error