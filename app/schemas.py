"""Request and response models (these also drive the OpenAPI docs at /docs).

Request models are deliberately forgiving about names (qty/quantity, dropLocation/delivery, ...; see
app/core/forgiving.py) and ignore fields they do not know, because the brief does not define the order body and
clients may use a different shape. Values are strictly validated.
"""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from app.core.forgiving import LAT, LNG, find_point, find_text, plain, rename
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
    model_config = ConfigDict(extra="ignore")

    lat: float = Field(ge=-85.05, le=85.05)
    lng: float = Field(ge=-180, le=180)

    @model_validator(mode="before")
    @classmethod
    def _however_it_is_written(cls, data: Any) -> Any:
        return find_point(data, strict=True) or data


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
    expires_in: int  # seconds; renew before that with POST /api/auth/refresh
    refresh_token: str
    user_id: str
    role: str


class RefreshIn(BaseModel):
    refresh_token: str = Field(min_length=20, max_length=200)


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
    # The rest is not in the contract. It is for our own pages and scripts.
    radius_km: float | None = Field(default=None, gt=0, le=50, description="Scatter everybody this far around `near`")
    online: bool = Field(default=True, description="false leaves the riders offline until their first ping")
    details: bool = Field(default=False, description="Also say what they are called and where they are")


class Actor(BaseModel):
    id: str
    token: str
    name: str | None = None
    lat: float | None = None
    lng: float | None = None


class RiderActor(Actor):
    capacity: int


class ActorsOut(BaseModel):
    riders: list[RiderActor]
    restaurants: list[Actor]
    customers: list[Actor]


# ---------- orders ----------


class OrderItemIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: Text = Field(default="Item", min_length=1, max_length=200)
    price: Decimal | None = Field(default=None, ge=0, le=100_000)
    quantity: int = Field(default=1, ge=1, le=100)
    menu_item_id: Text | None = Field(default=None, max_length=100)

    @model_validator(mode="before")
    @classmethod
    def _other_words(cls, data: Any) -> Any:
        if isinstance(data, str):  # just the name of a dish
            return {"name": data}
        return rename(data, {
            "name": ("title", "item", "dish", "itemname", "product", "productname"),
            "price": ("unitprice", "amount", "cost", "rate", "itemprice", "priceinr", "unitcost"),
            "quantity": ("qty", "count", "units"),
            "menu_item_id": ("itemid", "id", "sku", "productid", "dishid"),
        })  # fmt: skip

    @field_validator("menu_item_id", mode="before")
    @classmethod
    def _id_to_str(cls, v: Any) -> Any:
        return None if v is None else str(v)


# Words in front of a "lat" and a "lng" that mean the customer's door.
AT_THE_DOOR = ("", "delivery", "dropoff", "drop", "destination", "dest", "customer", "user", "to", "deliverto", "address", "location")


class OrderCreate(BaseModel):
    model_config = ConfigDict(
        extra="ignore",
        json_schema_extra={
            "example": {
                "restaurant_id": "3f0e4c7e-8a4b-4f43-9a7e-2a1f6b0c9d11",
                "items": [{"name": "Masala Dosa", "price": 120, "quantity": 2}],
                "delivery": {"lat": 12.9352, "lng": 77.6245},
                "address": "12 MG Road, second floor",
                "notes": "Ring the bell",
            }
        },
    )

    restaurant_id: uuid.UUID
    items: list[OrderItemIn] = Field(default_factory=list, max_length=100)
    delivery: Point | None = Field(default=None, description="Where to deliver. Defaults to the customer's saved location.")
    address: Text | None = Field(default=None, max_length=300, description="The same in words, for the rider")
    total: Decimal | None = Field(
        default=None,
        ge=0,
        le=1_000_000,
        description="Test mode only, and only when no item has a price. Otherwise the server computes the total.",
    )
    notes: Text | None = Field(default=None, max_length=500)
    customer_id: uuid.UUID | None = Field(default=None, description="Admins only: place the order for this customer")

    @model_validator(mode="before")
    @classmethod
    def _other_words(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        data = rename(data, {
            "restaurant_id": ("restaurant", "kitchenid", "kitchen", "storeid", "store", "vendorid", "merchantid"),
            "items": ("orderitems", "lineitems", "cart", "cartitems", "basket", "products", "dishes", "menuitems"),
            "delivery": (
                "deliverylocation", "dropoff", "dropofflocation", "drop", "droplocation", "destination", "deliverypoint", "dropoffpoint",
                "droppoint", "deliverto", "customerlocation", "deliveryaddress", "dropoffaddress", "dropaddress", "customeraddress", "to",
                "location", "coords", "coordinates", "latlng", "geo", "point", "position", "gps", "deliverycoordinates",
                "dropoffcoordinates", "customercoordinates", "deliverycoords", "dropoffcoords", "dropcoords", "customercoords",
                "destinationlocation", "shippingaddress", "shipto",
            ),
            "total": ("totalamount", "ordertotal", "totalprice", "grandtotal", "amount", "price"),
            "notes": ("note", "instructions", "deliveryinstructions", "specialinstructions", "comment", "comments"),
            "customer_id": ("customer", "userid"),
        })  # fmt: skip
        if isinstance(data.get("restaurant_id"), dict):
            data["restaurant_id"] = data["restaurant_id"].get("id")
        if isinstance(data.get("customer_id"), dict):
            data["customer_id"] = data["customer_id"].get("id")
        return cls._where_to(data)

    @classmethod
    def _where_to(cls, data: dict) -> dict:
        """Find the customer's door, under the names that say it is one (see "delivery" above, and delivery_lat with
        delivery_lng). A place given there is used or refused, never ignored: without an error the food would go to the
        saved address, and nobody would know why. Fields with other names are not looked into: what they hold is not a
        place we were asked to deliver to."""
        given, spoken = data.pop("delivery", None), data.pop("address", None)
        names = {plain(key): key for key in data}

        def half(words: tuple[str, ...]) -> dict[str, str]:
            """{prefix: field} of the fields that hold one coordinate of the door, e.g. {"drop": "drop_lat"}."""
            found: dict[str, str] = {}
            for word in words:  # in their order: "lat" before a stray "y"
                for key in names:
                    if key.endswith(word) and key[: -len(word)] in AT_THE_DOOR:
                        found.setdefault(key[: -len(word)], names[key])
            return found

        lats, lngs = half(LAT), half(LNG)
        # A lone number as the address in words may be a PIN code; anywhere else it is a broken place.
        point = find_point(given, strict=True) or find_point(spoken, strict=not isinstance(spoken, str))
        for before in sorted(set(lats) | set(lngs), key=AT_THE_DOOR.index):
            # Both, or the one we have, so that the validation says which is missing: half a place is no place.
            point = point or {"lat": data.get(lats.get(before, "")), "lng": data.get(lngs.get(before, ""))}
        words = [text for text in (find_text(spoken), find_text(given)) if text and find_point(text) is None]
        if point is not None:
            data["delivery"] = point
        elif given is not None and not words:
            data["delivery"] = given  # let the validation say what is wrong with it
        if words:
            data["address"] = ", ".join(dict.fromkeys(words))
        return data

    @model_validator(mode="after")
    def _something_was_ordered(self) -> "OrderCreate":
        if not self.items and ("items" in self.model_fields_set or self.total is None):
            raise ValueError("Add at least one item")
        return self


class StatusChange(BaseModel):
    model_config = ConfigDict(
        extra="ignore",
        json_schema_extra={"example": {"status": "ACCEPTED"}},
    )

    status: str
    reason: Text | None = Field(default=None, max_length=255)

    @model_validator(mode="before")
    @classmethod
    def _other_words(cls, data: Any) -> Any:
        return rename(data, {"status": ("state", "to", "newstatus", "nextstatus", "orderstatus", "targetstatus"), "reason": ("note",)})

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
    next_offset: int | None = Field(default=None, description="Where the next page begins (`offset`), or null after the last one")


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


class SearchStep(BaseModel):
    at: datetime
    what: str = Field(description="offer_created | offer_expired | offer_declined | no_rider_available | rider_assigned | rider_released")
    rider_id: str | None
    text: str = Field(description="The same in plain words, from the numbers below")
    numbers: dict[str, Any] = Field(description="What the engine wrote down when it decided. `score` is how many km later the food arrives than "
                                                "with a free rider at the restaurant, and the lowest one wins")  # fmt: skip


class SearchOut(BaseModel):
    order_id: str
    riders: dict[str, str] = Field(description="Who is who in the texts: {\"A\": rider id}")
    steps: list[SearchStep]


# ---------- riders ----------


class LocationPing(BaseModel):
    model_config = ConfigDict(
        extra="ignore",
        json_schema_extra={"example": {"lat": 12.9716, "lng": 77.5946, "speed_kmh": 18.5, "heading": 90}},
    )

    lat: float = Field(ge=-85.05, le=85.05)
    lng: float = Field(ge=-180, le=180)
    speed_kmh: float | None = Field(default=None, ge=0, le=200)
    heading: float | None = Field(default=None, ge=0, le=360)

    @model_validator(mode="before")
    @classmethod
    def _other_words(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        return {**rename(data, {"speed_kmh": ("speed",), "heading": ("bearing", "course")}), **(find_point(data, strict=True) or {})}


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
    rider_id: uuid.UUID | None = Field(default=None, description="From whom. If somebody else has the order by now, nothing changes")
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
        json_schema_extra={"example": {"order_id": "3f0e4c7e-8a4b-4f43-9a7e-2a1f6b0c9d11", "question": "Where is my order?"}},
    )

    question: Text = Field(min_length=1, max_length=1000)
    order_id: uuid.UUID | None = None

    @model_validator(mode="before")
    @classmethod
    def _other_words(cls, data: Any) -> Any:
        words = ("message", "query", "text", "q", "prompt", "input", "content", "usermessage")
        return rename(data, {"question": words, "order_id": ("order",)})


class DelayReason(BaseModel):
    code: str
    label: str
    detail: str
    severity: int
    resolved: bool = Field(description="History: it slowed the order down and is over. False: it is going on now")


class DelayReport(BaseModel):
    is_late: bool
    at_risk: bool
    minutes_late: int
    promised_at: datetime | None
    primary: DelayReason | None
    reasons: list[DelayReason]


class Understood(BaseModel):
    topics: list[str] = Field(description="What the question is about, the main topic first")
    by: Literal["our model", "word rules"] = Field(description="Our own small model, or word rules where it is not sure")
    sure: float | None = Field(description="How sure the model was, from 0 to 1. From 0.5 on it decides")
    declined: list[str] = Field(default=[], description="What they say they do not want, as in \"don't cancel it\". It is no topic then")


class SupportAnswer(BaseModel):
    answer: str
    order_id: str | None
    status: str | None = Field(description="The real status from the database, never generated text")
    eta_minutes: int | None = None
    delay: DelayReport | None = None
    tools_used: list[str]
    evidence: dict[str, dict[str, Any]] = Field(default={}, description="What each tool returned: every fact in the answer comes from here")
    source: Literal["gemini", "groq", "fallback"] = Field(description="Who wrote the answer. fallback: our own small model and plain code")
    language: Literal["en", "hi", "hi-Latn"] = Field(description="Of the question, as we understood it. hi-Latn is Hindi in Latin letters")
    understood: Understood | None = Field(default=None, description="How a plain answer (source: fallback) took the question")
    model: str | None = None
