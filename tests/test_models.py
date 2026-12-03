import unittest

from database import Base
from models import BusinessTripAttachment, TaskAttachment


class PostgreSQLModelTests(unittest.TestCase):
    def test_models_cover_all_prepared_tables(self):
        expected_tables = {
            "approval_history",
            "attendances",
            "business_trip_attachments",
            "business_trips",
            "clients",
            "leave_requests",
            "offices",
            "otp_codes",
            "projects",
            "task_backlog_history",
            "task_backlogs",
            "task_daily_reports",
            "task_attachments",
            "tasks",
            "users",
        }

        self.assertEqual(set(Base.metadata.tables), expected_tables)

    def test_attachment_models_store_only_file_urls(self):
        self.assertEqual(
            set(BusinessTripAttachment.__table__.columns.keys()),
            {"id", "claim_id", "user_id", "name", "mime_type", "url", "extra_data"},
        )
        self.assertEqual(
            set(TaskAttachment.__table__.columns.keys()),
            {
                "id", "task_id", "sort_order", "name", "mime_type", "url",
                "size_bytes", "added_by", "created_at", "extra_data",
            },
        )

    def test_table_columns_match_the_prepared_schema(self):
        expected_columns = {
            "approval_history": {
                "id", "user_id", "employee_id", "full_name", "email",
                "role", "department_id", "status", "processed_at", "extra_data",
            },
            "attendances": {
                "id", "uid", "email", "type", "status", "face_verified",
                "is_late", "late_minutes", "distance_meters", "latitude",
                "longitude", "timestamp", "extra_data",
            },
            "business_trip_attachments": {
                "id", "claim_id", "user_id", "name", "mime_type", "url",
                "extra_data",
            },
            "business_trips": {
                "id", "user_id", "user_name", "user_email", "client_id",
                "client_name", "client_ids", "client_names", "type",
                "transport_type", "purpose", "destination", "claim_date",
                "amount", "status", "receipts", "created_at", "extra_data",
            },
            "clients": {"id", "name", "company", "created_at", "extra_data"},
            "leave_requests": {
                "id", "user_id", "user_name", "user_email", "type",
                "leave_category", "start_date", "end_date", "reason",
                "doctor_certificate", "status", "approver_notes", "created_at",
                "extra_data",
            },
            "offices": {
                "id", "name", "latitude", "longitude", "radius_meters",
                "created_at", "extra_data",
            },
            "otp_codes": {
                "id", "user_id", "phone_number", "otp_code", "created_at",
                "expires_at", "extra_data",
            },
            "projects": {
                "id", "name", "client_id", "client_name", "internal_product",
                "pic_name", "status", "start_date", "deadline", "created_at",
                "extra_data",
            },
            "task_backlog_history": {
                "id", "task_id", "root_task_id", "backlog_id", "action",
                "actor_uid", "actor_name", "actor_email", "actor_role",
                "message", "created_at", "extra_data",
            },
            "task_backlogs": {
                "id", "task_id", "root_task_id", "sender_uid", "sender_name",
                "sender_email", "sender_role", "message", "read_by",
                "created_at", "extra_data",
            },
            "task_daily_reports": {
                "id", "task_id", "root_task_id", "task_title", "project_id",
                "project_name", "employee_id", "employee_name", "employee_email",
                "work_date", "description", "submitted_at", "extra_data",
            },
            "task_attachments": {
                "id", "task_id", "sort_order", "name", "mime_type",
                "url", "size_bytes", "added_by", "created_at", "extra_data",
            },
            "tasks": {
                "id", "title", "description", "detail_task", "status",
                "priority", "start_date", "deadline", "mandays", "endpoint_api",
                "internal_product", "is_shared_task", "project_id", "project_name",
                "client_name", "department_id", "department_name", "created_by_uid",
                "created_by_email", "created_by_role", "assigned_by_uid",
                "assigned_by_email", "assigned_to_id", "assigned_to_email",
                "assigned_to_name", "user_id", "user_email", "user_name",
                "parent_task_id", "parent_task_title", "related_task_id",
                "related_task_title", "root_task_id", "shared_task_group_id",
                "source_task_id", "source_leader_email", "attachments",
                "shared_assignee_ids", "shared_assignees", "created_at",
                "extra_data",
            },
            "users": {
                "id", "uid", "employee_id", "full_name", "email", "phone",
                "role", "department_id", "status", "face_registered",
                "face_encoding", "is_phone_verified", "otp_code", "otp_expires_at",
                "approved_at", "verified_at", "created_at", "extra_data",
            },
        }

        for table_name, columns in expected_columns.items():
            with self.subTest(table=table_name):
                self.assertEqual(
                    set(Base.metadata.tables[table_name].columns.keys()),
                    columns,
                )


if __name__ == "__main__":
    unittest.main()
