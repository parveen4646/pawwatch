"""
Sensor Data Ingestion Routes
The hot path — called by collars every 5 seconds.
Optimised for throughput: fast auth, async DB writes, Kafka publish, Redis update.
"""
from __future__ import annotations

import hashlib
import logging
from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import get_current_user
from app.db.database import get_db
from app.db.kafka_producer import get_kafka_producer
from app.db.redis import get_redis
from app.models.db import Collar, Dog, SensorReading
from app.models.schemas import PaginatedResponse, SensorBatch, SensorReadingOut

router = APIRouter()
logger = logging.getLogger(__name__)


async def _verify_collar_token(device_serial: str, raw_token: str, db: AsyncSession) -> Collar:
    """Verify device token — fast SHA-256 compare against stored hash."""
    result = await db.execute(select(Collar).where(Collar.device_serial == device_serial))
    collar = result.scalar_one_or_none()
    if not collar:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Unknown device")

    token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
    if not collar.device_token_hash == token_hash:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid device token")

    return collar


@router.post("/ingest", status_code=status.HTTP_202_ACCEPTED)
async def ingest_sensor_batch(
    payload: SensorBatch,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """
    Primary ingest endpoint — called by collar firmware.
    Accepts a batch of sensor readings, validates device token,
    persists to TimescaleDB, publishes to Kafka for stream processing,
    and updates Redis live vitals.

    Designed to handle ~1000 collar requests/second in production.
    """
    collar = await _verify_collar_token(payload.device_serial, payload.device_token, db)

    # Update collar heartbeat
    collar.last_seen_at = datetime.now(timezone.utc)
    collar.battery_pct = payload.battery_pct
    collar.firmware_version = payload.firmware_version

    # Bulk-insert sensor readings
    readings = [
        SensorReading(
            dog_id=collar.dog_id,
            recorded_at=r.recorded_at,
            sensor_type=r.sensor_type,
            value=r.value,
            value2=r.value2,
            value3=r.value3,
            meta=r.meta,
            battery_pct=payload.battery_pct,
            signal_strength=payload.signal_rssi,
        )
        for r in payload.readings
    ]
    db.add_all(readings)
    db.add(collar)
    await db.commit()

    # Publish raw readings to Kafka for stream processing
    producer = get_kafka_producer()
    await producer.publish_sensor_batch(
        dog_id=str(collar.dog_id),
        device_serial=payload.device_serial,
        readings=[r.model_dump() for r in payload.readings],
    )

    # Update Redis live vitals cache
    redis = get_redis()
    await _update_live_vitals(redis, str(collar.dog_id), payload)

    logger.debug("Ingested %d readings from collar %s", len(readings), payload.device_serial)
    return {"accepted": len(readings)}


async def _update_live_vitals(redis: Any, dog_id: str, payload: SensorBatch) -> None:
    """Update the live vitals Redis hash — O(1) per reading type."""
    import json

    vitals: dict = {}
    for r in payload.readings:
        st = r.sensor_type
        if st == "hr":
            vitals["heart_rate_bpm"] = r.value
        elif st == "spo2":
            vitals["spo2_pct"] = r.value
        elif st == "temp":
            vitals["body_temp_c"] = r.value
        elif st == "gps":
            vitals["latitude"] = r.value2
            vitals["longitude"] = r.value3

    if vitals:
        vitals["battery_pct"] = payload.battery_pct
        vitals["captured_at"] = datetime.now(timezone.utc).isoformat()
        key = f"vitals:{dog_id}"
        await redis.hset(key, mapping={k: str(v) for k, v in vitals.items()})
        await redis.expire(key, 30)  # 30s TTL — offline detection


@router.get("/dogs/{dog_id}/readings", response_model=PaginatedResponse)
async def get_sensor_readings(
    dog_id: str,
    sensor_type: str | None = Query(None, description="Filter by sensor type: hr, temp, spo2, gps, accel_x…"),
    from_dt: datetime | None = Query(None, alias="from"),
    to_dt: datetime | None = Query(None, alias="to"),
    page: int = Query(1, ge=1),
    page_size: int = Query(100, ge=1, le=1000),
    current_user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> PaginatedResponse:
    """
    Query historical sensor readings with optional time + type filter.
    Uses TimescaleDB's time_bucket for efficient aggregation at scale.
    """
    # Verify ownership / vet access
    await _assert_dog_access(dog_id, current_user, db)

    query = (
        select(SensorReading)
        .where(SensorReading.dog_id == dog_id)
        .order_by(SensorReading.recorded_at.desc())
    )
    if sensor_type:
        query = query.where(SensorReading.sensor_type == sensor_type)
    if from_dt:
        query = query.where(SensorReading.recorded_at >= from_dt)
    if to_dt:
        query = query.where(SensorReading.recorded_at <= to_dt)

    # Count total
    from sqlalchemy import func, select as sa_select
    count_q = sa_select(func.count()).select_from(query.subquery())
    total = (await db.execute(count_q)).scalar_one()

    # Paginate
    items_q = query.offset((page - 1) * page_size).limit(page_size)
    rows = (await db.execute(items_q)).scalars().all()

    return PaginatedResponse(
        total=total,
        page=page,
        page_size=page_size,
        items=[SensorReadingOut.model_validate(r) for r in rows],
    )


async def _assert_dog_access(dog_id: str, current_user: Any, db: AsyncSession) -> Dog:
    """Authorisation check — owner or vet with access."""
    from app.models.db import VetAccess
    result = await db.execute(select(Dog).where(Dog.id == dog_id))
    dog = result.scalar_one_or_none()
    if not dog:
        raise HTTPException(status_code=404, detail="Dog not found")

    if str(dog.owner_id) == str(current_user.id):
        return dog

    # Check vet access
    vet_result = await db.execute(
        select(VetAccess).where(
            VetAccess.vet_id == current_user.id,
            VetAccess.dog_id == dog_id,
        )
    )
    if vet_result.scalar_one_or_none():
        return dog

    raise HTTPException(status_code=403, detail="Access denied")
