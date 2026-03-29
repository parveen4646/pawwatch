"""
PawWatch AI Reports & Chat API
Generate daily/weekly health reports and conversational AI chat.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import get_current_user
from app.db.database import get_db
from app.models.db import AIReport
from app.models.schemas import AIReportOut, ChatRequest, ChatResponse

router = APIRouter()


@router.post("/dogs/{dog_id}/generate", response_model=AIReportOut, status_code=201)
async def generate_report(
    dog_id: str,
    report_type: str = Query("daily", pattern="^(daily|weekly)$"),
    current_user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> AIReportOut:
    """Generate an AI health report for the given period."""
    from app.agents.agents import get_orchestrator
    from app.services.context_builder import build_dog_context

    ctx = await build_dog_context(dog_id, db)
    orchestrator = get_orchestrator()

    hours = 24 if report_type == "daily" else 168
    markdown = await orchestrator.generate_daily_report(ctx, period_hours=hours)

    now = datetime.now(timezone.utc)
    report = AIReport(
        id=uuid.uuid4(),
        dog_id=dog_id,
        report_type=report_type,
        period_start=now - timedelta(hours=hours),
        period_end=now,
        summary_markdown=markdown,
        model_version="claude-sonnet-4-20250514",
    )
    db.add(report)
    await db.commit()
    await db.refresh(report)
    return AIReportOut.model_validate(report)


@router.get("/dogs/{dog_id}", response_model=list[AIReportOut])
async def list_reports(
    dog_id: str,
    report_type: str | None = Query(None),
    limit: int = Query(10, ge=1, le=50),
    current_user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[AIReportOut]:
    q = (
        select(AIReport)
        .where(AIReport.dog_id == dog_id)
        .order_by(AIReport.generated_at.desc())
        .limit(limit)
    )
    if report_type:
        q = q.where(AIReport.report_type == report_type)
    result = await db.execute(q)
    return [AIReportOut.model_validate(r) for r in result.scalars().all()]


@router.post("/chat", response_model=ChatResponse)
async def chat(
    payload: ChatRequest,
    current_user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ChatResponse:
    """Conversational AI endpoint grounded in the dog's real data."""
    from app.agents.agents import get_chat_agent
    from app.services.context_builder import build_dog_context

    ctx = await build_dog_context(str(payload.dog_id), db)
    agent = get_chat_agent()

    reply = await agent.chat(
        ctx=ctx,
        user_message=payload.message,
        history=[m.model_dump() for m in payload.history],
    )
    return ChatResponse(
        message=reply,
        context_used=["heart_rate", "spo2", "temperature", "steps", "activity"],
    )
