"""Request and response models (these also drive the OpenAPI docs at /docs).

Request models are deliberately forgiving about field names (lat/latitude, qty/quantity,
restaurantId/restaurant_id, ...) and ignore unknown fields, because the brief does not define the order
body and clients may use a slightly different shape. Values are strictly validated.
"""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from app.models import ORDER_STATUSES

STATUS_ALIASES = {
    "CANCELED": "CANCELLED",
    "CANCEL": "CANCELLED",
    "PICKEDUP": "PICKED_UP",
    "PICKED": "PICKED_UP",
    "PICKUP": "PICKED_UP",
    "OUT_FOR_DELIVERY": "PICKED_UP",
    "CONFIRMED": "ACCEPTED",
    "ACCEPT": "ACCEPTED",
    "PREPARED": "READY",
    "COMPLETED": "DELIVERED",
    "DELIVER": "DELIVERED",
}


def _no_control_characters(value: str) -> str:
    if any(ord(ch) < 32 and ch not in "\n\r\t" for ch in value):
        raise ValueError("must not contain control characters")
    return value


# Text a person typed: surrounding spaces removed, and nothing Postgres cannot store.
Text = Annotated[str, StringConstraints(strip_whitespace=True), AfterValidator(_no_control_characters)]


def normalize_status(value: str) -> str:
    v = str(value).strip().upper().replace("-", "_").replace(" ", "_")
    v = STATUS_ALIASES.get(v, v)
    if v not in ORDER_STATUSES:
        raise ValueError(f"status must be one of {', '.join(ORDER_STATUSES)}")
    return v


class Point(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    lat: float = Field(ge=-85.05, le=85.05, validation_alias=AliasChoices("lat", "latitude"))
    lng: float = Field(ge=-180, le=180, validation_alias=AliasChoices("lng", "lon", "long", "longitude"))


class ErrorDetail(BaseModel):
    code: str
    message: str
    details: Any = None
    request_id: str | None = None


class ErrorResponse(BaseModel):
    error: ErrorDetail


# ---------- auth ----------


class RegisterIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    role: Literal["customer", "restaurant", "rider"]
    name: Text = Field(min_length=1, max_length=120)
    email: str = Field(min_length=3, max_length=255, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    password: str = Field(min_length=8, max_length=128)
    location: Point | None = None
    capacity: int = Field(default=2, ge=1, le=10, description="Riders only")
    prep_minutes: int = Field(default=15, ge=1, le=120, description="Restaurants only")
    auto_accept: bool = Field(default=False, description="Restaurants only: confirm paid orders automatically")


class LoginIn(BaseModel):
    email: str = Field(min_length=3, max_length=255)
    password: str = Field(min_length=1, max_length=128)


class TokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user_id: str
    role: str


class MeOut(BaseModel):
    id: str
    role: str
    name: str
    email: str | None = None


# ---------- eval hook ----------


class ActorsIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    riders: int = Field(default=0, ge=0, le=2000)
    restaurants: int = Field(default=0, ge=0, le=500)
    customers: int = Field(default=0, ge=0, le=5000)
    near: Point = Field(default_factory=lambda: Point(lat=12.9716, lng=77.5946))
    rider_capacity: int = Field(default=2, ge=1, le=10)
    radius_km: float = Field(default=3.0, gt=0, le=50)


class RiderActor(BaseModel):
    id: str
    token: str
    capacity: int
    lat: float
    lng: float


class Actor(BaseModel):
    id: str
    token: str
    name: str | None = None
    lat: float | None = None
    lng: float | None = None


class ActorsOut(BaseModel):
    riders: list[RiderActor]
    restaurants: list[Actor]
    customers: list[Actor]


# ---------- orders ----------


class OrderItemIn(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    name: Text = Field(
        default="Item", min_length=1, max_length=200, validation_alias=AliasChoices("name", "title", "item", "dish")
    )
    price: Decimal | None = Field(
        default=None, ge=0, le=100_000, validation_alias=AliasChoices("price", "unit_price", "unitPrice", "amount", "cost")
    )
    quantity: int = Field(default=1, ge=1, le=100, validation_alias=AliasChoices("quantity", "qty", "count"))
    menu_item_id: Text | None = Field(
        default=None, max_length=100, validation_alias=AliasChoices("menu_item_id", "menuItemId", "item_id", "id", "sku")
    )

    @field_validator("menu_item_id", mode="before")
    @classmethod
    def _id_to_str(cls, v: Any) -> Any:
        return None if v is None else str(v)


class OrderCreate(BaseModel):
    model_config = ConfigDict(
        extra="ignore",
        populate_by_name=True,
        json_schema_extra={
            "example": {
                "restaurant_id": "3f0e4c7e-8a4b-4f43-9a7e-2a1f6b0c9d11",
                "items": [{"name": "Masala Dosa", "price": 120, "quantity": 2}],
                "delivery": {"lat": 12.9352, "lng": 77.6245},
                "notes": "Ring the bell",
            }
        },
    )

    restaurant_id: uuid.UUID = Field(validation_alias=AliasChoices("restaurant_id", "restaurantId", "restaurant"))
    items: list[OrderItemIn] = Field(default_factory=list, max_length=100)
    delivery: Point | None = Field(
        default=None,
        validation_alias=AliasChoices("delivery", "dropoff", "delivery_location", "drop", "address", "location"),
        description="Where to deliver. Defaults to the customer's saved location.",
    )
    delivery_lat: float | None = Field(default=None, ge=-85.05, le=85.05, validation_alias=AliasChoices("delivery_lat", "dropoff_lat", "lat"))
    delivery_lng: float | None = Field(default=None, ge=-180, le=180, validation_alias=AliasChoices("delivery_lng", "dropoff_lng", "lng", "lon"))
    total: Decimal | None = Field(
        default=None,
        ge=0,
        le=1_000_000,
        validation_alias=AliasChoices("total", "amount", "total_amount"),
        description="Test mode only, and only when no item has a price. Otherwise the server computes the total.",
    )
    notes: Text | None = Field(default=None, max_length=500)
    customer_id: uuid.UUID | None = Field(default=None, description="Admins only: place the order for this customer")

    @model_validator(mode="after")
    def _something_was_ordered(self) -> "OrderCreate":
        if not self.items and ("items" in self.model_fields_set or self.total is None):
            raise ValueError("Add at least one item")
        return self

    @field_validator("items", mode="before")
    @classmethod
    def _plain_strings_are_items(cls, v: Any) -> Any:
        if isinstance(v, list):
            return [{"name": item} if isinstance(item, str) else item for item in v]
        return v


class StatusChange(BaseModel):
    model_config = ConfigDict(
        extra="ignore",
        populate_by_name=True,
        json_schema_extra={"example": {"status": "ACCEPTED"}},
    )

    status: str = Field(validation_alias=AliasChoices("status", "state", "to", "new_status"))
    reason: Text | None = Field(default=None, max_length=255)

    @field_validator("status")
    @classmethod
    def _normalize(cls, v: str) -> str:
        return normalize_status(v)


class RiderView(BaseModel):
    id: str
    lat: float | None = None
    lng: float | None = None
    speed_kmh: float | None = None
    heading: float | None = None
    updated_at: str | None = None
    online: bool | None = None


class EtaView(BaseModel):
    seconds: int
    minutes: int
    at: str
    stage: str


class OrderOut(BaseModel):
    id: str
    status: str
    total: float
    currency: str
    payment_status: str
    amount_paid: float = Field(description="All payments for this order together")
    refund_due: float = Field(description="Owed back to the customer: paid twice or too much, or paid for a cancelled order")
    customer_id: str | None = Field(description="Riders see it only while the order is theirs")
    restaurant_id: str
    rider_id: str | None
    items: list[dict[str, Any]]
    pickup: dict[str, float]
    dropoff: dict[str, float] | None = Field(description="Null for a rider once the order is finished")
    prep_minutes: int
    notes: str | None = None
    created_at: datetime
    updated_at: datetime | None = None
    promised_at: datetime | None = None
    paid_at: datetime | None = None
    accepted_at: datetime | None = None
    ready_at: datetime | None = None
    assigned_at: datetime | None = None
    picked_up_at: datetime | None = None
    delivered_at: datetime | None = None
    cancelled_at: datetime | None = None
    cancel_reason: str | None = None
    rider: RiderView | None = None
    eta: EtaView | None = None
    eta_seconds: int | None = None
    eta_minutes: int | None = None
    tracking_url: str


class OrderList(BaseModel):
    orders: list[OrderOut]


class OrderEventOut(BaseModel):
    type: str
    from_status: str | None = None
    to_status: str | None = None
    actor_role: str | None = None
    data: dict[str, Any] = {}
    created_at: datetime


class TimelineOut(BaseModel):
    order_id: str
    events: list[OrderEventOut]


# ---------- riders ----------


class LocationPing(BaseModel):
    model_config = ConfigDict(
        extra="ignore",
        populate_by_name=True,
        json_schema_extra={"example": {"lat": 12.9716, "lng": 77.5946, "speed_kmh": 18.5, "heading": 90}},
    )

    lat: float = Field(ge=-85.05, le=85.05, validation_alias=AliasChoices("lat", "latitude"))
    lng: float = Field(ge=-180, le=180, validation_alias=AliasChoices("lng", "lon", "long", "longitude"))
    speed_kmh: float | None = Field(default=None, ge=0, le=200, validation_alias=AliasChoices("speed_kmh", "speed"))
    heading: float | None = Field(default=None, ge=0, le=360, validation_alias=AliasChoices("heading", "bearing"))


class PingOut(BaseModel):
    rider_id: str
    status: str
    lat: float
    lng: float
    speed_kmh: float
    active_orders: int
    received_at: str


class OfferOut(BaseModel):
    offer_id: str
    order_id: str
    status: str
    expires_at: datetime
    expires_in_seconds: float
    pickup: dict[str, float]
    dropoff: dict[str, float]
    distance_km: float
    batched: bool
    total: float


class OffersOut(BaseModel):
    offers: list[OfferOut]


class AcceptOut(BaseModel):
    offer_id: str
    order_id: str
    rider_id: str
    status: str
    order: OrderOut


class DeclineOut(BaseModel):
    offer_id: str
    order_id: str
    status: str


class RouteStop(BaseModel):
    order_id: str
    type: Literal["pickup", "drop"]
    lat: float
    lng: float


class RiderStatusOut(BaseModel):
    id: str
    name: str
    status: Literal["online", "offline"]
    capacity: int
    active_orders: int
    open_offers: int
    location: RiderView | None = None
    last_seen_seconds_ago: float | None = None
    route: list[RouteStop] = Field(default=[], description="Where to go next, in order (two orders on one route are combined)")


# ---------- restaurants ----------


class MenuItem(BaseModel):
    id: Text = Field(min_length=1, max_length=100)
    name: Text = Field(min_length=1, max_length=200)
    price: Decimal = Field(gt=0, le=100_000, decimal_places=2)


class MenuIn(BaseModel):
    model_config = ConfigDict(json_schema_extra={"example": {"items": [{"id": "dosa", "name": "Masala Dosa", "price": 120}]}})

    items: list[MenuItem] = Field(min_length=1, max_length=500)

    @model_validator(mode="after")
    def _unique(self) -> "MenuIn":
        for field in ("id", "name"):
            values = [getattr(item, field).lower() for item in self.items]
            if len(set(values)) != len(values):
                raise ValueError(f"two menu items share the same {field}")
        return self


class MenuItemOut(BaseModel):
    id: str
    name: str
    price: float


class MenuOut(BaseModel):
    restaurant_id: str
    items: list[MenuItemOut]


# ---------- ops ----------


class TakeBackIn(BaseModel):
    reason: Text | None = Field(default=None, max_length=255)


# ---------- payments ----------


class WebhookOut(BaseModel):
    received: bool
    event_id: str
    outcome: str
    order_id: str | None = None
    order_status: str | None = None
    payment_status: str | None = None
    duplicate: bool = False


class MockPayIn(BaseModel):
    order_id: uuid.UUID
    amount: Decimal | None = None


# ---------- support ----------


class SupportAsk(BaseModel):
    model_config = ConfigDict(
        extra="ignore",
        populate_by_name=True,
        json_schema_extra={"example": {"order_id": "3f0e4c7e-8a4b-4f43-9a7e-2a1f6b0c9d11", "question": "Where is my order?"}},
    )

    question: Text = Field(
        min_length=1, max_length=1000, validation_alias=AliasChoices("question", "message", "query", "text", "q")
    )
    order_id: uuid.UUID | None = Field(default=None, validation_alias=AliasChoices("order_id", "orderId", "order"))


class DelayReason(BaseModel):
    code: str
    label: str
    detail: str
    severity: int


class DelayReport(BaseModel):
    is_late: bool
    at_risk: bool
    minutes_late: int
    promised_at: datetime | None
    primary: DelayReason | None
    reasons: list[DelayReason]


class SupportAnswer(BaseModel):
    answer: str
    order_id: str | None
    status: str | None = Field(description="The real status from the database, never generated text")
    eta_minutes: int | None = None
    delay: DelayReport | None = None
    tools_used: list[str]
    source: Literal["claude", "fallback"]
    model: str | None = None
