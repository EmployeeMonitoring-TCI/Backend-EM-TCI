from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field
from typing import Optional, List, Dict, Any
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo
from uuid import uuid4
import logging
from firebase_admin import auth
from sqlalchemy import or_
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from database import get_db
from models import BusinessTrip, BusinessTripAttachment, User
from routes.profile import get_current_uid
from services.file_storage import decode_base64_payload, delete_file, write_file
from services.mailer import (
    send_expand_claim_submitted_email,
    send_expand_claim_status_email,
    SENDER_EMAIL,
)

router = APIRouter(prefix="/api/business-trip", tags=["Business Trip Claims"])
bearer_scheme = HTTPBearer(auto_error=False)
JAKARTA_TZ = ZoneInfo("Asia/Jakarta")
logger = logging.getLogger(__name__)

class CreateTripClaimRequest(BaseModel):
    userId: str
    type: str # TRANSPORT | OVERTIME | STANDBY | ALLOWANCE
    transportType: Optional[str] = ""
    claimDate: str # Tanggal Kegiatan/Transaksi
    tripStartDate: Optional[str] = None
    tripEndDate: Optional[str] = None
    clientId: Optional[str] = ""
    clientName: str
    destination: Optional[str] = ""
    purpose: str
    amount: float # Nilai Bruto
    receipts: List[Dict[str, Any]] # Menampung berkas dokumen / foto
    userEmail: str
    userName: Optional[str] = "Karyawan"
    startTime: Optional[str] = None
    endTime: Optional[str] = None
    otHours: Optional[float] = None
    mealAllowance: Optional[float] = None
    allowanceType: Optional[str] = None

class AuditTripClaimRequest(BaseModel):
    status: str # APPROVED | REJECTED

class BulkApproveRequest(BaseModel):
    claim_ids: List[str]
    approved_by: str

class AdminTeamTripRequest(BaseModel):
    leaderId: str = Field(min_length=1)
    destination: str = Field(min_length=1, max_length=250)
    amount: float = Field(gt=0, allow_inf_nan=False)
    purpose: str = Field(default="", max_length=1000)
    transportType: str = Field(default="SPD")
    claimDate: Optional[str] = None
    tripStartDate: Optional[str] = None
    tripEndDate: Optional[str] = None

@router.post("/admin/team-trip")
def create_admin_team_trip(
    req: AdminTeamTripRequest,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(bearer_scheme),
    db: Session = Depends(get_db),
):
    if not credentials:
        raise HTTPException(status_code=401, detail="Token autentikasi wajib disertakan.")

    try:
        decoded_token = auth.verify_id_token(credentials.credentials)
    except Exception as error:
        raise HTTPException(status_code=401, detail="Token autentikasi tidak valid atau sudah kedaluwarsa.") from error

    admin = db.query(User).filter(
        or_(User.id == decoded_token["uid"], User.uid == decoded_token["uid"])
    ).first()
    admin_role = str(admin.role if admin else "").strip().lower().replace("_", "-")
    if admin is None or admin_role not in {"admin", "hr"}:
        raise HTTPException(status_code=403, detail="Hanya HR/Admin yang dapat mencatat perjalanan bisnis tim.")

    leader = db.query(User).filter(
        or_(User.id == req.leaderId.strip(), User.uid == req.leaderId.strip())
    ).first()
    if leader is None:
        raise HTTPException(status_code=404, detail="Data leader tidak ditemukan.")

    leader_role = str(leader.role or "").strip().lower().replace("_", "-")
    if leader_role not in {"leader", "lead", "lead-department"}:
        raise HTTPException(status_code=400, detail="Akun yang dipilih bukan leader atau lead department.")
    if str(leader.status or "").strip().lower() not in {"approved", "active"}:
        raise HTTPException(status_code=400, detail="Akun leader belum aktif.")

    department_id = str(leader.department_id or "").strip()
    if not department_id:
        raise HTTPException(status_code=400, detail="Leader belum memiliki departemen.")
    destination = req.destination.strip()
    if not destination:
        raise HTTPException(status_code=400, detail="Tujuan perjalanan wajib diisi.")

    transport_type = req.transportType.strip().upper()
    if transport_type not in {"PP", "SPD"}:
        raise HTTPException(status_code=400, detail="Jenis perjalanan harus PP atau SPD.")

    today = datetime.now(JAKARTA_TZ).date()
    if transport_type == "PP":
        if not req.claimDate:
            raise HTTPException(status_code=400, detail="Tanggal kegiatan perjalanan PP wajib diisi.")
        try:
            claim_date = date.fromisoformat(req.claimDate)
        except ValueError as error:
            raise HTTPException(status_code=400, detail="Tanggal kegiatan perjalanan tidak valid.") from error
        if claim_date > today:
            raise HTTPException(status_code=400, detail="Tanggal perjalanan tidak boleh melewati hari ini.")
        trip_start_date = None
        trip_end_date = None
    else:
        if not req.tripStartDate or not req.tripEndDate:
            raise HTTPException(status_code=400, detail="Tanggal mulai dan selesai perjalanan SPD wajib diisi.")
        try:
            trip_start_date = date.fromisoformat(req.tripStartDate)
            trip_end_date = date.fromisoformat(req.tripEndDate)
        except ValueError as error:
            raise HTTPException(status_code=400, detail="Tanggal perjalanan SPD tidak valid.") from error
        if trip_start_date > today or trip_end_date > today:
            raise HTTPException(status_code=400, detail="Tanggal perjalanan tidak boleh melewati hari ini.")
        if trip_end_date < trip_start_date:
            raise HTTPException(status_code=400, detail="Tanggal selesai tidak boleh sebelum tanggal mulai.")
        claim_date = trip_start_date

    leader_id = leader.uid or leader.id
    participants = [{
        "userId": leader_id,
        "fullName": str(leader.full_name or leader.email or "Leader"),
        "email": str(leader.email or ""),
        "role": leader_role,
    }]
    department_users = db.query(User).filter(User.department_id == department_id).all()
    for user in department_users:
        if (user.uid or user.id) == leader_id:
            continue
        role = str(user.role or "").strip().lower().replace("_", "-")
        status = str(user.status or "").strip().lower()
        if role not in {"employee", "staff", "karyawan"} or status not in {"approved", "active"}:
            continue
        participants.append({
            "userId": user.uid or user.id,
            "fullName": str(user.full_name or user.email or "Karyawan"),
            "email": str(user.email or ""),
            "role": role,
        })

    leader_name = str(leader.full_name or leader.email or "Leader")
    purpose = req.purpose.strip() or f"Perjalanan bisnis tim {leader_name}"
    trip_id = uuid4().hex
    db.add(
        BusinessTrip(
            id=trip_id,
            user_id=leader_id,
            user_name=leader_name,
            user_email=str(leader.email or "").lower().strip(),
            type="TRANSPORT",
            transport_type=transport_type,
            claim_date=claim_date,
            client_name=destination,
            destination=destination,
            purpose=purpose,
            amount=req.amount,
            status="APPROVED",
            receipts=[],
            created_at=datetime.now(timezone.utc),
            extra_data={
                "tripStartDate": trip_start_date.isoformat() if trip_start_date else None,
                "tripEndDate": trip_end_date.isoformat() if trip_end_date else None,
                "approvedAmount": req.amount,
                "netTransferred": req.amount,
                "recordSource": "ADMIN_TEAM_TRIP",
                "teamLeaderId": leader_id,
                "teamLeaderName": leader_name,
                "departmentId": department_id,
                "participants": participants,
                "createdBy": decoded_token["uid"],
                "createdByName": str(admin.full_name or ""),
            },
        )
    )
    db.commit()

    return {
        "status": "success",
        "message": "Catatan perjalanan bisnis tim berhasil dibuat.",
        "tripId": trip_id,
        "participantsCount": len(participants),
    }

@router.post("/request")
def request_trip_claim(
    req: CreateTripClaimRequest,
    background_tasks: BackgroundTasks,
    uid: str = Depends(get_current_uid),
    db: Session = Depends(get_db),
):
    user = db.query(User).filter(or_(User.id == uid, User.uid == uid)).first()
    if user is None:
        raise HTTPException(status_code=403, detail="Akun tidak memiliki profil pengguna.")
    if req.userId not in {uid, user.id, user.uid}:
        raise HTTPException(status_code=403, detail="Klaim hanya dapat dibuat untuk akun Anda.")
    claim_type = req.type.upper().strip()
    if claim_type not in ["TRANSPORT", "OVERTIME", "STANDBY", "ALLOWANCE"]:
        raise HTTPException(status_code=400, detail="Tipe klaim tidak valid.")

    transport_type = (req.transportType or "").upper().strip()
    if claim_type == "TRANSPORT" and transport_type not in ["PP", "SPD"]:
        raise HTTPException(status_code=400, detail="Jenis transport harus PP atau SPD.")

    if not req.claimDate.strip():
        raise HTTPException(status_code=400, detail="Tanggal kegiatan/transaksi wajib diisi.")

    trip_start_date = (req.tripStartDate or "").strip()
    trip_end_date = (req.tripEndDate or "").strip()
    if claim_type == "TRANSPORT" and transport_type == "SPD":
        if not trip_start_date or not trip_end_date:
            raise HTTPException(status_code=400, detail="Tanggal mulai dan selesai perjalanan SPD wajib diisi.")
        try:
            parsed_start = date.fromisoformat(trip_start_date)
            parsed_end = date.fromisoformat(trip_end_date)
        except ValueError as error:
            raise HTTPException(status_code=400, detail="Tanggal perjalanan SPD tidak valid.") from error
        if parsed_end < parsed_start:
            raise HTTPException(status_code=400, detail="Tanggal selesai perjalanan tidak boleh sebelum tanggal mulai.")

    if not req.clientName.strip():
        raise HTTPException(status_code=400, detail="Perusahaan client wajib dipilih.")
        
    if not req.receipts:
        raise HTTPException(
            status_code=400, 
            detail="Wajib melampirkan minimal 1 dokumen/nota pendukung."
        )

    try:
        claim_date = date.fromisoformat(req.claimDate.strip())
    except ValueError as error:
        raise HTTPException(status_code=400, detail="Tanggal kegiatan/transaksi tidak valid.") from error

    admin_emails = []
    employee_email = str(user.email or "").lower().strip()
    employee_name = str(user.full_name or req.userName or "Karyawan").strip()
    if employee_email and "@" in employee_email:
        from services.mailer import DEFAULT_HR_EMAILS

        admin_emails = list(DEFAULT_HR_EMAILS)
        if SENDER_EMAIL and SENDER_EMAIL.lower().strip() not in admin_emails:
            admin_emails.append(SENDER_EMAIL.lower().strip())
        try:
            admin_users = db.query(User).filter(User.role.in_(["hr", "admin"])).all()
        except SQLAlchemyError as error:
            logger.exception("Could not load approval recipients from PostgreSQL.")
            raise HTTPException(
                status_code=503,
                detail="Data penerima notifikasi sementara tidak tersedia.",
            ) from error
        for user in admin_users:
            email = (user.email or "").strip().lower()
            if email and "@" in email and email not in admin_emails:
                admin_emails.append(email)

    claim_id = uuid4().hex
    stored_receipts = []
    attachment_rows = []
    created_file_ids = []
    try:
        for index, receipt in enumerate(req.receipts):
            payload = receipt.get("dataUri") or receipt.get("base64")
            if not isinstance(payload, str) or not payload.strip():
                raise HTTPException(
                    status_code=400,
                    detail="Setiap lampiran harus dikirim sebagai file sebelum klaim disimpan.",
                )
            mime_type, content = decode_base64_payload(
                payload,
                str(receipt.get("mimeType") or "application/octet-stream"),
            )
            attachment_id = uuid4().hex
            file_url = f"/api/business-trip/attachments/{attachment_id}"
            name = str(receipt.get("name") or f"attachment-{index + 1}")
            name = name.replace("\\", "/").rsplit("/", 1)[-1][:255]
            write_file(attachment_id, content)
            created_file_ids.append(attachment_id)
            attachment_rows.append(
                BusinessTripAttachment(
                    id=attachment_id,
                    claim_id=claim_id,
                    user_id=uid,
                    name=name,
                    mime_type=mime_type,
                    url=file_url,
                    extra_data={"sizeBytes": len(content)},
                )
            )
            stored_receipts.append(
                {
                    "attachmentId": attachment_id,
                    "name": name,
                    "mimeType": mime_type,
                    "url": file_url,
                }
            )
    except Exception:
        for attachment_id in created_file_ids:
            delete_file(attachment_id)
        raise

    try:
        db.add(
            BusinessTrip(
                id=claim_id,
                user_id=uid,
                user_name=employee_name,
                user_email=employee_email,
                client_id=req.clientId.strip() if req.clientId else None,
                client_name=req.clientName.strip(),
                type=claim_type,
                transport_type=transport_type if claim_type == "TRANSPORT" else "",
                claim_date=claim_date,
                destination=req.destination.strip() if req.destination else "",
                purpose=req.purpose.strip(),
                amount=req.amount,
                receipts=stored_receipts,
                status="PENDING_FINANCE",
                created_at=datetime.now(timezone.utc),
                extra_data={
                    **(
                        {"tripStartDate": trip_start_date, "tripEndDate": trip_end_date}
                        if claim_type == "TRANSPORT" and transport_type == "SPD"
                        else {}
                    ),
                    **(
                        {
                            "startTime": req.startTime,
                            "endTime": req.endTime,
                            "otHours": req.otHours,
                            "mealAllowance": req.mealAllowance,
                        }
                        if claim_type == "OVERTIME"
                        else {}
                    ),
                    **({"allowanceType": req.allowanceType} if claim_type == "ALLOWANCE" else {}),
                },
            )
        )
        db.add_all(attachment_rows)
        db.commit()
    except SQLAlchemyError as error:
        db.rollback()
        for attachment_id in created_file_ids:
            delete_file(attachment_id)
        raise HTTPException(
            status_code=503,
            detail="Pengajuan perjalanan bisnis belum dapat disimpan.",
        ) from error

    if admin_emails:
        background_tasks.add_task(
            send_expand_claim_submitted_email,
            admin_emails=admin_emails,
            employee_name=employee_name,
            employee_email=employee_email,
            claim_type=claim_type,
            amount=req.amount,
            purpose=req.purpose.strip(),
            claim_date=req.claimDate.strip(),
            client_name=req.clientName.strip(),
            destination=req.destination.strip() if req.destination else "",
            transport_type=transport_type,
            trip_start_date=trip_start_date if trip_start_date else None,
            trip_end_date=trip_end_date if trip_end_date else None,
        )

    return {
        "status": "success",
        "message": "Pengajuan berkas perjalanan bisnis berhasil dibuat.",
        "claimId": claim_id
    }

@router.patch("/{claim_id}/audit")
def audit_trip_claim(
    claim_id: str,
    req: AuditTripClaimRequest,
    background_tasks: BackgroundTasks,
    uid: str = Depends(get_current_uid),
    db: Session = Depends(get_db),
):
    actor = db.query(User).filter(or_(User.id == uid, User.uid == uid)).first()
    actor_role = str(actor.role if actor else "").strip().lower().replace("_", "-")
    if actor is None or actor_role not in {"admin", "hr"}:
        raise HTTPException(status_code=403, detail="Hanya HR/Admin yang dapat memproses klaim.")
    if req.status not in ["APPROVED", "REJECTED"]:
        raise HTTPException(status_code=400, detail="Status audit tidak valid.")

    claim = db.query(BusinessTrip).filter(BusinessTrip.id == claim_id).first()
    if claim is None:
        raise HTTPException(status_code=404, detail="Data pengajuan tidak ditemukan.")

    claim.status = req.status
    extra_data = dict(claim.extra_data or {})
    extra_data["auditedAt"] = datetime.now(timezone.utc).isoformat()
    claim.extra_data = extra_data
    db.commit()

    user_email = claim.user_email
    if user_email and "@" in user_email:
        background_tasks.add_task(
            send_expand_claim_status_email,
            employee_email=user_email,
            employee_name=claim.user_name or "Karyawan",
            status=req.status,
            claim_type=claim.type or "Expand",
            amount=float(claim.amount or 0),
            purpose=claim.purpose or "",
        )

    return {
        "status": "success",
        "message": f"Pengajuan berkas berhasil diubah menjadi {req.status}."
    }

@router.post("/finance/bulk-approve")
def finance_bulk_approve(
    req: BulkApproveRequest,
    background_tasks: BackgroundTasks,
    uid: str = Depends(get_current_uid),
    db: Session = Depends(get_db),
):
    """
    Endpoint Backend untuk memproses massal klaim (Bulk Approve) dari HR/Finance
    sekaligus mencatat nominal pencairan.
    """
    processed_count = 0
    total_net_payout = 0.0
    approved_claims_list = []

    try:
        actor = db.query(User).filter(or_(User.id == uid, User.uid == uid)).first()
        actor_role = str(actor.role if actor else "").strip().lower().replace("_", "-")
        if actor is None or actor_role not in {"admin", "hr"}:
            raise HTTPException(status_code=403, detail="Hanya HR/Admin yang dapat memproses pencairan.")
        claims = (
            db.query(BusinessTrip)
            .filter(BusinessTrip.id.in_(req.claim_ids))
            .all()
        )
        claim_by_id = {claim.id: claim for claim in claims}
        for claim_id in dict.fromkeys(req.claim_ids):
            claim = claim_by_id.get(claim_id)
            if claim is None:
                continue
            gross_amount = float(claim.amount or 0)
            claim.status = "APPROVED"
            extra_data = dict(claim.extra_data or {})
            extra_data.update(
                {
                    "approvedAmount": gross_amount,
                    "netTransferred": gross_amount,
                    "financeApprovedBy": uid,
                    "processedByFinanceAt": datetime.now(timezone.utc).isoformat(),
                }
            )
            claim.extra_data = extra_data
            processed_count += 1
            total_net_payout += gross_amount
            approved_claims_list.append(
                {
                    "claimId": claim_id,
                    "userEmail": claim.user_email,
                    "userName": claim.user_name or "Karyawan",
                    "type": claim.type or "Expand",
                    "amount": gross_amount,
                    "purpose": claim.purpose or "",
                }
            )
        db.commit()

        # Kirim email notifikasi pencairan expand ke setiap karyawan
        for c in approved_claims_list:
            if c.get("userEmail") and "@" in c["userEmail"]:
                background_tasks.add_task(
                    send_expand_claim_status_email,
                    employee_email=c["userEmail"],
                    employee_name=c["userName"],
                    status="APPROVED",
                    claim_type=c["type"],
                    amount=c["amount"],
                    approved_amount=c["amount"],
                    purpose=c["purpose"],
                    approver_notes=f"Disetujui dan dicairkan oleh Finance ({actor.full_name or uid})",
                )

        return {
            "status": "success",
            "message": f"Berhasil memproses pencairan untuk {processed_count} pengajuan.",
            "total_net_payout": total_net_payout
        }

    except SQLAlchemyError as e:
        db.rollback()
        logger.exception("Bulk approval update failed in PostgreSQL.")
        raise HTTPException(
            status_code=503,
            detail="Proses persetujuan klaim sementara tidak tersedia.",
        ) from e