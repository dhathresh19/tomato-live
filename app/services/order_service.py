from datetime import datetime, UTC
from decimal import Decimal
from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import TokenUser
from app.models.core import (
    Assignment,
    IdempotencyKey,
    Order,
    OrderEvent,
    OrderStatus,
    PaymentStatus,
    Restaurant,
    Rider,
)
from app.models.user import UserRole
from app.schemas.order import CreateOrderRequest

ALLOWED_TRANSITIONS: dict[OrderStatus, set[OrderStatus]] = {
    OrderStatus.PLACED: {OrderStatus.ACCEPTED, OrderStatus.CANCELLED},
    OrderStatus.ACCEPTED: {OrderStatus.READY, OrderStatus.CANCELLED},
    OrderStatus.READY: {OrderStatus.PICKED_UP, OrderStatus.CANCELLED},
    OrderStatus.PICKED_UP: {OrderStatus.DELIVERED},
    OrderStatus.DELIVERED: set(),
    OrderStatus.CANCELLED: set(),
}

async def create_order_idempotent(db: AsyncSession, customer_id: str, idempotency_key: str, data: CreateOrderRequest) -> tuple[Order, bool]:
    """Returns (order, created_flag). Safe under concurrent duplicate requests."""
    existing = await db.execute(
        select(Order)
        .join(IdempotencyKey, IdempotencyKey.order_id == Order.id)
        .where(
            IdempotencyKey.customer_id == customer_id,
            IdempotencyKey.key == idempotency_key,
        )
    )
    if found := existing.scalar_one_or_none():
        return found, False

    restaurant = await db.get(Restaurant, data.restaurant_id)
    if not restaurant:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Restaurant not found",
            headers={"X-Error-Code": "RESTAURANT_NOT_FOUND"},
        )
    total = sum((item.price * item.quantity for item in data.items), Decimal("0.00"))
    items_json = [item.model_dump(mode="json") for item in data.items]

    order = Order(
        customer_id=customer_id,
        restaurant_id=data.restaurant_id,
        status=OrderStatus.PLACED,
        payment_status=PaymentStatus.PENDING,
        total=total,
        dropoff_lat=data.dropoff_lat,
        dropoff_lng=data.dropoff_lng,
        items=items_json,
    )
    db.add(order)
    await db.flush()    # generates order.id (UUIDv7) without committing yet

    db.add(IdempotencyKey(customer_id=customer_id, key=idempotency_key, order_id=order.id))
    db.add(OrderEvent(order_id=order.id, event_type="ORDER_PLACED", payload={"total": str(total)}))

    try:
        await db.commit()
        await db.refresh(order)
        return order, True
    except IntegrityError:
        await db.rollback()
        # Race lost: another identical request commited first -> return that order
        retry = await db.execute(
            select(Order)
            .join(IdempotencyKey, IdempotencyKey.order_id == Order.id)
            .where(
                IdempotencyKey.customer_id == customer_id,
                IdempotencyKey.key == idempotency_key,
            )
        )
        if winner := retry.scalar_one_or_none():
            return winner, True
        raise

async def transition_order_status(db: AsyncSession, order_id: str, new_status: OrderStatus, actor: TokenUser,) -> Order:
    # Lock the order row so concurrent status updates cannot race
    result = await db.execute(
        select(Order)
        .where(Order.id == order_id)
        .with_for_update()
    )
    order = result.scalar_one_or_none()
    if not order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found",
            headers={"X-Error-Code": "ORDER_NOT_FOUND"},
        )

    # Role + ownership + business rules per target state
    if new_status in (OrderStatus.ACCEPTED, OrderStatus.READY):
        await _require_restaurant_owner_or_admin(db, order, actor)
        if new_status == OrderStatus.ACCEPTED and order.payment_status != PaymentStatus.SUCCEEDED:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Order cannot be accepted before payment succeeds",
                headers={"X-Error-Code": "PAYMENT_REQUIRED"},
            )
    elif new_status in (OrderStatus.PICKED_UP, OrderStatus.DELIVERED):
        await _require_assigned_rider_or_admin(db, order, actor)

    elif new_status == OrderStatus.CANCELLED:
        if order.status == OrderStatus.PLACED:
            if actor.role == UserRole.CUSTOMER and order.customer_id != actor.id:
                _forbid("Not your order")
            elif actor.role == UserRole.RESTAURANT:
                await _require_restaurant_owner_or_admin(db, order, actor)
            elif actor.role not in (UserRole.CUSTOMER, UserRole.RESTAURANT, UserRole.ADMIN):
                _forbid("Only customer, restaurant, or admin can cancel a PLACED order")
        else:
            # ACCEDPED or READY: restaurant or admin only
            await _require_restaurant_owner_or_admin(db, order, actor)

    old_status = order.status
    order.status = new_status

    # Free rider capaciry when delivered or cancelled after assignment
    if new_status in (OrderStatus.DELIVERED, OrderStatus.CANCELLED):
        active = await db.execute(
            select(Assignment)
            .where(
                Assignment.order_id == order.id,
                Assignment.completed_at.is_(None),
            )
        )
        if assignment := active.scalar_one_or_none():
            assignment.completed_at = datetime.now(UTC)
    db.add(
        OrderEvent(
            order_id=order.id,
            event_type=f"STATUS_{new_status.value}",
            payload={"from": old_status.value, "to": new_status.value, "actor_role": actor.role.value},
        )
    )
    await db.commit()
    await db.refresh(order)
    return order

async def _require_restaurant_owner_or_admin(db: AsyncSession, order: Order, actor: TokenUser) -> None:
    if actor.role == UserRole.ADMIN:
        return
    if actor.role != UserRole.RESTAURANT:
        _forbid("Restaurant role required")
    restaurant = await db.get(Restaurant, order.restaurant_id)
    if not restaurant or restaurant.user_id != actor.id:
        _forbid("Not the restaurant for this order")

async def _require_assigned_rider_or_admin(db: AsyncSession, order: Order, actor: TokenUser) -> None:
    if actor.role == UserRole.ADMIN:
        return
    if actor.role != UserRole.RIDER:
        _forbid("Rider role required")
    rider = await db.execute(select(Rider).where(Rider.user_id == actor.id))
    rider_obj = rider.scalar_one_or_none()
    if not rider_obj or rider_obj.id != order.assigned_rider_id:
        _forbid("You are not the assigned rider for this order")

def _forbid(msg: str) -> None:
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=msg,
        headers={"X-Error-Code": "FORBIDDEN"}
    )