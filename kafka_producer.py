"""
PawWatch Kafka Producer
Publishes raw sensor batches to Kafka for stream processing.
Uses aiokafka for async production with retry logic.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

from tenacity import retry, stop_after_attempt, wait_exponential

from app.core.config import settings

logger = logging.getLogger(__name__)

_producer = None


class KafkaProducerService:
    def __init__(self) -> None:
        self._producer = None

    async def start(self) -> None:
        from aiokafka import AIOKafkaProducer
        self._producer = AIOKafkaProducer(
            bootstrap_servers=settings.KAFKA_BOOTSTRAP_SERVERS,
            value_serializer=lambda v: json.dumps(v, default=str).encode(),
            compression_type="gzip",
            enable_idempotence=True,   # exactly-once semantics
            acks="all",
            request_timeout_ms=10_000,
        )
        await self._producer.start()
        logger.info("Kafka producer started: %s", settings.KAFKA_BOOTSTRAP_SERVERS)

    async def stop(self) -> None:
        if self._producer:
            await self._producer.stop()

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=1, min=0.5, max=4))
    async def publish_sensor_batch(
        self, dog_id: str, device_serial: str, readings: list[dict]
    ) -> None:
        if not self._producer:
            logger.warning("Kafka producer not started — skipping publish")
            return

        message = {
            "dog_id": dog_id,
            "device_serial": device_serial,
            "published_at": datetime.now(timezone.utc).isoformat(),
            "readings": readings,
        }
        await self._producer.send_and_wait(
            settings.KAFKA_TOPIC_SENSOR_RAW,
            value=message,
            key=dog_id.encode(),  # partition by dog_id for ordered processing
        )


_kafka_producer: KafkaProducerService | None = None


def get_kafka_producer() -> KafkaProducerService:
    global _kafka_producer
    if _kafka_producer is None:
        _kafka_producer = KafkaProducerService()
    return _kafka_producer
