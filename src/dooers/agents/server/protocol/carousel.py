"""Versioned, data-only cards shared by AgentSend and the persistence pipeline."""

from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, HttpUrl, StringConstraints, TypeAdapter

CardVariant = Literal["product", "image", "article", "profile", "place", "generic"]
Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=240)]
Money = Annotated[float, Field(ge=0, allow_inf_nan=False)]
_http = TypeAdapter(HttpUrl)


def _https(value: str) -> str:
    url = _http.validate_python(value)
    if url.scheme != "https" or url.username or url.password or "\\" in value or any(c.isspace() for c in value):
        raise ValueError("Expected an HTTPS URL without credentials")
    return value  # Preserve signatures and query strings verbatim.


Link = Annotated[str, Field(max_length=2083), AfterValidator(_https)]


class CardAction(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    label: Label
    url: Link


class CarouselCard(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    title: Label
    variant: CardVariant = "generic"
    id: Label | None = None
    description: str | None = Field(None, max_length=800)
    image_url: Link | None = None
    image_alt: Label | None = None
    url: Link | None = None
    price: Money | None = None
    original_price: Money | None = None
    currency: str = Field("BRL", pattern="^[A-Z]{3}$")
    installments: Label | None = None
    rating: float | None = Field(None, ge=0, le=5, allow_inf_nan=False)
    review_count: int | None = Field(None, ge=0)
    seller: Label | None = None
    logo_url: Link | None = None
    source: Label | None = None
    role: Label | None = None
    address: Label | None = None
    badges: list[Label] = Field(default_factory=list, max_length=4)
    actions: list[CardAction] = Field(default_factory=list, max_length=3)


class CarouselEventData(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    version: Literal[1] = 1
    message: str = Field("", max_length=1000)
    items: list[CarouselCard] = Field(min_length=1, max_length=20)
