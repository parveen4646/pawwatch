"""Initial schema with TimescaleDB hypertables

Revision ID: 0001_initial
Create Date: 2025-01-01 00:00:00.000000
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    # ── users ──────────────────────────────────────────────────────────────
    op.create_table(
        "users",
        sa.Column("id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("email", sa.String(255), nullable=False, unique=True),
        sa.Column("hashed_password", sa.String(255), nullable=False),
        sa.Column("full_name", sa.String(255), nullable=False),
        sa.Column("phone", sa.String(20)),
        sa.Column("fcm_token", sa.String(500)),
        sa.Column("is_active", sa.Boolean, server_default="true"),
        sa.Column("is_verified", sa.Boolean, server_default="false"),
        sa.Column("is_vet", sa.Boolean, server_default="false"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("ix_users_email", "users", ["email"])

    # ── dogs ───────────────────────────────────────────────────────────────
    op.create_table(
        "dogs",
        sa.Column("id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("owner_id", UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("breed", sa.String(100), server_default="other"),
        sa.Column("date_of_birth", sa.DateTime(timezone=True)),
        sa.Column("weight_kg", sa.Float),
        sa.Column("sex", sa.String(10), server_default="unknown"),
        sa.Column("neutered", sa.Boolean, server_default="false"),
        sa.Column("avatar_url", sa.String(500)),
        sa.Column("medical_notes", sa.Text),
        sa.Column("baseline_hr_bpm", sa.Float),
        sa.Column("baseline_temp_c", sa.Float),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("ix_dogs_owner_id", "dogs", ["owner_id"])

    # ── collars ────────────────────────────────────────────────────────────
    op.create_table(
        "collars",
        sa.Column("id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("dog_id", UUID(as_uuid=True), sa.ForeignKey("dogs.id"), unique=True, nullable=False),
        sa.Column("device_serial", sa.String(64), unique=True, nullable=False),
        sa.Column("device_token_hash", sa.String(255), nullable=False),
        sa.Column("firmware_version", sa.String(20), server_default="1.0.0"),
        sa.Column("hardware_revision", sa.String(10), server_default="v1"),
        sa.Column("status", sa.String(20), server_default="offline"),
        sa.Column("battery_pct", sa.Integer),
        sa.Column("last_seen_at", sa.DateTime(timezone=True)),
        sa.Column("registered_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )

    # ── sensor_readings (will become TimescaleDB hypertable) ──────────────
    op.create_table(
        "sensor_readings",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("dog_id", UUID(as_uuid=True), sa.ForeignKey("dogs.id"), nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("sensor_type", sa.String(30), nullable=False),
        sa.Column("value", sa.Float),
        sa.Column("value2", sa.Float),
        sa.Column("value3", sa.Float),
        sa.Column("meta", JSONB),
        sa.Column("battery_pct", sa.Integer),
        sa.Column("signal_strength", sa.Integer),
    )
    op.create_index("ix_sensor_dog_time", "sensor_readings", ["dog_id", "recorded_at"])
    op.create_index("ix_sensor_type_time", "sensor_readings", ["sensor_type", "recorded_at"])

    # ── Convert to TimescaleDB hypertable (partitioned by recorded_at) ────
    op.execute("""
        SELECT create_hypertable(
            'sensor_readings',
            'recorded_at',
            chunk_time_interval => INTERVAL '1 day',
            if_not_exists => TRUE
        );
    """)

    # Enable compression on chunks older than 7 days
    op.execute("""
        ALTER TABLE sensor_readings SET (
            timescaledb.compress,
            timescaledb.compress_segmentby = 'dog_id, sensor_type'
        );
    """)
    op.execute("""
        SELECT add_compression_policy('sensor_readings', INTERVAL '7 days', if_not_exists => TRUE);
    """)

    # Retention: auto-drop data older than 1 year
    op.execute("""
        SELECT add_retention_policy('sensor_readings', INTERVAL '1 year', if_not_exists => TRUE);
    """)

    # ── activity_sessions ─────────────────────────────────────────────────
    op.create_table(
        "activity_sessions",
        sa.Column("id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("dog_id", UUID(as_uuid=True), sa.ForeignKey("dogs.id"), nullable=False),
        sa.Column("session_type", sa.String(30), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True)),
        sa.Column("duration_seconds", sa.Integer),
        sa.Column("steps", sa.Integer),
        sa.Column("distance_meters", sa.Float),
        sa.Column("calories_kcal", sa.Float),
        sa.Column("avg_hr_bpm", sa.Float),
        sa.Column("max_hr_bpm", sa.Float),
        sa.Column("intensity_score", sa.Float),
    )
    op.create_index("ix_activity_dog_id", "activity_sessions", ["dog_id"])

    # ── sleep_sessions ────────────────────────────────────────────────────
    op.create_table(
        "sleep_sessions",
        sa.Column("id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("dog_id", UUID(as_uuid=True), sa.ForeignKey("dogs.id"), nullable=False),
        sa.Column("date", sa.DateTime(timezone=True), nullable=False),
        sa.Column("total_sleep_minutes", sa.Integer),
        sa.Column("deep_sleep_minutes", sa.Integer),
        sa.Column("rem_sleep_minutes", sa.Integer),
        sa.Column("awakenings", sa.Integer),
        sa.Column("sleep_quality_score", sa.Float),
        sa.Column("stages", JSONB),
    )

    # ── health_alerts ─────────────────────────────────────────────────────
    op.create_table(
        "health_alerts",
        sa.Column("id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("dog_id", UUID(as_uuid=True), sa.ForeignKey("dogs.id"), nullable=False),
        sa.Column("generated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("severity", sa.String(10), nullable=False),
        sa.Column("category", sa.String(30), nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("message", sa.Text, nullable=False),
        sa.Column("raw_data", JSONB),
        sa.Column("acknowledged", sa.Boolean, server_default="false"),
        sa.Column("acknowledged_at", sa.DateTime(timezone=True)),
        sa.Column("push_sent", sa.Boolean, server_default="false"),
    )
    op.create_index("ix_alerts_dog_id", "health_alerts", ["dog_id"])

    # ── ai_reports ────────────────────────────────────────────────────────
    op.create_table(
        "ai_reports",
        sa.Column("id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("dog_id", UUID(as_uuid=True), sa.ForeignKey("dogs.id"), nullable=False),
        sa.Column("report_type", sa.String(20), nullable=False),
        sa.Column("period_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("period_end", sa.DateTime(timezone=True), nullable=False),
        sa.Column("generated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("summary_markdown", sa.Text, nullable=False),
        sa.Column("structured_data", JSONB),
        sa.Column("model_version", sa.String(50)),
    )

    # ── geo_fences ────────────────────────────────────────────────────────
    op.create_table(
        "geo_fences",
        sa.Column("id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("dog_id", UUID(as_uuid=True), sa.ForeignKey("dogs.id"), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("center_lat", sa.Float, nullable=False),
        sa.Column("center_lon", sa.Float, nullable=False),
        sa.Column("radius_meters", sa.Float, nullable=False),
        sa.Column("is_active", sa.Boolean, server_default="true"),
        sa.Column("alert_on_exit", sa.Boolean, server_default="true"),
        sa.Column("alert_on_enter", sa.Boolean, server_default="false"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )

    # ── vet_access ────────────────────────────────────────────────────────
    op.create_table(
        "vet_access",
        sa.Column("id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("vet_id", UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("dog_id", UUID(as_uuid=True), sa.ForeignKey("dogs.id"), nullable=False),
        sa.Column("granted_by", UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("granted_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("expires_at", sa.DateTime(timezone=True)),
        sa.Column("notes", sa.Text),
        sa.UniqueConstraint("vet_id", "dog_id"),
    )


def downgrade() -> None:
    tables = [
        "vet_access", "geo_fences", "ai_reports",
        "health_alerts", "sleep_sessions", "activity_sessions",
        "sensor_readings", "collars", "dogs", "users",
    ]
    for t in tables:
        op.drop_table(t)
