"""MCP registration for execution intent workflows."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Annotated, Literal

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from .backend import TraderBackend
from .human_approval import ApprovalContext, HumanApprovalGate
from .market_order_workflow import (
    CancelOrderPreview,
    ClientOrderId,
    ClosePositionPreview,
    EditPendingOrderPreview,
    MarketOrderPreview,
    PendingOrderPreview,
    PositionProtectionPreview,
    PreviewCancelOrder,
    PreviewClosePosition,
    PreviewEditPendingOrder,
    PreviewMarketOrder,
    PreviewPendingOrder,
    PreviewPositionProtection,
    PreviewSubmitOrder,
    SubmitCancelOrder,
    SubmitEditPendingOrder,
    SubmitMarketOrder,
    SubmitOrder,
    SubmitPendingOrder,
    client_order_result,
    order_preview_fields,
)
from .models import ClientOrderExecution, ExecutionResult, OrderIntent


def register_execution_tools(
    server: FastMCP, backend: TraderBackend, approval_gate: HumanApprovalGate,
    ensure_started: Callable[[], Awaitable[None]], read_only: ToolAnnotations,
    preparation: ToolAnnotations, mutation: ToolAnnotations,
) -> None:
    async def submit_market_order(
        request: Annotated[
            PreviewMarketOrder | SubmitMarketOrder, Field(discriminator="action")
        ],
        ctx: ApprovalContext,
    ) -> MarketOrderPreview | ClientOrderExecution:
        """Compatibility alias for market entry. Use submit_order for new workflows.

        To use this alias, start with action=preview,
        contract, side and amount in contract units. Optional SL/TP are absolute
        prices; their good-till values are 0=Friday, 1=Cancel, 2=Day End.
        A preview does not write to the account. On the user's request, call
        action=submit with the returned client_order_id to open the human review
        form. The server submits the saved terms only after the person accepts.
        Use get_execution_status with the same client_order_id for UNKNOWN.
        Do not use this tool to close a position or retry an uncertain submission.
        """
        await ensure_started()
        if isinstance(request, SubmitMarketOrder):
            order_id = request.client_order_id
            result = await approval_gate.execute_by_client_order_id("market_order", order_id, ctx)
            return client_order_result(result, order_id)

        intent = await backend.prepare_market_order(
            request.contract, request.amount, request.side, request.ttl_seconds,
            take_profit_price=request.take_profit_price,
            take_profit_good_till=request.take_profit_good_till,
            stop_loss_price=request.stop_loss_price,
            stop_loss_good_till=request.stop_loss_good_till,
            key_by_client_order_id=True,
        )
        return MarketOrderPreview.model_validate(order_preview_fields(intent))

    async def submit_pending_order(
        request: Annotated[
            PreviewPendingOrder | SubmitPendingOrder, Field(discriminator="action")
        ],
        ctx: ApprovalContext,
    ) -> PendingOrderPreview | ClientOrderExecution:
        """Compatibility alias for opening LIMIT or STOP orders. Use submit_order for new workflows.

        With action=preview, supply contract, side, amount in contract units,
        order_type and price. The preview shows expiry and any attached SL/TP.
        Good-till codes are 0=Friday, 1=Cancel and 2=Day End. Use action=submit
        with the returned client_order_id to open the human approval form for
        those saved terms. EXECUTED confirms submission of the pending order.
        Check get_order_detail for fills after the pending order is created. For
        a market execution created by addDeal, use get_open_positions or
        get_position_detail instead. For UNKNOWN, use get_execution_status
        with the original client_order_id. Use edit_pending_order to change a
        working order and the cancellation workflow to cancel it.
        """
        await ensure_started()
        if isinstance(request, SubmitPendingOrder):
            order_id = request.client_order_id
            result = await approval_gate.execute_by_client_order_id("pending_order", order_id, ctx)
            return client_order_result(result, order_id)

        intent = await backend.prepare_pending_order(
            request.contract, request.amount, request.side, request.order_type, request.price,
            request.good_till, request.take_profit_price, request.take_profit_good_till,
            request.stop_loss_price, request.stop_loss_good_till, request.ttl_seconds,
            key_by_client_order_id=True,
        )
        return PendingOrderPreview.model_validate({
            **order_preview_fields(intent),
            "order_type": "LIMIT" if intent.details["limitOrStop"] else "STOP",
            "price": intent.details["price"],
            "good_till": intent.details["goodTill"],
        })

    server.tool(
        title="Market order (compatibility)", annotations=mutation, structured_output=True,
    )(submit_market_order)
    server.tool(
        title="Pending order (compatibility)", annotations=mutation, structured_output=True,
    )(submit_pending_order)

    @server.tool(annotations=mutation, structured_output=True)
    async def submit_order(
        request: Annotated[PreviewSubmitOrder | SubmitOrder, Field(discriminator="action")],
        ctx: ApprovalContext,
    ) -> MarketOrderPreview | PendingOrderPreview | ClientOrderExecution:
        """Preferred tool to preview and submit an opening MARKET, LIMIT or STOP order.

        Start with action=preview and give the exact contract, side, amount in
        contract units and order_type. LIMIT and STOP require an entry price.
        MARKET uses the server's execution price. Review the returned terms and
        use action=submit with the preview's client_order_id to open the human
        form. After approval the order is sent once. EXECUTED for a pending
        order confirms submission, not a fill. For UNKNOWN, look up the original
        client_order_id with get_execution_status.
        """
        if isinstance(request, SubmitOrder):
            await ensure_started()
            order_id = request.client_order_id
            result = await approval_gate.execute_by_client_order_id(
                ("market_order", "pending_order"), order_id, ctx,
            )
            return client_order_result(result, order_id)
        terms = request.model_dump(exclude_none=True)
        if request.order_type == "MARKET":
            del terms["order_type"]
            return await submit_market_order(PreviewMarketOrder.model_validate(terms), ctx)
        return await submit_pending_order(PreviewPendingOrder.model_validate(terms), ctx)

    @server.tool(annotations=mutation, structured_output=True)
    async def edit_pending_order(
        request: Annotated[
            PreviewEditPendingOrder | SubmitEditPendingOrder, Field(discriminator="action")
        ],
        ctx: ApprovalContext,
    ) -> EditPendingOrderPreview | ClientOrderExecution:
        """Preview or apply changes to an existing working order.

        With action=preview, supply the order_ref and at least one field to change.
        Amount is in contract units and prices are absolute. Omitted fields are
        preserved. The preview shows the prior order and changes as REST field
        names. Use action=submit with the new client_order_id returned by the
        preview to open the human form for those saved changes. For UNKNOWN,
        query get_execution_status with that edit ID and keep the original journal.
        """
        await ensure_started()
        if isinstance(request, SubmitEditPendingOrder):
            order_id = request.client_order_id
            result = await approval_gate.execute_by_client_order_id("edit_order", order_id, ctx)
            return client_order_result(result, order_id)

        intent = await backend.prepare_edit_order(
            order_ref=request.order_ref, price=request.price, amount=request.amount,
            good_till=request.good_till, take_profit_price=request.take_profit_price,
            take_profit_good_till=request.take_profit_good_till,
            stop_loss_price=request.stop_loss_price,
            stop_loss_good_till=request.stop_loss_good_till, ttl_seconds=request.ttl_seconds,
            key_by_client_order_id=True,
        )
        return EditPendingOrderPreview.model_validate({
            **intent.model_dump(include={
                "prior_order", "quote", "execution_price_source", "expires_at", "account_binding",
            }),
            "client_order_id": int(intent.intent_id),
            "changes": {key: value for key, value in intent.details.items() if key != "orderNo"},
        })

    @server.tool(annotations=mutation, structured_output=True)
    async def cancel_pending_order(
        request: Annotated[PreviewCancelOrder | SubmitCancelOrder, Field(discriminator="action")],
        ctx: ApprovalContext,
    ) -> CancelOrderPreview | ExecutionResult:
        """Preview and cancel a working order by order_ref.

        Start with action=preview, the order reference and a cancellation comment.
        Use action=submit with the returned local intent_id to open the human
        form. HTTP 200 confirms cancellation even with an empty body. If the
        result is UNKNOWN, check the same intent_id with get_execution_status.
        It checks the original order reference and can confirm the cancelled
        state without identifying the actor.
        """
        await ensure_started()
        if isinstance(request, SubmitCancelOrder):
            return await approval_gate.execute_cancellation(request.intent_id, ctx)
        intent = await backend.prepare_cancel_order(
            request.order_ref, request.comment, request.ttl_seconds,
        )
        return CancelOrderPreview.model_validate({
            **intent.model_dump(include={
                "intent_id", "prior_order", "expires_at", "account_binding",
            }),
            "comment": intent.details["comment"],
        })

    @server.tool(annotations=mutation, structured_output=True)
    async def close_position(
        request: Annotated[PreviewClosePosition | SubmitOrder, Field(discriminator="action")],
        ctx: ApprovalContext,
    ) -> ClosePositionPreview | ClientOrderExecution:
        """Preview and close all or part of one open position.

        With action=preview, supply the exact position_ref and amount to close
        in contract units. Use the full reported amount to close the position.
        Review the original position, requested reduction, expected remaining
        amount and server price source. Pass the preview's client_order_id with
        action=submit to open the human form. Use that ID for UNKNOWN status.
        """
        await ensure_started()
        if isinstance(request, SubmitOrder):
            order_id = request.client_order_id
            result = await approval_gate.execute_by_client_order_id("liquidation", order_id, ctx)
            return client_order_result(result, order_id)
        intent = await backend.prepare_liquidation(
            request.position_ref, request.amount, request.ttl_seconds, key_by_client_order_id=True,
        )
        return ClosePositionPreview.model_validate({
            **intent.model_dump(include={
                "position_reduction", "quote", "execution_price_source", "expires_at",
                "account_binding",
            }),
            "client_order_id": int(intent.intent_id),
        })

    @server.tool(annotations=mutation, structured_output=True)
    async def set_position_protection(
        request: Annotated[PreviewPositionProtection | SubmitOrder, Field(discriminator="action")],
        ctx: ApprovalContext,
    ) -> PositionProtectionPreview | ClientOrderExecution:
        """Preview and set a complete take-profit and stop-loss pair on a position.

        With action=preview, supply position_ref and both positive absolute prices.
        Good-till codes are 0=Friday, 1=Cancel and 2=Day End. To keep one leg,
        supply its existing terms as part of the full pair. This tool cannot
        remove a leg. Pass the new client_order_id with action=submit to open the
        human form. Use that ID to check an UNKNOWN result.
        """
        await ensure_started()
        if isinstance(request, SubmitOrder):
            order_id = request.client_order_id
            result = await approval_gate.execute_by_client_order_id(
                "position_protection", order_id, ctx,
            )
            return client_order_result(result, order_id)
        intent = await backend.prepare_position_protection(
            request.position_ref, request.take_profit_price, request.stop_loss_price,
            request.take_profit_good_till, request.stop_loss_good_till, request.ttl_seconds,
            key_by_client_order_id=True,
        )
        return PositionProtectionPreview.model_validate({
            **intent.model_dump(include={
                "prior_position", "quote", "execution_price_source", "expires_at",
                "account_binding",
            }),
            "client_order_id": int(intent.intent_id),
            "changes": intent.details,
        })

    @server.tool(annotations=preparation, structured_output=True)
    async def prepare_market_order(
        contract: str,
        amount: Annotated[float, Field(strict=True, gt=0, allow_inf_nan=False)],
        side: Literal["BUY", "SELL"],
        ttl_seconds: int = 120,
        take_profit_price: Annotated[
            float, Field(strict=True, gt=0, allow_inf_nan=False)
        ] | None = None,
        take_profit_good_till: Annotated[int, Field(strict=True, ge=0, le=2)] | None = None,
        stop_loss_price: Annotated[
            float, Field(strict=True, gt=0, allow_inf_nan=False)
        ] | None = None,
        stop_loss_good_till: Annotated[int, Field(strict=True, ge=0, le=2)] | None = None,
    ) -> OrderIntent:
        """Use when the user asks to buy or sell and a current quote, contract
        validation, and approval summary must be prepared first.

        Do not use this tool to execute an order or to close a position. It only
        creates a local intent and does not change the account. Call
        execute_market_order only after the user explicitly approves the
        returned account, contract, side, amount, all SL/TP prices and good-till
        policies, quote source, and approval expiry. Optional protective prices
        are positive absolute prices; policies are 0=Friday, 1=Cancel (default
        when a price is provided), 2=Day End. A policy requires its price.
        Protection is submitted atomically with market entry in priceMode=1;
        price and priceTag are omitted and the server chooses the fill price.
        Preparation uses a fresh quote and does not guarantee the fill price.
        If validation or quote retrieval is ambiguous, do not execute the intent.
        """
        await ensure_started()
        return await backend.prepare_market_order(
            contract, amount, side, ttl_seconds,
            take_profit_price=take_profit_price, take_profit_good_till=take_profit_good_till,
            stop_loss_price=stop_loss_price, stop_loss_good_till=stop_loss_good_till,
        )

    @server.tool(annotations=mutation, structured_output=True)
    async def execute_market_order(
        intent_id: str, confirmation_token: str, ctx: ApprovalContext, approved: bool = False,
    ) -> ExecutionResult:
        """Use only after explicit user approval of a prepared market order.

        Pass the token returned by prepare_market_order and approved=true to request
        a human-operated MCP form showing the saved terms. That flag is not approval;
        the human must accept the form before the original intent expires. The server enforces
        explicit trading opt-in, local account binding, request integrity, and confirmation.
        Account type is unverified; independently confirm the intended account.
        A missing deal reference is
        reconciled against account state; never retry with a new client order ID
        when the result is UNKNOWN.
        Protected entry remains UNKNOWN until position identity and protection
        read-back verify requested SL/TP and expiry policies, even with a dealRef.
        Attached protection is checked through linked working order detail.
        Inspect protection
        and next_safe_action: MISMATCH needs manual review, never resubmission or
        an automatic protection repair. EXECUTED does not guarantee future SL fills.
        """
        await ensure_started()
        return await approval_gate.execute(
            "market_order", intent_id, confirmation_token, approved, ctx,
        )

    @server.tool(annotations=preparation, structured_output=True)
    async def prepare_pending_order(
        contract: str, amount: float, side: Literal["BUY", "SELL"],
        order_type: Literal["LIMIT", "STOP"], price: float,
        good_till: Literal[0, 1, 2] = 1, take_profit_price: float | None = None,
        take_profit_good_till: Literal[0, 1, 2] | None = None,
        stop_loss_price: float | None = None,
        stop_loss_good_till: Literal[0, 1, 2] | None = None, ttl_seconds: int = 120,
    ) -> OrderIntent:
        """Use to prepare a new opening limit or stop order at a specified future entry price.

        Use prepare_market_order for immediate entry and prepare_edit_order to
        modify an existing order. Stop-limit and closing pending orders are not
        supported by this tool. amount is contract units, not lots; validate with
        get_contract_settings and a fresh get_latest_quote. Buy limits are below
        ask and buy stops above ask; sell limits are above bid and sell stops below bid.
        good_till uses the backend codes: 0=Friday, 1=Cancel, 2=Day End.
        TP/SL must be on the appropriate side of the entry price; their good-till
        defaults to the entry's good_till when a protective price is provided.
        This only creates a local intent. Show all terms, account binding and
        approval expiry; call execute_pending_order only after explicit approval.
        The approval TTL limits submission, not the working order's lifetime.
        """
        await ensure_started()
        return await backend.prepare_pending_order(
            contract, amount, side, order_type, price, good_till, take_profit_price,
            take_profit_good_till, stop_loss_price, stop_loss_good_till, ttl_seconds,
        )

    @server.tool(annotations=mutation, structured_output=True)
    async def execute_pending_order(
        intent_id: str, confirmation_token: str, ctx: ApprovalContext, approved: bool = False,
    ) -> ExecutionResult:
        """Use only after explicit approval of a prepared pending order's complete terms.

        Requires the unchanged account configuration, matching confirmation token,
        approved=true, a separate accepted human MCP form, and trading enabled.
        The flag alone is not consent. Calls addOrder once with a stable
        client order ID. EXECUTED confirms order submission, not a filled position.
        Use get_working_orders or get_order_detail for current order lifecycle state.
        A 202 response or missing reliable orderNo is UNKNOWN; get_execution_status
        checks the same client ID without another write. No ID in the read-back or
        conflicting records cannot confirm submission. Never submit a replacement
        for UNKNOWN. Use prepare_edit_order or prepare_cancel_order once the order
        reference is confirmed, and approve those operations separately.
        """
        await ensure_started()
        return await approval_gate.execute(
            "pending_order", intent_id, confirmation_token, approved, ctx,
        )

    @server.tool(annotations=preparation, structured_output=True)
    async def prepare_liquidation(
        order_ref: str,
        amount: Annotated[float, Field(strict=True, gt=0, allow_inf_nan=False)],
        ttl_seconds: int = 120,
    ) -> OrderIntent:
        """Use when the user wants to close an existing position.

        Do not use it without a known open position reference. This only creates
        a local intent and does not modify the account. Confirm the position
        reference and amount in contract units before execution. The saved
        position_reduction shows prior amount, requested close and expected
        remainder (zero for full close). Review these exact terms with the user.
        If position lookup or amount rules are unavailable, do not guess them;
        call get_open_positions and get_contract_settings first.
        """
        await ensure_started()
        return await backend.prepare_liquidation(order_ref, amount, ttl_seconds)

    @server.tool(annotations=mutation, structured_output=True)
    async def execute_liquidation(
        intent_id: str, confirmation_token: str, ctx: ApprovalContext, approved: bool = False,
    ) -> ExecutionResult:
        """Use only after explicit user approval of a prepared liquidation.

        Pass approved=true and the token returned by prepare_liquidation to open
        a separate human MCP form. Only accepting the exact saved terms before
        expiry authorizes execution; the flag alone cannot. A missing
        liquidation reference is not failure. Confirmation needs the original
        execution correlation and the exact remaining position in detail and
        account state. Position disappearance or a similar reduction alone
        cannot prove this operation executed. UNKNOWN is status-only: call
        get_execution_status with the original intent; never submit a replacement.
        """
        await ensure_started()
        return await approval_gate.execute(
            "liquidation", intent_id, confirmation_token, approved, ctx,
        )

    @server.tool(annotations=preparation, structured_output=True)
    async def prepare_position_protection(
        order_ref: str,
        take_profit_price: Annotated[float, Field(strict=True, gt=0, allow_inf_nan=False)],
        stop_loss_price: Annotated[float, Field(strict=True, gt=0, allow_inf_nan=False)],
        take_profit_good_till: Annotated[int, Field(strict=True, ge=0, le=2)] = 1,
        stop_loss_good_till: Annotated[int, Field(strict=True, ge=0, le=2)] = 1,
        ttl_seconds: int = 120,
    ) -> OrderIntent:
        """Prepare setting or changing BOTH SL/TP levels on an existing open position.

        Use get_open_positions to identify the exact position reference first.
        This does not trade. Both positive absolute prices are required; expiry
        policies are 0=Friday, 1=Cancel (explicit adapter default), 2=Day End.
        The tool does not support removal or omitted partner fields because the
        published REST contract does not define those semantics. Do not substitute
        zero, null or -1, cancel linked orders, or use pending-order edit to remove
        protection. To preserve a level, explicitly supply its verified existing
        price and policy alongside the changed level, and review the whole pair.
        Show the account binding, position, full remaining amount, prior_position,
        every new price/policy, quote source and approval expiry. Null prior terms
        mean UNREPORTED, not absent. Obtain explicit approval of this exact pair
        before calling execute_position_protection. This changes server-side
        position protection, not chart markers, position size or pending entry price.
        """
        await ensure_started()
        return await backend.prepare_position_protection(
            order_ref, take_profit_price, stop_loss_price,
            take_profit_good_till, stop_loss_good_till, ttl_seconds,
        )

    @server.tool(annotations=mutation, structured_output=True)
    async def execute_position_protection(
        intent_id: str, confirmation_token: str, ctx: ApprovalContext, approved: bool = False,
    ) -> ExecutionResult:
        """Use only after explicit approval of a prepared position SL/TP pair.

        Requires approved=true, the returned confirmation token, acceptance of a
        separate human MCP form showing prior_position and the full pair, trading enabled
        and unchanged account/intent binding. Rechecks position identity, remaining
        amount, prior protection and a fresh quote before editDealOcoPair dispatch.
        A closed or concurrently changed position blocks submission. Uses one
        stable client ID; 200 or returned protection refs alone do not confirm
        success. EXECUTED requires linked working orders on this exact position,
        approved prices and expiry policies, plus returned refs or matching client
        IDs. UNKNOWN means check the same get_execution_status intent, never
        repeat the mutation or automatically repair protection. MISMATCH requires
        manual review. Verified read-back is an observation, not a future fill
        guarantee or an atomic server-side compare-and-set.
        """
        await ensure_started()
        return await approval_gate.execute(
            "position_protection", intent_id, confirmation_token, approved, ctx,
        )

    @server.tool(annotations=preparation, structured_output=True)
    async def prepare_edit_order(
        order_ref: str,
        price: float | None = None,
        amount: float | None = None,
        good_till: int | None = None,
        take_profit_price: float | None = None,
        take_profit_good_till: int | None = None,
        stop_loss_price: float | None = None,
        stop_loss_good_till: int | None = None,
        ttl_seconds: int = 120,
    ) -> OrderIntent:
        """Use when the user asks to modify an existing pending order.

        Provide at least one editable field. This creates a local approval
        intent only and does not call editOrder. Show the order reference and
        every requested change and complete prior_order, then call execute_edit_order
        only after explicit user approval. Preparation reads the original working
        order and validates effective entry, amount and protection against account
        rules and a fresh quote. Manual changes or a fill invalidate approval.
        A matching receipt or mutation client ID plus complete read-back is required;
        matching requested fields alone cannot confirm an empty/202 response.
        Use get_execution_status on UNKNOWN; never submit a replacement automatically.
        """
        await ensure_started()
        return await backend.prepare_edit_order(
            order_ref,
            price,
            amount,
            good_till,
            take_profit_price,
            take_profit_good_till,
            stop_loss_price,
            stop_loss_good_till,
            ttl_seconds,
        )

    @server.tool(annotations=mutation, structured_output=True)
    async def execute_edit_order(
        intent_id: str, confirmation_token: str, ctx: ApprovalContext, approved: bool = False,
    ) -> ExecutionResult:
        """Use only after explicit approval of a prepared order edit.

        The MCP host must pass the returned confirmation token and approved=true,
        then a person must accept the server's separate exact-intent MCP form.
        A model argument or Always Allow setting is not approval.
        This calls editOrder once with a stable client order ID. Without a
        reliable reference, only a matching mutation client ID and original order
        terms can confirm the read-back; otherwise return UNKNOWN. After an ambiguous
        API error, use get_execution_status to reconcile without resubmitting.
        Do not retry with a new client order ID.
        """
        await ensure_started()
        return await approval_gate.execute(
            "edit_order", intent_id, confirmation_token, approved, ctx,
        )

    @server.tool(annotations=preparation, structured_output=True)
    async def prepare_cancel_order(
        order_ref: str, comment: str, ttl_seconds: int = 120
    ) -> OrderIntent:
        """Use when the user asks to cancel an existing working order.

        This creates a local approval intent only and does not call cancelOrder.
        Show the complete prior_order, order reference and comment, then execute only
        after explicit approval. The API may return HTTP 200 without a response
        body, so execution verifies the original order's identity and terms in
        cancelled state, with no conflicting working or executed record. Disappearance
        alone is not confirmation. Changed terms or a fill before dispatch stop the write.
        """
        await ensure_started()
        return await backend.prepare_cancel_order(order_ref, comment, ttl_seconds)

    @server.tool(annotations=mutation, structured_output=True)
    async def execute_cancel_order(
        intent_id: str, confirmation_token: str, ctx: ApprovalContext, approved: bool = False,
    ) -> ExecutionResult:
        """Use only after explicit approval of a prepared order cancellation.

        The MCP host must pass the returned confirmation token and approved=true,
        then a person must accept the server's separate exact-intent MCP form.
        A model argument or Always Allow setting is not approval.
        This calls cancelOrder once. HTTP 200 confirms cancellation even with
        an empty body. On an ambiguous response, the tool checks the original
        order reference and returns UNKNOWN if cancellation remains unconfirmed.
        """
        await ensure_started()
        return await approval_gate.execute(
            "cancel_order", intent_id, confirmation_token, approved, ctx,
        )

    @server.tool(annotations=read_only, structured_output=True)
    async def get_execution_status(
        intent_id: str | None = None,
        client_order_id: ClientOrderId | None = None,
    ) -> ClientOrderExecution | ExecutionResult | None:
        """Use after a delayed or ambiguous execution to inspect the MCP
        operation state. Pass client_order_id for the shared local journal
        lookup or intent_id for a legacy workflow. Supply exactly one ID.
        This does not submit a new request and may reconcile
        the same client order ID after a process restart. If it remains UNKNOWN,
        do not create a new intent or retry with a new client order ID.
        Each call makes at most three read-back attempts, with a ten-second
        timeout per attempt and one second between attempts. Use
        confirmation_evidence, last_checked_at_ms, and last_check_error to
        distinguish confirmation from a failed check. Follow next_safe_action:
        CHECK_EXECUTION_STATUS means check the same intent again later;
        retry_after_seconds is advisory, not automatic polling. MANUAL_REVIEW
        means resolve the read/access problem and inspect account state first.
        An unbound legacy intent or changed account configuration requires
        MANUAL_REVIEW without backend reads. Keep the original journal and configuration.
        A null result means no execution result is recorded in this journal.
        An intent may exist from preparation alone. Inspect the original
        intent and account state manually rather than assuming execution failed.
        """
        if (intent_id is None) == (client_order_id is None):
            raise ValueError("Provide exactly one of client_order_id and intent_id.")
        await ensure_started()
        if client_order_id is not None:
            result = await backend.refresh_client_order_status(client_order_id)
            return client_order_result(result, client_order_id) if result is not None else None
        assert intent_id is not None
        return await backend.refresh_execution_status(intent_id)
