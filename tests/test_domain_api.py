import json
import os
import tempfile
import unittest
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import BackgroundTasks, FastAPI
from fastapi.testclient import TestClient

from database import get_db
from models import (
    ApprovalHistory,
    BusinessTrip,
    BusinessTripAttachment,
    Task,
    TaskAttachment,
    TaskBacklog,
    TaskBacklogHistory,
    TaskDailyReport,
    User,
    Project,
)
from routes.domain_api import _values, router
from routes.employee import (
    AdminUserCreate,
    ApprovalDecision,
    approval_history_router,
    decide_employee_account,
    router as employee_router,
    update_user_by_admin,
)
from routes import profile
from routes.profile import get_current_uid
from routes.task import router as task_router


class FakeQuery:
    def __init__(self, db, model):
        self.db = db
        self.model = model
        self.conditions = []

    def filter(self, *conditions, **_kwargs):
        self.conditions.extend(conditions)
        return self

    def limit(self, _limit):
        return self

    def order_by(self, *_args, **_kwargs):
        return self

    def all(self):
        rows = list(self.db.rows.get(self.model, []))
        return [
            row for row in rows
            if all(self._matches(row, condition) for condition in self.conditions)
        ]

    def _matches(self, row, condition):
        if hasattr(condition, "clauses"):
            matches = [self._matches(row, item) for item in condition.clauses]
            return any(matches) if getattr(condition, "operator", None).__name__ == "or_" else all(matches)
        left = getattr(condition, "left", None)
        right = getattr(getattr(condition, "right", None), "value", None)
        if left is None:
            return True
        if getattr(left, "name", None) == "replace":
            args = list(left.clauses)
            source_column = list(args[0].clauses)[0]
            value = str(getattr(row, source_column.key, "") or "").lower()
            value = value.replace(args[1].value, args[2].value)
        else:
            key = getattr(left, "key", None)
            if key is None:
                return True
            value = getattr(row, key, None)
        operator = getattr(getattr(condition, "operator", None), "__name__", "")
        if operator == "not_in_op":
            return value not in right
        if operator == "in_op":
            return value in right
        return value == right

    def first(self):
        rows = self.all()
        return rows[0] if rows else None

    def scalar(self):
        return None


class FakeDB:
    def __init__(self):
        self.user = SimpleNamespace(
            id="uid-1",
            uid="uid-1",
            role="employee",
            email="employee@example.com",
            full_name="Employee One",
            employee_id="emp-1",
            department_id="dept-1",
            phone="",
            status="approved",
            face_registered=False,
            is_phone_verified=False,
            created_at=None,
            approved_at=None,
            verified_at=None,
            extra_data={},
        )
        self.rows = {
            User: [self.user],
            Task: [
                Task(
                    id="task-owned",
                    title="Owned task",
                    user_id="uid-1",
                    user_email="employee@example.com",
                    department_id="dept-1",
                    extra_data={},
                ),
                Task(
                    id="task-other",
                    title="Private task",
                    user_id="uid-2",
                    user_email="other@example.com",
                    department_id="dept-2",
                    extra_data={},
                ),
            ],
            TaskAttachment: [],
            TaskBacklog: [
                TaskBacklog(
                    id="backlog-owned",
                    task_id="task-owned",
                    root_task_id="task-owned",
                    sender_uid="uid-1",
                    sender_name="Employee One",
                    sender_email="employee@example.com",
                    sender_role="employee",
                    message="Backlog message",
                    read_by=[],
                    extra_data={},
                )
            ],
            TaskBacklogHistory: [],
            TaskDailyReport: [
                TaskDailyReport(
                    id="report-other",
                    task_id="task-other",
                    employee_id="employee-other",
                    employee_name="Employee Other",
                    employee_email="other@example.com",
                    work_date=None,
                    description="Other department report",
                    extra_data={},
                )
            ],
            BusinessTrip: [
                BusinessTrip(
                    id="trip-owned",
                    user_id="uid-1",
                    user_email="employee@example.com",
                    extra_data={},
                )
            ],
            BusinessTripAttachment: [],
            ApprovalHistory: [],
            Project: [],
        }

    def query(self, model):
        return FakeQuery(self, model)

    def add(self, row):
        self.rows.setdefault(type(row), []).append(row)

    def commit(self):
        pass

    def rollback(self):
        pass

    def refresh(self, _row):
        pass

    def delete(self, row):
        self.rows[type(row)].remove(row)


class DomainApiTests(unittest.TestCase):
    def setUp(self):
        self.storage_dir = tempfile.TemporaryDirectory()
        self.previous_storage_dir = os.environ.get("APP_FILE_STORAGE_DIR")
        os.environ["APP_FILE_STORAGE_DIR"] = self.storage_dir.name
        self.db = FakeDB()
        self.app = FastAPI()
        self.app.include_router(router)
        self.app.dependency_overrides[get_db] = lambda: self.db
        self.app.dependency_overrides[get_current_uid] = lambda: "uid-1"
        self.client = TestClient(self.app)

    def tearDown(self):
        self.app.dependency_overrides.clear()
        if self.previous_storage_dir is None:
            os.environ.pop("APP_FILE_STORAGE_DIR", None)
        else:
            os.environ["APP_FILE_STORAGE_DIR"] = self.previous_storage_dir
        self.storage_dir.cleanup()

    def test_collection_list_wraps_data_and_filters_to_owned_tasks(self):
        response = self.client.get("/api/tasks")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [item["id"] for item in response.json()["data"]],
            ["task-owned"],
        )

    def test_optional_blank_date_fields_become_null_for_postgres(self):
        values, _ = _values(Project, {
            "startDate": "",
            "deadline": "2026-12-03",
        })

        self.assertIsNone(values["start_date"])
        self.assertEqual(values["deadline"], date(2026, 12, 3))

    def test_task_collection_precomputes_relation_groups_before_serializing_rows(self):
        with patch(
            "routes.domain_api.related_tasks",
            side_effect=AssertionError("Task list should use precomputed relation groups."),
        ), patch(
            "routes.domain_api.conversation_tasks",
            side_effect=AssertionError("Task list should use precomputed conversation groups."),
        ):
            response = self.client.get("/api/tasks")

        self.assertEqual(response.status_code, 200)

    def test_backlog_collection_reuses_task_context_for_visibility_and_serialization(self):
        with patch(
            "routes.domain_api.conversation_tasks",
            side_effect=AssertionError("Backlog list should use precomputed conversation groups."),
        ):
            response = self.client.get("/api/task-backlogs")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [item["id"] for item in response.json()["data"]],
            ["backlog-owned"],
        )

    def test_scoped_backlog_collection_includes_related_task_messages_only(self):
        self.db.rows[Task][0].related_task_id = "task-related"
        self.db.add(Task(
            id="task-related",
            title="Related task",
            user_id="uid-2",
            user_email="other@example.com",
            related_task_id="task-owned",
            extra_data={},
        ))
        self.db.add(TaskBacklog(
            id="backlog-related",
            task_id="task-related",
            root_task_id="task-owned",
            sender_uid="uid-2",
            sender_name="Employee Two",
            sender_email="other@example.com",
            sender_role="employee",
            message="Related task message",
            read_by=[],
            extra_data={},
        ))
        self.db.add(TaskBacklog(
            id="backlog-private",
            task_id="task-other",
            root_task_id="task-other",
            sender_uid="uid-2",
            sender_name="Other Employee",
            sender_email="other@example.com",
            sender_role="employee",
            message="Private task message",
            read_by=[],
            extra_data={},
        ))

        response = self.client.get("/api/task-backlogs?taskId=task-owned")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            {item["id"] for item in response.json()["data"]},
            {"backlog-owned", "backlog-related"},
        )

    def test_backlog_history_can_be_filtered_by_task_and_backlog(self):
        self.db.add(TaskBacklogHistory(
            id="history-owned",
            task_id="task-owned",
            root_task_id="task-owned",
            backlog_id="backlog-owned",
            action="edited",
            actor_uid="uid-1",
            actor_name="Employee One",
            message="Old message",
            extra_data={},
        ))
        self.db.add(TaskBacklogHistory(
            id="history-other",
            task_id="task-owned",
            root_task_id="task-owned",
            backlog_id="backlog-other",
            action="edited",
            actor_uid="uid-1",
            actor_name="Employee One",
            message="Different message",
            extra_data={},
        ))

        response = self.client.get(
            "/api/task-backlog-history?taskId=task-owned&backlogId=backlog-owned"
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [item["id"] for item in response.json()["data"]],
            ["history-owned"],
        )

    def test_collection_requires_firebase_bearer_authentication(self):
        unauthenticated = FastAPI()
        unauthenticated.include_router(router)

        response = TestClient(unauthenticated).get("/api/tasks")

        self.assertEqual(response.status_code, 401)

    def test_employee_cannot_read_another_employee_task(self):
        response = self.client.get("/api/tasks/task-other")

        self.assertEqual(response.status_code, 403)

    def test_company_leader_can_read_company_tasks_reports_and_employee_list(self):
        self.db.user.role = "leader"
        self.db.user.department_id = "leader"
        self.db.rows[User].extend([
            SimpleNamespace(
                id="employee-dept-1",
                uid="employee-dept-1",
                full_name="Employee Dept One",
                email="one@example.com",
                employee_id="emp-dept-1",
                department_id="dept-1",
                role="employee",
                phone="",
                status="approved",
                extra_data={},
            ),
            SimpleNamespace(
                id="employee-dept-2",
                uid="employee-dept-2",
                full_name="Employee Dept Two",
                email="two@example.com",
                employee_id="emp-dept-2",
                department_id="dept-2",
                role="employee",
                phone="",
                status="approved",
                extra_data={},
            ),
        ])
        self.app.include_router(employee_router)

        tasks = self.client.get("/api/tasks")
        reports = self.client.get("/api/task-daily-reports")
        employees = self.client.get("/api/employees/list?status=approved&role=employee")

        self.assertEqual(
            {task["id"] for task in tasks.json()["data"]},
            {"task-owned", "task-other"},
        )
        self.assertEqual(
            [report["id"] for report in reports.json()["data"]],
            ["report-other"],
        )
        self.assertEqual(
            {employee["id"] for employee in employees.json()["data"]},
            {"employee-dept-1", "employee-dept-2"},
        )

    def test_company_leader_can_assign_task_to_employee_in_another_department(self):
        self.db.user.role = "leader"
        self.db.user.department_id = "leader"
        target_employee = SimpleNamespace(
            id="employee-dept-2",
            uid="employee-dept-2",
            department_id="dept-2",
            extra_data={},
        )
        self.db.rows[User].append(target_employee)

        response = self.client.post(
            "/api/tasks",
            json={
                "id": "company-task",
                "title": "Company task",
                "departmentId": "dept-2",
                "assignedToId": "employee-dept-2",
                "userId": "employee-dept-2",
            },
        )

        self.assertEqual(response.status_code, 200)
        task = next(task for task in self.db.rows[Task] if task.id == "company-task")
        self.assertEqual(task.department_id, "dept-2")

    def test_shared_task_assignment_uses_created_task_id_as_group_id(self):
        self.db.user.role = "leader"
        self.db.rows[Project].append(
            Project(id="project-shared", name="Shared project", extra_data={})
        )
        self.db.rows[User].extend([
            SimpleNamespace(
                id="employee-1",
                uid="employee-1",
                full_name="Employee One",
                email="one@example.com",
                employee_id="emp-1",
                role="employee",
                department_id="dept-1",
                phone="",
                status="approved",
                face_registered=False,
                is_phone_verified=False,
                created_at=None,
                approved_at=None,
                verified_at=None,
                extra_data={},
            ),
            SimpleNamespace(
                id="employee-2",
                uid="employee-2",
                full_name="Employee Two",
                email="two@example.com",
                employee_id="emp-2",
                role="employee",
                department_id="dept-1",
                phone="",
                status="approved",
                face_registered=False,
                is_phone_verified=False,
                created_at=None,
                approved_at=None,
                verified_at=None,
                extra_data={},
            ),
        ])
        self.app.include_router(task_router)

        response = self.client.post(
            "/api/tasks/leader-assignment",
            json={
                "title": "Shared task",
                "description": "Work together",
                "projectId": "project-shared",
                "assignmentType": "employee",
                "assignedToId": "employee-1",
                "assignedEmployeeIds": ["employee-1", "employee-2"],
            },
        )

        self.assertEqual(response.status_code, 200, response.text)
        root_task_id = response.json()["taskId"]
        created_tasks = [
            task for task in self.db.rows[Task]
            if task.shared_task_group_id == root_task_id
        ]
        self.assertEqual(len(created_tasks), 2)
        self.assertEqual({task.root_task_id for task in created_tasks}, {root_task_id})

    def test_company_leader_can_edit_task_created_in_another_department(self):
        self.db.user.role = "leader"
        self.db.user.department_id = "leader"
        self.db.rows[User].append(
            SimpleNamespace(
                id="uid-2",
                uid="uid-2",
                department_id="dept-2",
                extra_data={},
            )
        )

        response = self.client.patch("/api/tasks/task-other", json={"title": "Updated by leader"})

        self.assertEqual(response.status_code, 200)
        task = next(task for task in self.db.rows[Task] if task.id == "task-other")
        self.assertEqual(task.title, "Updated by leader")

    def test_company_leader_can_archive_task_created_in_another_department(self):
        self.db.user.role = "leader"
        self.db.user.department_id = "leader"
        self.app.include_router(task_router)

        response = self.client.patch("/api/tasks/task-other/archive")

        self.assertEqual(response.status_code, 200)
        task = next(task for task in self.db.rows[Task] if task.id == "task-other")
        self.assertTrue(task.extra_data["isArchived"])

    def test_lead_department_cannot_archive_task_from_another_department(self):
        self.db.user.role = "lead-department"
        self.db.user.department_id = "dept-1"
        self.app.include_router(task_router)

        denied = self.client.patch("/api/tasks/task-other/archive")

        self.assertEqual(denied.status_code, 403)
        other_task = next(task for task in self.db.rows[Task] if task.id == "task-other")
        self.assertFalse(other_task.extra_data.get("isArchived", False))

        allowed = self.client.patch("/api/tasks/task-owned/archive")

        self.assertEqual(allowed.status_code, 200)
        own_department_task = next(task for task in self.db.rows[Task] if task.id == "task-owned")
        self.assertTrue(own_department_task.extra_data["isArchived"])

    def test_backlog_read_and_delete_use_supported_resource_routes(self):
        with patch(
            "routes.domain_api.in_app_notifications.publish",
            new_callable=AsyncMock,
        ) as publish:
            marked = self.client.patch(
                "/api/task-backlogs/backlog-owned",
                json={"readBy": ["uid-1"]},
            )
            deleted = self.client.delete("/api/task-backlogs/backlog-owned")

        self.assertEqual(marked.status_code, 200)
        self.assertEqual(marked.json()["data"]["readBy"], ["uid-1"])
        self.assertEqual(deleted.status_code, 200)
        self.assertTrue(self.db.rows[TaskBacklog][0].extra_data["isDeleted"])
        self.assertEqual(self.db.rows[TaskBacklogHistory][0].action, "deleted")
        self.assertEqual(
            [call.args[1]["collection"] for call in publish.await_args_list],
            ["task-backlogs", "task-backlog-history"],
        )

    def test_creating_a_daily_report_publishes_to_task_viewers(self):
        self.db.rows[User].append(SimpleNamespace(
            id="uid-unrelated",
            uid="uid-unrelated",
            role="employee",
            email="unrelated@example.com",
            department_id="dept-2",
            full_name="Unrelated Employee",
            extra_data={},
        ))
        with patch(
            "routes.domain_api.in_app_notifications.publish",
            new_callable=AsyncMock,
        ) as publish:
            response = self.client.post(
                "/api/task-daily-reports",
                json={"taskId": "task-owned", "description": "Completed API work"},
            )

        self.assertEqual(response.status_code, 200)
        publish.assert_awaited_once()
        recipient_uid, event = publish.await_args.args
        self.assertEqual(recipient_uid, "uid-1")
        self.assertEqual(event["type"], "task-data-changed")
        self.assertEqual(event["collection"], "task-daily-reports")
        self.assertEqual(event["taskId"], "task-owned")

    def test_completing_a_related_task_completes_the_entire_relation_group(self):
        related_task = Task(
            id="task-related",
            title="Related task",
            status="IN_PROGRESS",
            user_id="uid-1",
            assigned_to_id="uid-1",
            user_email="employee@example.com",
            assigned_to_email="employee@example.com",
            department_id="dept-1",
            parent_task_id="task-owned",
            related_task_id="task-owned",
            extra_data={},
        )
        self.db.rows[Task].append(related_task)

        response = self.client.patch(
            "/api/tasks/task-owned",
            json={"status": "COMPLETED"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.db.rows[Task][0].status, "COMPLETED")
        self.assertEqual(related_task.status, "COMPLETED")

    def test_related_employees_share_backlog_visibility_and_conversation_root(self):
        related_task = Task(
            id="task-related",
            title="Related task",
            description="Related task brief",
            detail_task="Related task detail",
            status="IN_PROGRESS",
            deadline=date(2026, 12, 15),
            user_id="uid-2",
            assigned_to_id="uid-2",
            assigned_to_name="Employee Two",
            user_email="other@example.com",
            assigned_to_email="other@example.com",
            department_id="dept-1",
            department_name="Operations",
            project_name="Related project",
            related_task_id="task-owned",
            extra_data={},
        )
        self.db.rows[Task].append(related_task)
        self.db.rows[User].append(
            SimpleNamespace(
                id="uid-2",
                uid="uid-2",
                role="employee",
                email="other@example.com",
                full_name="Employee Two",
                employee_id="emp-2",
                department_id="dept-1",
                extra_data={},
            )
        )
        self.db.rows[TaskBacklog].append(
            TaskBacklog(
                id="backlog-related",
                task_id="task-related",
                root_task_id="task-related",
                sender_uid="uid-2",
                sender_name="Employee Two",
                sender_email="other@example.com",
                sender_role="employee",
                message="Shared relation message",
                read_by=[],
                extra_data={},
            )
        )
        self.db.rows[TaskDailyReport].append(
            TaskDailyReport(
                id="report-related",
                task_id="task-related",
                root_task_id="task-related",
                employee_id="uid-2",
                employee_name="Employee Two",
                employee_email="other@example.com",
                description="Shared daily report",
                extra_data={},
            )
        )
        self.db.rows[TaskBacklogHistory].append(
            TaskBacklogHistory(
                id="history-related",
                task_id="task-related",
                root_task_id="task-related",
                backlog_id="backlog-related",
                action="edited",
                actor_uid="uid-2",
                actor_name="Employee Two",
                actor_email="other@example.com",
                actor_role="employee",
                message="Original related message",
                extra_data={},
            )
        )

        employee_one_messages = self.client.get("/api/task-backlogs")
        employee_one_reports = self.client.get("/api/task-daily-reports")
        employee_one_history = self.client.get("/api/task-backlog-history")
        employee_one_tasks = self.client.get("/api/tasks")

        self.assertEqual(employee_one_messages.status_code, 200)
        self.assertIn(
            "backlog-related",
            {item["id"] for item in employee_one_messages.json()["data"]},
        )
        shared_report = next(
            item for item in employee_one_reports.json()["data"]
            if item["id"] == "report-related"
        )
        self.assertEqual(shared_report["rootTaskId"], "task-owned")
        shared_history = next(
            item for item in employee_one_history.json()["data"]
            if item["id"] == "history-related"
        )
        self.assertEqual(shared_history["rootTaskId"], "task-owned")
        serialized_related_task = next(
            item for item in employee_one_tasks.json()["data"]
            if item["id"] == "task-owned"
        )["relatedTasks"][0]
        self.assertEqual(serialized_related_task["id"], "task-related")
        self.assertEqual(serialized_related_task["title"], "Related task")
        self.assertEqual(serialized_related_task["description"], "Related task brief")
        self.assertEqual(serialized_related_task["detailTask"], "Related task detail")
        self.assertEqual(serialized_related_task["assignedToName"], "Employee Two")
        self.assertEqual(serialized_related_task["deadline"], "2026-12-15")

        employee_two_app = FastAPI()
        employee_two_app.include_router(router)
        employee_two_app.dependency_overrides[get_db] = lambda: self.db
        employee_two_app.dependency_overrides[get_current_uid] = lambda: "uid-2"
        employee_two = TestClient(employee_two_app)
        posted = employee_two.post(
            "/api/task-backlogs",
            json={"taskId": "task-related", "message": "Another shared message"},
        )

        self.assertEqual(posted.status_code, 200)
        self.assertEqual(posted.json()["data"]["rootTaskId"], "task-owned")

    def test_leave_create_uses_authenticated_user_and_success_envelope(self):
        response = self.client.post(
            "/api/leave-requests",
            json={
                "userId": "uid-attacker",
                "userEmail": "attacker@example.com",
                "type": "leave",
                "reason": "Annual leave",
                "startDate": "2026-12-10",
                "endDate": "2026-12-12",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "success")
        self.assertEqual(response.json()["data"]["userId"], "uid-1")
        self.assertEqual(response.json()["data"]["userEmail"], "employee@example.com")
        self.assertEqual(response.json()["data"]["status"], "PENDING")

    def test_task_attachment_stores_file_on_disk_and_downloads_with_safe_headers(self):
        upload = self.client.post(
            "/api/task-attachments",
            data={"task_id": "task-owned"},
            files={"file": ("../invoice <1>.pdf", b"pdf-bytes", "application/pdf")},
        )

        self.assertEqual(upload.status_code, 200)
        attachment_id = upload.json()["id"]
        self.assertEqual(upload.json()["url"], f"/api/task-attachments/{attachment_id}")
        self.assertFalse(hasattr(self.db.rows[TaskAttachment][-1], "content"))
        download = self.client.get(f"/api/task-attachments/{attachment_id}")

        self.assertEqual(download.status_code, 200)
        self.assertEqual(download.content, b"pdf-bytes")
        self.assertEqual(download.headers["content-type"], "application/pdf")
        self.assertEqual(
            download.headers["content-disposition"],
            'attachment; filename="invoice__1_.pdf"',
        )

    def test_employee_can_link_only_uploaded_attachments_to_visible_task(self):
        upload = self.client.post(
            "/api/task-attachments",
            data={"task_id": "task-owned"},
            files={"file": ("work.pdf", b"pdf-bytes", "application/pdf")},
        )
        attachment_id = upload.json()["id"]

        linked = self.client.patch(
            "/api/tasks/task-owned",
            json={
                "extraData": {"preserved": True},
                "attachments": [{
                    "attachmentId": attachment_id,
                    "name": "untrusted.pdf",
                    "mimeType": "text/plain",
                }],
            },
        )
        forged = self.client.patch(
            "/api/tasks/task-owned",
            json={"attachments": [{"attachmentId": "foreign-attachment"}]},
        )

        self.assertEqual(linked.status_code, 200)
        metadata = linked.json()["data"]["attachments"][0]
        self.assertEqual(metadata["attachmentId"], attachment_id)
        self.assertEqual(metadata["name"], "work.pdf")
        self.assertEqual(metadata["mimeType"], "application/pdf")
        self.assertEqual(forged.status_code, 400)

    def test_business_trip_attachment_is_owned_and_served_from_filesystem(self):
        upload = self.client.post(
            "/api/business-trip/attachments",
            data={"claim_id": "trip-owned"},
            files={"file": ("receipt.png", b"image-bytes", "image/png")},
        )

        self.assertEqual(upload.status_code, 200)
        attachment_id = upload.json()["attachmentId"]
        self.assertEqual(upload.json()["url"], f"/api/business-trip/attachments/{attachment_id}")
        self.assertFalse(hasattr(self.db.rows[BusinessTripAttachment][-1], "content"))
        download = self.client.get(f"/api/business-trip/attachments/{attachment_id}")

        self.assertEqual(download.status_code, 200)
        self.assertEqual(download.content, b"image-bytes")
        self.assertEqual(download.headers["content-type"], "image/png")

    def test_leave_certificate_data_uri_is_saved_as_url_and_download_authorized(self):
        certificate = json.dumps({
            "name": "doctor.pdf",
            "mimeType": "application/pdf",
            "dataUri": "data:application/pdf;base64,SGVsbG8=",
        })
        created = self.client.post(
            "/api/leave-requests",
            json={"type": "leave", "doctorCertificate": certificate},
        )

        self.assertEqual(created.status_code, 200)
        normalized = json.loads(created.json()["data"]["doctorCertificate"])
        self.assertNotIn("dataUri", normalized)
        self.assertTrue(normalized["url"].startswith("/api/leave-requests/"))
        downloaded = self.client.get(normalized["url"])

        self.assertEqual(downloaded.status_code, 200)
        self.assertEqual(downloaded.content, b"Hello")

    def test_profile_photo_data_uri_is_saved_as_filesystem_url(self):
        self.app.include_router(profile.router)
        photo_data = (
            "data:image/png;base64,"
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/"
            "wXcAAAAASUVORK5CYII="
        )

        updated = self.client.patch("/api/profile/me", json={"photoURL": photo_data})

        self.assertEqual(updated.status_code, 200)
        photo_url = updated.json()["data"]["photoURL"]
        self.assertTrue(photo_url.startswith("/api/profile/photos/uid-1/"))
        self.assertNotIn("data:", self.db.user.extra_data["photoURL"])
        downloaded = self.client.get(photo_url)
        self.assertEqual(downloaded.status_code, 200)
        self.assertTrue(downloaded.content.startswith(b"\xff\xd8"))

    def test_business_trip_owner_can_save_only_attachments_uploaded_for_claim(self):
        upload = self.client.post(
            "/api/business-trip/attachments",
            data={"claim_id": "trip-owned"},
            files={"file": ("receipt.png", b"image-bytes", "image/png")},
        )
        attachment_id = upload.json()["attachmentId"]

        saved = self.client.patch(
            "/api/business-trip/trip-owned",
            json={"receipts": [{
                "attachmentId": attachment_id,
                "name": "untrusted-name.png",
                "mimeType": "text/plain",
            }]},
        )
        cross_claim = self.client.patch(
            "/api/business-trip/trip-owned",
            json={"receipts": [{"attachmentId": "not-uploaded-for-this-claim"}]},
        )

        self.assertEqual(saved.status_code, 200)
        self.assertEqual(saved.json()["data"]["receipts"], [{
            "attachmentId": attachment_id,
            "name": "receipt.png",
            "mimeType": "image/png",
            "url": f"/api/business-trip/attachments/{attachment_id}",
        }])
        self.assertEqual(cross_claim.status_code, 400)

    def test_profile_email_sync_uses_verified_firebase_email_and_tracks_old_alias(self):
        self.app.include_router(profile.router)
        with patch.object(
            profile.auth,
            "get_user",
            return_value=SimpleNamespace(email="new@example.com", email_verified=True),
        ):
            response = self.client.post("/api/profile/sync-email")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["email"], "new@example.com")
        self.assertEqual(self.db.user.email, "new@example.com")
        self.assertEqual(self.db.user.extra_data["previousEmails"], ["employee@example.com"])

    def test_email_alias_resolution_is_authenticated_and_returns_latest_email(self):
        self.db.user.extra_data = {"previousEmails": ["former@example.com"]}
        self.db.user.email = "current@example.com"
        self.app.include_router(profile.router)
        response = self.client.post(
            "/api/profile/resolve-emails",
            json={"emails": ["former@example.com", "unknown@example.com"]},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()["data"],
            [
                {"email": "former@example.com", "resolvedEmail": "current@example.com"},
                {"email": "unknown@example.com", "resolvedEmail": "unknown@example.com"},
            ],
        )

    def test_employee_list_restricts_pending_status_to_hr_and_scopes_department(self):
        self.app.include_router(employee_router)
        denied = self.client.get("/api/employees/list?status=pending_approval")
        self.assertEqual(denied.status_code, 403)

        self.db.user.role = "hr"
        pending = SimpleNamespace(
            id="pending-1",
            uid="pending-1",
            full_name="Pending User",
            email="pending@example.com",
            employee_id="emp-2",
            department_id="dept-2",
            role="employee",
            phone="",
            status="pending_approval",
            extra_data={},
        )
        self.db.rows[User].append(pending)
        allowed = self.client.get("/api/employees/list?status=pending_approval")

        self.assertEqual(allowed.status_code, 200)
        self.assertEqual([row["id"] for row in allowed.json()["data"]], ["pending-1"])

    def test_approval_history_is_hr_only(self):
        self.app.include_router(approval_history_router)
        denied = self.client.get("/api/approval-history")
        self.assertEqual(denied.status_code, 403)

        self.db.user.role = "hr"
        self.db.rows[ApprovalHistory].append(
            SimpleNamespace(
                id="history-1",
                user_id="user-1",
                employee_id="emp-1",
                full_name="Former Employee",
                email="former@example.com",
                role="employee",
                department_id="dept-1",
                status="approved",
                processed_at=None,
                extra_data={},
            )
        )
        allowed = self.client.get("/api/approval-history")

        self.assertEqual(allowed.status_code, 200)
        self.assertEqual(allowed.json()["data"][0]["id"], "history-1")

    def test_hr_employee_list_can_filter_by_role(self):
        self.app.include_router(employee_router)
        self.db.user.role = "hr"
        employee = SimpleNamespace(
            id="employee-2",
            uid="employee-2",
            full_name="Employee Two",
            email="employee2@example.com",
            employee_id="emp-2",
            department_id="dept-2",
            role="employee",
            phone="",
            status="approved",
            extra_data={},
        )
        self.db.rows[User].append(employee)
        response = self.client.get("/api/employees/list?status=all&role=employee")

        self.assertEqual(response.status_code, 200)
        self.assertEqual([row["id"] for row in response.json()["data"]], ["employee-2"])

    def test_admin_employee_updates_persist_join_date(self):
        payload = AdminUserCreate(
            fullName="New Employee",
            email="new@example.com",
            password="secure-pass",
            joinDate="2026-01-15",
        )
        with patch(
            "routes.employee.auth.create_user",
            return_value=SimpleNamespace(uid="new-user"),
        ):
            from routes.employee import create_user_by_admin
            create_user_by_admin(payload, "admin-1", self.db)

        created = next(user for user in self.db.rows[User] if user.id == "new-user")
        self.assertEqual(created.extra_data["joinDate"], "2026-01-15")

        update_payload = AdminUserCreate(
            fullName="Employee One",
            email="employee@example.com",
            password="secure-pass",
        )
        from routes.employee import AdminUserUpdate
        editable = AdminUserUpdate(
            userId="uid-1",
            fullName=update_payload.fullName,
            email=update_payload.email,
            joinDate="2024-06-02",
        )
        with patch("routes.employee.auth.update_user"):
            update_user_by_admin(editable, "admin-1", self.db)
        self.assertEqual(self.db.user.extra_data["joinDate"], "2024-06-02")

    def test_approval_sets_default_employee_role_only_when_approved(self):
        self.db.user.role = "lead-department"
        decide_employee_account(
            "uid-1",
            ApprovalDecision(status="approved"),
            BackgroundTasks(),
            "hr-1",
            self.db,
        )
        self.assertEqual(self.db.user.role, "employee")

        self.db.user.role = "lead-department"
        decide_employee_account(
            "uid-1",
            ApprovalDecision(status="rejected"),
            BackgroundTasks(),
            "hr-1",
            self.db,
        )
        self.assertEqual(self.db.user.role, "lead-department")


if __name__ == "__main__":
    unittest.main()
