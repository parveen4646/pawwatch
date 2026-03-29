"""
PawWatch AI Agent System
─────────────────────────────────────────────────────────────────────────────
Architecture: LangGraph-based multi-agent pipeline with an Orchestrator PM agent
that routes work to specialised sub-agents and aggregates their outputs.

Agents:
  OrchestratorAgent  — decides which agents to invoke, aggregates reports
  HealthAgent        — cardiac, SpO2, temperature anomaly detection
  ActivityAgent      — step counting, session classification, calorie estimation
  LocationAgent      — geo-fence breach detection, route analysis
  NutritionAgent     — feeding recommendation based on activity + weight
  ChatAgent          — conversational Q&A grounded in dog's real data

All agents are async, stateless between invocations (state lives in DB/Redis).
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, TypedDict

import anthropic

from app.core.config import settings

logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────────────────────────────────────
# Shared types
# ─────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class DogContext:
    """Snapshot of a dog's recent data passed into every agent invocation."""
    dog_id: str
    dog_name: str
    breed: str
    weight_kg: float | None
    age_years: float | None
    baseline_hr: float | None
    baseline_temp: float | None
    # Recent readings (last N minutes)
    recent_hr: list[float]
    recent_spo2: list[float]
    recent_temp: list[float]
    recent_accel: list[dict]   # {"x","y","z","ts"}
    recent_gps: list[dict]     # {"lat","lon","ts"}
    recent_audio_rms: list[float]
    # Today's aggregates
    steps_today: int
    active_minutes_today: int
    current_geo_fences: list[dict]  # {"name","lat","lon","radius_m"}


class AgentResult(TypedDict):
    agent: str
    status: str              # ok | alert | error
    alerts: list[dict]       # [{severity, category, title, message, raw_data}]
    insights: list[str]      # human-readable bullet points
    metadata: dict[str, Any]


# ─────────────────────────────────────────────────────────────────────────────
# Base agent
# ─────────────────────────────────────────────────────────────────────────────

class BaseAgent:
    def __init__(self) -> None:
        self._client = anthropic.AsyncAnthropic(api_key=settings.ANTHROPIC_API_KEY)
        self._model = settings.AI_MODEL

    async def _call(
        self,
        system: str,
        user: str,
        temperature: float = 0.2,
        max_tokens: int = 1024,
    ) -> str:
        """Low-level Claude call — returns raw text content."""
        msg = await self._client.messages.create(
            model=self._model,
            max_tokens=max_tokens,
            temperature=temperature,
            system=system,
            messages=[{"role": "user", "content": user}],
        )
        return msg.content[0].text

    async def _call_json(self, system: str, user: str) -> dict | list:
        """Call Claude expecting JSON back — strips markdown fences."""
        raw = await self._call(
            system=system + "\n\nYou MUST respond ONLY with valid JSON — no prose, no markdown fences.",
            user=user,
        )
        cleaned = raw.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
        return json.loads(cleaned)


# ─────────────────────────────────────────────────────────────────────────────
# Health Agent
# ─────────────────────────────────────────────────────────────────────────────

class HealthAgent(BaseAgent):
    """
    Analyses biometric time-series data (HR, SpO2, temperature) to detect:
    - Bradycardia / Tachycardia relative to breed baseline
    - SpO2 desaturation events
    - Hyperthermia / hypothermia
    - Sustained elevated vitals suggesting pain or distress
    """

    SYSTEM = """You are a canine health monitoring AI agent embedded in a dog wearable collar system.
You receive recent biometric readings and the dog's baseline vitals.
Your job is to analyse the data and produce structured health alerts and insights.

Rules:
- Be clinically grounded. Use canine-specific normal ranges (HR 60-140 bpm at rest for most breeds, SpO2 > 95%, temp 38.3-39.2°C).
- Adjust thresholds by breed and age.
- Do NOT over-alert — only flag genuine anomalies sustained for >3 consecutive readings.
- Distinguish exercise-induced elevation from resting anomalies.
- Provide actionable guidance for owners.
"""

    async def analyse(self, ctx: DogContext) -> AgentResult:
        if not (ctx.recent_hr or ctx.recent_spo2 or ctx.recent_temp):
            return AgentResult(agent="health", status="ok", alerts=[], insights=["No recent biometric data available."], metadata={})

        payload = {
            "dog": {
                "name": ctx.dog_name, "breed": ctx.breed,
                "weight_kg": ctx.weight_kg, "age_years": ctx.age_years,
                "baseline_hr_bpm": ctx.baseline_hr,
                "baseline_temp_c": ctx.baseline_temp,
            },
            "readings": {
                "heart_rate_bpm": ctx.recent_hr[-30:],   # last 30 readings
                "spo2_pct": ctx.recent_spo2[-30:],
                "body_temp_c": ctx.recent_temp[-30:],
            },
            "activity_context": {
                "steps_today": ctx.steps_today,
                "active_minutes_today": ctx.active_minutes_today,
            },
        }

        result = await self._call_json(
            system=self.SYSTEM,
            user=f"""Analyse these biometric readings for {ctx.dog_name} and return JSON in this exact shape:
{{
  "status": "ok" | "alert",
  "alerts": [
    {{
      "severity": "info" | "warning" | "critical",
      "category": "hr" | "spo2" | "temp",
      "title": "short title (max 80 chars)",
      "message": "clear explanation for dog owner",
      "raw_data": {{}}
    }}
  ],
  "insights": ["bullet 1", "bullet 2"]
}}

Data: {json.dumps(payload)}""",
        )

        return AgentResult(
            agent="health",
            status=result.get("status", "ok"),
            alerts=result.get("alerts", []),
            insights=result.get("insights", []),
            metadata={"readings_analysed": len(ctx.recent_hr)},
        )


# ─────────────────────────────────────────────────────────────────────────────
# Activity Agent
# ─────────────────────────────────────────────────────────────────────────────

class ActivityAgent(BaseAgent):
    """
    Processes accelerometer data to:
    - Count steps using peak detection on resultant acceleration
    - Classify activity sessions (walk / run / play / rest / sleep)
    - Estimate calories using breed-weight-activity model
    - Detect sleep stages from motion + HR combination
    - Produce daily activity goal progress
    """

    SYSTEM = """You are a canine activity and fitness AI agent.
You receive raw accelerometer vectors and context from a dog wearable collar.
Analyse activity levels, classify sessions, estimate calories, and provide insights.

Use these canine activity guidelines:
- Adult dogs need 30-120 min exercise/day depending on breed
- High energy breeds (Husky, Lab, GSD): 60-120 min
- Low energy breeds (Bulldog, Basset): 30-45 min
- Puppies (<1yr): shorter, more frequent bursts — avoid overexertion
- Senior dogs (>8yr): gentler activity, watch joint stress indicators
"""

    async def analyse(self, ctx: DogContext) -> AgentResult:
        if not ctx.recent_accel:
            return AgentResult(agent="activity", status="ok", alerts=[], insights=["Collar not moving — dog may be resting."], metadata={})

        # Compute resultant acceleration magnitudes server-side before passing to LLM
        magnitudes = [
            round((r["x"]**2 + r["y"]**2 + r["z"]**2) ** 0.5, 3)
            for r in ctx.recent_accel
            if "x" in r and "y" in r and "z" in r
        ]

        payload = {
            "dog": {"name": ctx.dog_name, "breed": ctx.breed, "weight_kg": ctx.weight_kg, "age_years": ctx.age_years},
            "accel_magnitude_samples": magnitudes[-120:],  # last 2 min at 1Hz
            "steps_today": ctx.steps_today,
            "active_minutes_today": ctx.active_minutes_today,
        }

        result = await self._call_json(
            system=self.SYSTEM,
            user=f"""Analyse activity for {ctx.dog_name}. Return JSON:
{{
  "status": "ok" | "alert",
  "current_session_type": "walking" | "running" | "playing" | "resting" | "sleeping",
  "activity_score_today": 0-100,
  "estimated_calories_today": number,
  "alerts": [],
  "insights": ["bullet points"]
}}

Data: {json.dumps(payload)}""",
        )

        return AgentResult(
            agent="activity",
            status=result.get("status", "ok"),
            alerts=result.get("alerts", []),
            insights=result.get("insights", []),
            metadata={
                "current_session": result.get("current_session_type"),
                "activity_score": result.get("activity_score_today"),
                "calories_estimate": result.get("estimated_calories_today"),
            },
        )


# ─────────────────────────────────────────────────────────────────────────────
# Location Agent
# ─────────────────────────────────────────────────────────────────────────────

class LocationAgent(BaseAgent):
    """
    Processes GPS data to:
    - Detect geo-fence breaches (entry/exit events)
    - Estimate distance travelled
    - Flag unusual locations (very fast movement = collar off / in vehicle)
    - Detect stationary periods outside home zone (lost dog alert)
    """

    SYSTEM = """You are a canine location and safety AI agent.
You receive GPS coordinates from a dog collar and a list of defined safe zones.
Your job is to detect safety issues and provide location insights.

Rules:
- Geo-fence breach = dog outside defined radius, sustained for >30 seconds
- Speed >15 km/h while collar is "resting" = likely in a vehicle or collar removed
- Stationary >8h outside all safe zones = potential lost dog
- All lat/lon uses WGS84
"""

    @staticmethod
    def _haversine(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
        """Distance in metres between two GPS coordinates."""
        import math
        R = 6371000
        phi1, phi2 = math.radians(lat1), math.radians(lat2)
        dphi = math.radians(lat2 - lat1)
        dlam = math.radians(lon2 - lon1)
        a = math.sin(dphi/2)**2 + math.cos(phi1)*math.cos(phi2)*math.sin(dlam/2)**2
        return 2 * R * math.asin(a**0.5)

    async def analyse(self, ctx: DogContext) -> AgentResult:
        if not ctx.recent_gps:
            return AgentResult(agent="location", status="ok", alerts=[], insights=["No GPS fix."], metadata={})

        latest = ctx.recent_gps[-1]
        alerts: list[dict] = []

        # Rule-based geo-fence check (fast, no LLM needed for breach detection)
        breach_zones: list[str] = []
        for fence in ctx.current_geo_fences:
            if not fence.get("is_active", True):
                continue
            dist = self._haversine(
                latest["lat"], latest["lon"],
                fence["lat"], fence["lon"],
            )
            if dist > fence["radius_m"] and fence.get("alert_on_exit", True):
                breach_zones.append(fence["name"])

        if breach_zones:
            alerts.append({
                "severity": "critical",
                "category": "location",
                "title": f"{ctx.dog_name} left safe zone: {', '.join(breach_zones)}",
                "message": f"{ctx.dog_name} is outside the defined safe zone(s): {', '.join(breach_zones)}. Current position: {latest['lat']:.5f}, {latest['lon']:.5f}",
                "raw_data": {"lat": latest["lat"], "lon": latest["lon"], "zones": breach_zones},
            })

        # LLM for deeper route analysis (speed anomaly, lost dog)
        if len(ctx.recent_gps) >= 3:
            result = await self._call_json(
                system=self.SYSTEM,
                user=f"""Analyse these GPS points for {ctx.dog_name}. Return JSON:
{{
  "speed_anomaly": true | false,
  "possible_lost": true | false,
  "total_distance_m": number,
  "additional_alerts": [],
  "insights": []
}}

GPS points (last 20): {json.dumps(ctx.recent_gps[-20:])}
Safe zones: {json.dumps(ctx.current_geo_fences)}""",
            )
            if result.get("speed_anomaly"):
                alerts.append({
                    "severity": "warning",
                    "category": "location",
                    "title": "Unusual movement speed detected",
                    "message": "Movement speed is unusually high — collar may have been removed or dog is in a vehicle.",
                    "raw_data": {},
                })
            if result.get("possible_lost"):
                alerts.append({
                    "severity": "critical",
                    "category": "location",
                    "title": f"{ctx.dog_name} may be lost",
                    "message": f"{ctx.dog_name} has been stationary outside all safe zones for an extended period.",
                    "raw_data": {"last_known": latest},
                })

            return AgentResult(
                agent="location",
                status="alert" if alerts else "ok",
                alerts=alerts,
                insights=result.get("insights", []),
                metadata={"distance_m": result.get("total_distance_m", 0)},
            )

        return AgentResult(agent="location", status="alert" if alerts else "ok", alerts=alerts, insights=[], metadata={})


# ─────────────────────────────────────────────────────────────────────────────
# Nutrition Agent
# ─────────────────────────────────────────────────────────────────────────────

class NutritionAgent(BaseAgent):
    """
    Provides daily feeding recommendations based on:
    - Dog weight, breed, age, neutered status
    - Activity calories burned today
    - Any medical dietary restrictions in profile
    """

    SYSTEM = """You are a canine nutrition expert AI agent.
Based on the dog's profile and today's activity, recommend daily calorie intake and feeding schedule.
Use standard canine metabolic energy requirement (MER) formulas:
  RER (kcal) = 70 × (weight_kg ^ 0.75)
  MER = RER × activity_factor (1.6 for average adult, 2.0 for active, 1.2 for inactive/senior)

Provide practical, specific recommendations for the owner.
"""

    async def analyse(self, ctx: DogContext) -> AgentResult:
        payload = {
            "dog": {
                "name": ctx.dog_name, "breed": ctx.breed,
                "weight_kg": ctx.weight_kg, "age_years": ctx.age_years,
                "neutered": True,  # TODO: pull from context
            },
            "today_activity": {
                "steps": ctx.steps_today,
                "active_minutes": ctx.active_minutes_today,
            },
        }

        result = await self._call_json(
            system=self.SYSTEM,
            user=f"""Generate nutrition guidance for {ctx.dog_name}. Return JSON:
{{
  "status": "ok",
  "recommended_daily_kcal": number,
  "meals_per_day": number,
  "meal_timing": ["morning", "evening"],
  "water_ml_per_day": number,
  "alerts": [],
  "insights": ["bullet 1", "bullet 2"]
}}

Profile: {json.dumps(payload)}""",
        )

        return AgentResult(
            agent="nutrition",
            status=result.get("status", "ok"),
            alerts=result.get("alerts", []),
            insights=result.get("insights", []),
            metadata={
                "recommended_kcal": result.get("recommended_daily_kcal"),
                "meals_per_day": result.get("meals_per_day"),
            },
        )


# ─────────────────────────────────────────────────────────────────────────────
# Orchestrator Agent (PM)
# ─────────────────────────────────────────────────────────────────────────────

class OrchestratorAgent(BaseAgent):
    """
    The Orchestrator is the project manager of the agent system.

    Responsibilities:
    1. Decide which sub-agents need to run given recent data changes
    2. Run sub-agents concurrently
    3. Aggregate their outputs into a unified summary
    4. Prioritise alerts (de-duplicate, escalate criticals)
    5. Decide if a push notification is warranted
    6. Generate the daily/weekly health report narrative

    Uses asyncio.gather for parallel agent execution — no sequential blocking.
    """

    SYSTEM = """You are PawWatch Orchestrator — the senior AI system coordinator for a canine health monitoring platform.
You receive structured outputs from multiple specialist agents and must:
1. Synthesise them into a coherent, prioritised summary for the dog's owner
2. Identify the top 3 most important things the owner should know right now
3. Decide the overall health status: "great" | "good" | "attention_needed" | "urgent"
4. Generate a warm, caring, non-alarmist summary paragraph
Be empathetic — this is someone's beloved pet.
"""

    def __init__(self) -> None:
        super().__init__()
        self.health_agent = HealthAgent()
        self.activity_agent = ActivityAgent()
        self.location_agent = LocationAgent()
        self.nutrition_agent = NutritionAgent()

    async def run_full_analysis(self, ctx: DogContext) -> dict[str, Any]:
        """
        Fan out to all agents concurrently, then synthesise.
        Returns the full orchestrated report.
        """
        import asyncio

        logger.info("Orchestrator: starting full analysis for dog %s", ctx.dog_id)

        # Parallel agent execution
        results: list[AgentResult] = await asyncio.gather(
            self.health_agent.analyse(ctx),
            self.activity_agent.analyse(ctx),
            self.location_agent.analyse(ctx),
            self.nutrition_agent.analyse(ctx),
            return_exceptions=False,
        )

        health_r, activity_r, location_r, nutrition_r = results

        # Collect all alerts across agents
        all_alerts = [
            alert
            for r in results
            for alert in r["alerts"]
        ]

        # Sort: critical first, then warning, then info
        severity_order = {"critical": 0, "warning": 1, "info": 2}
        all_alerts.sort(key=lambda a: severity_order.get(a.get("severity", "info"), 99))

        # Determine worst-case status
        statuses = [r["status"] for r in results]
        if any(
            any(a.get("severity") == "critical" for a in r["alerts"])
            for r in results
        ):
            overall_health = "urgent"
        elif any(s == "alert" for s in statuses):
            overall_health = "attention_needed"
        elif activity_r["metadata"].get("activity_score", 100) < 40:
            overall_health = "good"
        else:
            overall_health = "great"

        # Build synthesis payload for LLM narrative
        synthesis_input = {
            "dog_name": ctx.dog_name,
            "overall_health": overall_health,
            "alerts": all_alerts[:5],  # top 5 only
            "agent_insights": {
                "health": health_r["insights"],
                "activity": activity_r["insights"],
                "location": location_r["insights"],
                "nutrition": nutrition_r["insights"],
            },
            "metadata": {
                "heart_rate_latest": ctx.recent_hr[-1] if ctx.recent_hr else None,
                "spo2_latest": ctx.recent_spo2[-1] if ctx.recent_spo2 else None,
                "temp_latest": ctx.recent_temp[-1] if ctx.recent_temp else None,
                "steps_today": ctx.steps_today,
                "activity_score": activity_r["metadata"].get("activity_score"),
                "calories": activity_r["metadata"].get("calories_estimate"),
            },
        }

        narrative = await self._call(
            system=self.SYSTEM,
            user=f"""Given this aggregated report for {ctx.dog_name}, write a 2-3 sentence warm summary for the owner.
Highlight the most important finding. Be friendly and caring.

Report: {json.dumps(synthesis_input, default=str)}""",
            temperature=0.4,
            max_tokens=300,
        )

        logger.info(
            "Orchestrator: analysis complete for dog %s — status=%s alerts=%d",
            ctx.dog_id, overall_health, len(all_alerts),
        )

        return {
            "dog_id": ctx.dog_id,
            "dog_name": ctx.dog_name,
            "analysed_at": datetime.now(timezone.utc).isoformat(),
            "overall_health": overall_health,
            "narrative": narrative,
            "alerts": all_alerts,
            "agent_results": {
                "health": dict(health_r),
                "activity": dict(activity_r),
                "location": dict(location_r),
                "nutrition": dict(nutrition_r),
            },
        }

    async def generate_daily_report(self, ctx: DogContext, period_hours: int = 24) -> str:
        """Generate markdown health report for a given period."""
        analysis = await self.run_full_analysis(ctx)

        prompt = f"""Generate a comprehensive daily health report for {ctx.dog_name} in markdown format.
Include sections: Summary, Vitals, Activity, Sleep (if data), Nutrition, Location, Alerts & Recommendations.
Use the following data:

{json.dumps(analysis, indent=2, default=str)}

Write for a caring dog owner — clear, warm, and actionable. Not clinical. Not alarmist."""

        return await self._call(
            system="You are PawWatch, a friendly dog health assistant generating a daily report.",
            user=prompt,
            temperature=0.5,
            max_tokens=settings.AI_MAX_TOKENS,
        )


# ─────────────────────────────────────────────────────────────────────────────
# Chat Agent
# ─────────────────────────────────────────────────────────────────────────────

class ChatAgent(BaseAgent):
    """
    Conversational agent allowing owners to ask questions about their dog.
    Grounded in the dog's actual health data, not generic advice.
    """

    SYSTEM_TEMPLATE = """You are PawWatch AI, a knowledgeable and caring dog health assistant.
You have access to real-time data from {dog_name}'s smart collar.

Current data summary:
- Heart rate: {hr} bpm
- SpO2: {spo2}%
- Body temperature: {temp}°C
- Steps today: {steps}
- Activity state: {activity_state}
- Battery: {battery}%

Answer questions specifically about {dog_name} using this real data.
If you don't have sufficient data to answer, say so clearly.
Always recommend consulting a vet for medical decisions.
Be warm, friendly, and use the dog's name.
"""

    async def chat(
        self,
        ctx: DogContext,
        user_message: str,
        history: list[dict],
    ) -> str:
        system = self.SYSTEM_TEMPLATE.format(
            dog_name=ctx.dog_name,
            hr=ctx.recent_hr[-1] if ctx.recent_hr else "N/A",
            spo2=ctx.recent_spo2[-1] if ctx.recent_spo2 else "N/A",
            temp=ctx.recent_temp[-1] if ctx.recent_temp else "N/A",
            steps=ctx.steps_today,
            activity_state="active" if ctx.steps_today > 100 else "resting",
            battery="unknown",
        )

        messages = [
            {"role": m["role"], "content": m["content"]}
            for m in history[-10:]  # last 10 turns for context window management
        ]
        messages.append({"role": "user", "content": user_message})

        msg = await self._client.messages.create(
            model=self._model,
            max_tokens=512,
            temperature=0.6,
            system=system,
            messages=messages,
        )
        return msg.content[0].text


# ─────────────────────────────────────────────────────────────────────────────
# Agent Registry (dependency injection friendly)
# ─────────────────────────────────────────────────────────────────────────────

_orchestrator: OrchestratorAgent | None = None
_chat_agent: ChatAgent | None = None


def get_orchestrator() -> OrchestratorAgent:
    global _orchestrator
    if _orchestrator is None:
        _orchestrator = OrchestratorAgent()
    return _orchestrator


def get_chat_agent() -> ChatAgent:
    global _chat_agent
    if _chat_agent is None:
        _chat_agent = ChatAgent()
    return _chat_agent
