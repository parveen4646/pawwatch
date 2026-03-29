"""
PawWatch Backend Configuration
Centralised settings using pydantic-settings for type-safety and env-var injection.
Supports local, staging, production environments with sensible defaults.
"""
from __future__ import annotations

import secrets
from enum import StrEnum
from functools import lru_cache
from typing import Any

from pydantic import AnyHttpUrl, Field, PostgresDsn, RedisDsn, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Environment(StrEnum):
    LOCAL = "local"
    STAGING = "staging"
    PRODUCTION = "production"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_nested_delimiter="__",
        case_sensitive=False,
        extra="ignore",
    )

    # ── Application ──────────────────────────────────────────────────────────
    APP_NAME: str = "PawWatch API"
    APP_VERSION: str = "1.0.0"
    ENVIRONMENT: Environment = Environment.LOCAL
    DEBUG: bool = False
    SECRET_KEY: str = Field(default_factory=lambda: secrets.token_urlsafe(64))

    # ── Server ────────────────────────────────────────────────────────────────
    HOST: str = "0.0.0.0"
    PORT: int = 8000
    WORKERS: int = 4
    ALLOWED_ORIGINS: list[AnyHttpUrl] = []

    # ── Database (TimescaleDB / PostgreSQL) ────────────────────────────────
    DATABASE_URL: PostgresDsn = Field(
        default="postgresql+asyncpg://pawwatch:pawwatch@localhost:5432/pawwatch"
    )
    DATABASE_POOL_SIZE: int = 20
    DATABASE_MAX_OVERFLOW: int = 10
    DATABASE_POOL_TIMEOUT: int = 30

    # ── Redis ─────────────────────────────────────────────────────────────────
    REDIS_URL: RedisDsn = Field(default="redis://localhost:6379/0")
    REDIS_LIVE_TTL_SECONDS: int = 30       # live vitals TTL
    REDIS_SESSION_TTL_SECONDS: int = 86400 # 24h

    # ── MQTT / Message broker ─────────────────────────────────────────────────
    MQTT_BROKER_HOST: str = "localhost"
    MQTT_BROKER_PORT: int = 1883
    MQTT_BROKER_TLS: bool = False
    MQTT_USERNAME: str = ""
    MQTT_PASSWORD: str = ""
    MQTT_QOS: int = 1

    # ── Kafka ─────────────────────────────────────────────────────────────────
    KAFKA_BOOTSTRAP_SERVERS: str = "localhost:9092"
    KAFKA_CONSUMER_GROUP: str = "pawwatch-backend"
    KAFKA_TOPIC_SENSOR_RAW: str = "sensor.raw"
    KAFKA_TOPIC_ALERTS: str = "alerts"
    KAFKA_TOPIC_PROCESSED: str = "sensor.processed"

    # ── Authentication ────────────────────────────────────────────────────────
    JWT_ALGORITHM: str = "HS256"
    JWT_ACCESS_TOKEN_EXPIRE_MINUTES: int = 60
    JWT_REFRESH_TOKEN_EXPIRE_DAYS: int = 30
    DEVICE_TOKEN_EXPIRE_DAYS: int = 365   # long-lived for collars

    # ── AI / Agents ───────────────────────────────────────────────────────────
    ANTHROPIC_API_KEY: str = ""
    AI_MODEL: str = "claude-sonnet-4-20250514"
    AI_MAX_TOKENS: int = 2048
    AI_AGENT_CONCURRENCY: int = 4

    # ── Sensor thresholds ─────────────────────────────────────────────────────
    HEART_RATE_MIN_BPM: int = 40
    HEART_RATE_MAX_BPM: int = 220
    TEMP_MIN_CELSIUS: float = 36.0
    TEMP_MAX_CELSIUS: float = 41.5
    SPO2_MIN_PERCENT: float = 85.0
    ACTIVITY_WINDOW_SECONDS: int = 60     # rolling window for step counting

    # ── Push notifications ─────────────────────────────────────────────────
    FCM_SERVER_KEY: str = ""
    APNS_KEY_ID: str = ""
    APNS_TEAM_ID: str = ""

    # ── Storage (S3 for firmware OTA, audio clips) ─────────────────────────
    AWS_REGION: str = "ap-south-1"
    S3_BUCKET_OTA: str = "pawwatch-ota-dev"
    S3_BUCKET_AUDIO: str = "pawwatch-audio-dev"

    # ── Observability ──────────────────────────────────────────────────────
    SENTRY_DSN: str = ""
    LOG_LEVEL: str = "INFO"
    PROMETHEUS_ENABLED: bool = True

    @field_validator("ALLOWED_ORIGINS", mode="before")
    @classmethod
    def parse_origins(cls, v: Any) -> list[str]:
        if isinstance(v, str):
            return [o.strip() for o in v.split(",") if o.strip()]
        return v

    @property
    def is_production(self) -> bool:
        return self.ENVIRONMENT == Environment.PRODUCTION

    @property
    def database_url_sync(self) -> str:
        """Synchronous URL for Alembic migrations."""
        return str(self.DATABASE_URL).replace("+asyncpg", "")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
