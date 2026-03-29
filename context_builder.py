"""
PawWatch Context Builder
Assembles a DogContext snapshot from TimescaleDB + Redis for agent invocations.
Efficiently queries the last N minutes of sensor data using TimescaleDB's
time_bucket and continuous aggregates.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.agents import DogContext
from app.db.redis import get_redis
from app.models.db import ActivitySession, Dog, GeoFence, SensorReading

logger = logging.getLogger(__name__)

RECENT_WINDOW_MINUTES = 15
ACCEL_WINDOW_MINUTES = 5


async def build_dog_context(dog_id: str, db: AsyncSession) -> DogContext:
    """
    Build a complete DogContext for agent analysis.
    Pulls from:
      - PostgreSQL/TimescaleDB: recent sensor readings, activity, geo-fences
      - Redis: live vitals cache (latest values, battery, status)
    """
    # Fetch dog profile
    result = await db.execute(select(Dog).where(Dog.id == dog_id))
    dog = result.scalar_one_or_none()
    if not dog:
        raise ValueError(f"Dog not found: {dog_id}")

    cutoff = datetime.now(timezone.utc) - timedelta(minutes=RECENT_WINDOW_MINUTES)
    accel_cutoff = datetime.now(timezone.utc) - timedelta(minutes=ACCEL_WINDOW_MINUTES)

    # Fetch recent readings by type — single query, filter in Python (fast at 15min window)
    readings_result = await db.execute(
        select(SensorReading)
        .where(
            SensorReading.dog_id == dog_id,
            SensorReading.recorded_at >= cutoff,
        )
        .order_by(SensorReading.recorded_at.asc())
    )
    readings = readings_result.scalars().all()

    # Group by type
    by_type: dict[str, list[SensorReading]] = {}
    for r in readings:
        by_type.setdefault(r.sensor_type, []).append(r)

    def floats(st: str) -> list[float]:
        return [r.value for r in by_type.get(st, []) if r.value is not None]

    # Build accel dicts (only last 5 min to keep context window lean)
    accel_data = []
    ax_rows = by_type.get("accel_x", [])
    ay_dict = {r.recorded_at: r.value for r in by_type.get("accel_y", [])}
    az_dict = {r.recorded_at: r.value for r in by_type.get("accel_z", [])}
    for r in ax_rows:
        if r.recorded_at < accel_cutoff:
            continue
        if r.value is not None:
            accel_data.append({
                "x": r.value,
                "y": ay_dict.get(r.recorded_at, 0.0),
                "z": az_dict.get(r.recorded_at, 1.0),
                "ts": r.recorded_at.isoformat(),
            })

    # GPS points
    gps_data = [
        {"lat": r.value2, "lon": r.value3, "ts": r.recorded_at.isoformat()}
        for r in by_type.get("gps", [])
        if r.value2 is not None and r.value3 is not None
    ]

    # Today's step count and active minutes (from activity_sessions)
    today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    sessions_result = await db.execute(
        select(ActivitySession)
        .where(ActivitySession.dog_id == dog_id, ActivitySession.started_at >= today_start)
    )
    sessions = sessions_result.scalars().all()
    steps_today = sum(s.steps or 0 for s in sessions)
    active_minutes_today = sum((s.duration_seconds or 0) // 60 for s in sessions
                               if s.session_type not in ("rest", "sleep"))

    # Geo-fences
    fences_result = await db.execute(
        select(GeoFence).where(GeoFence.dog_id == dog_id, GeoFence.is_active == True)
    )
    geo_fences = [
        {
            "name": f.name,
            "lat": f.center_lat,
            "lon": f.center_lon,
            "radius_m": f.radius_meters,
            "is_active": f.is_active,
            "alert_on_exit": f.alert_on_exit,
            "alert_on_enter": f.alert_on_enter,
        }
        for f in fences_result.scalars().all()
    ]

    # Calculate age in years
    age_years: float | None = None
    if dog.date_of_birth:
        delta = datetime.now(timezone.utc) - dog.date_of_birth.replace(tzinfo=timezone.utc)
        age_years = round(delta.days / 365.25, 1)

    logger.debug(
        "Built context for dog %s: hr=%d readings, accel=%d, gps=%d, steps=%d",
        dog_id, len(floats("hr")), len(accel_data), len(gps_data), steps_today,
    )

    return DogContext(
        dog_id=str(dog.id),
        dog_name=dog.name,
        breed=dog.breed,
        weight_kg=dog.weight_kg,
        age_years=age_years,
        baseline_hr=dog.baseline_hr_bpm,
        baseline_temp=dog.baseline_temp_c,
        recent_hr=floats("hr"),
        recent_spo2=floats("spo2"),
        recent_temp=floats("temp"),
        recent_accel=accel_data,
        recent_gps=gps_data,
        recent_audio_rms=floats("audio_rms"),
        steps_today=steps_today,
        active_minutes_today=active_minutes_today,
        current_geo_fences=geo_fences,
    )
