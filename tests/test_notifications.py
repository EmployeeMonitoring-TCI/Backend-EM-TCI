import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import BackgroundTasks

from routes import notifications


class DailyReportNotificationTests(unittest.TestCase):
    def test_inbox_notifies_task_participants_except_report_author(self):
        request = SimpleNamespace(
            taskId="task-1",
            rootTaskId="root-1",
            taskTitle="Daily task",
            employeeName="Employee One",
            employeeEmail="employee@example.com",
            leaderEmail=None,
            reportDescription="Progress hari ini",
            projectName="Project",
            workDate="2026-12-09",
            submittedAt="14:00",
            webUrl=None,
        )
        background_tasks = BackgroundTasks()
        db = object()
        participants = [
            "leader@example.com",
            "employee@example.com",
            "colleague@example.com",
            "leader@example.com",
        ]

        with patch.object(
            notifications,
            "find_leader_emails_for_task",
            return_value=["leader@example.com"],
        ), patch.object(
            notifications,
            "find_task_participant_emails",
            return_value=participants,
        ) as find_participants:
            response = notifications.notify_daily_report_submitted(
                request,
                background_tasks,
                db=db,
            )

        find_participants.assert_called_once_with(
            "task-1",
            "root-1",
            "employee@example.com",
            db,
        )
        persist_task = next(
            task for task in background_tasks.tasks
            if task.func is notifications.persist_in_app_notifications
        )
        self.assertEqual(
            persist_task.args[0],
            ["leader@example.com", "colleague@example.com"],
        )
        self.assertEqual(persist_task.args[3], "daily-report")
        self.assertEqual(response["potentialRecipients"], ["leader@example.com"])


if __name__ == "__main__":
    unittest.main()
