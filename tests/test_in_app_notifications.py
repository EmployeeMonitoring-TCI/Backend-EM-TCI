import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID

from routes import notifications
from services import in_app_notifications


class FakeCursor:
    def __init__(self, row=None, rows=None):
        self.row = row
        self.rows = rows or []

    def fetchone(self):
        return self.row

    def fetchall(self):
        return self.rows


class FakeConnection:
    def __init__(self, row=None, rows=None):
        self.row = row
        self.rows = rows or []
        self.sql = ""
        self.params = None

    def transaction(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, sql, params=None):
        self.sql = " ".join(sql.split())
        self.params = params
        return FakeCursor(self.row, self.rows)


class FakePool:
    def __init__(self, connection):
        self.fake_connection = connection

    def connection(self):
        return self.fake_connection


class InAppNotificationServiceTests(unittest.TestCase):
    def setUp(self):
        self.notification_id = UUID("329f36c0-57c4-48b2-a0db-a3c52f0b4e57")
        self.row = {
            "id": self.notification_id,
            "title": "Task baru",
            "body": "Anda mendapat task",
            "category": "task-assigned",
            "data": {"taskId": "task-1"},
            "created_at": datetime(2025, 1, 1, tzinfo=timezone.utc),
            "is_read": False,
        }

    def test_list_notifications_serializes_timestamp_and_filters_by_uid(self):
        connection = FakeConnection(rows=[self.row])
        with patch.object(
            in_app_notifications,
            "_get_pool",
            return_value=FakePool(connection),
        ):
            result = in_app_notifications.list_notifications("uid-1")

        self.assertIn("WHERE recipient_uid = %s", connection.sql)
        self.assertEqual(connection.params, ("uid-1", 500))
        self.assertEqual(result[0]["id"], str(self.notification_id))
        self.assertEqual(result[0]["timestamp"], 1735689600000)
        self.assertEqual(result[0]["data"], {"taskId": "task-1"})
        self.assertFalse(result[0]["read"])

    def test_create_notification_inserts_postgres_record(self):
        connection = FakeConnection(row=self.row)
        with patch.object(
            in_app_notifications,
            "_get_pool",
            return_value=FakePool(connection),
        ):
            result = in_app_notifications.create_notification(
                "uid-1",
                "employee@example.com",
                "Task baru",
                "Anda mendapat task",
                "task-assigned",
                {"taskId": "task-1"},
            )

        self.assertIn("INSERT INTO in_app_notifications", connection.sql)
        self.assertEqual(connection.params[1:6], (
            "uid-1",
            "employee@example.com",
            "Task baru",
            "Anda mendapat task",
            "task-assigned",
        ))
        self.assertEqual(result["id"], str(self.notification_id))

    def test_mark_read_is_scoped_to_uid_and_notification_id(self):
        connection = FakeConnection(row=self.row)
        with patch.object(
            in_app_notifications,
            "_get_pool",
            return_value=FakePool(connection),
        ):
            result = in_app_notifications.mark_notification_read(
                "uid-1",
                self.notification_id,
            )

        self.assertIn("WHERE recipient_uid = %s AND id = %s", connection.sql)
        self.assertEqual(connection.params, ("uid-1", self.notification_id))
        self.assertEqual(result["id"], str(self.notification_id))

    def test_clear_deletes_only_the_recipient_inbox(self):
        connection = FakeConnection()
        with patch.object(
            in_app_notifications,
            "_get_pool",
            return_value=FakePool(connection),
        ):
            in_app_notifications.clear_notifications("uid-1")

        self.assertEqual(
            connection.sql,
            "DELETE FROM in_app_notifications WHERE recipient_uid = %s",
        )
        self.assertEqual(connection.params, ("uid-1",))


class InAppNotificationDeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_email_recipient_is_resolved_and_published_to_the_inbox(self):
        notification = {"id": "notification-1", "timestamp": 1735689600000}
        with patch.object(
            notifications.auth,
            "get_user_by_email",
            return_value=SimpleNamespace(uid="uid-1"),
        ), patch.object(
            notifications.in_app_notifications,
            "create_notification",
            return_value=notification,
        ) as create, patch.object(
            notifications.in_app_notifications,
            "publish",
            new_callable=AsyncMock,
        ) as publish:
            await notifications.persist_in_app_notifications(
                ["EMPLOYEE@example.com"],
                "Task baru",
                "Anda mendapat task",
                "task-assigned",
                {"taskId": "task-1"},
            )

        create.assert_called_once_with(
            "uid-1",
            "employee@example.com",
            "Task baru",
            "Anda mendapat task",
            "task-assigned",
            {"taskId": "task-1"},
        )
        publish.assert_awaited_once_with(
            "uid-1",
            {"type": "notification", "data": notification},
        )


if __name__ == "__main__":
    unittest.main()
