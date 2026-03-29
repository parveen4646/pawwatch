"""
PawWatch Health & Alerts API
Retrieve alerts, trigger agent analysis, acknowledge alerts.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import get_current_user
from app.db.database import get_db
from app.models.db import HealthAlert
from app.models.schemas import AlertOut

router = APIRouter()


@router.get("/dogs/{dog_id}/alerts", response_model=list[AlertOut])
async def get_alerts(
    dog_id: str,
    acknowledged: bool | None = Query(None),
    severity: str | None = Query(None),
    limit: int = Query(50, ge=1, le=200),
    current_user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[AlertOut]:
    q = (
        select(HealthAlert)
        .where(HealthAlert.dog_id == dog_id)
        .order_by(HealthAlert.generated_at.desc())
        .limit(limit)
    )
    if acknowledged is not None:
        q = q.where(HealthAlert.acknowledged == acknowledged)
    if severity:
        q = q.where(HealthAlert.severity == severity)

    result = await db.execute(q)
    return [AlertOut.model_validate(a) for a in result.scalars().all()]


@router.post("/dogs/{dog_id}/alerts/{alert_id}/acknowledge")
async def acknowledge_alert(
    dog_id: str,
    alert_id: str,
    current_user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    await db.execute(
        update(HealthAlert)
        .where(HealthAlert.id == alert_id, HealthAlert.dog_id == dog_id)
        .values(acknowledged=True, acknowledged_at=datetime.now(timezone.utc))
    )
    await db.commit()
    return {"acknowledged": True}


@router.post("/dogs/{dog_id}/analyse")
async def trigger_analysis(
    dog_id: str,
    current_user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """
    Manually trigger the orchestrator agent to analyse a dog's recent data.
    Normally this runs on a schedule, but can be triggered on-demand.
    """
    from app.agents.agents import get_orchestrator
    from app.services.context_builder import build_dog_context

    ctx = await build_dog_context(dog_id, db)
    orchestrator = get_orchestrator()
    result = await orchestrator.run_full_analysis(ctx)

    # Persist any new alerts
    for alert_data in result.get("alerts", []):
        alert = HealthAlert(
            id=uuid.uuid4(),
            dog_id=dog_id,
            severity=alert_data.get("severity", "info"),
            category=alert_data.get("category", "health"),
            title=alert_data.get("title", ""),
            message=alert_data.get("message", ""),
            raw_data=alert_data.get("raw_data"),
        )
        db.add(alert)
    await db.commit()

    return {
        "overall_health": result["overall_health"],
        "narrative": result["narrative"],
        "alerts_generated": len(result["alerts"]),
    }
