from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any

from .config import Settings
from .models import AccountBinding, OrderIntent


def _canonical(value: object) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False,
    ).encode("utf-8")


def _sign(settings: Settings, purpose: str, value: object) -> str:
    return hmac.new(
        settings.api_key.encode("utf-8"), purpose.encode("ascii") + b":" + _canonical(value),
        hashlib.sha256,
    ).hexdigest()


def _account_context(settings: Settings) -> dict[str, str]:
    settings.validate()
    return {
        "username": settings.username,
        "trade_key": settings.trade_key,
        "web_proxy_url": settings.web_proxy_url.rstrip("/"),
        "fxserver_rest_url": settings.fxserver_rest_url.rstrip("/"),
        "fxserver_ws_url": settings.fxserver_ws_url.rstrip("/"),
        "price_agent_ws_url": settings.price_agent_ws_url.rstrip("/"),
        "chart_server_url": settings.chart_server_url.rstrip("/"),
    }


def account_binding(settings: Settings) -> AccountBinding:
    """Bind local credentials and routes without asserting backend account type."""
    return AccountBinding(
        environment="unverified",
        fingerprint=_sign(settings, "account-context-v2", _account_context(settings)),
    )


def matches_account_binding(settings: Settings, binding: AccountBinding | None) -> bool:
    """Recognize signed legacy bindings for recovery without trusting their label."""
    if binding is None:
        return False
    if binding.environment == "unverified":
        return binding == account_binding(settings)
    context = dict(_account_context(settings), environment=binding.environment)
    expected = _sign(settings, "account-context-v1", context)
    return hmac.compare_digest(binding.fingerprint, expected)


def mutation_request(intent: OrderIntent, client_order_id: int | None) -> dict[str, Any]:
    """The exact REST mutation represented by an approval; no credentials are included."""
    if intent.operation != "cancel_order" and (
        isinstance(client_order_id, bool) or not isinstance(client_order_id, int)
        or not 1 <= client_order_id <= 2_147_483_647
    ):
        raise ValueError("The prepared execution has no valid client order ID.")
    if intent.operation == "market_order":
        if intent.side not in {"BUY", "SELL"}:
            raise ValueError("The prepared execution has no valid market side.")
        path = "addDeal"
        body = {
            "clientOrderId": client_order_id, "priceMode": 1,
            "contractCode": intent.contract, "amount": intent.amount,
            "buyOrSell": intent.side == "BUY",
        }
        allowed = {
            "takeProfitPrice", "takeProfitGoodTill", "stopLossPrice", "stopLossGoodTill",
        }
        if intent.details.keys() - allowed:
            raise ValueError("Unsupported market-entry protection fields.")
        body.update(intent.details)
    elif intent.operation == "liquidation":
        path = "liquidate"
        body = {
            "clientOrderId": client_order_id, "priceMode": 1,
            "orderNo": intent.order_ref, "amount": intent.amount,
        }
    elif intent.operation == "position_protection":
        allowed = {"takeProfitPrice", "takeProfitGoodTill", "stopLossPrice", "stopLossGoodTill"}
        if intent.details.keys() != allowed or intent.prior_position is None:
            raise ValueError("Position protection requires the complete pair and prior state.")
        path = "editDealOcoPair"
        body = dict(intent.details, orderNo=intent.order_ref, clientOrderId=client_order_id)
    elif intent.operation in {"pending_order", "edit_order"}:
        path = "addOrder" if intent.operation == "pending_order" else "editOrder"
        body = dict(intent.details, clientOrderId=client_order_id)
    elif intent.operation == "cancel_order":
        path = "cancelOrder"
        body = dict(intent.details)
    else:
        raise ValueError("Unsupported prepared execution operation.")
    return {"method": "POST", "path": path, "body": body}


def request_hash(intent: OrderIntent, client_order_id: int | None) -> str:
    return hashlib.sha256(_canonical(mutation_request(intent, client_order_id))).hexdigest()


def approval_signature(settings: Settings, intent: OrderIntent, client_order_id: int | None) -> str:
    # Keep existing unresolved journals verifiable when the new optional field is absent.
    serialized = intent.model_dump(mode="json", exclude={
        name for name in ("prior_position", "position_reduction", "prior_order")
        if getattr(intent, name) is None
    })
    return _sign(settings, "prepared-approval-v1", {
        "intent": serialized, "client_order_id": client_order_id,
    })


def verify_approval(
    settings: Settings, intent: OrderIntent, client_order_id: int | None, signature: str | None,
) -> None:
    if not matches_account_binding(settings, intent.account_binding):
        raise PermissionError(
            "The prepared intent is unbound or belongs to another account configuration. "
            "Retain the journal and review it using the original configuration."
        )
    try:
        valid = (
            intent.confirmation_required is True and intent.request_hash is not None
            and hmac.compare_digest(intent.request_hash, request_hash(intent, client_order_id))
            and isinstance(signature, str)
            and hmac.compare_digest(
                signature, approval_signature(settings, intent, client_order_id),
            )
        )
    except (TypeError, ValueError):
        valid = False
    if not valid:
        raise PermissionError(
            "The prepared request or approval has changed. Do not execute or reconcile it; "
            "retain any unresolved journal for manual review."
        )
