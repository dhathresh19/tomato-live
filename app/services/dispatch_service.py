import json
from datetime import datetime, timedelta, timezone, UTC

from fastapi import HTTPException, status
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.redis import redis_client
from app.models.core import (
    Assignment,
    OfferStatus,
    Order,
    OrderEvent,
    OrderStatus,
    Restaurant,
    Rider,
    RiderOffer,
)
from app.services.location_service import find_nearby_online_riders

OFFER_TIMEOUT_SECONDS = 30
RETRY_NO_RIDER_SECONDS = 5
DISPATCH_RADIUS_KM = 10.0

async def offer_next_rider(db: AsyncSession, order_id: str, arq_redis) -> RiderOffer | None:
    """Finds the nearest available online rider with capacity and creates a 30s offer."""
    order = await db.get(Order, order_id)
    if not order or order.status != OrderStatus.READY or order.assigned_rider_id is not None:
        return None

    # Already has an active, unexpired PENDING offer -> don't double offer
    now = datetime.now(UTC)
    active_offer = await db.execute(
        select(RiderOffer).where(
            RiderOffer.order_id == order_id,
            RiderOffer.status == OfferStatus.PENDING,
            RiderOffer.expires_at > now,
        )
    )
    if active_offer.scalar_one_or_none():
        return None

    restaurant = await db.get(Restaurant, order.restaurant_id)
    if not restaurant:
        return None

    # Exclude riders already offered this order (rejected/expired)
    tried_res = await db.execute(
        select(RiderOffer.rider_id).where(RiderOffer.order_id == order_id)
    )
    tried_ids = set(tried_res.scalars().all())

    # Redis GEO lookup happens OUTSIDE any DB row lock
    candidates = await find_nearby_online_riders(
        restaurant.lat, restaurant.lng, radius_km=DISPATCH_RADIUS_KM, limit=100
    )
    for cand in candidates:
        rid = cand["rider_id"]
        if rid in tried_ids:
            continue
        rider = await db.get(Rider, rid)
        if not rider:
            continue

        # Check active assignments AND unexpired pending offers (prevents offer herding)
        active_count = await db.scalar(
            select(func.count(Assignment.id)).where(
                Assignment.rider_id == rid,
                Assignment.completed_at.is_(None),
            )
        )
        pending_count = await db.scalar(
            select(func.count(RiderOffer.id)).where(
                RiderOffer.rider_id == rid,
                RiderOffer.status == OfferStatus.PENDING,
                RiderOffer.expires_at > now,
            )
        )
        if (active_count or 0) + (pending_count or 0) >= rider.capacity:
            continue

        # Lock oder briefly to gaurantee still READY & unassigned before creating offer
        locked = await db.execute(select(Order).where(Order.id == order_id).with_for_update())
        locked_order = locked.scalar_one_or_none()
        if not locked_order or locked_order.status != OrderStatus.READY or locked_order.assigned_rider_id is not None:
            await db.rollback()
            return None

        expires_at = datetime.now(UTC) + timedelta(seconds=OFFER_TIMEOUT_SECONDS)
        offer = RiderOffer(
            order_id=order_id,
            rider_id=rid,
            status=OfferStatus.PENDING,
            expires_at=expires_at,
        )
        db.add(offer)
        db.add(
            OrderEvent(
                order_id=order_id,
                event_type="OFFER_CREATED",
                payload={"rider_id": rid, "distance_km": cand["distance_km"]},
            )
        )
        try:
            await db.commit()
            await db.refresh(offer)
        except IntegrityError:
            await db.rollback()
            continue

        # Schedule automatic 30s expiration job in ARQ
        await arq_redis.enqueue_job(
            "expire_offer",
            offer.id,
            _defer_by=timedelta(seconds=OFFER_TIMEOUT_SECONDS),
        )
        return offer

    # No rider free right now -> retry shortly while order is still READY
    await arq_redis.enqueue_job(
        "dispatch_order",
        order_id,
        _defer_by=timedelta(seconds=RETRY_NO_RIDER_SECONDS),
    )
    return None

async def expire_offer_and_retry(db: AsyncSession, offer_id: str, arq_redis) -> None:
    """Marks a stale PENDING offer EXPIRED and immediately offers the next rider."""
    res = await db.execute(select(RiderOffer).where(RiderOffer.id == offer_id).with_for_update())
    offer = res.scalar_one_or_none()
    if not offer or offer.status != OfferStatus.PENDING:
        return
    now = datetime.now(UTC)
    if offer.expires_at > now:
        return
    offer.status = OfferStatus.EXPIRED
    db.add(
        OrderEvent(
            order_id=offer.order_id,
            event_type="OFFER_EXPIRED",
            payload={"offer_id": offer.id, "rider_id": offer.rider_id},
        )
    )
    await db.commit()

    # Move immediately to the next nearest available rider
    await offer_next_rider(db, offer.order_id, arq_redis)

async def accept_offer(db: AsyncSession, rider_id: str, offer_id: str) -> dict:
    """Atomic acceptance with strict lock order: Order -> Rider -> Offer."""
    # Quick lookup to get order_id before acquiring locks in fixed order
    offer_ref = await db.get(RiderOffer, offer_id)
    if not offer_ref or offer_ref.rider_id != rider_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Offer not found for this rider",
            headers={"X-Error-Code": "OFFER_NOT_FOUND"},
        )

    # 1. Lock Order
    order_res = await db.execute(select(Order).where(Order.id == offer_ref.order_id).with_for_update())
    order = order_res.scalar_one_or_none()
    if not order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found",
            headers={"X-Error-Code": "ORDER_NOT_FOUND"},
        )

    # 2. Lock rider (serializes capacity checks for this rider)
    rider_res = await db.execute(select(Rider).where(Rider.id == rider_id).with_for_update())
    rider = rider_res.scalar_one_or_none()
    if not rider:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Rider not found",
            headers={"X-Error-Code": "RIDER_NOT_FOUND"},
        )

    # 3. Lock Offer
    offer_res = await db.execute(select(RiderOffer).where(RiderOffer.id == offer_id).with_for_update())
    offer = offer_res.scalar_one_or_none()

    now = datetime.now(UTC)
    if not offer or offer.status != OfferStatus.PENDING:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Offer is no longer pending (status: {offer.status.value if offer else 'MISSING'})",
            headers={"X-Error-Code": "OFFER_NOT_PENDING"},
        )
    if offer.expires_at <= now:
        offer.status = OfferStatus.EXPIRED
        await db.commit()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Offer has expired",
            headers={"X-Error-Code": "OFFER_EXPIRED"},
        )
    if order.status != OrderStatus.READY or order.assigned_rider_id is not None:
        offer.status = OfferStatus.CANCELLED
        await db.commit()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Order is already assigned or no longer READY",
            headers={"X-Error-Code": "ORDER_UNAVAILABLE"},
        )

    # Re-check capacity while holding the Rider lock
    active_count = await db.scalar(
        select(func.count(Assignment.id)).where(
            Assignment.rider_id == rider_id,
            Assignment.completed_at.is_(None),
        )
    )
    if (active_count or 0) >= rider.capacity:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Rider has reached maximum capacity",
            headers={"X-Error-Code": "RIDER_AT_CAPCITY"},
        )

    # Commit atomic assignment (backed by partial unique index uq_active_assignment_per_order)
    db.add(Assignment(order_id=order.id, rider_id=rider_id))
    order.assigned_rider_id = rider_id
    offer.status = OfferStatus.ACCEPTED

    await db.execute(
        update(RiderOffer).where(
            RiderOffer.order_id == order.id,
            RiderOffer.id != offer.id,
            RiderOffer.status == OfferStatus.PENDING
        )
        .values(status=OfferStatus.CANCELLED)
    )
    db.add(
        OrderEvent(
            order_id=order.id,
            event_type="RIDER_ASSIGNED",
            payload={"rider_id": rider_id, "offer_id": offer.id},
        )
    )
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Order was already assigned",
            headers={"X-Error-Code": "DOUBLE_ASSIGNMENT_PREVENTED"},
        )

    # Notify live tracking channel
    await redis_client.publish(
        f"order:{order.id}:track",
        json.dumps({"event": "assigned", "order_id": order.id, "rider_id": rider_id}),
    )
    return {"status": "accepted", "order_id": order.id, "rider_id": rider_id, "offer_id": offer.id}
