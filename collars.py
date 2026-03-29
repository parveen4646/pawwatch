"""
PawWatch Collars API
Register devices, view collar status, trigger OTA firmware updates.
"""
from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import generate_device_token, get_current_user
from app.db.database import get_db
from app.models.db import Collar, Dog
from app.models.schemas import CollarOut, CollarRegister

router = APIRouter()


@router.post("/register", response_model=dict, status_code=status.HTTP_201_CREATED)
async def register_collar(
    payload: CollarRegister,
    current_user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """
    Register a new collar and bind it to a dog.
    Returns the raw device token ONCE — it must be flashed to the collar firmware.
    The backend only stores the SHA-256 hash.
    """
    # Verify dog ownership
    result = await db.execute(select(Dog).where(Dog.id == payload.dog_id))
    dog = result.scalar_one_or_none()
    if not dog or str(dog.owner_id) != str(current_user.id):
        raise HTTPException(status_code=403, detail="Dog not found or access denied")

    # Check serial uniqueness
    existing = await db.execute(
        select(Collar).where(Collar.device_serial == payload.device_serial)
    )
    if existing.scalar_one_or_none():
        raise HTTPException(status_code=409, detail="Device serial already registered")

    raw_token, token_hash = generate_device_token()
    collar = Collar(
        id=uuid.uuid4(),
        dog_id=payload.dog_id,
        device_serial=payload.device_serial,
        device_token_hash=token_hash,
    )
    db.add(collar)
    await db.commit()

    return {
        "collar_id": str(collar.id),
        "device_serial": collar.device_serial,
        "device_token": raw_token,   # return raw token ONCE — store securely, flash to device
        "warning": "Store this token securely. It will not be shown again.",
    }


@router.get("/dogs/{dog_id}", response_model=CollarOut)
async def get_collar(
    dog_id: str,
    current_user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> CollarOut:
    result = await db.execute(select(Collar).where(Collar.dog_id == dog_id))
    collar = result.scalar_one_or_none()
    if not collar:
        raise HTTPException(status_code=404, detail="No collar registered for this dog")
    return CollarOut.model_validate(collar)


@router.post("/dogs/{dog_id}/ota")
async def trigger_ota(
    dog_id: str,
    firmware_version: str,
    current_user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Trigger an OTA firmware update for the collar."""
    from app.main import app as fastapi_app

    result = await db.execute(select(Collar).where(Collar.dog_id == dog_id))
    collar = result.scalar_one_or_none()
    if not collar:
        raise HTTPException(status_code=404, detail="Collar not found")

    mqtt: Any = getattr(fastapi_app.state, "mqtt", None)
    if mqtt:
        await mqtt.publish_command(
            collar.device_serial,
            {"cmd": "ota", "version": firmware_version, "url": f"https://ota.pawwatch.io/fw/{firmware_version}.bin"},
        )

    return {"triggered": True, "target_version": firmware_version, "serial": collar.device_serial}
