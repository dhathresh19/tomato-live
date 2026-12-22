from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession
from typing import Annotated

from app.core.config import settings
from app.core.security import create_access_token, hash_password
from app.db.database import get_db
from app.models.core import Restaurant, Rider, new_id
from app.models.user import User, UserRole

router = APIRouter(prefix="/api/eval", tags=["eval"])

class NearLocation(BaseModel):
    lat: float = Field(ge=-90, lt=90)
    lng: float = Field(ge=-180, le=180)

class CreateActorsRequest(BaseModel):
    riders: int = Field(ge=0, le=500, default=0)
    restaurants: int = Field(ge=0, le=100, default=0)
    customers: int = Field(ge=0, le=500, default=0)
    near: NearLocation
    rider_capacity: int = Field(ge=1, le=10, default=2)

@router.post("/actors")
async def create_eval_actors(body: CreateActorsRequest, db: Annotated[AsyncSession, Depends(get_db)]):
    if not settings.enable_eval_hooks:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Eval hooks disabled",
            headers={"X-Error-Code": "NOT_FOUND"}
        )

    pw_hash = hash_password("eval-password-123")
    riders_out = []
    restaurants_out = []
    customers_out = []

    for _ in range(body.riders):
        user = User(email=f"eval-rider-{new_id()}@tomato.test", password_hash=pw_hash, role=UserRole.RIDER)
        db.add(user)
        await db.flush()
        rider = Rider(user_id=user.id, capacity=body.rider_capacity, is_online=False)
        db.add(rider)
        await db.flush()
        riders_out.append({
            "id": rider.id,
            "token": create_access_token(user.id, UserRole.RIDER.value),
            "capacity": rider.capacity,
        })

    for i in range(body.restaurants):
        user = User(email=f"eval-rest-{new_id()}@tomato.test", password_hash=pw_hash, role=UserRole.RESTAURANT)
        db.add(user)
        await db.flush()
        rest = Restaurant(user_id=user.id, name=f"Eval Restaurant {i + 1}", lat=body.near.lat, lng=body.near.lng,)
        db.add(rest)
        await db.flush()
        restaurants_out.append({
            "id": rest.id,
            "token": create_access_token(user.id, UserRole.RESTAURANT.value)
        })

    for _ in range(body.customers):
        user = User(email=f"eval-cust-{new_id()}@tomato.test", password_hash=pw_hash, role=UserRole.CUSTOMER)
        db.add(user)
        await db.flush()
        customers_out.append({
            "id": user.id,
            "token": create_access_token(user.id, UserRole.CUSTOMER.value)
        })
    await db.commit()
    return {"riders": riders_out, "restaurants": restaurants_out, "customers": customers_out}