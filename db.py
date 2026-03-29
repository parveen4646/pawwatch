"""
PawWatch Database Models
SQLAlchemy 2.0 async ORM models.
TimescaleDB hypertable setup is handled in migrations (Alembic).
"""
from __future__ import annotations

import enum
import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy.sql import func


class Base(DeclarativeBase):
    pass


# ─────────────────────────────────────────────────────────────────────────────
# Users & Authentication
# ─────────────────────────────────────────────────────────────────────────────

class User(Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    email: Mapped[str] = mapped_column(String(255), unique=True, nullable=False, index=True)
    hashed_password: Mapped[str] = mapped_column(String(255), nullable=False)
    full_name: Mapped[str] = mapped_column(String(255), nullable=False)
    phone: Mapped[str | None] = mapped_column(String(20))
    fcm_token: Mapped[str | None] = mapped_column(String(500))  # push notifications
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    is_verified: Mapped[bool] = mapped_column(Boolean, default=False)
    is_vet: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    dogs: Mapped[list[Dog]] = relationship("Dog", back_populates="owner", cascade="all, delete-orphan")
    vet_access: Mapped[list[VetAccess]] = relationship("VetAccess", foreign_keys="VetAccess.vet_id", back_populates="vet")


class DogBreed(str, enum.Enum):
    # Common breeds – extendable
    LABRADOR = "labrador"
    GOLDEN_RETRIEVER = "golden_retriever"
    GERMAN_SHEPHERD = "german_shepherd"
    BULLDOG = "bulldog"
    POODLE = "poodle"
    BEAGLE = "beagle"
    HUSKY = "husky"
    MIXED = "mixed"
    OTHER = "other"


class Dog(Base):
    __tablename__ = "dogs"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    owner_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    breed: Mapped[str] = mapped_column(String(100), default=DogBreed.OTHER)
    date_of_birth: Mapped[datetime | None] = mapped_column(DateTime)
    weight_kg: Mapped[float | None] = mapped_column(Float)
    sex: Mapped[str] = mapped_column(String(10), default="unknown")  # male / female / unknown
    neutered: Mapped[bool] = mapped_column(Boolean, default=False)
    avatar_url: Mapped[str | None] = mapped_column(String(500))
    medical_notes: Mapped[str | None] = mapped_column(Text)
    baseline_hr_bpm: Mapped[float | None] = mapped_column(Float)  # calibrated resting HR
    baseline_temp_c: Mapped[float | None] = mapped_column(Float)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    owner: Mapped[User] = relationship("User", back_populates="dogs")
    collar: Mapped[Collar | None] = relationship("Collar", back_populates="dog", uselist=False)
    geo_fences: Mapped[list[GeoFence]] = relationship("GeoFence", back_populates="dog", cascade="all, delete-orphan")
    vet_access: Mapped[list[VetAccess]] = relationship("VetAccess", back_populates="dog")


# ─────────────────────────────────────────────────────────────────────────────
# Collar Device
# ─────────────────────────────────────────────────────────────────────────────

class CollarStatus(str, enum.Enum):
    ACTIVE = "active"
    SLEEPING = "sleeping"
    CHARGING = "charging"
    OFFLINE = "offline"
    FIRMWARE_UPDATE = "firmware_update"


class Collar(Base):
    __tablename__ = "collars"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    dog_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("dogs.id"), unique=True, nullable=False)
    device_serial: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    device_token_hash: Mapped[str] = mapped_column(String(255), nullable=False)  # hashed MQTT token
    firmware_version: Mapped[str] = mapped_column(String(20), default="1.0.0")
    hardware_revision: Mapped[str] = mapped_column(String(10), default="v1")
    status: Mapped[CollarStatus] = mapped_column(Enum(CollarStatus), default=CollarStatus.OFFLINE)
    battery_pct: Mapped[int | None] = mapped_column(Integer)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    registered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    dog: Mapped[Dog] = relationship("Dog", back_populates="collar")


# ─────────────────────────────────────────────────────────────────────────────
# Sensor Data (TimescaleDB hypertable — partitioned by time)
# ─────────────────────────────────────────────────────────────────────────────

class SensorReading(Base):
    """
    Core time-series table. In production this becomes a TimescaleDB hypertable:
        SELECT create_hypertable('sensor_readings', 'recorded_at', chunk_time_interval => INTERVAL '1 day');
    Compression policy + retention policy applied via migration.
    """
    __tablename__ = "sensor_readings"
    __table_args__ = (
        Index("ix_sensor_dog_time", "dog_id", "recorded_at"),
        Index("ix_sensor_type_time", "sensor_type", "recorded_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    dog_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("dogs.id"), nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    sensor_type: Mapped[str] = mapped_column(String(30), nullable=False)  # "hr","temp","spo2","accel","gps","audio","env"
    value: Mapped[float | None] = mapped_column(Float)            # primary scalar
    value2: Mapped[float | None] = mapped_column(Float)           # secondary (e.g. lat for GPS)
    value3: Mapped[float | None] = mapped_column(Float)           # tertiary (e.g. lon for GPS)
    meta: Mapped[dict | None] = mapped_column(JSONB)              # extra: {"axis":"x","quality":0.95}
    battery_pct: Mapped[int | None] = mapped_column(Integer)
    signal_strength: Mapped[int | None] = mapped_column(Integer)  # RSSI dBm


class ActivitySession(Base):
    """Aggregated activity session — derived from raw accelerometer data by the Activity agent."""
    __tablename__ = "activity_sessions"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    dog_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("dogs.id"), nullable=False, index=True)
    session_type: Mapped[str] = mapped_column(String(30), nullable=False)  # walk, run, play, rest, sleep
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    duration_seconds: Mapped[int | None] = mapped_column(Integer)
    steps: Mapped[int | None] = mapped_column(Integer)
    distance_meters: Mapped[float | None] = mapped_column(Float)
    calories_kcal: Mapped[float | None] = mapped_column(Float)
    avg_hr_bpm: Mapped[float | None] = mapped_column(Float)
    max_hr_bpm: Mapped[float | None] = mapped_column(Float)
    intensity_score: Mapped[float | None] = mapped_column(Float)  # 0.0 – 1.0


class SleepSession(Base):
    """Nightly sleep analysis produced by Activity agent."""
    __tablename__ = "sleep_sessions"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    dog_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("dogs.id"), nullable=False, index=True)
    date: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    total_sleep_minutes: Mapped[int | None] = mapped_column(Integer)
    deep_sleep_minutes: Mapped[int | None] = mapped_column(Integer)
    rem_sleep_minutes: Mapped[int | None] = mapped_column(Integer)
    awakenings: Mapped[int | None] = mapped_column(Integer)
    sleep_quality_score: Mapped[float | None] = mapped_column(Float)  # 0–100
    stages: Mapped[list | None] = mapped_column(JSONB)  # [{start, end, stage}]


class HealthAlert(Base):
    """Alerts generated by AI agents."""
    __tablename__ = "health_alerts"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    dog_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("dogs.id"), nullable=False, index=True)
    generated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)
    severity: Mapped[str] = mapped_column(String(10), nullable=False)   # info, warning, critical
    category: Mapped[str] = mapped_column(String(30), nullable=False)   # hr, temp, spo2, activity, location, nutrition
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    raw_data: Mapped[dict | None] = mapped_column(JSONB)
    acknowledged: Mapped[bool] = mapped_column(Boolean, default=False)
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    push_sent: Mapped[bool] = mapped_column(Boolean, default=False)


class AIReport(Base):
    """Daily / weekly AI health reports."""
    __tablename__ = "ai_reports"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    dog_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("dogs.id"), nullable=False, index=True)
    report_type: Mapped[str] = mapped_column(String(20), nullable=False)  # daily, weekly
    period_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    period_end: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    generated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    summary_markdown: Mapped[str] = mapped_column(Text, nullable=False)
    structured_data: Mapped[dict | None] = mapped_column(JSONB)
    model_version: Mapped[str | None] = mapped_column(String(50))


class GeoFence(Base):
    """Safe zones for GPS geo-fencing."""
    __tablename__ = "geo_fences"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    dog_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("dogs.id"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    center_lat: Mapped[float] = mapped_column(Float, nullable=False)
    center_lon: Mapped[float] = mapped_column(Float, nullable=False)
    radius_meters: Mapped[float] = mapped_column(Float, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    alert_on_exit: Mapped[bool] = mapped_column(Boolean, default=True)
    alert_on_enter: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    dog: Mapped[Dog] = relationship("Dog", back_populates="geo_fences")


class VetAccess(Base):
    """Grants a vet user read access to a dog's health data."""
    __tablename__ = "vet_access"
    __table_args__ = (UniqueConstraint("vet_id", "dog_id"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    vet_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False, index=True)
    dog_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("dogs.id"), nullable=False, index=True)
    granted_by: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False)
    granted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    notes: Mapped[str | None] = mapped_column(Text)

    vet: Mapped[User] = relationship("User", foreign_keys=[vet_id], back_populates="vet_access")
    dog: Mapped[Dog] = relationship("Dog", back_populates="vet_access")
