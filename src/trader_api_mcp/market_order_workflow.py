"""Public order workflows using the broker's client order ID."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .models import (
    AccountBinding,
    ClientOrderExecution,
    ExecutionResult,
    OrderIntent,
    PendingOrderState,
    PositionProtectionState,
    PositionReduction,
    Quote,
)

ClientOrderId = Annotated[int, Field(strict=True, ge=1, le=2_147_483_647)]
PositivePrice = Annotated[float, Field(strict=True, gt=0, allow_inf_nan=False)]
GoodTill = Annotated[int, Field(strict=True, ge=0, le=2)]
PreviewTTL = Annotated[int, Field(strict=True, ge=30, le=300)]


class PreviewOrder(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["preview"]
    contract: str
    amount: PositivePrice
    side: Literal["BUY", "SELL"]
    ttl_seconds: PreviewTTL = 120
    take_profit_price: PositivePrice | None = None
    take_profit_good_till: GoodTill | None = None
    stop_loss_price: PositivePrice | None = None
    stop_loss_good_till: GoodTill | None = None


class PreviewMarketOrder(PreviewOrder):
    pass


class PreviewPendingOrder(PreviewOrder):
    order_type: Literal["LIMIT", "STOP"]
    price: PositivePrice
    good_till: GoodTill = 1


class PreviewSubmitOrder(PreviewOrder):
    order_type: Literal["MARKET", "LIMIT", "STOP"]
    price: PositivePrice | None = None
    good_till: GoodTill | None = None

    @model_validator(mode="after")
    def validate_entry_terms(self) -> "PreviewSubmitOrder":
        if self.order_type == "MARKET":
            if self.price is not None or self.good_till is not None:
                raise ValueError("Market orders use the server price and have no entry good-till.")
        elif self.price is None:
            raise ValueError("LIMIT and STOP orders require an entry price.")
        return self


class PreviewEditPendingOrder(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["preview"]
    order_ref: str
    price: PositivePrice | None = None
    amount: PositivePrice | None = None
    good_till: GoodTill | None = None
    take_profit_price: PositivePrice | None = None
    take_profit_good_till: GoodTill | None = None
    stop_loss_price: PositivePrice | None = None
    stop_loss_good_till: GoodTill | None = None
    ttl_seconds: PreviewTTL = 120


class SubmitOrder(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["submit"]
    client_order_id: ClientOrderId


class SubmitMarketOrder(SubmitOrder):
    pass


class SubmitPendingOrder(SubmitOrder):
    pass


class SubmitEditPendingOrder(SubmitOrder):
    pass


class PreviewPositionChange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["preview"]
    position_ref: str
    ttl_seconds: PreviewTTL = 120


class PreviewClosePosition(PreviewPositionChange):
    amount: PositivePrice


class PreviewPositionProtection(PreviewPositionChange):
    take_profit_price: PositivePrice
    stop_loss_price: PositivePrice
    take_profit_good_till: GoodTill = 1
    stop_loss_good_till: GoodTill = 1


class PreviewCancelOrder(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["preview"]
    order_ref: str
    comment: str
    ttl_seconds: PreviewTTL = 120


class SubmitCancelOrder(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["submit"]
    intent_id: Annotated[str, Field(min_length=1, max_length=128)]


class OrderPreview(BaseModel):
    state: Literal["PREPARED"] = "PREPARED"
    client_order_id: ClientOrderId
    contract: str
    amount: float
    side: str
    quote: Quote
    execution_price_source: str
    expires_at: float
    take_profit_price: float | None
    take_profit_good_till: int | None
    stop_loss_price: float | None
    stop_loss_good_till: int | None
    account_binding: AccountBinding


class MarketOrderPreview(OrderPreview):
    pass


class PendingOrderPreview(OrderPreview):
    order_type: Literal["LIMIT", "STOP"]
    price: float
    good_till: int


class EditPendingOrderPreview(BaseModel):
    state: Literal["PREPARED"] = "PREPARED"
    client_order_id: ClientOrderId
    prior_order: PendingOrderState
    changes: dict[str, int | float]
    quote: Quote
    execution_price_source: str
    expires_at: float
    account_binding: AccountBinding


class PositionChangePreview(BaseModel):
    state: Literal["PREPARED"] = "PREPARED"
    client_order_id: ClientOrderId
    quote: Quote
    execution_price_source: str
    expires_at: float
    account_binding: AccountBinding


class ClosePositionPreview(PositionChangePreview):
    position_reduction: PositionReduction


class PositionProtectionPreview(PositionChangePreview):
    prior_position: PositionProtectionState
    changes: dict[str, int | float]


class CancelOrderPreview(BaseModel):
    state: Literal["PREPARED"] = "PREPARED"
    intent_id: str
    prior_order: PendingOrderState
    comment: str
    expires_at: float
    account_binding: AccountBinding


def order_preview_fields(intent: OrderIntent) -> dict[str, object]:
    return {
        "client_order_id": int(intent.intent_id),
        **intent.model_dump(include={
            "contract", "amount", "side", "quote", "execution_price_source",
            "expires_at", "account_binding",
        }),
        "take_profit_price": intent.details.get("takeProfitPrice"),
        "take_profit_good_till": intent.details.get("takeProfitGoodTill"),
        "stop_loss_price": intent.details.get("stopLossPrice"),
        "stop_loss_good_till": intent.details.get("stopLossGoodTill"),
    }


def client_order_result(result: ExecutionResult, client_order_id: int) -> ClientOrderExecution:
    return ClientOrderExecution.model_validate({
        **result.model_dump(exclude={"intent_id"}),
        "client_order_id": client_order_id,
    })
