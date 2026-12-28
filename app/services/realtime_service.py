import asyncio
import contextlib
from collections import defaultdict
from datetime import UTC, datetime
from typing import Any

from fastapi import WebSocket
from fastapi.encoders import jsonable_encoder


class RealtimeConnectionManager:
    def __init__(self) -> None:
        self._connections: dict[str, set[WebSocket]] = defaultdict(set)
        #: Which sign-in opened each connection, so signing out closes it.
        self._sessions: dict[WebSocket, str] = {}
        self._loop: asyncio.AbstractEventLoop | None = None

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    async def connect(self, user_id: str, websocket: WebSocket, session_key: str | None = None) -> None:
        await websocket.accept()
        self._connections[user_id].add(websocket)
        if session_key:
            self._sessions[websocket] = session_key

    async def _close(self, user_id: str, session_key: str | None) -> None:
        for websocket in list(self._connections.get(user_id, set())):
            if session_key is not None and self._sessions.get(websocket) != session_key:
                continue
            # Off the list first: nothing more is sent, however slow the close is.
            self.disconnect(user_id, websocket)
            with contextlib.suppress(Exception):
                await websocket.close(code=4401, reason="Signed out")

    def close_session_sync(self, user_id: str, session_key: str) -> None:
        """End the connections one sign-in holds open."""
        if self._loop:
            asyncio.run_coroutine_threadsafe(self._close(user_id, session_key), self._loop)

    def close_user_sync(self, user_id: str) -> None:
        """End every connection this account holds open."""
        if self._loop:
            asyncio.run_coroutine_threadsafe(self._close(user_id, None), self._loop)

    def disconnect(self, user_id: str, websocket: WebSocket) -> None:
        self._sessions.pop(websocket, None)
        sockets = self._connections.get(user_id)
        if not sockets:
            return
        sockets.discard(websocket)
        if not sockets:
            self._connections.pop(user_id, None)

    async def publish_user_event(
        self,
        user_id: str,
        event_type: str,
        payload: Any,
    ) -> None:
        sockets = list(self._connections.get(user_id, set()))
        if not sockets:
            return

        message = {
            "type": event_type,
            "payload": jsonable_encoder(payload),
            "occurred_at": datetime.now(UTC).isoformat(),
        }

        stale_sockets: list[WebSocket] = []
        for websocket in sockets:
            try:
                await websocket.send_json(message)
            except Exception:
                stale_sockets.append(websocket)

        for websocket in stale_sockets:
            self.disconnect(user_id, websocket)

    async def publish_many_user_event(
        self,
        user_ids: list[str],
        event_type: str,
        payload: Any,
    ) -> None:
        unique_ids = list(dict.fromkeys(user_ids))
        for user_id in unique_ids:
            await self.publish_user_event(user_id, event_type, payload)

    async def broadcast_event(self, event_type: str, payload: Any) -> None:
        user_ids = list(self._connections.keys())
        if not user_ids:
            return
        await self.publish_many_user_event(user_ids, event_type, payload)

    def publish_user_event_sync(self, user_id: str, event_type: str, payload: Any) -> None:
        if not self._loop:
            return
        asyncio.run_coroutine_threadsafe(
            self.publish_user_event(user_id, event_type, payload),
            self._loop,
        )

    def publish_many_user_event_sync(
        self,
        user_ids: list[str],
        event_type: str,
        payload: Any,
    ) -> None:
        if not self._loop:
            return
        asyncio.run_coroutine_threadsafe(
            self.publish_many_user_event(user_ids, event_type, payload),
            self._loop,
        )

    def broadcast_event_sync(self, event_type: str, payload: Any) -> None:
        if not self._loop:
            return
        asyncio.run_coroutine_threadsafe(
            self.broadcast_event(event_type, payload),
            self._loop,
        )


realtime_manager = RealtimeConnectionManager()
