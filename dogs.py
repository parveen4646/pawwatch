"""
PawWatch Dogs API
Full CRUD for dog profiles. Enforces ownership at every endpoint.
"""
from __future__ import annotations

import logging
import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.security import get_current_user
from app.db.database import get_db
from app.models.db import Dog, VetAccess
from app.models.schemas import DogCreate, DogOut, DogUpdate

router = APIRouter()
logger = logging.getLogger(__name__)


async def _get_dog_or_404(dog_id: str, db: AsyncSession) -> Dog:
    result = await db.execute(
        select(Dog).options(selectinload(Dog.collar)).where(Dog.id == dog_id)
    )
    dog = result.scalar_one_or_none()
    if not dog:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Dog not found")
    return dog


async def _assert_owner(dog: Dog, current_user: Any) -> None:
    if str(dog.owner_id) != str(current_user.id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")


async def _assert_owner_or_vet(dog: Dog, current_user: Any, db: AsyncSession) -> None:
    if str(dog.owner_id) == str(current_user.id):
        return
    result = await db.execute(
        select(VetAccess).where(VetAccess.vet_id == current_user.id, VetAccess.dog_id == dog.id)
    )
    if not result.scalar_one_or_none():
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")


@router.post("/", response_model=DogOut, status_code=status.HTTP_201_CREATED)
async def create_dog(
    payload: DogCreate,
    current_user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> DogOut:
    dog = Dog(
        id=uuid.uuid4(),
        owner_id=current_user.id,
        **payload.model_dump(exclude_none=False),
    )
    db.add(dog)
    await db.commit()
    await db.refresh(dog)
    logger.info("Dog created: %s (owner=%s)", dog.name, current_user.email)
    return DogOut.model_validate(dog)


@router.get("/", response_model=list[DogOut])
async def list_dogs(
    current_user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[DogOut]:
    result = await db.execute(
        select(Dog)
        .options(selectinload(Dog.collar))
        .where(Dog.owner_id == current_user.id)
        .order_by(Dog.created_at)
    )
    return [DogOut.model_validate(d) for d in result.scalars().all()]


@router.get("/{dog_id}", response_model=DogOut)
async def get_dog(
    dog_id: str,
    current_user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> DogOut:
    dog = await _get_dog_or_404(dog_id, db)
    await _assert_owner_or_vet(dog, current_user, db)
    return DogOut.model_validate(dog)


@router.patch("/{dog_id}", response_model=DogOut)
async def update_dog(
    dog_id: str,
    payload: DogUpdate,
    current_user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> DogOut:
    dog = await _get_dog_or_404(dog_id, db)
    await _assert_owner(dog, current_user)

    update_data = payload.model_dump(exclude_none=True)
    for field, value in update_data.items():
        setattr(dog, field, value)

    await db.commit()
    await db.refresh(dog)
    return DogOut.model_validate(dog)


@router.delete("/{dog_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_dog(
    dog_id: str,
    current_user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> None:
    dog = await _get_dog_or_404(dog_id, db)
    await _assert_owner(dog, current_user)
    await db.delete(dog)
    await db.commit()
    logger.info("Dog deleted: %s", dog_id)


@router.post("/{dog_id}/vet-access", status_code=status.HTTP_201_CREATED)
async def grant_vet_access(
    dog_id: str,
    vet_email: str,
    current_user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Grant a vet user read access to this dog's health data."""
    from app.models.db import User

    dog = await _get_dog_or_404(dog_id, db)
    await _assert_owner(dog, current_user)

    vet_result = await db.execute(select(User).where(User.email == vet_email, User.is_vet == True))
    vet = vet_result.scalar_one_or_none()
    if not vet:
        raise HTTPException(status_code=404, detail="Vet user not found")

    access = VetAccess(
        vet_id=vet.id, dog_id=dog.id, granted_by=current_user.id
    )
    db.add(access)
    await db.commit()
    return {"granted": True, "vet_email": vet_email}
