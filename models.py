from sqlalchemy import (
    ARRAY,
    TIMESTAMP,
    Boolean,
    Column,
    Date,
    Float,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB

from database import Base


class User(Base):
    __tablename__ = "users"

    id = Column(String(128), primary_key=True)
    uid = Column(String(128))
    employee_id = Column(String(50))
    full_name = Column(String(255))
    email = Column(String(255))
    phone = Column(String(30))
    role = Column(String(50))
    department_id = Column(String(150))
    status = Column(String(50))
    face_registered = Column(Boolean, default=False)
    face_encoding = Column(ARRAY(Float))
    is_phone_verified = Column(Boolean, default=False)
    otp_code = Column(String(20))
    otp_expires_at = Column(TIMESTAMP(timezone=True))
    approved_at = Column(TIMESTAMP(timezone=True))
    verified_at = Column(TIMESTAMP(timezone=True))
    created_at = Column(TIMESTAMP(timezone=True))
    extra_data = Column(JSONB)


class Client(Base):
    __tablename__ = "clients"

    id = Column(String(128), primary_key=True)
    name = Column(String(255))
    company = Column(String(255))
    created_at = Column(TIMESTAMP(timezone=True))
    extra_data = Column(JSONB)


class Office(Base):
    __tablename__ = "offices"

    id = Column(String(128), primary_key=True)
    name = Column(String(255))
    latitude = Column(Float)
    longitude = Column(Float)
    radius_meters = Column(Integer)
    created_at = Column(TIMESTAMP(timezone=True))
    extra_data = Column(JSONB)


class Project(Base):
    __tablename__ = "projects"

    id = Column(String(128), primary_key=True)
    name = Column(String(255))
    client_id = Column(String(128))
    client_name = Column(String(255))
    internal_product = Column(String(150))
    pic_name = Column(String(255))
    status = Column(String(50))
    start_date = Column(Date)
    deadline = Column(Date)
    created_at = Column(TIMESTAMP(timezone=True))
    extra_data = Column(JSONB)


class Task(Base):
    __tablename__ = "tasks"

    id = Column(String(128), primary_key=True)
    title = Column(String(255))
    description = Column(Text)
    detail_task = Column(Text)
    status = Column(String(50))
    priority = Column(String(30))
    start_date = Column(Date)
    deadline = Column(Date)
    mandays = Column(Integer)
    endpoint_api = Column(Text)
    internal_product = Column(String(150))
    is_shared_task = Column(Boolean, default=False)
    project_id = Column(String(128))
    project_name = Column(String(255))
    client_name = Column(String(255))
    department_id = Column(String(150))
    department_name = Column(String(150))
    created_by_uid = Column(String(128))
    created_by_email = Column(String(255))
    created_by_role = Column(String(50))
    assigned_by_uid = Column(String(128))
    assigned_by_email = Column(String(255))
    assigned_to_id = Column(String(128))
    assigned_to_email = Column(String(255))
    assigned_to_name = Column(String(255))
    user_id = Column(String(128))
    user_email = Column(String(255))
    user_name = Column(String(255))
    parent_task_id = Column(String(128))
    parent_task_title = Column(String(255))
    related_task_id = Column(String(128))
    related_task_title = Column(String(255))
    root_task_id = Column(String(128))
    shared_task_group_id = Column(String(128))
    source_task_id = Column(String(128))
    source_leader_email = Column(String(255))
    attachments = Column(JSONB)
    shared_assignee_ids = Column(ARRAY(Text))
    shared_assignees = Column(JSONB)
    created_at = Column(TIMESTAMP(timezone=True))
    extra_data = Column(JSONB)


class TaskAttachment(Base):
    __tablename__ = "task_attachments"
    __table_args__ = (
        UniqueConstraint("task_id", "sort_order", name="uq_task_attachments_task_order"),
    )

    id = Column(String(128), primary_key=True)
    task_id = Column(String(128), nullable=False)
    sort_order = Column(Integer, nullable=False)
    name = Column(String(255))
    mime_type = Column(String(100))
    url = Column(Text)
    size_bytes = Column(Integer)
    added_by = Column(String(255))
    created_at = Column(TIMESTAMP(timezone=True))
    extra_data = Column(JSONB)


class TaskDailyReport(Base):
    __tablename__ = "task_daily_reports"

    id = Column(String(128), primary_key=True)
    task_id = Column(String(128))
    root_task_id = Column(String(128))
    task_title = Column(String(255))
    project_id = Column(String(128))
    project_name = Column(String(255))
    employee_id = Column(String(128))
    employee_name = Column(String(255))
    employee_email = Column(String(255))
    work_date = Column(Date)
    description = Column(Text)
    submitted_at = Column(TIMESTAMP(timezone=True))
    extra_data = Column(JSONB)


class TaskBacklog(Base):
    __tablename__ = "task_backlogs"

    id = Column(String(128), primary_key=True)
    task_id = Column(String(128))
    root_task_id = Column(String(128))
    sender_uid = Column(String(128))
    sender_name = Column(String(255))
    sender_email = Column(String(255))
    sender_role = Column(String(50))
    message = Column(Text)
    read_by = Column(ARRAY(Text))
    created_at = Column(TIMESTAMP(timezone=True))
    extra_data = Column(JSONB)


class TaskBacklogHistory(Base):
    __tablename__ = "task_backlog_history"

    id = Column(String(128), primary_key=True)
    task_id = Column(String(128))
    root_task_id = Column(String(128))
    backlog_id = Column(String(128))
    action = Column(String(100))
    actor_uid = Column(String(128))
    actor_name = Column(String(255))
    actor_email = Column(String(255))
    actor_role = Column(String(50))
    message = Column(Text)
    created_at = Column(TIMESTAMP(timezone=True))
    extra_data = Column(JSONB)


class Attendance(Base):
    __tablename__ = "attendances"

    id = Column(String(128), primary_key=True)
    uid = Column(String(128))
    email = Column(String(255))
    type = Column(String(30))
    status = Column(String(50))
    face_verified = Column(Boolean, default=False)
    is_late = Column(Boolean, default=False)
    late_minutes = Column(Integer, default=0)
    distance_meters = Column(Float)
    latitude = Column(Float)
    longitude = Column(Float)
    timestamp = Column(TIMESTAMP(timezone=True))
    extra_data = Column(JSONB)


class LeaveRequest(Base):
    __tablename__ = "leave_requests"

    id = Column(String(128), primary_key=True)
    user_id = Column(String(128))
    user_name = Column(String(255))
    user_email = Column(String(255))
    type = Column(String(50))
    leave_category = Column(String(50))
    start_date = Column(Date)
    end_date = Column(Date)
    reason = Column(Text)
    doctor_certificate = Column(Text)
    status = Column(String(50))
    approver_notes = Column(Text)
    created_at = Column(TIMESTAMP(timezone=True))
    extra_data = Column(JSONB)


class BusinessTrip(Base):
    __tablename__ = "business_trips"

    id = Column(String(128), primary_key=True)
    user_id = Column(String(128))
    user_name = Column(String(255))
    user_email = Column(String(255))
    client_id = Column(String(128))
    client_name = Column(String(255))
    client_ids = Column(JSONB)
    client_names = Column(JSONB)
    type = Column(String(50))
    transport_type = Column(String(50))
    purpose = Column(String(255))
    destination = Column(String(255))
    claim_date = Column(Date)
    amount = Column(Numeric(15, 2))
    status = Column(String(50))
    receipts = Column(JSONB)
    created_at = Column(TIMESTAMP(timezone=True))
    extra_data = Column(JSONB)


class BusinessTripAttachment(Base):
    __tablename__ = "business_trip_attachments"

    id = Column(String(128), primary_key=True)
    claim_id = Column(String(128))
    user_id = Column(String(128))
    name = Column(String(255))
    mime_type = Column(String(100))
    url = Column(Text)
    extra_data = Column(JSONB)


class ApprovalHistory(Base):
    __tablename__ = "approval_history"

    id = Column(String(128), primary_key=True)
    user_id = Column(String(128))
    employee_id = Column(String(50))
    full_name = Column(String(255))
    email = Column(String(255))
    role = Column(String(50))
    department_id = Column(String(150))
    status = Column(String(50))
    processed_at = Column(TIMESTAMP(timezone=True))
    extra_data = Column(JSONB)


class OtpCode(Base):
    __tablename__ = "otp_codes"

    id = Column(String(128), primary_key=True)
    user_id = Column(String(128))
    phone_number = Column(String(30))
    otp_code = Column(String(20))
    created_at = Column(TIMESTAMP(timezone=True))
    expires_at = Column(TIMESTAMP(timezone=True))
    extra_data = Column(JSONB)
