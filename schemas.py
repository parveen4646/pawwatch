"""
PawWatch Pydantic Schemas
All API request/response models. Strict validation everywhere.
"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator


# ── Shared base ───────────────────────────────────────────────────────────────

class CamelModel(BaseModel):
    model_config = ConfigDict(
        from_attributes=True,
        populate_by_name=True,
        str_strip_whitespace=True,
    )


# ── Auth ──────────────────────────────────────────────────────────────────────

class UserRegister(CamelModel):
    email: EmailStr
    password: Annotated[str, Field(min_length=8, max_length=128)]
    full_name: Annotated[str, Field(min_length=2, max_length=255)]
    phone: str | None = None

    @field_validator("password")
    @classmethod
    def password_strength(cls, v: str) -> str:
        if not any(c.isdigit() for c in v):
            raise ValueError("Password must contain at least one digit")
        if not any(c.isupper() for c in v):
            raise ValueError("Password must contain at least one uppercase letter")
        return v


class UserLogin(CamelModel):
    email: EmailStr
    password: str


class TokenResponse(CamelModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int


class UserOut(CamelModel):
    id: uuid.UUID
    email: str
    full_name: str
    phone: str | None
    is_active: bool
    is_vet: bool
    created_at: datetime


# ── Dog ───────────────────────────────────────────────────────────────────────

class DogCreate(CamelModel):
    name: Annotated[str, Field(min_length=1, max_length=100)]
    breed: str = "other"
    date_of_birth: datetime | None = None
    weight_kg: Annotated[float | None, Field(gt=0, le=150)] = None
    sex: str = "unknown"
    neutered: bool = False
    medical_notes: str | None = None


class DogUpdate(CamelModel):
    name: Annotated[str | None, Field(min_length=1, max_length=100)] = None
    weight_kg: Annotated[float | None, Field(gt=0, le=150)] = None
    medical_notes: str | None = None
    avatar_url: str | None = None
    neutered: bool | None = None


class DogOut(CamelModel):
    id: uuid.UUID
    name: str
    breed: str
    date_of_birth: datetime | None
    weight_kg: float | None
    sex: str
    neutered: bool
    avatar_url: str | None
    medical_notes: str | None
    baseline_hr_bpm: float | None
    baseline_temp_c: float | None
    created_at: datetime
    collar: CollarOut | None = None


# ── Collar ────────────────────────────────────────────────────────────────────

class CollarRegister(CamelModel):
    dog_id: uuid.UUID
    device_serial: Annotated[str, Field(min_length=8, max_length=64)]


class CollarOut(CamelModel):
    id: uuid.UUID
    device_serial: str
    firmware_version: str
    hardware_revision: str
    status: str
    battery_pct: int | None
    last_seen_at: datetime | None


# ── Sensor Ingest (from collar firmware) ─────────────────────────────────────

class SensorBatch(CamelModel):
    """Batch of sensor readings sent from the collar every N seconds."""
    device_serial: str
    device_token: str   # raw token — validated against stored hash
    firmware_version: str
    battery_pct: int
    signal_rssi: int
    readings: list[SensorReadingIn]


class SensorReadingIn(CamelModel):
    recorded_at: datetime
    sensor_type: str  # hr | temp | spo2 | accel_x/y/z | gps | audio_rms | env_humidity | env_uv
    value: float | None = None
    value2: float | None = None  # for GPS: latitude
    value3: float | None = None  # for GPS: longitude
    meta: dict[str, Any] | None = None


class SensorReadingOut(CamelModel):
    id: int
    dog_id: uuid.UUID
    recorded_at: datetime
    sensor_type: str
    value: float | None
    value2: float | None
    value3: float | None
    meta: dict | None


# ── Live Vitals (Redis-backed, pushed over WebSocket) ─────────────────────────

class LiveVitals(CamelModel):
    dog_id: uuid.UUID
    captured_at: datetime
    heart_rate_bpm: float | None = None
    spo2_pct: float | None = None
    body_temp_c: float | None = None
    activity_state: str | None = None   # walking, running, resting, sleeping
    step_count_today: int | None = None
    latitude: float | None = None
    longitude: float | None = None
    battery_pct: int | None = None
    collar_status: str | None = None


# ── Activity & Sleep ──────────────────────────────────────────────────────────

class ActivitySummaryOut(CamelModel):
    date: datetime
    total_steps: int
    total_distance_meters: float
    total_active_minutes: int
    total_calories_kcal: float
    sessions: list[ActivitySessionOut]


class ActivitySessionOut(CamelModel):
    id: uuid.UUID
    session_type: str
    started_at: datetime
    ended_at: datetime | None
    duration_seconds: int | None
    steps: int | None
    distance_meters: float | None
    calories_kcal: float | None
    avg_hr_bpm: float | None
    max_hr_bpm: float | None
    intensity_score: float | None


class SleepSummaryOut(CamelModel):
    id: uuid.UUID
    date: datetime
    total_sleep_minutes: int | None
    deep_sleep_minutes: int | None
    rem_sleep_minutes: int | None
    awakenings: int | None
    sleep_quality_score: float | None
    stages: list[dict] | None


# ── Alerts ────────────────────────────────────────────────────────────────────

class AlertOut(CamelModel):
    id: uuid.UUID
    dog_id: uuid.UUID
    generated_at: datetime
    severity: str
    category: str
    title: str
    message: str
    acknowledged: bool
    acknowledged_at: datetime | None


# ── AI Reports ────────────────────────────────────────────────────────────────

class AIReportOut(CamelModel):
    id: uuid.UUID
    dog_id: uuid.UUID
    report_type: str
    period_start: datetime
    period_end: datetime
    generated_at: datetime
    summary_markdown: str
    structured_data: dict | None


# ── Geo-fence ─────────────────────────────────────────────────────────────────

class GeoFenceCreate(CamelModel):
    name: Annotated[str, Field(min_length=1, max_length=100)]
    center_lat: Annotated[float, Field(ge=-90, le=90)]
    center_lon: Annotated[float, Field(ge=-180, le=180)]
    radius_meters: Annotated[float, Field(gt=10, le=50000)]
    alert_on_exit: bool = True
    alert_on_enter: bool = False


class GeoFenceOut(CamelModel):
    id: uuid.UUID
    name: str
    center_lat: float
    center_lon: float
    radius_meters: float
    is_active: bool
    alert_on_exit: bool
    alert_on_enter: bool


# ── AI Chat ───────────────────────────────────────────────────────────────────

class ChatMessage(CamelModel):
    role: str   # user | assistant
    content: str


class ChatRequest(CamelModel):
    dog_id: uuid.UUID
    message: str
    history: list[ChatMessage] = []


class ChatResponse(CamelModel):
    message: str
    context_used: list[str] = []  # which data points informed the response


# ── Pagination ────────────────────────────────────────────────────────────────

class PaginatedResponse(CamelModel):
    total: int
    page: int
    page_size: int
    items: list[Any]
