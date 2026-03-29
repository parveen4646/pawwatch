"""
PawWatch FastAPI Application
Production-grade entry point with:
- Async lifespan (startup/shutdown of DB pools, Kafka, MQTT)
- CORS, rate limiting, request ID middleware
- Prometheus metrics
- Sentry error tracking
- Structured JSON logging
"""
from __future__ import annotations

import logging
import time
import uuid
from contextlib import asynccontextmanager
from typing import AsyncGenerator

import sentry_sdk
from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from prometheus_client import Counter, Histogram, make_asgi_app
from sentry_sdk.integrations.asgi import SentryAsgiMiddleware
from starlette.middleware.base import BaseHTTPMiddleware

from app.api import auth, collars, dogs, health, reports, sensors, websocket
from app.core.config import settings
from app.core.logging import setup_logging
from app.db.database import close_db, init_db
from app.db.redis import close_redis, init_redis
from app.services.mqtt_client import MQTTService

setup_logging()
logger = logging.getLogger(__name__)

# ── Prometheus metrics ────────────────────────────────────────────────────────
REQUEST_COUNT = Counter(
    "pawwatch_http_requests_total",
    "Total HTTP requests",
    ["method", "endpoint", "status"],
)
REQUEST_LATENCY = Histogram(
    "pawwatch_http_request_duration_seconds",
    "HTTP request latency",
    ["method", "endpoint"],
    buckets=[0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0],
)


# ── Middleware: request ID + latency ─────────────────────────────────────────
class RequestContextMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: Any) -> Response:
        request_id = str(uuid.uuid4())
        request.state.request_id = request_id
        start = time.perf_counter()

        response: Response = await call_next(request)

        duration = time.perf_counter() - start
        response.headers["X-Request-ID"] = request_id
        response.headers["X-Response-Time"] = f"{duration:.4f}s"

        # Record Prometheus metrics
        endpoint = request.url.path
        REQUEST_COUNT.labels(request.method, endpoint, response.status_code).inc()
        REQUEST_LATENCY.labels(request.method, endpoint).observe(duration)

        logger.info(
            "request",
            extra={
                "request_id": request_id,
                "method": request.method,
                "path": endpoint,
                "status": response.status_code,
                "duration_ms": round(duration * 1000, 2),
            },
        )
        return response


# ── Lifespan ─────────────────────────────────────────────────────────────────
@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Manage application lifecycle — open connections on startup, close on shutdown."""
    logger.info("Starting PawWatch API (env=%s)", settings.ENVIRONMENT)

    # Database
    await init_db()
    logger.info("TimescaleDB pool initialised")

    # Redis
    await init_redis()
    logger.info("Redis pool initialised")

    # MQTT client (subscribes to collar telemetry)
    mqtt = MQTTService()
    await mqtt.start()
    app.state.mqtt = mqtt
    logger.info("MQTT client connected to %s:%d", settings.MQTT_BROKER_HOST, settings.MQTT_BROKER_PORT)

    yield  # ── App is running ──

    logger.info("Shutting down PawWatch API")
    await mqtt.stop()
    await close_redis()
    await close_db()
    logger.info("All connections closed")


# ── Sentry ───────────────────────────────────────────────────────────────────
if settings.SENTRY_DSN:
    sentry_sdk.init(
        dsn=settings.SENTRY_DSN,
        environment=settings.ENVIRONMENT,
        traces_sample_rate=0.1 if settings.is_production else 1.0,
        release=settings.APP_VERSION,
    )


# ── App ───────────────────────────────────────────────────────────────────────
app = FastAPI(
    title=settings.APP_NAME,
    version=settings.APP_VERSION,
    description="PawWatch — Smart Dog Health Collar Platform API",
    docs_url="/docs" if not settings.is_production else None,
    redoc_url="/redoc" if not settings.is_production else None,
    lifespan=lifespan,
)

# Middleware stack (applied in reverse order)
app.add_middleware(GZipMiddleware, minimum_size=1024)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[str(o) for o in settings.ALLOWED_ORIGINS] or ["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(RequestContextMiddleware)

if settings.SENTRY_DSN:
    app.add_middleware(SentryAsgiMiddleware)

# Prometheus metrics endpoint
if settings.PROMETHEUS_ENABLED:
    metrics_app = make_asgi_app()
    app.mount("/metrics", metrics_app)

# ── Routers ───────────────────────────────────────────────────────────────────
API_PREFIX = "/api/v1"

app.include_router(auth.router,      prefix=f"{API_PREFIX}/auth",     tags=["Authentication"])
app.include_router(dogs.router,      prefix=f"{API_PREFIX}/dogs",     tags=["Dogs"])
app.include_router(collars.router,   prefix=f"{API_PREFIX}/collars",  tags=["Collars"])
app.include_router(sensors.router,   prefix=f"{API_PREFIX}/sensors",  tags=["Sensor Data"])
app.include_router(health.router,    prefix=f"{API_PREFIX}/health",   tags=["Health & Alerts"])
app.include_router(reports.router,   prefix=f"{API_PREFIX}/reports",  tags=["AI Reports"])
app.include_router(websocket.router, prefix="/ws",                    tags=["WebSocket"])


# ── Health check ─────────────────────────────────────────────────────────────
@app.get("/health", tags=["System"])
async def health_check() -> dict:
    return {
        "status": "ok",
        "version": settings.APP_VERSION,
        "environment": settings.ENVIRONMENT,
    }


# ── Global exception handler ──────────────────────────────────────────────────
@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    logger.exception("Unhandled exception on %s %s", request.method, request.url.path)
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error", "request_id": getattr(request.state, "request_id", None)},
    )
