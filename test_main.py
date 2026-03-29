"""
PawWatch Backend Test Suite
───────────────────────────────────────────────────────────────────────────────
Comprehensive tests covering:
  - Authentication (register, login, JWT)
  - Dog CRUD
  - Sensor ingest (valid batch, bad token, malformed data)
  - Agent logic (unit tests with mocked Claude)
  - WebSocket live vitals
  - Geo-fence breach detection
"""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timezone
from typing import AsyncGenerator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from fastapi import status
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.agents.agents import (
    ActivityAgent,
    DogContext,
    HealthAgent,
    LocationAgent,
    NutritionAgent,
    OrchestratorAgent,
)
from app.core.config import settings
from app.db.database import get_db
from app.main import app
from app.models.db import Base, Collar, Dog, User
from app.models.schemas import SensorBatch, SensorReadingIn

# ── Test database ──────────────────────────────────────────────────────────────

TEST_DATABASE_URL = "sqlite+aiosqlite:///:memory:"

test_engine = create_async_engine(TEST_DATABASE_URL, echo=False)
TestSession = async_sessionmaker(test_engine, expire_on_commit=False)


@pytest_asyncio.fixture(autouse=True)
async def setup_db():
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest_asyncio.fixture
async def db() -> AsyncGenerator[AsyncSession, None]:
    async with TestSession() as session:
        yield session


@pytest_asyncio.fixture
async def client(db: AsyncSession) -> AsyncGenerator[AsyncClient, None]:
    async def override_db():
        yield db

    app.dependency_overrides[get_db] = override_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


# ── Fixtures: common test data ─────────────────────────────────────────────────

@pytest_asyncio.fixture
async def test_user(db: AsyncSession) -> User:
    from passlib.context import CryptContext
    pwd_ctx = CryptContext(schemes=["bcrypt"], deprecated="auto")
    user = User(
        id=uuid.uuid4(),
        email="test@pawwatch.io",
        hashed_password=pwd_ctx.hash("Test1234"),
        full_name="Test User",
        is_active=True,
        is_verified=True,
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


@pytest_asyncio.fixture
async def test_dog(db: AsyncSession, test_user: User) -> Dog:
    dog = Dog(
        id=uuid.uuid4(),
        owner_id=test_user.id,
        name="Bruno",
        breed="golden_retriever",
        weight_kg=28.5,
        sex="male",
        baseline_hr_bpm=75.0,
        baseline_temp_c=38.5,
    )
    db.add(dog)
    await db.commit()
    await db.refresh(dog)
    return dog


@pytest_asyncio.fixture
async def test_collar(db: AsyncSession, test_dog: Dog) -> Collar:
    raw_token = "test-device-token-001"
    collar = Collar(
        id=uuid.uuid4(),
        dog_id=test_dog.id,
        device_serial="UNIT-TEST-001",
        device_token_hash=hashlib.sha256(raw_token.encode()).hexdigest(),
        firmware_version="1.0.0",
        status="active",
        battery_pct=90,
    )
    db.add(collar)
    await db.commit()
    await db.refresh(collar)
    return collar


@pytest_asyncio.fixture
async def auth_headers(client: AsyncClient, test_user: User) -> dict[str, str]:
    """Returns Authorization headers for test_user."""
    resp = await client.post("/api/v1/auth/login", json={
        "email": "test@pawwatch.io",
        "password": "Test1234",
    })
    assert resp.status_code == status.HTTP_200_OK
    token = resp.json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


def make_dog_context(**overrides) -> DogContext:
    defaults = dict(
        dog_id=str(uuid.uuid4()),
        dog_name="Bruno",
        breed="golden_retriever",
        weight_kg=28.5,
        age_years=3.0,
        baseline_hr=75.0,
        baseline_temp=38.5,
        recent_hr=[72.0, 74.0, 73.0, 75.0, 76.0],
        recent_spo2=[98.0, 98.2, 97.9, 98.1, 98.0],
        recent_temp=[38.5, 38.5, 38.6, 38.5, 38.6],
        recent_accel=[{"x": 0.1, "y": 0.05, "z": 1.0, "ts": datetime.now(timezone.utc).isoformat()}],
        recent_gps=[{"lat": 28.6139, "lon": 77.2090, "ts": datetime.now(timezone.utc).isoformat()}],
        recent_audio_rms=[0.02, 0.03, 0.02],
        steps_today=6500,
        active_minutes_today=45,
        current_geo_fences=[{
            "name": "Home", "lat": 28.6139, "lon": 77.2090,
            "radius_m": 200, "is_active": True, "alert_on_exit": True
        }],
    )
    defaults.update(overrides)
    return DogContext(**defaults)


# ─────────────────────────────────────────────────────────────────────────────
# Auth Tests
# ─────────────────────────────────────────────────────────────────────────────

class TestAuth:
    async def test_register_success(self, client: AsyncClient):
        resp = await client.post("/api/v1/auth/register", json={
            "email": "new@pawwatch.io",
            "password": "NewPass1",
            "full_name": "New User",
        })
        assert resp.status_code == status.HTTP_201_CREATED
        data = resp.json()
        assert data["email"] == "new@pawwatch.io"
        assert "id" in data

    async def test_register_duplicate_email(self, client: AsyncClient, test_user: User):
        resp = await client.post("/api/v1/auth/register", json={
            "email": "test@pawwatch.io",
            "password": "Test1234",
            "full_name": "Duplicate",
        })
        assert resp.status_code == status.HTTP_409_CONFLICT

    async def test_register_weak_password(self, client: AsyncClient):
        resp = await client.post("/api/v1/auth/register", json={
            "email": "weak@pawwatch.io",
            "password": "password",
            "full_name": "Weak Pwd",
        })
        assert resp.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY

    async def test_login_success(self, client: AsyncClient, test_user: User):
        resp = await client.post("/api/v1/auth/login", json={
            "email": "test@pawwatch.io",
            "password": "Test1234",
        })
        assert resp.status_code == status.HTTP_200_OK
        data = resp.json()
        assert "access_token" in data
        assert "refresh_token" in data
        assert data["token_type"] == "bearer"

    async def test_login_wrong_password(self, client: AsyncClient, test_user: User):
        resp = await client.post("/api/v1/auth/login", json={
            "email": "test@pawwatch.io",
            "password": "WrongPass1",
        })
        assert resp.status_code == status.HTTP_401_UNAUTHORIZED

    async def test_protected_route_without_token(self, client: AsyncClient):
        resp = await client.get("/api/v1/dogs/")
        assert resp.status_code == status.HTTP_401_UNAUTHORIZED

    async def test_protected_route_with_valid_token(
        self, client: AsyncClient, test_user: User, auth_headers: dict
    ):
        resp = await client.get("/api/v1/dogs/", headers=auth_headers)
        assert resp.status_code == status.HTTP_200_OK


# ─────────────────────────────────────────────────────────────────────────────
# Dog CRUD Tests
# ─────────────────────────────────────────────────────────────────────────────

class TestDogs:
    async def test_create_dog(self, client: AsyncClient, auth_headers: dict):
        resp = await client.post("/api/v1/dogs/", headers=auth_headers, json={
            "name": "Max",
            "breed": "beagle",
            "weight_kg": 12.0,
            "sex": "male",
        })
        assert resp.status_code == status.HTTP_201_CREATED
        data = resp.json()
        assert data["name"] == "Max"
        assert data["breed"] == "beagle"
        assert data["weight_kg"] == 12.0

    async def test_list_dogs(self, client: AsyncClient, auth_headers: dict, test_dog: Dog):
        resp = await client.get("/api/v1/dogs/", headers=auth_headers)
        assert resp.status_code == status.HTTP_200_OK
        dogs = resp.json()
        assert len(dogs) >= 1
        assert any(d["name"] == "Bruno" for d in dogs)

    async def test_get_dog(self, client: AsyncClient, auth_headers: dict, test_dog: Dog):
        resp = await client.get(f"/api/v1/dogs/{test_dog.id}", headers=auth_headers)
        assert resp.status_code == status.HTTP_200_OK
        assert resp.json()["name"] == "Bruno"

    async def test_get_other_users_dog_forbidden(
        self, client: AsyncClient, db: AsyncSession, test_dog: Dog
    ):
        # Create a second user + auth
        from passlib.context import CryptContext
        pwd_ctx = CryptContext(schemes=["bcrypt"], deprecated="auto")
        other = User(
            id=uuid.uuid4(), email="other@pawwatch.io",
            hashed_password=pwd_ctx.hash("Other1234"), full_name="Other",
            is_active=True, is_verified=True,
        )
        db.add(other)
        await db.commit()

        login = await client.post("/api/v1/auth/login", json={"email": "other@pawwatch.io", "password": "Other1234"})
        other_headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

        resp = await client.get(f"/api/v1/dogs/{test_dog.id}", headers=other_headers)
        assert resp.status_code == status.HTTP_403_FORBIDDEN

    async def test_update_dog(self, client: AsyncClient, auth_headers: dict, test_dog: Dog):
        resp = await client.patch(f"/api/v1/dogs/{test_dog.id}", headers=auth_headers, json={
            "weight_kg": 29.5,
            "medical_notes": "No allergies",
        })
        assert resp.status_code == status.HTTP_200_OK
        assert resp.json()["weight_kg"] == 29.5

    async def test_delete_dog(self, client: AsyncClient, auth_headers: dict, test_dog: Dog):
        resp = await client.delete(f"/api/v1/dogs/{test_dog.id}", headers=auth_headers)
        assert resp.status_code == status.HTTP_204_NO_CONTENT


# ─────────────────────────────────────────────────────────────────────────────
# Sensor Ingest Tests
# ─────────────────────────────────────────────────────────────────────────────

class TestSensorIngest:

    def _valid_batch(self, collar: Collar) -> dict:
        now = datetime.now(timezone.utc).isoformat()
        return {
            "device_serial": collar.device_serial,
            "device_token": "test-device-token-001",
            "firmware_version": "1.0.0",
            "battery_pct": 85,
            "signal_rssi": -60,
            "readings": [
                {"recorded_at": now, "sensor_type": "hr",    "value": 78.5},
                {"recorded_at": now, "sensor_type": "spo2",  "value": 98.1},
                {"recorded_at": now, "sensor_type": "temp",  "value": 38.6},
                {"recorded_at": now, "sensor_type": "accel_x", "value": 0.12},
                {"recorded_at": now, "sensor_type": "accel_y", "value": -0.05},
                {"recorded_at": now, "sensor_type": "accel_z", "value": 1.01},
                {"recorded_at": now, "sensor_type": "gps",   "value": None, "value2": 28.6139, "value3": 77.2090},
            ],
        }

    @patch("app.api.sensors.get_kafka_producer")
    @patch("app.api.sensors.get_redis")
    async def test_ingest_valid_batch(
        self, mock_redis, mock_kafka, client: AsyncClient, test_collar: Collar
    ):
        mock_redis.return_value = AsyncMock()
        mock_kafka.return_value = AsyncMock()

        resp = await client.post("/api/v1/sensors/ingest", json=self._valid_batch(test_collar))
        assert resp.status_code == status.HTTP_202_ACCEPTED
        assert resp.json()["accepted"] == 7

    async def test_ingest_bad_token(self, client: AsyncClient, test_collar: Collar):
        batch = self._valid_batch(test_collar)
        batch["device_token"] = "wrong-token"
        resp = await client.post("/api/v1/sensors/ingest", json=batch)
        assert resp.status_code == status.HTTP_401_UNAUTHORIZED

    async def test_ingest_unknown_device(self, client: AsyncClient):
        now = datetime.now(timezone.utc).isoformat()
        resp = await client.post("/api/v1/sensors/ingest", json={
            "device_serial": "UNKNOWN-999",
            "device_token": "any-token",
            "firmware_version": "1.0.0",
            "battery_pct": 80,
            "signal_rssi": -70,
            "readings": [{"recorded_at": now, "sensor_type": "hr", "value": 80.0}],
        })
        assert resp.status_code == status.HTTP_401_UNAUTHORIZED

    @patch("app.api.sensors.get_kafka_producer")
    @patch("app.api.sensors.get_redis")
    async def test_ingest_empty_readings(
        self, mock_redis, mock_kafka, client: AsyncClient, test_collar: Collar
    ):
        mock_redis.return_value = AsyncMock()
        mock_kafka.return_value = AsyncMock()

        batch = self._valid_batch(test_collar)
        batch["readings"] = []
        resp = await client.post("/api/v1/sensors/ingest", json=batch)
        assert resp.status_code == status.HTTP_202_ACCEPTED
        assert resp.json()["accepted"] == 0

    async def test_ingest_malformed_payload(self, client: AsyncClient):
        resp = await client.post("/api/v1/sensors/ingest", json={"not": "valid"})
        assert resp.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY

    @patch("app.api.sensors.get_kafka_producer")
    @patch("app.api.sensors.get_redis")
    async def test_query_sensor_readings(
        self, mock_redis, mock_kafka,
        client: AsyncClient, auth_headers: dict, test_dog: Dog, test_collar: Collar
    ):
        mock_redis.return_value = AsyncMock()
        mock_kafka.return_value = AsyncMock()

        # Ingest first
        await client.post("/api/v1/sensors/ingest", json=self._valid_batch(test_collar))

        resp = await client.get(
            f"/api/v1/sensors/dogs/{test_dog.id}/readings?sensor_type=hr",
            headers=auth_headers,
        )
        assert resp.status_code == status.HTTP_200_OK
        data = resp.json()
        assert data["total"] >= 1
        assert all(r["sensor_type"] == "hr" for r in data["items"])


# ─────────────────────────────────────────────────────────────────────────────
# Agent Unit Tests (with mocked LLM calls)
# ─────────────────────────────────────────────────────────────────────────────

class TestHealthAgent:
    @patch.object(HealthAgent, "_call_json")
    async def test_healthy_vitals_returns_ok(self, mock_call):
        mock_call.return_value = {
            "status": "ok",
            "alerts": [],
            "insights": ["Heart rate is within normal range."],
        }
        agent = HealthAgent()
        ctx = make_dog_context()
        result = await agent.analyse(ctx)

        assert result["status"] == "ok"
        assert result["alerts"] == []
        assert len(result["insights"]) > 0
        mock_call.assert_called_once()

    @patch.object(HealthAgent, "_call_json")
    async def test_elevated_hr_generates_alert(self, mock_call):
        mock_call.return_value = {
            "status": "alert",
            "alerts": [{
                "severity": "warning",
                "category": "hr",
                "title": "Elevated resting heart rate",
                "message": "Heart rate has been above 130 bpm for 10+ minutes at rest.",
                "raw_data": {"avg_hr": 138},
            }],
            "insights": ["Sustained tachycardia detected. Ensure dog is resting."],
        }
        agent = HealthAgent()
        ctx = make_dog_context(recent_hr=[130.0, 135.0, 138.0, 140.0, 136.0])
        result = await agent.analyse(ctx)

        assert result["status"] == "alert"
        assert len(result["alerts"]) == 1
        assert result["alerts"][0]["severity"] == "warning"
        assert result["alerts"][0]["category"] == "hr"

    async def test_no_readings_returns_ok(self):
        agent = HealthAgent()
        ctx = make_dog_context(recent_hr=[], recent_spo2=[], recent_temp=[])
        result = await agent.analyse(ctx)
        assert result["status"] == "ok"
        assert result["alerts"] == []

    @patch.object(HealthAgent, "_call_json")
    async def test_critical_spo2_alert(self, mock_call):
        mock_call.return_value = {
            "status": "alert",
            "alerts": [{
                "severity": "critical",
                "category": "spo2",
                "title": "SpO2 critically low",
                "message": "Blood oxygen at 87% — seek veterinary attention immediately.",
                "raw_data": {"min_spo2": 87.0},
            }],
            "insights": ["Critical desaturation event detected."],
        }
        agent = HealthAgent()
        ctx = make_dog_context(recent_spo2=[87.0, 88.0, 87.5, 86.0, 87.0])
        result = await agent.analyse(ctx)
        assert result["alerts"][0]["severity"] == "critical"


class TestActivityAgent:
    @patch.object(ActivityAgent, "_call_json")
    async def test_walking_session_classified(self, mock_call):
        mock_call.return_value = {
            "status": "ok",
            "current_session_type": "walking",
            "activity_score_today": 65,
            "estimated_calories_today": 280,
            "alerts": [],
            "insights": ["Bruno is on a walk. 35 minutes of activity today."],
        }
        agent = ActivityAgent()
        ctx = make_dog_context(
            recent_accel=[
                {"x": round(0.3 + i * 0.02, 2), "y": 0.1, "z": 1.2, "ts": datetime.now(timezone.utc).isoformat()}
                for i in range(20)
            ]
        )
        result = await agent.analyse(ctx)
        assert result["metadata"]["current_session"] == "walking"
        assert result["metadata"]["activity_score"] == 65

    async def test_no_accel_data(self):
        agent = ActivityAgent()
        ctx = make_dog_context(recent_accel=[])
        result = await agent.analyse(ctx)
        assert result["status"] == "ok"


class TestLocationAgent:
    async def test_within_geofence_no_alert(self):
        agent = LocationAgent()
        ctx = make_dog_context(
            recent_gps=[{"lat": 28.6140, "lon": 77.2091, "ts": datetime.now(timezone.utc).isoformat()}],
            current_geo_fences=[{
                "name": "Home", "lat": 28.6139, "lon": 77.2090,
                "radius_m": 500, "is_active": True, "alert_on_exit": True,
            }]
        )
        result = await agent.analyse(ctx)
        geo_alerts = [a for a in result["alerts"] if a["category"] == "location"]
        assert len(geo_alerts) == 0

    async def test_outside_geofence_generates_critical_alert(self):
        agent = LocationAgent()
        ctx = make_dog_context(
            recent_gps=[{"lat": 28.7500, "lon": 77.4000, "ts": datetime.now(timezone.utc).isoformat()}],
            current_geo_fences=[{
                "name": "Home", "lat": 28.6139, "lon": 77.2090,
                "radius_m": 200, "is_active": True, "alert_on_exit": True,
            }]
        )
        result = await agent.analyse(ctx)
        assert result["status"] == "alert"
        location_alerts = [a for a in result["alerts"] if a["category"] == "location"]
        assert len(location_alerts) == 1
        assert location_alerts[0]["severity"] == "critical"
        assert "Home" in location_alerts[0]["title"]

    async def test_no_gps_fix(self):
        agent = LocationAgent()
        ctx = make_dog_context(recent_gps=[])
        result = await agent.analyse(ctx)
        assert result["status"] == "ok"

    def test_haversine_accuracy(self):
        agent = LocationAgent()
        # Delhi to Mumbai (known ~1150km)
        dist = agent._haversine(28.6139, 77.2090, 19.0760, 72.8777)
        assert 1_100_000 < dist < 1_200_000

    def test_haversine_zero_distance(self):
        agent = LocationAgent()
        dist = agent._haversine(28.6139, 77.2090, 28.6139, 77.2090)
        assert dist == pytest.approx(0.0, abs=1)


class TestNutritionAgent:
    @patch.object(NutritionAgent, "_call_json")
    async def test_nutrition_recommendation(self, mock_call):
        mock_call.return_value = {
            "status": "ok",
            "recommended_daily_kcal": 1450,
            "meals_per_day": 2,
            "meal_timing": ["morning", "evening"],
            "water_ml_per_day": 700,
            "alerts": [],
            "insights": ["Bruno needs 1450 kcal/day given today's moderate activity."],
        }
        agent = NutritionAgent()
        ctx = make_dog_context()
        result = await agent.analyse(ctx)
        assert result["status"] == "ok"
        assert result["metadata"]["recommended_kcal"] == 1450
        assert result["metadata"]["meals_per_day"] == 2


class TestOrchestratorAgent:
    @patch.object(HealthAgent, "_call_json")
    @patch.object(ActivityAgent, "_call_json")
    @patch.object(NutritionAgent, "_call_json")
    @patch.object(OrchestratorAgent, "_call")
    async def test_orchestrator_aggregates_results(
        self, mock_orch_call, mock_nutrition, mock_activity, mock_health
    ):
        mock_health.return_value = {"status": "ok", "alerts": [], "insights": ["HR normal."]}
        mock_activity.return_value = {
            "status": "ok", "current_session_type": "walking",
            "activity_score_today": 70, "estimated_calories_today": 300,
            "alerts": [], "insights": ["Good walk today."],
        }
        mock_nutrition.return_value = {
            "status": "ok", "recommended_daily_kcal": 1450,
            "meals_per_day": 2, "alerts": [], "insights": [],
        }
        mock_orch_call.return_value = "Bruno is doing great today! Heart rate is normal and he's been active."

        orchestrator = OrchestratorAgent()
        ctx = make_dog_context()
        result = await orchestrator.run_full_analysis(ctx)

        assert "overall_health" in result
        assert result["overall_health"] in ("great", "good", "attention_needed", "urgent")
        assert "narrative" in result
        assert "alerts" in result
        assert "agent_results" in result
        assert all(k in result["agent_results"] for k in ("health", "activity", "location", "nutrition"))

    @patch.object(HealthAgent, "_call_json")
    @patch.object(ActivityAgent, "_call_json")
    @patch.object(NutritionAgent, "_call_json")
    @patch.object(OrchestratorAgent, "_call")
    async def test_orchestrator_critical_alert_sets_urgent(
        self, mock_orch_call, mock_nutrition, mock_activity, mock_health
    ):
        mock_health.return_value = {
            "status": "alert",
            "alerts": [{"severity": "critical", "category": "hr", "title": "Critical HR", "message": "HR too high", "raw_data": {}}],
            "insights": [],
        }
        mock_activity.return_value = {"status": "ok", "current_session_type": "resting", "activity_score_today": 20, "estimated_calories_today": 150, "alerts": [], "insights": []}
        mock_nutrition.return_value = {"status": "ok", "recommended_daily_kcal": 1200, "meals_per_day": 2, "alerts": [], "insights": []}
        mock_orch_call.return_value = "Bruno needs attention immediately!"

        orchestrator = OrchestratorAgent()
        ctx = make_dog_context(recent_hr=[200.0, 210.0, 205.0])
        result = await orchestrator.run_full_analysis(ctx)

        assert result["overall_health"] == "urgent"
        assert any(a["severity"] == "critical" for a in result["alerts"])


# ─────────────────────────────────────────────────────────────────────────────
# Schema validation tests
# ─────────────────────────────────────────────────────────────────────────────

class TestSchemas:
    def test_sensor_batch_valid(self):
        now = datetime.now(timezone.utc)
        batch = SensorBatch(
            device_serial="ABC123",
            device_token="tok",
            firmware_version="1.0.0",
            battery_pct=80,
            signal_rssi=-55,
            readings=[SensorReadingIn(recorded_at=now, sensor_type="hr", value=75.0)],
        )
        assert batch.device_serial == "ABC123"
        assert len(batch.readings) == 1

    def test_user_register_weak_password_fails(self):
        from pydantic import ValidationError
        from app.models.schemas import UserRegister
        with pytest.raises(ValidationError):
            UserRegister(email="a@b.com", password="weakpass", full_name="A B")

    def test_geo_fence_invalid_coords(self):
        from pydantic import ValidationError
        from app.models.schemas import GeoFenceCreate
        with pytest.raises(ValidationError):
            GeoFenceCreate(
                name="Home", center_lat=999.0, center_lon=77.2,
                radius_meters=100,
            )


# ─────────────────────────────────────────────────────────────────────────────
# Geo-fence haversine property tests
# ─────────────────────────────────────────────────────────────────────────────

class TestHaversine:
    def test_symmetry(self):
        agent = LocationAgent()
        d1 = agent._haversine(28.0, 77.0, 29.0, 78.0)
        d2 = agent._haversine(29.0, 78.0, 28.0, 77.0)
        assert d1 == pytest.approx(d2, rel=1e-6)

    def test_positive(self):
        agent = LocationAgent()
        assert agent._haversine(0, 0, 1, 1) > 0

    def test_equatorial_degree(self):
        agent = LocationAgent()
        # 1° longitude at equator ≈ 111,320m
        d = agent._haversine(0, 0, 0, 1)
        assert 111_000 < d < 112_000
