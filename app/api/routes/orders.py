from fastapi import APIRouter, Depends, Header, HTTPException, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from typing import Annotated

from app.api.deps import TokenUser, get_current_user, require_roles
from app.core.redis import arq_pool
from app.db.database import get_db
from app.models.core import Order, OrderStatus, Restaurant, Rider
from app.models.user import UserRole
from app.schemas.order import CreateOrderRequest, OrderResponse, UpdateOrderStatusRequest
from app.services.order_service import create_order_idempotent, transition_order_status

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

    # Dispatch happens OUTSIDE the DB transaction and OUTSIDE the HTTP request
    if order.status == OrderStatus.READY and arq_pool is not None:
        await arq_pool.enqueue_job("ping_job", f"dispatch:{order.id}")

    return order
