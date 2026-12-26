"""後台 WebSocket 連線與新照片通知。"""

import asyncio
import logging
from typing import Any, Dict, List, Optional

from fastapi import WebSocket

from app import auth, config
from app.photo_events import PhotoAnnouncer

logger = logging.getLogger(__name__)


class ConnectionManager:
    def __init__(self):
        self.active_connections: set[WebSocket] = set()
        self._connection_users: Dict[WebSocket, str] = {}
        self._connection_sessions: Dict[WebSocket, str] = {}

    async def connect(self, websocket: WebSocket, username: str, session_token: str) -> None:
        await websocket.accept()
        self.active_connections.add(websocket)
        self._connection_users[websocket] = username
        self._connection_sessions[websocket] = session_token
        logger.info(f"🔗 新 WebSocket 連接 (總連接數: {len(self.active_connections)})")

    def disconnect(self, websocket: WebSocket) -> None:
        self.active_connections.discard(websocket)
        self._connection_users.pop(websocket, None)
        self._connection_sessions.pop(websocket, None)
        logger.info(f"🔌 WebSocket 斷線 (剩餘: {len(self.active_connections)})")

    async def disconnect_user(self, username: str) -> None:
        await self._close_connections([
            connection for connection, connected_user in self._connection_users.items()
            if connected_user == username
        ])

    async def disconnect_session(self, session_token: str) -> None:
        await self._close_connections([
            connection for connection, token in self._connection_sessions.items()
            if token == session_token
        ])

    async def _close_connections(self, connections: List[WebSocket], code: int = 1008) -> None:
        for connection in connections:
            self.disconnect(connection)
            try:
                await connection.close(code=code)
            except Exception as exc:
                logger.debug("WebSocket close failed during session revocation: %s", exc)

    async def disconnect_revoked(self) -> None:
        """關閉登入已失效的連線；伺服器指令改過帳號時，閒置中的連線靠這裡才會關閉。"""
        await self._close_connections([
            connection for connection, token in list(self._connection_sessions.items())
            if not auth.signed_in_user(token)
        ])

    async def disconnect_all(self) -> None:
        # 1012 Service Restart：前端會稍後重連，不視為登出
        await self._close_connections(list(self.active_connections), code=config.WS_CLOSE_SERVICE_RESTART)

    async def broadcast(self, message: Dict[str, Any]) -> None:
        connections = list(self.active_connections)

        async def _send(conn: WebSocket) -> Optional[WebSocket]:
            if not auth.signed_in_user(self._connection_sessions.get(conn)):
                await self._close_connections([conn])
                return None
            try:
                await asyncio.wait_for(conn.send_json(message), timeout=config.WS_SEND_TIMEOUT)
                return None
            except Exception as e:
                logger.error(f"⚠️ 廣播失敗: {e}")
                return conn

        results = await asyncio.gather(*(_send(c) for c in connections))
        for connection in results:
            if connection is not None:
                self.disconnect(connection)


manager = ConnectionManager()
photo_announcer = PhotoAnnouncer(manager.broadcast)


async def announce_deleted(count: int) -> None:
    """照片被刪除：其他開著的後台頁面重新載入照片列表。"""
    if count:
        await manager.broadcast({"type": config.WS_MESSAGE_TYPE_PHOTOS_DELETED, "count": count})
