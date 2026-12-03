import logging
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect
from firebase_admin import auth

from routes.profile import get_current_uid
from services import in_app_notifications

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/notifications/inbox", tags=["In-app Notifications"])


def _storage_error(error: Exception) -> HTTPException:
    logger.error(
        "PostgreSQL inbox operation failed.",
        exc_info=(type(error), error, error.__traceback__),
    )
    return HTTPException(
        status_code=503,
        detail="Inbox notifikasi belum tersedia. Periksa koneksi PostgreSQL.",
    )


@router.get("")
def get_inbox(uid: str = Depends(get_current_uid)):
    try:
        return {"status": "success", "data": in_app_notifications.list_notifications(uid)}
    except Exception as error:
        raise _storage_error(error) from error


@router.patch("/{notification_id}/read")
async def mark_as_read(notification_id: UUID, uid: str = Depends(get_current_uid)):
    try:
        notification = in_app_notifications.mark_notification_read(uid, notification_id)
    except Exception as error:
        raise _storage_error(error) from error
    if notification is None:
        raise HTTPException(status_code=404, detail="Notifikasi tidak ditemukan.")
    await in_app_notifications.publish(
        uid,
        {"type": "updated", "data": notification},
    )
    return {"status": "success", "data": notification}


@router.delete("")
async def clear_inbox(uid: str = Depends(get_current_uid)):
    try:
        in_app_notifications.clear_notifications(uid)
    except Exception as error:
        raise _storage_error(error) from error
    await in_app_notifications.publish(uid, {"type": "cleared"})
    return {"status": "success"}


@router.websocket("/ws")
async def inbox_websocket(websocket: WebSocket):
    await websocket.accept()
    uid = ""
    try:
        message = await websocket.receive_json()
        token = message.get("token") if isinstance(message, dict) else None
        message_type = message.get("type") if isinstance(message, dict) else None
        if message_type != "auth" or not isinstance(token, str) or not token:
            await websocket.close(code=4401, reason="Autentikasi diperlukan.")
            return
        try:
            uid = auth.verify_id_token(token, clock_skew_seconds=60)["uid"]
        except Exception:
            logger.info("Rejected unauthenticated inbox WebSocket.")
            await websocket.close(code=4401, reason="Token autentikasi tidak valid.")
            return
        await in_app_notifications.register_connection(uid, websocket)
        await websocket.send_json({"type": "authenticated"})
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    except Exception:
        logger.exception("Inbox WebSocket connection failed.")
        if websocket.client_state.name == "CONNECTED":
            await websocket.close(code=1011, reason="Koneksi notifikasi gagal.")
    finally:
        if uid:
            await in_app_notifications.unregister_connection(uid, websocket)
