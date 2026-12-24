from datetime import datetime, UTC
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.core import OfferStatus, Order, OrderEvent, OrderStatus, PaymentStatus, RiderOffer
from app.services.location_service import get_rider_location
from app.services.tracking_service import estimate_eta_minutes

async def tool_get_order_status(db: AsyncSession, order: Order) -> dict:
    res = await db.execute(
        select(OrderEvent)
        .where(OrderEvent.order_id == order.id)
        .order_by(OrderEvent.created_at.desc())
        .limit(1)
    )
    latest = res.scalar_one_or_none()
    return {
        "order_id": order.id,
        "status": order.status.value,
        "payment_status": order.payment_status.value,
        "assigned_rider_id": order.assigned_rider_id,
        "last_event": latest.event_type if latest else None,
        "updated_at": order.updated_at.isoformat(),
    }

async def tool_get_latest_rider_location(order: Order) -> dict | None:
    if not order.assigned_rider_id:
        return None
    return await get_rider_location(order.assigned_rider_id)

def tool_calculate_delivery_eta(order: Order, loc: dict | None) -> dict | None:
    if not loc or order.status in (OrderStatus.DELIVERED, OrderStatus.CANCELLED):
        return None
    dist_km, eta_min = estimate_eta_minutes(loc["lat"], loc["lng"], order.dropoff_lat, order.dropoff_lng)
    return {"distance_km": dist_km, "eta_minutes": eta_min}

async def tool_get_order_delay_reason(db: AsyncSession, order: Order) -> dict:
    """Deterministic ops delay classifier grounded in real DB events & offers."""
    now = datetime.now(UTC)
    age_minutes = max(0, int((now - order.updated_at).total_seconds() // 60))

    expired_offers = await db.scalar(
        select(func.count(RiderOffer.id)).where(
            RiderOffer.order_id == order.id,
            RiderOffer.status == OfferStatus.EXPIRED,
        )
    )
    expired_offers = expired_offers or 0
    def response_body(code: str, detail: str, expired_offers: int = expired_offers):
        return {
            "code": code,
            "detail": detail,
            "expired_offers": expired_offers,
        }
    
    if order.status == OrderStatus.DELIVERED:
        return response_body("DELIVERED", "Order has already been delivered.")
    if order.status == OrderStatus.CANCELLED:
        return response_body("CANCELLED", "Order was cancelled.")
    if order.status == OrderStatus.PLACED and order.payment_status != PaymentStatus.SUCCEEDED:
        return response_body("PAYMENT_PENDING", "Waiting for payment confirmation before the restaurant can accept")
    if order.status == OrderStatus.ACCEPTED and age_minutes >= 15:
        return response_body("RESTAURANT_PREP_DELAY", f"Restaurant has been preparing this order for {age_minutes} minutes.")
    if order.status == OrderStatus.READY and order.assigned_rider_id is None:
        if expired_offers > 0:
            return response_body("RIDER_OFFER_TIMEOUTS", f"{expired_offers} rider offer(s) timed out; dispatch is offering the next nearest rider.")
        if age_minutes >= 2:
            return response_body("NO_RIDER_AVAILABLE", f"Order has been ready for {age_minutes} minutes, waiting for an available nearby rider.")
    if order.status == OrderStatus.PICKED_UP and age_minutes >= 25:
        return response_body("DELIVERY_IN_TRANSIT_DELAY", f"Order has been in transit for {age_minutes} minutes.")
    return response_body("ONLINE", f"Order is progressing normally in status {order.status.value}")

async def answer_support_question(db: AsyncSession, order: Order, question: str) -> dict:
    # Always ground the answer in real tool outputs
    status_data = await tool_get_order_status(db, order)
    loc_data = await tool_get_latest_rider_location(order)
    eta_data = tool_calculate_delivery_eta(order, loc_data)
    delay_data = await tool_get_order_delay_reason(db, order)

    tool_calls = [
        {"tool": "get_order_status", "result": status_data},
        {"tool": "get_latest_rider_location", "result": loc_data},
        {"tool": "calculate_delivery_eta", "result": eta_data},
        {"tool": "get_order_delay_reason", "result": delay_data},
    ]

    q = question.lower()
    is_late_q = any(w in q for w in ("late", "delay", "slow", "why", "taking so long"))
    if is_late_q:
        answer = f"Your order is currently {order.status.value}. {delay_data['detail']}."
        if eta_data:
            answer += f" Estimated arrival: ~{eta_data['eta_mimutes']} min {eta_data['distance_km']} km away."
    else:
        if order.status == OrderStatus.DELIVERED:
            answer = "Ypur order has been DELIVERED."
        elif order.status == OrderStatus.CANCELLED:
            answer = "Your order was CANCELLED."
        elif eta_data:
            answer = (
                f"Your order is currently {order.status.value}. "
                f"Your rider is {eta_data['distance_km']} km away, "
                f"With an estimated ETA of {eta_data['eta_mimutes']} minutes(s)."
            )
        elif order.assigned_rider_id:
            answer = f"Your order is currently {order.status.value} with a rider assigned (no recent GPS ping yet)."
        else:
            answer = f"Your order is currently {order.status.value}. {delay_data['detail']}"

    return {
        "order_id": order.id,
        "status": order.status.value,
        "answer": answer,
        "delay_reason": delay_data["code"],
        "eta_minutes": eta_data["eta_minutes"] if eta_data else None,
        "tool_calls": tool_calls,
    }
