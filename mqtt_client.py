"""
PawWatch MQTT Service
Subscribes to collar telemetry topics and routes payloads through
the sensor ingest pipeline — bridging the IoT protocol to the REST/Kafka layer.

Topic structure:
  collar/telemetry/{device_serial}   — sensor batch (published by collar)
  collar/cmd/{device_serial}         — commands (published by backend)
  collar/status/{device_serial}      — last-will + status updates
"""
from __future__ import annotations

import json
import logging

import aiomqtt

from app.core.config import settings

logger = logging.getLogger(__name__)


class MQTTService:
    def __init__(self) -> None:
        self._client: aiomqtt.Client | None = None
        self._task = None

    async def start(self) -> None:
        import asyncio
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _run(self) -> None:
        import asyncio

        while True:
            try:
                async with aiomqtt.Client(
                    hostname=settings.MQTT_BROKER_HOST,
                    port=settings.MQTT_BROKER_PORT,
                    username=settings.MQTT_USERNAME or None,
                    password=settings.MQTT_PASSWORD or None,
                    keepalive=30,
                ) as client:
                    self._client = client
                    logger.info("MQTT connected — subscribing to collar/telemetry/#")
                    await client.subscribe("collar/telemetry/#", qos=settings.MQTT_QOS)
                    await client.subscribe("collar/status/#",    qos=0)

                    async for message in client.messages:
                        await self._handle_message(str(message.topic), message.payload)

            except aiomqtt.MqttError as e:
                logger.warning("MQTT disconnected (%s) — reconnecting in 5s", e)
                await asyncio.sleep(5)
            except Exception as e:
                logger.exception("MQTT unexpected error: %s", e)
                await asyncio.sleep(10)

    async def _handle_message(self, topic: str, payload: bytes) -> None:
        """Route incoming MQTT message to the appropriate handler."""
        try:
            parts = topic.split("/")
            if len(parts) < 3:
                return

            category = parts[1]   # telemetry | status | cmd
            device_serial = parts[2]

            data = json.loads(payload.decode("utf-8"))

            if category == "telemetry":
                await self._ingest_telemetry(device_serial, data)
            elif category == "status":
                await self._handle_status(device_serial, data)

        except json.JSONDecodeError:
            logger.warning("MQTT: invalid JSON payload on topic %s", topic)
        except Exception as e:
            logger.exception("MQTT handler error on topic %s: %s", topic, e)

    async def _ingest_telemetry(self, device_serial: str, data: dict) -> None:
        """
        Transform collar-format MQTT payload into the REST ingest format.
        Collar sends compact JSON (shorter field names to save bandwidth).
        """
        from datetime import datetime, timezone
        import httpx

        # Collar compact format -> ingest API format
        ingest_payload = {
            "device_serial": device_serial,
            "device_token": data.get("token", ""),
            "firmware_version": data.get("fw", "unknown"),
            "battery_pct": data.get("bat", 0),
            "signal_rssi": data.get("rssi", -100),
            "readings": [
                {
                    "recorded_at": datetime.now(timezone.utc).isoformat(),
                    "sensor_type": r.get("t", r.get("sensor_type", "")),
                    "value":  r.get("v",  r.get("value")),
                    "value2": r.get("v2", r.get("value2")),
                    "value3": r.get("v3", r.get("value3")),
                    "meta":   r.get("meta"),
                }
                for r in data.get("readings", [])
            ],
        }

        # Post to our own ingest API — keeps auth + validation in one place
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.post(
                f"http://localhost:{settings.PORT}/api/v1/sensors/ingest",
                json=ingest_payload,
            )
            if resp.status_code != 202:
                logger.warning(
                    "MQTT ingest failed for %s: HTTP %d — %s",
                    device_serial, resp.status_code, resp.text[:200],
                )

    async def _handle_status(self, device_serial: str, data: dict) -> None:
        """Handle collar status updates (online/offline/charging)."""
        status = data.get("status", "offline")
        battery = data.get("bat")
        logger.info("Collar %s status: %s (bat=%s%%)", device_serial, status, battery)
        # TODO: update collar.status in DB + push WebSocket notification

    async def publish_command(self, device_serial: str, command: dict) -> None:
        """Send a command to a specific collar (OTA trigger, beep, LED)."""
        if not self._client:
            logger.warning("MQTT not connected — cannot publish command")
            return
        topic = f"collar/cmd/{device_serial}"
        await self._client.publish(
            topic,
            payload=json.dumps(command).encode(),
            qos=1,
        )
        logger.info("Published command to %s: %s", topic, command)
