from datetime import datetime
from decimal import Decimal
from pydantic import BaseModel, ConfigDict, Field
from app.models.core import OrderStatus, PaymentStatus

class OrderItemIn(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    quantity: int = Field(gt=0, default=1)
    price: Decimal = Field(gt=0)

class CreateOrderRequest(BaseModel):
    restaurant_id: str
    items: list[OrderItemIn] = Field(min_length=1)
    dropoff_lat: float = Field(ge=-90, le=90)
    dropoff_lng: float = Field(ge=-180, le=180)

class UpdateOrderStatusRequest(BaseModel):
    status: OrderStatus

class OrderResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    customer_id: str
    restaurant_id: str
    assigned_rider_id: str | None
    status: OrderStatus
    payment_status: PaymentStatus
    total: float
    dropoff_lat: float
    dropoff_lng: float
    items: list
    created_at: datetime
    updated_at: datetime
    