from __future__ import annotations

from typing import TYPE_CHECKING

from starlette.status import WS_1006_ABNORMAL_CLOSURE
from starlette.websockets import WebSocketDisconnect, WebSocketState

if TYPE_CHECKING:
    from fastapi import WebSocket


class ConnectionManager:
    """Track accepted WebSocket connections for an endpoint."""

    def __init__(self) -> None:
        self.active_connections: list[WebSocket] = []

    async def connect(self, websocket: WebSocket) -> None:
        """Record a connection, accepting it first unless the application did.

        Raises:
            WebSocketDisconnect: The peer left before the connection was accepted.
        """
        if websocket.application_state != WebSocketState.CONNECTED:
            try:
                await websocket.accept()
            except OSError as error:
                # Starlette converts this error only for messages after the first.
                raise WebSocketDisconnect(WS_1006_ABNORMAL_CLOSURE) from error
        self.active_connections.append(websocket)

    def disconnect(self, websocket: WebSocket) -> None:
        """Forget a connection. Forgetting it again does nothing."""
        if websocket in self.active_connections:
            self.active_connections.remove(websocket)
