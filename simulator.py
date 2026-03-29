#!/usr/bin/env python3
"""
PawWatch Collar Firmware Simulator
───────────────────────────────────────────────────────────────────────────────
Simulates a real ESP32-S3 collar sending realistic sensor data to the backend.
Used for local development and CI testing without physical hardware.

Simulates:
  - Heart rate (resting 60-90 bpm with activity spikes)
  - SpO2 (95-99%, rare dip events)
  - Body temperature (38.0-39.5°C, slight exercise rise)
  - Accelerometer (rest/walk/run patterns)
  - GPS track (random walk around a home base)
  - Audio RMS (bark events)
  - Battery drain

Run: python simulator.py --serial SIM001 --token <token> --api http://localhost:8000
"""
from __future__ import annotations

import argparse
import asyncio
import math
import random
import time
from datetime import datetime, timezone
from enum import auto, Enum

import httpx

# ── Activity state machine ────────────────────────────────────────────────────

class ActivityState(Enum):
    SLEEPING = auto()
    RESTING = auto()
    WALKING = auto()
    RUNNING = auto()
    PLAYING = auto()


ACTIVITY_TRANSITIONS = {
    ActivityState.SLEEPING: {ActivityState.RESTING: 0.05, ActivityState.SLEEPING: 0.95},
    ActivityState.RESTING:  {ActivityState.WALKING: 0.15, ActivityState.SLEEPING: 0.05, ActivityState.RESTING: 0.8},
    ActivityState.WALKING:  {ActivityState.RUNNING: 0.1, ActivityState.RESTING: 0.2, ActivityState.PLAYING: 0.1, ActivityState.WALKING: 0.6},
    ActivityState.RUNNING:  {ActivityState.WALKING: 0.3, ActivityState.RESTING: 0.05, ActivityState.RUNNING: 0.65},
    ActivityState.PLAYING:  {ActivityState.WALKING: 0.2, ActivityState.RESTING: 0.1, ActivityState.PLAYING: 0.7},
}

# HR ranges per state (bpm)
HR_RANGES = {
    ActivityState.SLEEPING: (50, 70),
    ActivityState.RESTING:  (60, 85),
    ActivityState.WALKING:  (80, 120),
    ActivityState.RUNNING:  (130, 180),
    ActivityState.PLAYING:  (110, 160),
}

# Acceleration ranges (g) per state
ACCEL_RANGES = {
    ActivityState.SLEEPING: (0.02, 0.05),
    ActivityState.RESTING:  (0.05, 0.15),
    ActivityState.WALKING:  (0.3, 0.9),
    ActivityState.RUNNING:  (1.0, 2.5),
    ActivityState.PLAYING:  (0.5, 2.0),
}


class CollarSimulator:
    def __init__(
        self,
        device_serial: str,
        device_token: str,
        api_base: str,
        home_lat: float = 28.6139,
        home_lon: float = 77.2090,
    ) -> None:
        self.device_serial = device_serial
        self.device_token = device_token
        self.api_base = api_base.rstrip("/")

        self.state = ActivityState.RESTING
        self.lat = home_lat + random.uniform(-0.001, 0.001)
        self.lon = home_lon + random.uniform(-0.001, 0.001)
        self.heading = random.uniform(0, 360)

        self.battery_pct = 100
        self._battery_drain_rate = 0.005  # % per second
        self._tick = 0
        self._client = httpx.AsyncClient(timeout=10.0)

    # ── State machine ─────────────────────────────────────────────────────────

    def _next_state(self) -> None:
        transitions = ACTIVITY_TRANSITIONS[self.state]
        rand = random.random()
        cumulative = 0.0
        for next_state, prob in transitions.items():
            cumulative += prob
            if rand < cumulative:
                self.state = next_state
                return

    # ── Sensor generators ─────────────────────────────────────────────────────

    def _heart_rate(self) -> float:
        lo, hi = HR_RANGES[self.state]
        base = random.uniform(lo, hi)
        # Add subtle cardiac variability
        variability = math.sin(self._tick * 0.3) * 3.0
        return round(max(40.0, base + variability), 1)

    def _spo2(self) -> float:
        base = random.uniform(96.5, 99.5)
        # Rare dip simulation
        if random.random() < 0.005:
            base -= random.uniform(3.0, 8.0)
        return round(max(85.0, min(100.0, base)), 1)

    def _temperature(self) -> float:
        base_temp = 38.5
        activity_heat = {
            ActivityState.SLEEPING: -0.3,
            ActivityState.RESTING:  0.0,
            ActivityState.WALKING:  0.3,
            ActivityState.RUNNING:  0.8,
            ActivityState.PLAYING:  0.6,
        }[self.state]
        noise = random.gauss(0, 0.05)
        return round(base_temp + activity_heat + noise, 2)

    def _accelerometer(self) -> tuple[float, float, float]:
        lo, hi = ACCEL_RANGES[self.state]
        mag = random.uniform(lo, hi)
        # Distribute across axes with natural asymmetry
        if self.state in (ActivityState.WALKING, ActivityState.RUNNING):
            ax = random.gauss(0, mag * 0.3)
            ay = random.gauss(0, mag * 0.3)
            az = 1.0 + random.gauss(0, mag * 0.8)  # dominant vertical axis for steps
        else:
            ax = random.gauss(0, mag * 0.5)
            ay = random.gauss(0, mag * 0.5)
            az = 1.0 + random.gauss(0, mag * 0.3)
        return round(ax, 3), round(ay, 3), round(az, 3)

    def _gps(self) -> tuple[float, float]:
        """Random walk GPS with drift proportional to activity."""
        speed = {
            ActivityState.SLEEPING: 0.0,
            ActivityState.RESTING:  0.0,
            ActivityState.WALKING:  0.00001,  # ~1m per second
            ActivityState.RUNNING:  0.00003,
            ActivityState.PLAYING:  0.00002,
        }[self.state]

        if speed > 0:
            # Drift in heading direction with occasional turns
            if random.random() < 0.1:
                self.heading += random.uniform(-30, 30)
            self.lat += math.cos(math.radians(self.heading)) * speed * random.uniform(0.5, 1.5)
            self.lon += math.sin(math.radians(self.heading)) * speed * random.uniform(0.5, 1.5)

        return round(self.lat, 6), round(self.lon, 6)

    def _audio_rms(self) -> float:
        # Bark event: rare burst of high RMS
        if self.state == ActivityState.PLAYING and random.random() < 0.03:
            return round(random.uniform(0.6, 0.95), 3)  # bark!
        return round(random.uniform(0.01, 0.08), 3)  # ambient

    # ── Reading batch ─────────────────────────────────────────────────────────

    def _build_batch(self) -> dict:
        now = datetime.now(timezone.utc).isoformat()
        lat, lon = self._gps()
        ax, ay, az = self._accelerometer()

        readings = [
            {"recorded_at": now, "sensor_type": "hr",         "value": self._heart_rate()},
            {"recorded_at": now, "sensor_type": "spo2",       "value": self._spo2()},
            {"recorded_at": now, "sensor_type": "temp",       "value": self._temperature()},
            {"recorded_at": now, "sensor_type": "accel_x",    "value": ax},
            {"recorded_at": now, "sensor_type": "accel_y",    "value": ay},
            {"recorded_at": now, "sensor_type": "accel_z",    "value": az},
            {"recorded_at": now, "sensor_type": "gps",        "value": None, "value2": lat, "value3": lon},
            {"recorded_at": now, "sensor_type": "audio_rms",  "value": self._audio_rms()},
        ]

        return {
            "device_serial": self.device_serial,
            "device_token": self.device_token,
            "firmware_version": "1.0.0-sim",
            "battery_pct": int(self.battery_pct),
            "signal_rssi": random.randint(-80, -40),
            "readings": readings,
        }

    # ── Main loop ─────────────────────────────────────────────────────────────

    async def run(self, interval_seconds: float = 5.0) -> None:
        print(f"[SIM] Starting simulator | collar={self.device_serial} | api={self.api_base}")
        print(f"[SIM] Home position: {self.lat:.5f}, {self.lon:.5f}")

        while True:
            self._tick += 1
            self._next_state()
            self.battery_pct = max(0.0, self.battery_pct - self._battery_drain_rate)

            batch = self._build_batch()

            try:
                resp = await self._client.post(
                    f"{self.api_base}/api/v1/sensors/ingest",
                    json=batch,
                )
                if resp.status_code == 202:
                    hr = next(r["value"] for r in batch["readings"] if r["sensor_type"] == "hr")
                    print(
                        f"[SIM] tick={self._tick:05d} | state={self.state.name:<10} "
                        f"| HR={hr} bpm | bat={int(self.battery_pct)}% | ✓",
                    )
                else:
                    print(f"[SIM] HTTP {resp.status_code}: {resp.text[:200]}")
            except httpx.ConnectError:
                print(f"[SIM] ⚠ Cannot reach {self.api_base} — retrying...")
            except Exception as e:
                print(f"[SIM] Error: {e}")

            await asyncio.sleep(interval_seconds)


# ── CLI ───────────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(description="PawWatch Collar Simulator")
    parser.add_argument("--serial",   default="SIM001",            help="Device serial")
    parser.add_argument("--token",    default="dev-token-changeme", help="Device auth token")
    parser.add_argument("--api",      default="http://localhost:8000", help="API base URL")
    parser.add_argument("--interval", default=5.0, type=float,     help="Send interval (seconds)")
    parser.add_argument("--lat",      default=28.6139, type=float,  help="Home latitude")
    parser.add_argument("--lon",      default=77.2090, type=float,  help="Home longitude")
    args = parser.parse_args()

    sim = CollarSimulator(
        device_serial=args.serial,
        device_token=args.token,
        api_base=args.api,
        home_lat=args.lat,
        home_lon=args.lon,
    )
    asyncio.run(sim.run(args.interval))


if __name__ == "__main__":
    main()
