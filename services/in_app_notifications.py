import json
import logging
import os
import threading
from contextlib import contextmanager
from typing import Any, Iterator
from uuid import UUID, uuid4

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

logger = logging.getLogger(__name__)
_pool: ConnectionPool | None = None
_pool_lock = threading.Lock()
_connections: dict[str, set[Any]] = {}
_connections_lock = threading.Lock()


def _get_pool() -> ConnectionPool:
    global _pool
    if _pool is None:
        with _pool_lock:
            if _pool is None:
                database_url = os.getenv("DATABASE_URL")
                if not database_url:
                    raise RuntimeError("DATABASE_URL belum dikonfigurasi.")
                _pool = ConnectionPool(
                    conninfo=database_url,
                    min_size=1,
                    max_size=5,
                    kwargs={"row_factory": dict_row},
                )
    return _pool


@contextmanager
def _connection() -> Iterator[Any]:
    with _get_pool().connection() as connection:
        with connection.transaction():
            yield connection


def _as_notification(row: dict[str, Any]) -> dict[str, Any]:
    created_at = row["created_at"]
    data = row.get("data") or {}
    if isinstance(data, str):
        data = json.loads(data)
    return {
        "id": str(row["id"]),
        "title": row["title"],
        "body": row["body"],
        "category": row["category"],
        "data": data,
        "timestamp": int(created_at.timestamp() * 1000),
        "read": row["is_read"],
        "persisted": True,
    }


async def register_connection(uid: str, websocket: Any) -> None:
    with _connections_lock:
        _connections.setdefault(uid, set()).add(websocket)


async def unregister_connection(uid: str, websocket: Any) -> None:
    with _connections_lock:
        user_connections = _connections.get(uid)
        if user_connections is None:
            return
        user_connections.discard(websocket)
        if not user_connections:
            _connections.pop(uid, None)


async def publish(uid: str, event: dict[str, Any]) -> None:
    with _connections_lock:
        connections = tuple(_connections.get(uid, ()))
    for websocket in connections:
        try:
            await websocket.send_json(event)
        except Exception:
            logger.exception("Failed to publish inbox event to an active WebSocket.")
            await unregister_connection(uid, websocket)


def create_notification(
    recipient_uid: str,
    recipient_email: str,
    title: str,
    body: str,
    category: str,
    data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    notification_id = uuid4()
    with _connection() as connection:
        row = connection.execute(
            """
            INSERT INTO in_app_notifications
                (id, recipient_uid, recipient_email, title, body, category, data)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            RETURNING id, title, body, category, data, created_at, is_read
            """,
            (
                notification_id,
                recipient_uid,
                recipient_email,
                title,
                body,
                category,
                Jsonb(data or {}),
            ),
        ).fetchone()
    if row is None:
        raise RuntimeError("PostgreSQL tidak mengembalikan notifikasi yang disimpan.")
    return _as_notification(row)


def list_notifications(recipient_uid: str, limit: int = 500) -> list[dict[str, Any]]:
    with _connection() as connection:
        rows = connection.execute(
            """
            SELECT id, title, body, category, data, created_at, is_read
            FROM in_app_notifications
            WHERE recipient_uid = %s
            ORDER BY created_at DESC
            LIMIT %s
            """,
            (recipient_uid, limit),
        ).fetchall()
    return [_as_notification(row) for row in rows]


def mark_notification_read(recipient_uid: str, notification_id: UUID) -> dict[str, Any] | None:
    with _connection() as connection:
        row = connection.execute(
            """
            UPDATE in_app_notifications
            SET is_read = TRUE
            WHERE recipient_uid = %s AND id = %s
            RETURNING id, title, body, category, data, created_at, is_read
            """,
            (recipient_uid, notification_id),
        ).fetchone()
    if row is None:
        return None
    return _as_notification(row)


def clear_notifications(recipient_uid: str) -> None:
    with _connection() as connection:
        connection.execute(
            "DELETE FROM in_app_notifications WHERE recipient_uid = %s",
            (recipient_uid,),
        )
