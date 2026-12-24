import json
from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from typing import Annotated
from datetime import datetime, UTC

from app.api.deps import TokenUser, require_roles
from app.core.redis import redis_client
from app.db.database import get_db
from app.models.core import Order, OrderStatus, Rider, OfferStatus, RiderOffer
from app.models.user import UserRole
from app.services.dispatch_service import accept_offer
from app.services.location_service import (
    find_nearby_online_riders,
    update_rider_location,
)

router = APIRouter(prefix="/api/riders", tags=["riders"])

class LocationPingRequest(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)

@router.post("/{rider_id}/location")
async def ingest_location(
    rider_id: str,
    body: LocationPingRequest,
    user: Annotated[TokenUser, Depends(require_roles(UserRole.RIDER, UserRole.ADMIN))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    rider = await db.get(Rider, rider_id)
    if not rider:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Rider not found",
            headers={"X-Error-Code": "RIDER_NOT_FOUND"},
        )
    if user.role == UserRole.RIDER and rider.user_id != user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cannot update another rider's location",
            headers={"X-Error-Code": "FORBIDDEN"},
        )
    loc = await update_rider_location(rider_id, body.lat, body.lng)

    # Broadcast to any active order tracking channel for this rider
    active_orders = await db.execute(
        select(Order.id).where(
            Order.assigned_rider_id == rider_id,
            Order.status.in_([OrderStatus.READY, OrderStatus.PICKED_UP]),
        )
    )
    order_ids = active_orders.scalars().all()
    if order_ids:
        payload = json.dumps({"event": "location", "rider_id": rider_id, "lat": body.lat, "lng": body.lng, "ts": loc["ts"]})
        pipe = redis_client.pipeline()
        for oid in order_ids:
            pipe.publish(f"order:{oid}:track", payload)
        await pipe.execute()

    return loc

@router.get("/nearby")
async def get_nearby_riders(
    lat: Annotated[float, Query(ge=-90, le=90)],
    lng: Annotated[float, Query(ge=-180, le=180)],
     _: Annotated[TokenUser, Depends(require_roles(UserRole.ADMIN, UserRole.RESTAURANT))],
    radius_km: Annotated[float, Query(gt=0, le=50)] = 5.0,
):
    riders = await find_nearby_online_riders(lat, lng, radius_km)
    return {"riders": riders}

@router.get("/{rider_id}/offers")
async def list_rider_offers(
    rider_id: str,
    user: Annotated[TokenUser, Depends(require_roles(UserRole.RIDER, UserRole.ADMIN))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    rider = await db.get(Rider, rider_id)
    if not rider:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Rider not found",
            headers={"X-Error-Code": "RIDER_NOT_FOUND"},
        )
    if user.role == UserRole.RIDER and user.id != rider.user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden",
            headers={"X-Error-Code": "FORBIDDEN"},
        )
    now = datetime.now(UTC)
    res = await db.execute(
        select(RiderOffer)
        .where(
            RiderOffer.rider_id == rider_id,
            RiderOffer.status == OfferStatus.PENDING,
            RiderOffer.expires_at > now,
        )
        .order_by(RiderOffer.created_at.asc())
    )
    offers = res.scalars().all()
    return {
        "offers": [{"offer_id": o.id, "order_id": o.order_id} for o in offers]
    }

@router.post("/{rider_id}/offers/{offer_id}/accept")
async def accept_rider_offer(
    rider_id: str,
    offer_id: str,
    user: Annotated[TokenUser, Depends(require_roles(UserRole.RIDER, UserRole.ADMIN))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    rider = await db.get(Rider, rider_id)
    if not rider:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Rider not found",
            headers={"X-Error-Code": "RIDER_NOT_FOUND"},
        )
    if user.role == UserRole.RIDER and rider.user_id != user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden",
            headers={"X-Error-Code": "FORBIDDEN"},
        )
    return await accept_offer(db, rider_id, offer_id)

    