import logging
import asyncio
from typing import Optional, List, Union
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from pydantic import BaseModel, EmailStr
from firebase_admin import auth
from sqlalchemy import or_
from sqlalchemy.orm import Session

from database import get_db
from models import Task, User
from services import in_app_notifications
from services.mailer import (
    send_task_assignment_email,
    send_daily_task_email,
    send_backlog_message_email,
    send_general_notification_email,
    send_leave_request_submitted_email,
    send_leave_request_status_email,
    send_expand_claim_submitted_email,
    send_expand_claim_status_email,
    send_account_registration_submitted_email,
    send_account_approval_decision_email,
)

logger = logging.getLogger("notifications_route")
router = APIRouter(prefix="/api/notifications", tags=["Notification Email Service"])


async def persist_in_app_notifications(
    recipient_emails: List[str],
    title: str,
    body: str,
    category: str,
    data: Optional[dict] = None,
) -> None:
    for recipient_email in dict.fromkeys(
        email.strip().lower()
        for email in recipient_emails
        if email and "@" in email
    ):
        try:
            recipient = await asyncio.to_thread(
                auth.get_user_by_email,
                recipient_email,
            )
            notification = await asyncio.to_thread(
                in_app_notifications.create_notification,
                recipient.uid,
                recipient_email,
                title,
                body,
                category,
                data or {},
            )
            await in_app_notifications.publish(
                recipient.uid,
                {"type": "notification", "data": notification},
            )
        except auth.UserNotFoundError:
            logger.warning(
                "Not storing inbox notification: recipient account not found (%s).",
                recipient_email,
            )
        except Exception:
            logger.exception(
                "Failed to persist inbox notification for %s.",
                recipient_email,
            )


# ==============================================================================
# PYDANTIC SCHEMAS
# ==============================================================================

class TaskAssignedNotificationRequest(BaseModel):
    taskId: str
    taskTitle: str
    taskDescription: Optional[str] = ""
    detailTask: Optional[str] = ""
    endpointApi: Optional[str] = ""
    mandays: Optional[str] = ""
    projectName: Optional[str] = ""
    clientName: Optional[str] = ""
    priority: Optional[str] = "MEDIUM"
    deadline: Optional[str] = ""
    startDate: Optional[str] = ""
    assignedToEmail: str
    assignedToName: Optional[str] = "Karyawan"
    assignedByEmail: Optional[str] = ""
    assignedByName: Optional[str] = "Leader"
    webUrl: Optional[str] = None


class DailyReportNotificationRequest(BaseModel):
    taskId: str
    rootTaskId: Optional[str] = None
    taskTitle: str
    projectName: Optional[str] = ""
    employeeName: str
    employeeEmail: str
    leaderEmail: Optional[Union[str, List[str]]] = None
    reportDescription: str
    workDate: Optional[str] = ""
    submittedAt: Optional[str] = ""
    webUrl: Optional[str] = None


class BacklogNotificationRequest(BaseModel):
    taskId: str
    rootTaskId: Optional[str] = None
    taskTitle: str
    senderName: str
    senderRole: Optional[str] = "Pengguna"
    senderEmail: Optional[str] = ""
    recipientEmails: Union[str, List[str]]
    message: str
    webUrl: Optional[str] = None


class GeneralNotificationRequest(BaseModel):
    recipientEmail: Union[str, List[str]]
    title: str
    message: str
    category: Optional[str] = "Informasi"
    actionUrl: Optional[str] = None
    actionLabel: Optional[str] = "Lihat Detail"


class LeaveRequestSubmittedRequest(BaseModel):
    requestId: Optional[str] = None
    employeeName: str
    employeeEmail: str
    leaveType: str  # leave | wfh
    leaveCategory: Optional[str] = None  # annual | sick | special
    startDate: str
    endDate: Optional[str] = None
    reason: str
    adminEmail: Optional[Union[str, List[str]]] = None
    webUrl: Optional[str] = None


class LeaveRequestStatusRequest(BaseModel):
    requestId: Optional[str] = None
    employeeName: str
    employeeEmail: str
    leaveType: str
    status: str  # APPROVED | REJECTED
    startDate: str
    endDate: Optional[str] = None
    approverNotes: Optional[str] = None
    webUrl: Optional[str] = None


class ExpandClaimSubmittedRequest(BaseModel):
    claimId: Optional[str] = None
    employeeName: str
    employeeEmail: str
    claimType: str  # TRANSPORT | OVERTIME | STANDBY | ALLOWANCE
    amount: float
    purpose: str
    claimDate: str
    clientName: Optional[str] = ""
    destination: Optional[str] = ""
    transportType: Optional[str] = ""
    tripStartDate: Optional[str] = None
    tripEndDate: Optional[str] = None
    adminEmail: Optional[Union[str, List[str]]] = None
    webUrl: Optional[str] = None


class ExpandClaimStatusRequest(BaseModel):
    claimId: Optional[str] = None
    employeeName: str
    employeeEmail: str
    status: str  # APPROVED | REJECTED
    claimType: str
    amount: float
    approvedAmount: Optional[float] = None
    purpose: Optional[str] = ""
    approverNotes: Optional[str] = None
    webUrl: Optional[str] = None


class AccountRegistrationSubmittedRequest(BaseModel):
    employeeName: str
    employeeEmail: str
    phone: Optional[str] = ""
    departmentId: Optional[str] = ""
    employeeId: Optional[str] = ""
    adminEmail: Optional[Union[str, List[str]]] = None
    webUrl: Optional[str] = None


class AccountApprovalDecisionRequest(BaseModel):
    employeeEmail: str
    employeeName: str
    status: str  # approved | rejected
    webUrl: Optional[str] = None


class TestEmailRequest(BaseModel):
    targetEmail: EmailStr


# ==============================================================================
# HELPER: LOOKUP LEADER EMAILS FROM FIRESTORE
# ==============================================================================

def find_leader_emails_for_task(
    task_id: str,
    root_task_id: Optional[str],
    db: Session,
) -> List[str]:
    """
    Mencari email Leader / Lead Department penanggung jawab task dari PostgreSQL:
    1. Dari dokumen task / root task itu sendiri (createdByEmail, assignedByEmail, sourceLeaderEmail).
    2. Fallback: semua user dengan role 'leader'.
    """
    emails: List[str] = []
    target_ids = [tid for tid in [root_task_id, task_id] if tid]
    task_filter = []
    if target_ids:
        task_filter.extend([Task.id.in_(target_ids), Task.root_task_id.in_(target_ids)])
    if task_id:
        task_filter.append(Task.parent_task_id == task_id)
    tasks = db.query(Task).filter(or_(*task_filter)).all() if task_filter else []
    for task in tasks:
        extra_data = task.extra_data or {}
        values = (
            task.source_leader_email,
            task.created_by_email,
            task.assigned_by_email,
            extra_data.get("leaderEmail"),
        )
        for value in values:
            if value and "@" in value:
                clean = value.strip().lower()
                if clean not in emails:
                    emails.append(clean)

    # Jika masih tidak ada email leader, fallback cari semua user yang memiliki role 'leader'
    if not emails:
        leaders = db.query(User).filter(User.role == "leader").all()
        for leader in leaders:
            email = (leader.email or "").strip().lower()
            if email and "@" in email and email not in emails:
                emails.append(email)

    return emails


DEFAULT_HR_EMAILS = [
    "fiismatunnissa@gmail.com",
    "andhini.dini91@gmail.com",
]


def find_admin_emails(db: Session) -> List[str]:
    """
    Mencari semua email HR/Admin di PostgreSQL untuk dikirimi notifikasi persetujuan.
    Selalu mengikutsertakan DEFAULT_HR_EMAILS (fiismatunnissa@gmail.com, andhini.dini91@gmail.com).
    """
    emails: List[str] = list(DEFAULT_HR_EMAILS)
    admin_users = db.query(User).filter(User.role.in_(["hr", "admin"])).all()
    for user in admin_users:
        email = (user.email or "").strip().lower()
        if email and "@" in email and email not in emails:
            emails.append(email)

    # Fallback jika belum ada user HR di database
    from services.mailer import SENDER_EMAIL
    if not emails and SENDER_EMAIL and "@" in SENDER_EMAIL:
        clean_sender = SENDER_EMAIL.lower().strip()
        if clean_sender not in emails:
            emails.append(clean_sender)

    return emails


def find_task_participant_emails(
    task_id: str,
    root_task_id: Optional[str],
    exclude_email: Optional[str],
    db: Session,
) -> List[str]:
    """
    Mengambil semua email pengguna yang terlibat dalam task (penerima tugas, pembuat tugas, leader, rekan tim).
    Mengecualikan email pengirim pesan (exclude_email) agar tidak menerima email pesannya sendiri.
    """
    emails: List[str] = []
    clean_exclude = (exclude_email or "").strip().lower()
    target_ids = [tid for tid in [task_id, root_task_id] if tid]
    effective_root = root_task_id or task_id
    task_filters = []
    if target_ids:
        task_filters.append(Task.id.in_(target_ids))
    if effective_root:
        task_filters.extend(
            [Task.root_task_id == effective_root, Task.parent_task_id == effective_root]
        )
    tasks = db.query(Task).filter(or_(*task_filters)).all() if task_filters else []
    for task in tasks:
        for value in (
            task.assigned_to_email,
            task.user_email,
            task.created_by_email,
            task.assigned_by_email,
            task.source_leader_email,
            (task.extra_data or {}).get("leaderEmail"),
            (task.extra_data or {}).get("departmentLeadEmail"),
        ):
            if value and "@" in value:
                clean = value.strip().lower()
                if clean != clean_exclude and clean not in emails:
                    emails.append(clean)

    return emails


# ==============================================================================
# ENDPOINTS
# ==============================================================================

@router.post("/task-assigned")
def notify_task_assigned(req: TaskAssignedNotificationRequest, background_tasks: BackgroundTasks):
    """
    Kirim email notifikasi saat ada task baru yang ditugaskan ke Karyawan (misal Leader -> Arya).
    """
    clean_target = req.assignedToEmail.strip().lower()
    if not clean_target or "@" not in clean_target:
        raise HTTPException(status_code=400, detail="assignedToEmail tidak valid.")

    def run_send():
        try:
            send_task_assignment_email(
                task_id=req.taskId,
                task_title=req.taskTitle,
                task_description=req.taskDescription or "",
                assigned_to_email=clean_target,
                assigned_to_name=req.assignedToName or "Karyawan",
                assigned_by_name=req.assignedByName or "Leader",
                assigned_by_email=req.assignedByEmail or "",
                project_name=req.projectName or "",
                client_name=req.clientName or "",
                deadline=req.deadline or "",
                start_date=req.startDate or "",
                priority=req.priority or "MEDIUM",
                detail_task=req.detailTask or "",
                endpoint_api=req.endpointApi or "",
                mandays=req.mandays or "",
                custom_base_url=req.webUrl,
            )
        except Exception as err:
            logger.exception(f"Background task-assigned email failed: {err}")

    background_tasks.add_task(run_send)
    background_tasks.add_task(
        persist_in_app_notifications,
        [clean_target],
        f"Task baru: {req.taskTitle}",
        f"{req.assignedByName or 'Leader'} menugaskan task kepada Anda."
        + (f" Deadline: {req.deadline}." if req.deadline else ""),
        "task-assigned",
        {"taskId": req.taskId, "actionUrl": req.webUrl or ""},
    )

    return {
        "status": "success",
        "message": f"Notifikasi email penugasan task '{req.taskTitle}' sedang dikirim ke {clean_target}.",
        "taskId": req.taskId,
        "recipient": clean_target,
    }


@router.post("/daily-report-submitted")
def notify_daily_report_submitted(
    req: DailyReportNotificationRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    """
    Kirim email notifikasi saat Karyawan submit daily task report ke Leader penanggung jawab.
    """
    leader_recipients: List[str] = []

    if req.leaderEmail:
        if isinstance(req.leaderEmail, list):
            leader_recipients.extend([e.strip().lower() for e in req.leaderEmail if "@" in e])
        elif isinstance(req.leaderEmail, str):
            for part in req.leaderEmail.split(","):
                clean = part.strip().lower()
                if clean and "@" in clean and clean not in leader_recipients:
                    leader_recipients.append(clean)

    # Jika leader email belum didapatkan, cari dari task terkait di PostgreSQL.
    if not leader_recipients:
        leader_recipients = find_leader_emails_for_task(
            req.taskId,
            req.rootTaskId,
            db,
        )

    if not leader_recipients:
        logger.warning("Tidak ada email Leader yang ditemukan untuk task %s.", req.taskId)

    report_author = req.employeeEmail.strip().lower()
    inbox_recipients = [
        email for email in leader_recipients
        if email != report_author
    ]
    for email in find_task_participant_emails(
        req.taskId,
        req.rootTaskId,
        report_author,
        db,
    ):
        clean_email = email.strip().lower()
        if clean_email and clean_email != report_author and clean_email not in inbox_recipients:
            inbox_recipients.append(clean_email)

    def run_send():
        try:
            if leader_recipients:
                send_daily_task_email(
                    task_id=req.taskId,
                    task_title=req.taskTitle,
                    employee_name=req.employeeName,
                    employee_email=req.employeeEmail,
                    leader_email=leader_recipients,
                    report_description=req.reportDescription,
                    project_name=req.projectName or "",
                    work_date=req.workDate or "",
                    submitted_at=req.submittedAt or "",
                    root_task_id=req.rootTaskId,
                    custom_base_url=req.webUrl,
                )
            else:
                logger.error(f"Gagal mengirim notifikasi daily task: Leader email tidak dapat ditentukan.")
        except Exception as err:
            logger.exception(f"Background daily-report email failed: {err}")

    background_tasks.add_task(run_send)
    background_tasks.add_task(
        persist_in_app_notifications,
        inbox_recipients,
        f"Daily task dikirim: {req.taskTitle}",
        f"{req.employeeName} telah mengirim daily task.",
        "daily-report",
        {
            "taskId": req.taskId,
            "rootTaskId": req.rootTaskId or req.taskId,
            "employeeName": req.employeeName,
            "workDate": req.workDate or "",
            "actionUrl": req.webUrl or "",
        },
    )

    return {
        "status": "success",
        "message": f"Notifikasi daily report dari {req.employeeName} sedang dikirim ke Leader.",
        "taskId": req.taskId,
        "potentialRecipients": leader_recipients,
    }


@router.post("/backlog-message")
def notify_backlog_message(
    req: BacklogNotificationRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    """
    Kirim email notifikasi jika ada pesan diskusi / backlog baru pada task.
    """
    recipients = [req.recipientEmails] if isinstance(req.recipientEmails, str) else req.recipientEmails
    clean_recipients = [r.strip().lower() for r in recipients if r and "@" in r]

    # Jangan kirim ke si pengirim itu sendiri
    sender_clean = (req.senderEmail or "").strip().lower()

    # Lengkapi penerima dengan anggota task dari PostgreSQL.
    db_recipients = find_task_participant_emails(
        req.taskId,
        req.rootTaskId,
        sender_clean,
        db,
    )
    for email in db_recipients:
        if email not in clean_recipients and email != sender_clean:
            clean_recipients.append(email)

    if sender_clean:
        clean_recipients = [r for r in clean_recipients if r != sender_clean]

    if not clean_recipients:
        return {"status": "skipped", "message": "Tidak ada penerima backlog yang perlu dikirimi email."}

    def run_send():
        try:
            send_backlog_message_email(
                task_id=req.taskId,
                task_title=req.taskTitle,
                sender_name=req.senderName,
                sender_role=req.senderRole or "Pengguna",
                message=req.message,
                recipient_email=clean_recipients,
                root_task_id=req.rootTaskId,
                custom_base_url=req.webUrl,
            )
        except Exception as err:
            logger.exception(f"Background backlog email failed: {err}")

    background_tasks.add_task(run_send)
    background_tasks.add_task(
        persist_in_app_notifications,
        clean_recipients,
        f"Pesan task: {req.taskTitle}",
        f"{req.senderName}: {req.message}",
        "task-backlog",
        {
            "taskId": req.taskId,
            "rootTaskId": req.rootTaskId or req.taskId,
            "senderName": req.senderName,
            "actionUrl": req.webUrl or "",
        },
    )

    return {
        "status": "success",
        "message": f"Notifikasi backlog task '{req.taskTitle}' sedang dikirim ke {len(clean_recipients)} pengguna.",
        "recipients": clean_recipients,
    }


@router.post("/general")
def notify_general(req: GeneralNotificationRequest, background_tasks: BackgroundTasks):
    """
    Kirim notifikasi email umum (cuti, izin, dsb).
    """
    def run_send():
        try:
            send_general_notification_email(
                to_email=req.recipientEmail,
                title=req.title,
                message=req.message,
                category=req.category or "Informasi",
                action_url=req.actionUrl,
                action_label=req.actionLabel or "Lihat Detail",
            )
        except Exception as err:
            logger.exception(f"Background general email failed: {err}")

    background_tasks.add_task(run_send)
    recipients = (
        [req.recipientEmail]
        if isinstance(req.recipientEmail, str)
        else req.recipientEmail
    )
    background_tasks.add_task(
        persist_in_app_notifications,
        recipients,
        req.title,
        req.message,
        req.category or "Informasi",
        {
            "actionUrl": req.actionUrl or "",
            "actionLabel": req.actionLabel or "Lihat Detail",
        },
    )

    return {"status": "success", "message": "Email notifikasi umum sedang dikirim."}


# ------------------------------------------------------------------------------
# CUTI (LEAVE REQUESTS): KARYAWAN -> ADMIN & ADMIN -> KARYAWAN
# ------------------------------------------------------------------------------

@router.post("/leave-request-submitted")
def notify_leave_request_submitted(
    req: LeaveRequestSubmittedRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    """
    Karyawan -> Admin: Notifikasi pengajuan cuti/izin/WFH baru.
    """
    admin_targets: List[str] = []
    if req.adminEmail:
        if isinstance(req.adminEmail, list):
            admin_targets.extend([e.strip().lower() for e in req.adminEmail if "@" in e])
        elif isinstance(req.adminEmail, str):
            for part in req.adminEmail.split(","):
                clean = part.strip().lower()
                if clean and "@" in clean and clean not in admin_targets:
                    admin_targets.append(clean)

    if not admin_targets:
        admin_targets = find_admin_emails(db)

    def run_send():
        try:
            send_leave_request_submitted_email(
                admin_emails=admin_targets,
                employee_name=req.employeeName,
                employee_email=req.employeeEmail,
                leave_type=req.leaveType,
                start_date=req.startDate,
                end_date=req.endDate,
                reason=req.reason,
                leave_category=req.leaveCategory,
                custom_base_url=req.webUrl,
            )
        except Exception as err:
            logger.exception(f"Background leave-request-submitted email failed: {err}")

    background_tasks.add_task(run_send)
    background_tasks.add_task(
        persist_in_app_notifications,
        admin_targets,
        f"Pengajuan {req.leaveType} baru",
        f"{req.employeeName} mengajukan {req.leaveType} untuk {req.startDate}."
        + (f" Alasan: {req.reason}" if req.reason else ""),
        "leave-request",
        {"requestId": req.requestId or "", "employeeEmail": req.employeeEmail},
    )

    return {
        "status": "success",
        "message": f"Notifikasi pengajuan cuti {req.employeeName} sedang dikirim ke Admin.",
        "recipients": admin_targets,
    }


@router.post("/leave-request-status")
def notify_leave_request_status(req: LeaveRequestStatusRequest, background_tasks: BackgroundTasks):
    """
    Admin -> Karyawan: Notifikasi keputusan cuti (Disetujui / Ditolak).
    """
    clean_target = req.employeeEmail.strip().lower()
    if not clean_target or "@" not in clean_target:
        raise HTTPException(status_code=400, detail="employeeEmail tidak valid.")

    def run_send():
        try:
            send_leave_request_status_email(
                employee_email=clean_target,
                employee_name=req.employeeName,
                status=req.status,
                leave_type=req.leaveType,
                start_date=req.startDate,
                end_date=req.endDate,
                approver_notes=req.approverNotes,
                custom_base_url=req.webUrl,
            )
        except Exception as err:
            logger.exception(f"Background leave-request-status email failed: {err}")

    background_tasks.add_task(run_send)
    background_tasks.add_task(
        persist_in_app_notifications,
        [clean_target],
        f"Status {req.leaveType}: {req.status}",
        f"Pengajuan Anda untuk {req.startDate} telah {req.status.lower()}."
        + (f" Catatan: {req.approverNotes}" if req.approverNotes else ""),
        "leave-status",
        {"requestId": req.requestId or "", "status": req.status},
    )

    return {
        "status": "success",
        "message": f"Notifikasi status cuti ({req.status}) sedang dikirim ke {clean_target}.",
        "recipient": clean_target,
    }


# ------------------------------------------------------------------------------
# EXPAND / BUSINESS TRIP CLAIMS: KARYAWAN -> ADMIN & ADMIN -> KARYAWAN
# ------------------------------------------------------------------------------

@router.post("/expand-claim-submitted")
def notify_expand_claim_submitted(
    req: ExpandClaimSubmittedRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    """
    Karyawan -> Admin: Notifikasi pengajuan klaim biaya expand / perjalanan dinas baru.
    """
    admin_targets: List[str] = []
    if req.adminEmail:
        if isinstance(req.adminEmail, list):
            admin_targets.extend([e.strip().lower() for e in req.adminEmail if "@" in e])
        elif isinstance(req.adminEmail, str):
            for part in req.adminEmail.split(","):
                clean = part.strip().lower()
                if clean and "@" in clean and clean not in admin_targets:
                    admin_targets.append(clean)

    if not admin_targets:
        admin_targets = find_admin_emails(db)

    def run_send():
        try:
            send_expand_claim_submitted_email(
                admin_emails=admin_targets,
                employee_name=req.employeeName,
                employee_email=req.employeeEmail,
                claim_type=req.claimType,
                amount=req.amount,
                purpose=req.purpose,
                claim_date=req.claimDate,
                client_name=req.clientName or "",
                destination=req.destination or "",
                transport_type=req.transportType or "",
                trip_start_date=req.tripStartDate,
                trip_end_date=req.tripEndDate,
                custom_base_url=req.webUrl,
            )
        except Exception as err:
            logger.exception(f"Background expand-claim-submitted email failed: {err}")

    background_tasks.add_task(run_send)
    background_tasks.add_task(
        persist_in_app_notifications,
        admin_targets,
        f"Pengajuan klaim baru dari {req.employeeName}",
        f"{req.claimType}: {req.purpose} (Rp{req.amount:,.0f}).",
        "claim-request",
        {"claimId": req.claimId or "", "employeeEmail": req.employeeEmail},
    )

    return {
        "status": "success",
        "message": f"Notifikasi klaim expand {req.employeeName} sedang dikirim ke Admin/Finance.",
        "recipients": admin_targets,
    }


@router.post("/expand-claim-status")
def notify_expand_claim_status(req: ExpandClaimStatusRequest, background_tasks: BackgroundTasks):
    """
    Admin -> Karyawan: Notifikasi keputusan klaim expand (Disetujui / Ditolak).
    """
    clean_target = req.employeeEmail.strip().lower()
    if not clean_target or "@" not in clean_target:
        raise HTTPException(status_code=400, detail="employeeEmail tidak valid.")

    def run_send():
        try:
            send_expand_claim_status_email(
                employee_email=clean_target,
                employee_name=req.employeeName,
                status=req.status,
                claim_type=req.claimType,
                amount=req.amount,
                approved_amount=req.approvedAmount,
                purpose=req.purpose or "",
                approver_notes=req.approverNotes,
                custom_base_url=req.webUrl,
            )
        except Exception as err:
            logger.exception(f"Background expand-claim-status email failed: {err}")

    background_tasks.add_task(run_send)
    background_tasks.add_task(
        persist_in_app_notifications,
        [clean_target],
        f"Status klaim: {req.status}",
        f"Pengajuan klaim Anda ({req.claimType}) telah {req.status.lower()}."
        + (f" Catatan: {req.approverNotes}" if req.approverNotes else ""),
        "claim-status",
        {"claimId": req.claimId or "", "status": req.status},
    )

    return {
        "status": "success",
        "message": f"Notifikasi status expand ({req.status}) sedang dikirim ke {clean_target}.",
        "recipient": clean_target,
    }


# ------------------------------------------------------------------------------
# PERSETUJUAN AKUN (ACCOUNT APPROVALS): KARYAWAN -> ADMIN & ADMIN -> KARYAWAN
# ------------------------------------------------------------------------------

@router.post("/account-registration-submitted")
def notify_account_registration_submitted(
    req: AccountRegistrationSubmittedRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    """
    Karyawan -> Admin: Notifikasi pendaftaran akun baru yang telah lolos verifikasi OTP dan menunggu persetujuan HRD.
    """
    admin_targets: List[str] = []
    if req.adminEmail:
        if isinstance(req.adminEmail, list):
            admin_targets.extend([e.strip().lower() for e in req.adminEmail if "@" in e])
        elif isinstance(req.adminEmail, str):
            for part in req.adminEmail.split(","):
                clean = part.strip().lower()
                if clean and "@" in clean and clean not in admin_targets:
                    admin_targets.append(clean)

    if not admin_targets:
        admin_targets = find_admin_emails(db)

    def run_send():
        try:
            send_account_registration_submitted_email(
                admin_emails=admin_targets,
                employee_name=req.employeeName,
                employee_email=req.employeeEmail,
                phone=req.phone or "",
                department_id=req.departmentId or "",
                employee_id=req.employeeId or "",
                custom_base_url=req.webUrl,
            )
        except Exception as err:
            logger.exception(f"Background account-registration-submitted email failed: {err}")

    background_tasks.add_task(run_send)
    background_tasks.add_task(
        persist_in_app_notifications,
        admin_targets,
        f"Pendaftaran akun: {req.employeeName}",
        f"Pendaftaran akun {req.employeeName} menunggu persetujuan.",
        "account-registration",
        {"employeeEmail": req.employeeEmail},
    )

    return {
        "status": "success",
        "message": f"Notifikasi pendaftaran akun {req.employeeName} sedang dikirim ke Tim HRD.",
        "recipients": admin_targets,
    }


@router.post("/account-approval-decision")
def notify_account_approval_decision(req: AccountApprovalDecisionRequest, background_tasks: BackgroundTasks):
    """
    Admin -> Karyawan: Notifikasi keputusan persetujuan akun (Disetujui / Ditolak) oleh HRD.
    """
    clean_target = req.employeeEmail.strip().lower()
    if not clean_target or "@" not in clean_target:
        raise HTTPException(status_code=400, detail="employeeEmail tidak valid.")

    def run_send():
        try:
            send_account_approval_decision_email(
                employee_email=clean_target,
                employee_name=req.employeeName,
                status=req.status,
                custom_base_url=req.webUrl,
            )
        except Exception as err:
            logger.exception(f"Background account-approval-decision email failed: {err}")

    background_tasks.add_task(run_send)
    background_tasks.add_task(
        persist_in_app_notifications,
        [clean_target],
        f"Status pendaftaran akun: {req.status}",
        f"Pendaftaran akun Anda telah {req.status.lower()}.",
        "account-approval",
        {"status": req.status},
    )

    return {
        "status": "success",
        "message": f"Notifikasi keputusan akun ({req.status}) sedang dikirim ke {clean_target}.",
        "recipient": clean_target,
    }


@router.post("/test-email")
def test_send_email(req: TestEmailRequest):
    """
    Endpoint uji coba pengiriman email langsung.
    """
    ok = send_general_notification_email(
        to_email=req.targetEmail,
        title="Uji Coba Sistem Notifikasi Email",
        message="Ini adalah email uji coba untuk memverifikasi bahwa integrasi notifikasi email PT Tri Cipta Integra telah aktif dan berjalan dengan baik.",
        category="Uji Coba",
    )
    if not ok:
        raise HTTPException(status_code=500, detail="Pengiriman email uji coba gagal. Periksa log server dan kredensial SMTP.")

    return {
        "status": "success",
        "message": f"Email uji coba berhasil dikirimkan ke {req.targetEmail}!",
    }
