import hashlib
import hmac
import json
import time
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.database import get_db
from app.models.core import Order, OrderEvent, Payment, PaymentStatus

router = APIRouter(prefix="/api/payments", tags=["payments"])
REPLAY_TOLERANCE_SECONDS = 300  # 5 minutes

def _verify_signature(raw_body: bytes, sig_header: str | None) -> None:
    if not sig_header:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing X-Signature header",
            headers={"X-Error-Code": "INVALID_SIGNATURE"},
        )
    parts: dict[str, str] = {}
    for item in sig_header.split(","):
        if "=" in item:
            k, v = item.strip().split("=", 1)
            parts[k] = v
    timestamp_str = parts.get("t")
    provided_sig = parts.get("v1")
    if not timestamp_str or not provided_sig:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Malformed X-Signature header",
            headers={"X-Error-Code": "INVALID_SIGNATURE"},
        )

    try:
        timestamp = int(timestamp_str)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid signature timestamp",
            headers={"X-Error-Code": "INVALID_SIGNATURE"},
        )

    # Replay protection: reject stale or far-future timestamps
    if abs(int(time.time()) - timestamp) > REPLAY_TOLERANCE_SECONDS:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Webhook timestamp outside tolerance window",
            headers={"X-Error-Code": "WEBHOOK_REPLAY_EXPIRED"},
        )

    signed_payload = f"{timestamp}.".encode("utf-8") + raw_body
    expected_sig = hmac.new(
        settings.payment_webhook_secret.encode("utf-8"),
        signed_payload,
        hashlib.sha256,
    ).hexdigest()

    # Constant-time comparision prevents timing attacks
    if not hmac.compare_digest(expected_sig, provided_sig):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Webhook signature verification failed",
            headers={"X-Error-Code": "INVALID_SIGNATURE"},
        )

@router.post("/webhook")
async def payment_webhook(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    x_signature: Annotated[str | None, Header(alias="X-Signature")] = None,
):
    raw_body = await request.body()
    _verify_signature(raw_body, x_signature)

    try:
        payload = json.loads(raw_body)
        event_id = str(payload["id"])
        event_type = str(payload["type"])
        data = payload["data"]
        order_id = str(data["order_id"])
        amount = Decimal(str(data["amount"]))
    except (ValueError, KeyError, TypeError):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid webhook payload",
            headers={"X-Error-Code": "INVALID_WEBHOOK_PAYLOAD"},
        )

    # Fast duplicate check
    existing = await db.execute(select(Payment).where(Payment.provider_event_id == event_id))
    if existing.scalar_one_or_none():
        return {"status": "already_processed", "event_id": event_id}

    res = await db.execute(select(Order).where(Order.id == order_id).with_for_update())
    order = res.scalar_one_or_none()
    if not order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found",
            headers={"X-Error-Code": "ORDER_NOT_FOUND"},
        )
    pay_status = PaymentStatus.SUCCEEDED if event_type == "payment.succeeded" else PaymentStatus.FAILED
    db.add(
        Payment(
            order_id=order.id,
            provider_event_id=event_id,
            amount=amount,
            status=pay_status,
        )
    )

    if pay_status == PaymentStatus.SUCCEEDED:
        order.payment_status = PaymentStatus.SUCCEEDED
        db.add(
            OrderEvent(
                order_id=order.id,
                event_type="PAYMENT_SUCCEEDED",
                payload={"event_id": event_id, "amount": str(amount)},
            )
        )
    else:
        db.add(
            OrderEvent(
                order_id=order.id,
                event_type="PAYMENT_FAILED",
                payload={"event_id": event_id, "amount": str(amount)},
            )
        )

    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        return {"status": "already_processed", "event_id": event_id}
    return {"status": "processed", "event_id": event_id, "order_id": order.id}
