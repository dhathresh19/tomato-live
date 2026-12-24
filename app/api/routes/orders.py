from fastapi import APIRouter, Depends, Header, HTTPException, Response, status, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from typing import Annotated
import asyncio
import json

from app.api.deps import TokenUser, get_current_user, require_roles
from app.core import redis as redis_mod
from app.db.database import get_db
from app.models.core import Order, OrderStatus, Restaurant, Rider
from app.models.user import UserRole
from app.schemas.order import CreateOrderRequest, OrderResponse, UpdateOrderStatusRequest
from app.services.order_service import create_order_idempotent, transition_order_status
from app.services.location_service import get_rider_location
from app.services.tracking_service import estimate_eta_minutes

router = APIRouter(prefix="/api/orders", tags=["orders"])

@router.post("", response_model=OrderResponse)
async def create_order(
    body: CreateOrderRequest, 
    response: Response,
    user: Annotated[TokenUser, Depends(require_roles(UserRole.CUSTOMER, UserRole.ADMIN))],
    db: Annotated[AsyncSession, Depends(get_db)],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
):
    if not idempotency_key or not idempotency_key.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Idempotency-Key header is required",
            headers={"X-Error-Code": "MISSING_IDEMPOTENCY_KEY"},
        )
    order, created = await create_order_idempotent(db, user.id, idempotency_key.strip(), body)
    response.status_code = status.HTTP_201_CREATED if created else status.HTTP_200_OK
    return order

@router.get("/{order_id}", response_model=OrderResponse)
async def get_order(
    order_id: str,
    user: Annotated[TokenUser, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)]
):
    order = await db.get(Order, order_id)
    if not order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found",
            headers={"X-Error-Code": "ORDER_NOT_FOUND"},
        )
    _forbidden = HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Forbidden",
        headers={"X-Error-Code": "FORBIDDEN"},
    )
    if user.role == UserRole.CUSTOMER and order.customer_id != user.id:
        raise _forbidden
    if user.role == UserRole.RESTAURANT:
        restaurant = await db.get(Restaurant, order.restaurant_id)
        if not restaurant or restaurant.user_id != user.id:
            raise _forbidden
    if user.role == UserRole.RIDER:
        res = await db.execute(select(Rider).where(Rider.user_id == user.id))
        rider = res.scalar_one_or_none()
        if not rider or rider.id != order.assigned_rider_id:
            raise _forbidden
    return order

@router.post("/{order_id}/status", response_model=OrderResponse)
async def update_order_status(
    order_id: str,
    body: UpdateOrderStatusRequest,
    user: Annotated[TokenUser, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    order = await transition_order_status(db, order_id, body.status, user)
    await redis_mod.redis_client.publish(
        f"order:{order.id}:track",
        json.dumps({"event": "status", "order_id": order.id, "status": order.status.value}),
    )

    # Dispatch happens OUTSIDE the DB transaction and OUTSIDE the HTTP request
    if order.status == OrderStatus.READY and redis_mod.arq_pool is not None:
        await redis_mod.arq_pool.enqueue_job("dispatch_order", order.id)

    return order

def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"

@router.get("/{order_id}/track")
async def track_order(
    order_id: str, 
    request: Request,
    user: Annotated[TokenUser, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    order = await db.get(Order, order_id)
    if not order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found",
            headers={"X-Error-Code": "ORDER_NOT_FOUND"},
        )
    if user.role == UserRole.CUSTOMER and order.customer_id != user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden",
            headers={"X-Error-Code": "FORBIDDEN"},
        )
    if user.role == UserRole.RESTAURANT:
        rest = await db.get(Restaurant, order.restaurant_id)
        if not rest or rest.user_id != user.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Forbidden",
                headers={"X-Error-Code": "FORBIDDEN"},
            )
    dest_lat, dest_lng = order.dropoff_lat, order.dropoff_lng
    initial_status = order.status.value
    initial_rider_id = order.assigned_rider_id
    initial_loc = await get_rider_location(initial_rider_id) if initial_rider_id else None

    async def event_stream():
        # 1. Send immediate snapshot so client doesn't wait for the next ping
        snapshot = {"order_id": order_id, "status": initial_status, "rider_id": initial_rider_id}
        if initial_loc:
            dist_km, eta_min = estimate_eta_minutes(initial_loc["lat"], initial_loc["lng"], dest_lat, dest_lng)
            snapshot.update({
                "lat": initial_loc["lat"],
                "lng": initial_loc["lng"],
                "distance_km": dist_km,
                "eta_minutes": eta_min,
            })
        yield _sse("snapshot", snapshot)

        if initial_status in (OrderStatus.DELIVERED.value, OrderStatus.CANCELLED.value):
            return

        # 2. Subscribe to Redis Pub/Sub for live updates
        pubsub = redis_mod.redis_client.pubsub()
        channel = f"order:{order_id}:track"
        await pubsub.subscribe(channel)
        try:
            while True:
                if await request.is_disconnected():
                    break
                msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                if msg and msg["type"] == "message":
                    payload = json.loads(msg["data"])
                    ev = payload.get("event", "update")
                    if ev == "location":
                        dist_km, eta_min = estimate_eta_minutes(payload["lat"], payload["lng"], dest_lat, dest_lng)
                        payload["distance_km"] = dist_km
                        payload["eta_minutes"] = eta_min
                    yield _sse(ev, payload)
                    if ev == "status" and payload.get("status") in (OrderStatus.DELIVERED.value, OrderStatus.CANCELLED.value):
                        break
                else:
                    # Keep-alive comment prevents idle proxy timeouts
                    yield ": keep-alive\n\n"
                    await asyncio.sleep(0.5)
        finally:
            await pubsub.unsubscribe(channel)
            await pubsub.close()

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
