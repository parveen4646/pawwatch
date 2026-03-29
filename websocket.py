"""
PawWatch WebSocket — Live Vitals Streaming
Streams real-time collar data to connected app clients.

Architecture:
  Collar → MQTT → Kafka → Redis → WebSocket → App

WebSocket connection is per-dog. Auth via query-param JWT.
Server pushes updates whenever Redis key changes (poll every 2s for local dev;
in prod use Redis Pub/Sub for zero-latency fan-out).
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Query, WebSocket, WebSocketDisconnect
from jose import JWTError, jwt

from app.core.config import settings
from app.db.redis import get_redis

router = APIRouter()
logger = logging.getLogger(__name__)

# ── Connection Manager ────────────────────────────────────────────────────────

class ConnectionManager:
    """Manages active WebSocket connections per dog_id."""

    def __init__(self) -> None:
        # dog_id -> list of active connections
        self._connections: dict[str, list[WebSocket]] = {}

    async def connect(self, dog_id: str, ws: WebSocket) -> None:
        await ws.accept()
        self._connections.setdefault(dog_id, []).append(ws)
        logger.info("WS connected for dog %s (total=%d)", dog_id, len(self._connections[dog_id]))

    def disconnect(self, dog_id: str, ws: WebSocket) -> None:
        conns = self._connections.get(dog_id, [])
        if ws in conns:
            conns.remove(ws)
        if not conns:
            self._connections.pop(dog_id, None)
        logger.info("WS disconnected for dog %s", dog_id)

    async def broadcast(self, dog_id: str, data: dict) -> None:
        """Send data to all clients watching this dog."""
        dead: list[WebSocket] = []
        for ws in self._connections.get(dog_id, []):
            try:
                await ws.send_json(data)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.disconnect(dog_id, ws)

    @property
    def active_dog_ids(self) -> set[str]:
        return set(self._connections.keys())


manager = ConnectionManager()


# ── Auth helper ───────────────────────────────────────────────────────────────

def _extract_user_id(token: str) -> str | None:
    try:
        payload = jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.JWT_ALGORITHM])
        return payload.get("sub")
    except JWTError:
        return None


# ── WebSocket endpoint ────────────────────────────────────────────────────────

@router.websocket("/live/{dog_id}")
async def live_vitals(
    websocket: WebSocket,
    dog_id: str,
    token: str = Query(..., description="JWT access token"),
) -> None:
    """
    WebSocket stream for live collar vitals.

    Client connects → server polls Redis every 2s → pushes JSON vitals frame.

    Frame schema:
    {
      "type": "vitals",
      "dog_id": "...",
      "captured_at": "ISO8601",
      "heart_rate_bpm": 72.0,
      "spo2_pct": 98.2,
      "body_temp_c": 38.6,
      "latitude": 28.6139,
      "longitude": 77.2090,
      "battery_pct": 85,
      "collar_status": "active"
    }
    """
    user_id = _extract_user_id(token)
    if not user_id:
        await websocket.close(code=4001, reason="Unauthorised")
        return

    # TODO: verify user owns dog or has vet access (DB check)
    # For local dev we trust the token

    await manager.connect(dog_id, websocket)
    redis = get_redis()
    last_hash: str | None = None

    try:
        while True:
            # Pull latest vitals from Redis
            raw = await redis.hgetall(f"vitals:{dog_id}")

            if raw:
                # Build frame
                frame = {
                    "type": "vitals",
                    "dog_id": dog_id,
                    "captured_at": raw.get("captured_at", datetime.now(timezone.utc).isoformat()),
                    "heart_rate_bpm": _float(raw.get("heart_rate_bpm")),
                    "spo2_pct": _float(raw.get("spo2_pct")),
                    "body_temp_c": _float(raw.get("body_temp_c")),
                    "latitude": _float(raw.get("latitude")),
                    "longitude": _float(raw.get("longitude")),
                    "battery_pct": _int(raw.get("battery_pct")),
                    "collar_status": "active",
                }

                # Only push if data changed (avoid redundant frames)
                frame_hash = json.dumps(frame, sort_keys=True)
                if frame_hash != last_hash:
                    await websocket.send_json(frame)
                    last_hash = frame_hash
            else:
                # No data — send offline status
                await websocket.send_json({
                    "type": "status",
                    "dog_id": dog_id,
                    "collar_status": "offline",
                    "captured_at": datetime.now(timezone.utc).isoformat(),
                })

            # Check for incoming client messages (heartbeat/pings)
            try:
                msg = await asyncio.wait_for(websocket.receive_json(), timeout=0.1)
                if msg.get("type") == "ping":
                    await websocket.send_json({"type": "pong"})
            except asyncio.TimeoutError:
                pass

            await asyncio.sleep(2)  # 2s poll interval

    except WebSocketDisconnect:
        logger.info("WS client disconnected for dog %s", dog_id)
    except Exception as e:
        logger.warning("WS error for dog %s: %s", dog_id, e)
    finally:
        manager.disconnect(dog_id, websocket)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _float(v: str | None) -> float | None:
    try:
        return float(v) if v else None
    except (ValueError, TypeError):
        return None


def _int(v: str | None) -> int | None:
    try:
        return int(float(v)) if v else None
    except (ValueError, TypeError):
        return None
