from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from typing import Annotated

from app.api.deps import TokenUser, get_current_user
from app.db.database import get_db
from app.models.core import Order, Restaurant, Rider
from app.models.user import UserRole
from app.services.support_service import answer_support_question

router = APIRouter(prefix="/api/support", tags=["support"])

class SupportAskRequest(BaseModel):
    order_id: str
    question: str = Field(min_length=1, max_length=500)


@router.post("/ask")
async def ask_support(
    body: SupportAskRequest,
    user: Annotated[TokenUser, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    order = await db.get(Order, body.order_id)
    if not order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found",
            headers={"X-Error-Code": "ORDER_NOT_FOUND"},
        )

    # Authorization: only order participants or admin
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
    if user.role == UserRole.RIDER:
        res = await db.execute(select(Rider).where(Rider.user_id == user.id))
        rider = res.scalar_one_or_none()
        if not rider or order.assigned_rider_id != rider.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Forbidden",
                headers={"X-Error-Code": "FROBIDDEN"},
            )
    return await answer_support_question(db, order, body.question)
