from __future__ import annotations

import asyncio
import math
import secrets
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, cast
from urllib.parse import quote

from requests.exceptions import RequestException

from .account_review import (
    AccountReview,
    ActivityRequest,
    ActivityReview,
    build_account_review,
    build_activity_review,
)
from .approval import matches_account_binding, mutation_request
from .config import Settings
from .execution.binding import IntentBinding
from .execution.lifecycle import IntentLifecycle
from .execution.pending_reconciliation import check_pending_change
from .execution.state import ExecutionJournal, PendingIntent
from .indicators import AnalysisBatch, AnalysisRequest, IndicatorAnalysis, analyze_completed_bars
from .liquidation import (
    matches_prior,
    prepare_reduction,
    reconcile_liquidation,
)
from .market_data import ObservedPriceSession, assess_bars
from .market_orders import assess_protection, linked_protection_fields, market_protection_fields
from .models import (
    AccountSnapshot,
    ExecutionResult,
    ExecutionState,
    Freshness,
    HistoricalBars,
    MarketStatus,
    OrderIntent,
    PendingOrderState,
    ProtectionEvidence,
    Quote,
    RiskSourceRead,
    RiskSummary,
)
from .pending_orders import (
    edited_order_fields,
    matches_pending_order,
    order_client_id,
    order_reference,
    pending_order_fields,
    read_order_state,
    same_order,
    validate_pending_amount,
)
from .position_protection import (
    correlated_protection,
    protection_reference,
    read_protection_state,
    same_position,
    same_protection_state,
)
from .reconciliation import MAX_ATTEMPTS, annotate_result
from .risk import (
    LIMITATIONS,
    account_metrics,
    reported_currencies,
    stop_loss_context,
    summarize_exposure,
)
from .risk_estimates import TradeRiskEstimate, TradeRiskRequest, calculate_trade_risk
from .trader_client import (
    PERIOD_DURATION,
    ApiError,
    MarketNettingReceipt,
    _record_client_order_id,
    _record_matches_trade,
    _record_ref,
    _unique_record_ref,
)

_PendingIntent = PendingIntent


class _SubmissionGuardRejected(RuntimeError):
    """A local guard stopped dispatch before a trade could be accepted."""


def _market_contract(contract: str) -> str:
    normalized = contract.strip().upper()
    if not normalized:
        raise ValueError("contract must not be empty.")
    return normalized


class TraderBackend:
    """Adapter around the existing REST and Price Agent clients."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.trading_guard: Callable[[], None] | None = None
        self._binding = IntentBinding(settings)
        self._account_binding = self._binding.account
        self._client: Any = None
        self._price_session: Any = None
        self._journal = ExecutionJournal(settings.journal_path)
        self._lifecycle = IntentLifecycle(
            self._journal, self._binding, lambda: self.settings,
            lambda: time.time(), lambda: secrets.randbelow(2_000_000_000) + 1,
        )
        self._reconciliation_locks = self._lifecycle.reconciliation_locks
        self._submission_in_progress = self._lifecycle.submission_in_progress
        self._position_locks: dict[str, asyncio.Lock] = {}
        self._order_locks: dict[str, asyncio.Lock] = {}

    @property
    def _journal_path(self) -> Path:
        """Compatibility view for recovery tests and maintainer diagnostics."""
        return self._journal.path

    @property
    def _intents(self) -> dict[str, _PendingIntent]:
        return self._journal.intents

    @property
    def _results(self) -> dict[str, ExecutionResult]:
        return self._journal.results

    async def start(self) -> None:
        from .trader_client import TraderApiClient

        if self._client is not None and self._price_session is not None:
            return
        self._journal.acquire()
        try:
            self._load_journal()
            self._client = TraderApiClient(
                web_proxy_url=self.settings.web_proxy_url,
                fxserver_url=self.settings.fxserver_rest_url,
                chart_server_url=self.settings.chart_server_url,
                api_key=self.settings.api_key,
            )
            # Keep the REST client usable when the optional price stream is down.
            # PriceStreamSession connects lazily when a quote is requested.
            self._price_session = ObservedPriceSession(self.settings)
        except BaseException:
            await self.close()
            raise

    async def close(self) -> None:
        try:
            try:
                if self._price_session is not None:
                    await self._price_session.close()
            finally:
                if self._client is not None:
                    await self._client.__aexit__(None, None, None)
        finally:
            self._price_session = None
            self._client = None
            self._journal.release()

    def _load_journal(self) -> None:
        self._journal.load()

    def _save_journal(self) -> None:
        self._journal.save()

    def _store_result(
        self, intent_id: str, result: ExecutionResult, *, checked: bool = True
    ) -> None:
        self._journal.store_result(intent_id, result, checked=checked)

    def _record_submission(self, pending: _PendingIntent) -> None:
        self._lifecycle.record_submission(pending)

    def _bind_pending(self, pending: _PendingIntent) -> None:
        self._binding.bind(pending)

    def _verify_pending(self, pending: _PendingIntent) -> None:
        self._binding.verify(pending, self.settings)

    async def _save_prepared(self, intent: OrderIntent, client_order_id: int | None) -> OrderIntent:
        return await self._lifecycle.save_prepared(intent, client_order_id)

    async def _begin_market_submission(self, pending: _PendingIntent) -> ExecutionResult | None:
        intent_id = pending.intent.intent_id
        lock = self._reconciliation_locks.setdefault(intent_id, asyncio.Lock())
        async with lock:
            self._verify_pending(pending)
            if existing := self._results.get(intent_id):
                return existing
            pending.position_refs_before_submission = _position_refs(
                await self._execution_positions()
            )
            if pending.intent.details:
                quote = await self.latest_quote(pending.intent.contract)
                if quote.contract != pending.intent.contract:
                    raise ValueError("The quote does not belong to the requested contract.")
                market_protection_fields(
                    pending.intent.side or "", quote,
                    pending.intent.details.get("takeProfitPrice"),
                    pending.intent.details.get("takeProfitGoodTill"),
                    pending.intent.details.get("stopLossPrice"),
                    pending.intent.details.get("stopLossGoodTill"),
                )
            if time.time() > pending.intent.expires_at:
                self.discard_reviewed_intent(pending.intent)
                raise ValueError("Order intent has expired; prepare a new order.")
            self._record_submission(pending)
        return None

    def _require_client(self) -> Any:
        if self._client is None:
            raise RuntimeError("Trader REST backend is not connected.")
        return self._client

    def _require_price_session(self) -> Any:
        if self._price_session is None:
            raise RuntimeError("Trader price backend is not connected.")
        return self._price_session

    async def _authenticated_request(
        self, method: str, base_url: str, path: str, *,
        before_send: Callable[[], Awaitable[None]] | None = None, **kwargs: Any,
    ) -> Any:
        """Send an authenticated request through the Trader API client."""
        client = self._require_client()
        request = getattr(client, "_request", None)
        auth_headers = getattr(client, "_auth_headers", None)
        if not callable(request) or not callable(auth_headers):
            raise RuntimeError(
                "Trader API client does not expose the authenticated request boundary."
            )

        headers = await auth_headers()
        extra_headers = kwargs.pop("headers", None)
        if isinstance(extra_headers, dict):
            headers.update({str(key): str(value) for key, value in extra_headers.items()})
        url = f"{base_url.rstrip('/')}/{path.lstrip('/')}"
        if before_send is None:
            return await request(method, url, headers=headers, **kwargs)
        # Own the single 401 retry so token refresh cannot bypass the dispatch guard.
        async def guarded_send() -> None:
            await before_send()
            if self.trading_guard is not None:
                try:
                    self.trading_guard()
                except PermissionError as exc:
                    raise _SubmissionGuardRejected(str(exc)) from exc

        await guarded_send()
        try:
            return await request(
                method, url, headers=headers, retry_unauthorized=False, **kwargs,
            )
        except ApiError as error:
            if error.status_code != 401:
                raise
        await guarded_send()
        token = await client.access_token(force=True)
        headers = dict(headers, Authorization=f"Bearer {token}")
        await guarded_send()
        return await request(
            method, url, headers=headers, retry_unauthorized=False, **kwargs,
        )

    @staticmethod
    def _response_json(response: Any, context: str) -> Any:
        try:
            return response.json()
        except ValueError as error:
            raise ApiError(f"{context} response was not JSON.") from error

    def _webproxy_base(self) -> str:
        client = self._require_client()
        web_api = getattr(client, "_web_api", None)
        if not isinstance(web_api, str) or not web_api:
            raise RuntimeError(
                "Trader API client does not expose the authenticated WebProxy base URL."
            )
        return web_api

    @staticmethod
    def _require_client_order_id(pending: _PendingIntent) -> int:
        if pending.client_order_id is None:
            raise RuntimeError("This execution intent has no client order ID.")
        return pending.client_order_id

    async def account_snapshot(self) -> AccountSnapshot:
        client = self._require_client()
        balance, positions, orders = await asyncio.gather(
            client.get_account_balance(),
            client.get_positions(),
            client.get_orders(),
        )
        return AccountSnapshot(balance=balance, positions=positions, orders=orders)

    async def risk_summary(self) -> RiskSummary:
        client = self._require_client()
        sources: dict[str, RiskSourceRead] = {}

        async def read(name: str, endpoint: str) -> Any:
            started = int(time.time() * 1000)
            error = None
            payload = None
            try:
                async with asyncio.timeout(10):
                    if name == "balance":
                        payload = await client.get_account_balance()
                    else:
                        response = await self._authenticated_request(
                            "GET", self._webproxy_base(), endpoint,
                        )
                        payload = self._response_json(response, "Risk summary")
                    if not isinstance(payload, dict):
                        raise ValueError("Invalid envelope")
            except (ApiError, RequestException, TimeoutError, ValueError):
                # Raw exceptions may include URLs or credentials. Expose only the source failure.
                error = "Source unavailable or response envelope invalid; state is UNKNOWN."
                payload = None
            sources[name] = RiskSourceRead(
                endpoint=endpoint, started_at_ms=started, completed_at_ms=int(time.time() * 1000),
                status="AVAILABLE" if error is None else "UNAVAILABLE", error=error,
            )
            return payload

        balance, positions, orders = await asyncio.gather(
            read("balance", "accountBalance"), read("positions", "getPositionToday"),
            read("orders", "getOrderToday"),
        )
        open_positions = summarize_exposure(positions, "positions")
        working_orders = summarize_exposure(orders, "workingOrders")
        for name, summary in (("positions", open_positions), ("orders", working_orders)):
            if summary.status == "UNKNOWN" and sources[name].error is None:
                sources[name].status = "UNAVAILABLE"
                sources[name].error = "Incomplete or invalid records; totals are UNKNOWN."
        return RiskSummary(
            account_binding=self._account_binding.model_copy(deep=True), sources=sources,
            account_metrics=account_metrics(balance),
            reported_currencies=reported_currencies(balance),
            open_positions=open_positions, working_orders=working_orders,
            stop_loss_context=stop_loss_context(positions, open_positions), limitations=LIMITATIONS,
        )

    async def _review_source(
        self, endpoint: str, params: dict[str, str] | None = None,
    ) -> tuple[Any, RiskSourceRead]:
        client = self._require_client()
        started = int(time.time() * 1000)
        payload = None
        error = None
        try:
            async with asyncio.timeout(10):
                if endpoint == "accountBalance":
                    payload = await client.get_account_balance()
                else:
                    response = await self._authenticated_request(
                        "GET", self._webproxy_base(), endpoint, params=params,
                    )
                    payload = self._response_json(response, "Account/activity review")
                expected = list if params is not None else dict
                if not isinstance(payload, expected):
                    raise ValueError("Invalid review envelope")
        except (ApiError, RequestException, TimeoutError, ValueError):
            payload = None
            error = "Source unavailable or malformed; state is unknown."
        return payload, RiskSourceRead(
            endpoint=endpoint, started_at_ms=started, completed_at_ms=int(time.time() * 1000),
            status="AVAILABLE" if error is None else "UNAVAILABLE", error=error,
        )

    async def account_review(self, limit: int = 50) -> AccountReview:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ValueError("limit must be an integer from 1 to 100.")
        balance, positions, orders = await asyncio.gather(
            self._review_source("accountBalance"), self._review_source("getPositionToday"),
            self._review_source("getOrderToday"),
        )
        return build_account_review(
            self._account_binding.model_copy(deep=True),
            {"balance": balance[1], "positions": positions[1], "orders": orders[1]},
            balance[0], positions[0], orders[0], limit=limit,
        )

    async def activity_review(self, request: ActivityRequest) -> ActivityReview:
        params = {"beginDate": request.begin_date, "endDate": request.end_date,
                  "currency": request.currency}
        orders, deals = await asyncio.gather(
            self._review_source("executedOrder", dict(params)),
            self._review_source("liquidation", dict(params)),
        )
        return build_activity_review(
            self._account_binding.model_copy(deep=True), request,
            {"executed_orders": orders[1], "liquidations": deals[1]}, orders[0], deals[0],
        )

    async def estimate_trade_risk(self, request: TradeRiskRequest) -> TradeRiskEstimate:
        result = TradeRiskEstimate(
            request=request, account_binding=self._account_binding.model_copy(deep=True),
            price_basis="ASK" if request.side == "BUY" else "BID",
        )

        async def read(name: str, endpoint: str, action: Callable[[], Awaitable[Any]]) -> Any:
            started = int(time.time() * 1000)
            value = None
            error = None
            try:
                async with asyncio.timeout(15):
                    value = await action()
            except (ApiError, RequestException, TimeoutError, ValueError, RuntimeError):
                error = "Source unavailable; the dependent estimate is unavailable."
            result.sources[name] = RiskSourceRead(
                endpoint=endpoint, started_at_ms=started, completed_at_ms=int(time.time() * 1000),
                status="AVAILABLE" if error is None else "UNAVAILABLE", error=error,
            )
            return value

        contracts, price = await asyncio.gather(
            read("contracts", "contractSetting", self.contract_settings),
            read("quote", "PRICE_AGENT", lambda: self.latest_quote(request.contract)),
        )
        portfolio = None
        if request.risk_budget is not None:
            portfolio = await read("portfolio", "risk_summary", self.risk_summary)
            if isinstance(portfolio, RiskSummary):
                result.sources.update(portfolio.sources)
        result.quote = price if isinstance(price, Quote) else None
        return calculate_trade_risk(
            result, contracts if isinstance(contracts, list) else None,
            portfolio if isinstance(portfolio, RiskSummary) else None,
            now_ms=int(time.time() * 1000),
        )

    async def positions(self) -> list[dict[str, Any]]:
        client = self._require_client()
        return cast(list[dict[str, Any]], await client.get_positions())

    async def _execution_positions(self) -> list[dict[str, Any]]:
        # The SDK drops malformed records; execution evidence needs the complete raw snapshot.
        response = await self._authenticated_request(
            "GET", self._webproxy_base(), "getPositionToday",
        )
        payload = self._response_json(response, "Position snapshot")
        if not isinstance(payload, dict):
            raise ApiError("Position snapshot had an unexpected shape.")
        positions = payload.get("positions")
        references = _position_refs(positions)
        return [dict(position, ref=reference) for position, reference in zip(
            cast(list[dict[str, Any]], positions), references, strict=True,
        )]

    async def orders(self) -> dict[str, list[dict[str, Any]]]:
        client = self._require_client()
        return cast(dict[str, list[dict[str, Any]]], await client.get_orders())

    async def contract_settings(self) -> list[dict[str, Any]]:
        client = self._require_client()
        return cast(list[dict[str, Any]], await client.get_contract_settings())

    async def trading_hours(self, contract: str) -> list[dict[str, Any]]:
        """Read the authenticated WebProxy weekly schedule for one contract."""
        normalized = contract.strip()
        if not normalized:
            raise ValueError("contract must not be empty.")

        response = await self._authenticated_request(
            "GET",
            self._webproxy_base(),
            f"contractSetting/{quote(normalized, safe='')}/tradingHour",
        )
        payload = self._response_json(response, "Trading hours")
        if not isinstance(payload, list) or not all(isinstance(item, dict) for item in payload):
            raise ApiError("Trading hours response had an unexpected shape.")
        return [dict(item) for item in payload]

    async def order_history(
        self, begin_date: str, end_date: str, currency: str = ""
    ) -> list[dict[str, Any]]:
        """Return executed-order history from the authenticated WebProxy API."""
        params = _history_params(begin_date, end_date, currency)
        response = await self._authenticated_request(
            "GET", self._webproxy_base(), "executedOrder", params=params
        )
        payload = self._response_json(response, "Executed-order history")
        if not isinstance(payload, list) or not all(isinstance(item, dict) for item in payload):
            raise ApiError("Executed-order history response had an unexpected shape.")
        return [dict(item) for item in payload]

    async def deal_history(
        self, begin_date: str, end_date: str, currency: str = ""
    ) -> list[dict[str, Any]]:
        """Return liquidation/deal history from the authenticated WebProxy API."""
        params = _history_params(begin_date, end_date, currency)
        response = await self._authenticated_request(
            "GET", self._webproxy_base(), "liquidation", params=params
        )
        payload = self._response_json(response, "Liquidation history")
        if not isinstance(payload, list) or not all(isinstance(item, dict) for item in payload):
            raise ApiError("Liquidation history response had an unexpected shape.")
        return [dict(item) for item in payload]

    async def position_detail(self, order_ref: str) -> dict[str, Any] | None:
        normalized = order_ref.strip()
        if not normalized:
            raise ValueError("order_ref must not be empty.")
        client = self._require_client()
        return cast(dict[str, Any] | None, await client.get_position_detail(normalized))

    async def order_detail(self, order_ref: str, order_type: int) -> dict[str, Any] | None:
        normalized = order_ref.strip()
        if not normalized:
            raise ValueError("order_ref must not be empty.")
        if order_type not in {1, 2, 3}:
            raise ValueError("order_type must be 1 (working), 2 (executed), or 3 (cancelled).")
        response = await self._authenticated_request(
            "GET",
            self._webproxy_base(),
            "getOrderDetail",
            params={"ref": normalized, "type": str(order_type)},
        )
        payload = self._response_json(response, "Order detail")
        if payload is None:
            return None
        if not isinstance(payload, dict):
            raise ApiError("Order detail response had an unexpected shape.")
        return dict(payload)

    async def latest_quote(self, contract: str) -> Quote:
        contract = _market_contract(contract)
        price_session = self._require_price_session()
        try:
            quote = await price_session.get_quote(contract)
        except RequestException as error:
            # SDK init performs token exchange through requests, outside its quote error wrapper.
            raise ApiError("Price Agent authentication or connection request failed.") from error
        if not all(math.isfinite(value) and value > 0 for value in (quote.bid, quote.ask)):
            raise ApiError("Price Agent returned an invalid quote.")
        if quote.bid > quote.ask:
            raise ApiError("Price Agent returned a crossed quote.")
        return Quote(
            contract=quote.contract,
            bid=quote.bid,
            ask=quote.ask,
            price_tag_present=bool(quote.tag),
            source="PRICE_AGENT",
            freshness=price_session.quote_freshness(contract, self.settings.quote_max_age_seconds),
        )

    async def historical_bars(
        self, contract: str, period_type: int, count: int
    ) -> HistoricalBars:
        contract = _market_contract(contract)
        if not 1 <= count <= 1000:
            raise ValueError("count must be between 1 and 1000.")
        client = self._require_client()
        try:
            bars = await client.get_completed_bars(
                contract=contract,
                period_type=period_type,
                count=count,
            )
        except TimeoutError:
            raise
        except (ValueError, OverflowError, OSError) as error:
            # The client leaves JSON decoding and datetime conversion errors unwrapped.
            raise ApiError(
                "Historical bars contained invalid response data or timestamps."
            ) from error
        return assess_bars(
            contract, period_type, count, [bar.__dict__ for bar in bars],
            now=time.time(), grace_seconds=self.settings.bar_grace_seconds,
        )

    async def analyze_indicators(self, requests: list[AnalysisRequest]) -> AnalysisBatch:
        if not 1 <= len(requests) <= 4:
            raise ValueError("Analysis requires between 1 and 4 series.")
        results: list[IndicatorAnalysis] = []
        for request in requests:
            try:
                history = await self.historical_bars(
                    request.contract, request.period_type, request.count + request.offset,
                )
                results.append(analyze_completed_bars(request, history))
            except (ApiError, TimeoutError, RequestException):
                results.append(IndicatorAnalysis(
                    request=request, status="ERROR", issues=["HISTORY_SOURCE_UNAVAILABLE"],
                ))
        return AnalysisBatch(results=results)

    async def market_status(self, contract: str, period_type: int) -> MarketStatus:
        contract = _market_contract(contract)
        if period_type not in PERIOD_DURATION:
            raise ValueError("Unsupported bar period.")
        checked_at = int(time.time() * 1000)
        status = MarketStatus(
            contract=contract, checked_at_ms=checked_at, trading_hours=None,
            quote=Freshness(checked_at_ms=checked_at), bars=Freshness(checked_at_ms=checked_at),
        )
        # Independent read failures must not turn into a claim that the market is closed.
        for name in ("quote", "bars", "trading_hours"):
            try:
                if name == "quote":
                    status.quote = (await self.latest_quote(contract)).freshness
                elif name == "bars":
                    status.bars = (await self.historical_bars(contract, period_type, 2)).freshness
                else:
                    status.trading_hours = await self.trading_hours(contract)
            except (ApiError, TimeoutError) as error:
                reason = f"{name} read failed ({type(error).__name__})."
                status.errors[name] = reason
                if name != "trading_hours":
                    setattr(status, name, Freshness(
                        status="UNAVAILABLE", checked_at_ms=int(time.time() * 1000), reason=reason,
                    ))
        return status

    async def prepare_market_order(
        self, contract: str, amount: float, side: str, ttl_seconds: int, *,
        take_profit_price: float | None = None, take_profit_good_till: int | None = None,
        stop_loss_price: float | None = None, stop_loss_good_till: int | None = None,
        key_by_client_order_id: bool = False,
    ) -> OrderIntent:
        contract = _market_contract(contract)
        if isinstance(amount, bool) or not math.isfinite(amount) or amount <= 0:
            raise ValueError("amount must be a finite number greater than zero.")
        if side not in {"BUY", "SELL"}:
            raise ValueError("side must be BUY or SELL.")
        settings = await self.contract_settings()
        wanted = contract.upper()
        available = next(
            (
                item
                for item in settings
                if str(item.get("market", item.get("contractCode", ""))).strip().upper() == wanted
            ),
            None,
        )
        if available is None:
            raise ValueError(f"Contract {contract} is not available for this account.")
        _validate_contract_trade_rules(available, amount)
        quote = await self.latest_quote(contract)
        if quote.freshness.status != "FRESH":
            raise ValueError("A fresh per-contract quote is required before preparing an order.")
        if quote.contract != contract:
            raise ValueError("The quote does not belong to the requested contract.")
        protection = market_protection_fields(
            side, quote, take_profit_price, take_profit_good_till,
            stop_loss_price, stop_loss_good_till,
        )
        intent = OrderIntent(
            intent_id="" if key_by_client_order_id else secrets.token_urlsafe(18),
            confirmation_token=secrets.token_urlsafe(24),
            operation="market_order",
            contract=contract,
            amount=amount,
            side=side,
            quote=quote,
            execution_price_source="SERVER_LATEST_PRICE",
            expires_at=time.time() + max(30, min(ttl_seconds, 300)),
            confirmation_required=self.settings.require_confirmation,
            details=protection,
        )
        client_order_id = secrets.randbelow(2_000_000_000) + 1
        if key_by_client_order_id:
            return await self._lifecycle.save_prepared(
                intent, client_order_id, key_by_client_order_id=True,
            )
        return await self._save_prepared(intent, client_order_id)

    async def prepare_pending_order(
        self, contract: str, amount: float, side: str, order_type: str, price: float,
        good_till: int = 1, take_profit_price: float | None = None,
        take_profit_good_till: int | None = None, stop_loss_price: float | None = None,
        stop_loss_good_till: int | None = None, ttl_seconds: int = 120,
        *, key_by_client_order_id: bool = False,
    ) -> OrderIntent:
        contract = _market_contract(contract)
        available = next((item for item in await self.contract_settings()
                          if str(item.get("market", item.get("contractCode", "")))
                          .strip().upper() == contract), None)
        if available is None:
            raise ValueError(f"Contract {contract} is not available for this account.")
        if isinstance(amount, bool) or not math.isfinite(amount) or amount <= 0:
            raise ValueError("amount must be a finite number greater than zero.")
        validate_pending_amount(available, amount)
        quote = await self.latest_quote(contract)
        if quote.freshness.status != "FRESH":
            raise ValueError("A fresh per-contract quote is required before preparing an order.")
        if quote.contract != contract:
            raise ValueError("The quote does not belong to the requested contract.")
        details = pending_order_fields(
            contract, amount, side, order_type, price, good_till, quote,
            take_profit_price, take_profit_good_till, stop_loss_price, stop_loss_good_till,
        )
        intent = OrderIntent(
            intent_id="" if key_by_client_order_id else secrets.token_urlsafe(18),
            confirmation_token=secrets.token_urlsafe(24),
            operation="pending_order", contract=contract, amount=amount, side=side, quote=quote,
            execution_price_source="PENDING_ENTRY_PRICE",
            expires_at=time.time() + max(30, min(ttl_seconds, 300)), details=details,
        )
        client_order_id = secrets.randbelow(2_000_000_000) + 1
        if key_by_client_order_id:
            return await self._lifecycle.save_prepared(
                intent, client_order_id, key_by_client_order_id=True,
            )
        return await self._save_prepared(intent, client_order_id)

    async def execute_pending_order(
        self, intent_id: str, confirmation_token: str, approved: bool,
    ) -> ExecutionResult:
        pending = self._prepare_mutation_execution(
            intent_id, confirmation_token, approved, "pending_order",
        )
        return await self._execute_pending_mutation(pending)

    async def execute_market_order(
        self, intent_id: str, confirmation_token: str, approved: bool
    ) -> ExecutionResult:
        pending = self._prepare_mutation_execution(
            intent_id, confirmation_token, approved, "market_order"
        )
        if existing := self._results.get(intent_id):
            return existing
        client = self._require_client()
        client_order_id = self._require_client_order_id(pending)
        if pending.intent.details:
            return await self._execute_protected_market_order(pending)
        buy = pending.intent.side == "BUY"
        if existing := await self._begin_market_submission(pending):
            return existing
        try:
            reference = await client.add_market_deal(
                contract=pending.intent.contract,
                amount=pending.intent.amount,
                buy=buy,
                client_order_id=client_order_id,
            )
        except (ApiError, TimeoutError) as error:
            result = self._error_result(
                intent_id=intent_id, operation="market_order",
                client_order_id=client_order_id, error=error,
            )
            self._store_result(intent_id, result)
            if isinstance(error, TimeoutError) or (
                error.is_duplicate_client_order_id or error.is_transient_response
            ):
                reference = None
            else:
                return result
        finally:
            self._submission_in_progress.discard(intent_id)
        if isinstance(reference, MarketNettingReceipt):
            return self._store_market_netting_result(pending, reference)
        if reference:
            result = ExecutionResult(
                intent_id=intent_id,
                state=ExecutionState.EXECUTED,
                operation="market_order",
                client_order_id=client_order_id,
                reference=reference,
                message="Market order accepted with a deal reference.",
            )
            self._store_result(intent_id, result)
            return result
        return await self._reconcile_result(intent_id, max_attempts=1)

    def _store_market_netting_result(
        self, pending: _PendingIntent, receipt: MarketNettingReceipt,
    ) -> ExecutionResult:
        intent = pending.intent
        protected = bool(intent.details)
        result = ExecutionResult(
            intent_id=intent.intent_id,
            state=ExecutionState.UNKNOWN if protected else ExecutionState.EXECUTED,
            operation="market_order", client_order_id=pending.client_order_id,
            message=(
                "The API confirmed a netting liquidation. Review the requested protection manually."
                if protected else "The API confirmed the market order as a netting liquidation."
            ),
            details={
                "submission_status_code": 200,
                "netting": True,
                "liquidation_reference": receipt.liquidation_reference,
            },
            confirmation_evidence="BACKEND_REFERENCE",
            next_safe_action="MANUAL_REVIEW" if protected else "NONE",
            protection=ProtectionEvidence(requested=intent.details) if protected else None,
        )
        self._store_result(intent.intent_id, result)
        return result

    async def _execute_protected_market_order(self, pending: _PendingIntent) -> ExecutionResult:
        intent = pending.intent
        body = mutation_request(intent, pending.client_order_id)["body"]
        requested_protection = dict(intent.details)
        if existing := await self._begin_market_submission(pending):
            return existing

        async def before_send() -> None:
            try:
                quote = await self.latest_quote(intent.contract)
                if quote.contract != intent.contract:
                    raise ValueError("The quote does not belong to the requested contract.")
                market_protection_fields(
                    intent.side or "", quote,
                    requested_protection.get("takeProfitPrice"),
                    requested_protection.get("takeProfitGoodTill"),
                    requested_protection.get("stopLossPrice"),
                    requested_protection.get("stopLossGoodTill"),
                )
                # Quote retrieval may await; approval must still hold after it completes.
                self._lifecycle.validate_dispatch_binding(pending)
                if time.time() >= intent.expires_at:
                    raise ValueError("The prepared intent has expired; prepare a new operation.")
                if mutation_request(intent, pending.client_order_id)["body"] != body:
                    raise PermissionError("The submission differs from the approved request.")
            except (PermissionError, ValueError) as error:
                raise _SubmissionGuardRejected(str(error)) from None
            except (ApiError, TimeoutError):
                raise _SubmissionGuardRejected(
                    "A fresh per-contract quote could not be verified; prepare a new operation."
                ) from None

        try:
            response = await self._authenticated_request(
                "POST", self._fxserver_base(), "addDeal", json=body, before_send=before_send,
            )
        except _SubmissionGuardRejected as error:
            result = ExecutionResult(
                intent_id=intent.intent_id, state=ExecutionState.REJECTED,
                operation="market_order", client_order_id=pending.client_order_id,
                message=f"Market submission blocked by the local approval guard: {error}",
                confirmation_evidence="LOCAL_GUARD_REJECTION",
                protection=ProtectionEvidence(requested=requested_protection),
            )
            self._store_result(intent.intent_id, result)
        except (ApiError, TimeoutError) as error:
            result = self._error_result(
                intent_id=intent.intent_id, operation="market_order",
                client_order_id=pending.client_order_id, error=error,
            )
            result.protection = ProtectionEvidence(requested=requested_protection)
            self._store_result(intent.intent_id, result)
        else:
            payload = self._optional_response_json(response)
            if receipt := MarketNettingReceipt.parse(response.status_code, payload):
                return self._store_market_netting_result(pending, receipt)
            value = (
                payload.get("dealRef")
                if isinstance(payload, dict) and payload.get("netting") is not True else None
            )
            reference = (
                value.strip() if isinstance(value, str) and value.strip() else None
            ) if response.status_code == 200 else None
            if reference and (
                reference in (pending.position_refs_before_submission or ())
                or self._market_reference_claimed(pending, reference)
            ):
                reference = None
            result = ExecutionResult(
                intent_id=intent.intent_id, state=ExecutionState.UNKNOWN,
                operation="market_order", client_order_id=pending.client_order_id,
                reference=reference,
                message=(
                    "Deal reference received; requested protection is not yet verified. "
                    "Do not resubmit this operation."
                    if reference else "Protected market submission is unconfirmed. Do not resubmit."
                ),
                details={
                    "submission_status_code": response.status_code,
                    "entry_confirmation": "BACKEND_REFERENCE" if reference else "NONE",
                },
                protection=ProtectionEvidence(requested=requested_protection),
            )
            self._store_result(intent.intent_id, result)
        finally:
            self._submission_in_progress.discard(intent.intent_id)
        return result if result.state == ExecutionState.REJECTED else await self._reconcile_result(
            intent.intent_id, max_attempts=1,
        )

    @staticmethod
    def _error_result(
        *, intent_id: str, operation: str, client_order_id: int | None,
        error: ApiError | TimeoutError,
    ) -> ExecutionResult:
        # A cancellation can return 404 after the order has left the working list.
        rejected = (
            isinstance(error, ApiError)
            and error.is_definitive_rejection
            and not (operation == "cancel_order" and error.status_code == 404)
        )
        state = ExecutionState.REJECTED if rejected else ExecutionState.UNKNOWN
        description = str(error) if isinstance(error, ApiError) else "request timed out"
        result = ExecutionResult(
            intent_id=intent_id,
            state=state,
            operation=operation,
            client_order_id=client_order_id,
            details={"submission_status_code": (
                error.status_code if isinstance(error, ApiError) else None
            )},
            message=(
                f"{operation} was rejected by the API: {description}"
                if state is ExecutionState.REJECTED
                else (
                    f"{operation} result is ambiguous after an API failure: {description}. "
                    "Do not retry with a new order ID."
                )
            ),
        )
        annotate_result(result)
        return result

    async def prepare_liquidation(
        self, order_ref: str, amount: float, ttl_seconds: int, *,
        key_by_client_order_id: bool = False,
    ) -> OrderIntent:
        reference = order_ref.strip()
        if not reference:
            raise ValueError("order_ref must not be empty.")
        if isinstance(amount, bool) or not math.isfinite(amount) or amount <= 0:
            raise ValueError("amount must be a finite number greater than zero.")
        self._require_resolved_position(reference)
        detail = await self.position_detail(reference)
        if not isinstance(detail, dict):
            raise ValueError("Position is closed or unavailable; refusing liquidation.")
        rules = await self._liquidation_rules(str(detail.get("contractCode", "")))
        _validate_contract_trade_rules(rules, amount)
        reduction = prepare_reduction(detail, reference, amount, rules)
        quote = await self.latest_quote(reduction.contract)
        if quote.contract != reduction.contract or quote.freshness.status != "FRESH":
            raise ValueError("A fresh quote for the position contract is required.")
        if not matches_prior(reduction, await self.position_detail(reference)):
            raise ValueError("Position changed during preparation; read it again.")
        self._require_resolved_position(reference)
        intent = OrderIntent(
            intent_id=secrets.token_urlsafe(18),
            confirmation_token=secrets.token_urlsafe(24),
            operation="liquidation",
            contract=reduction.contract, side=reduction.side, quote=quote,
            amount=amount,
            order_ref=reference, position_reduction=reduction,
            execution_price_source="SERVER_LATEST_PRICE",
            expires_at=time.time() + max(30, min(ttl_seconds, 300)),
            confirmation_required=self.settings.require_confirmation,
        )
        return await self._lifecycle.save_prepared(
            intent, secrets.randbelow(2_000_000_000) + 1,
            key_by_client_order_id=key_by_client_order_id,
        )

    async def _liquidation_rules(self, contract: str) -> dict[str, Any]:
        matches = [item for item in await self.contract_settings() if str(
            item.get("market", item.get("contractCode", "")),
        ).strip().upper() == contract.strip().upper()]
        if len(matches) != 1:
            raise ValueError("The position contract has no unique account settings.")
        return matches[0]

    async def execute_liquidation(
        self, intent_id: str, confirmation_token: str, approved: bool
    ) -> ExecutionResult:
        pending = self._prepare_mutation_execution(
            intent_id, confirmation_token, approved, "liquidation"
        )
        intent = pending.intent
        lock = self._position_locks.setdefault(intent.order_ref or "", asyncio.Lock())
        async with lock:
            self._prepare_mutation_execution(intent_id, confirmation_token, approved, "liquidation")
            if existing := self._results.get(intent_id):
                return existing
            reduction = intent.position_reduction
            if reduction is None:
                raise ValueError("This legacy intent has no reduction terms; prepare again.")
            body = mutation_request(intent, pending.client_order_id)["body"]
            self._record_submission(pending)
            submission_details = dict(self._results[intent_id].details)

            async def before_send() -> None:
                try:
                    self._require_resolved_position(intent.order_ref or "", intent_id)
                    rules = await self._liquidation_rules(intent.contract)
                    _validate_contract_trade_rules(rules, intent.amount)
                    current = await self.position_detail(intent.order_ref or "")
                    if not matches_prior(reduction, current):
                        raise ValueError("The original position changed after preparation.")
                    assert current is not None
                    if prepare_reduction(
                        current, intent.order_ref or "", intent.amount, rules,
                    ) != reduction:
                        raise ValueError("The requested reduction no longer matches account rules.")
                    self._lifecycle.validate_dispatch_binding(pending)
                    self._require_resolved_position(intent.order_ref or "", intent_id)
                    if time.time() >= intent.expires_at:
                        raise ValueError("The prepared liquidation has expired.")
                    if mutation_request(intent, pending.client_order_id)["body"] != body:
                        raise PermissionError("Submission differs from the approved liquidation.")
                except (PermissionError, ValueError, ApiError, TimeoutError):
                    raise _SubmissionGuardRejected(
                        "The original position, amount rules or approval could not be verified."
                    ) from None

            try:
                response = await self._authenticated_request(
                    "POST", self._fxserver_base(), "liquidate", json=body, before_send=before_send,
                )
            except _SubmissionGuardRejected as error:
                result = ExecutionResult(
                    intent_id=intent_id, operation="liquidation", state=ExecutionState.REJECTED,
                    client_order_id=pending.client_order_id, message=str(error),
                    confirmation_evidence="LOCAL_GUARD_REJECTION",
                )
            except (ApiError, TimeoutError) as error:
                result = self._error_result(
                    intent_id=intent_id, operation="liquidation",
                    client_order_id=pending.client_order_id, error=error,
                )
            else:
                payload = self._optional_response_json(response)
                reference = payload.get("liqRef") if isinstance(payload, dict) else None
                reference = protection_reference(reference)
                if (isinstance(payload, dict) and "netting" in payload
                        and payload["netting"] is not False):
                    reference = None
                result = ExecutionResult(
                    intent_id=intent_id, operation="liquidation", state=ExecutionState.UNKNOWN,
                    client_order_id=pending.client_order_id,
                    reference=reference if response.status_code == 200 and reference else None,
                    message="Liquidation submitted once; original reduction is not yet verified.",
                    details={"status_code": response.status_code},
                )
            finally:
                self._submission_in_progress.discard(intent_id)
            result.details = dict(submission_details, **result.details)
            self._store_result(intent_id, result)
        return await self._reconcile_result(intent_id, max_attempts=MAX_ATTEMPTS)

    def _require_resolved_position(self, reference: str, intent_id: str | None = None) -> None:
        for key, pending in self._intents.items():
            if key == intent_id or not matches_account_binding(
                self.settings, pending.intent.account_binding,
            ):
                continue
            result = self._results.get(key)
            if (
                result is not None and result.state == ExecutionState.UNKNOWN
                and (pending.intent.order_ref == reference or result.reference == reference)
                and pending.intent.operation in {
                    "position_protection", "liquidation", "market_order",
                }
            ):
                raise ValueError(
                    "This position has an unresolved execution; "
                    "reconcile its original intent first."
                )

    async def prepare_position_protection(
        self, order_ref: str, take_profit_price: float, stop_loss_price: float,
        take_profit_good_till: int = 1, stop_loss_good_till: int = 1, ttl_seconds: int = 120,
        *, key_by_client_order_id: bool = False,
    ) -> OrderIntent:
        reference = order_ref.strip()
        if not reference:
            raise ValueError("order_ref must not be empty.")
        self._require_resolved_position(reference)
        prior, _ = await read_protection_state(reference, self.position_detail, self.order_detail)
        quote = await self.latest_quote(prior.contract)
        if quote.contract != prior.contract:
            raise ValueError("The quote does not belong to the position contract.")
        if take_profit_price is None or stop_loss_price is None:
            raise ValueError(
                "Both positive SL/TP prices are required. Removal and omitted-field semantics "
                "are not defined by the published REST contract."
            )
        details = market_protection_fields(
            prior.side, quote, take_profit_price, take_profit_good_till,
            stop_loss_price, stop_loss_good_till,
        )
        if details == prior.terms:
            raise ValueError("The requested pair already matches the reported protection terms.")
        current, _ = await read_protection_state(reference, self.position_detail, self.order_detail)
        if not same_protection_state(prior, current):
            raise ValueError("Position protection changed during preparation; prepare again.")
        self._require_resolved_position(reference)
        intent = OrderIntent(
            intent_id=secrets.token_urlsafe(18), confirmation_token=secrets.token_urlsafe(24),
            operation="position_protection", contract=prior.contract, side=prior.side,
            amount=prior.amount, order_ref=reference, quote=quote,
            execution_price_source="ABSOLUTE_PROTECTION_PRICES",
            expires_at=time.time() + max(30, min(ttl_seconds, 300)),
            details=details, prior_position=current,
        )
        return await self._lifecycle.save_prepared(
            intent, secrets.randbelow(2_000_000_000) + 1,
            key_by_client_order_id=key_by_client_order_id,
        )

    async def execute_position_protection(
        self, intent_id: str, confirmation_token: str, approved: bool,
    ) -> ExecutionResult:
        pending = self._prepare_mutation_execution(
            intent_id, confirmation_token, approved, "position_protection",
        )
        intent = pending.intent
        lock = self._position_locks.setdefault(intent.order_ref or "", asyncio.Lock())
        async with lock:
            # Approval may expire or the account may change while waiting for another execution.
            self._prepare_mutation_execution(intent_id, confirmation_token, approved,
                                             "position_protection")
            if existing := self._results.get(intent_id):
                return existing
            body = mutation_request(intent, pending.client_order_id)["body"]
            self._record_submission(pending)

            async def before_send() -> None:
                try:
                    self._require_resolved_position(intent.order_ref or "", intent_id)
                    quote = await self.latest_quote(intent.contract)
                    if quote.contract != intent.contract:
                        raise ValueError("The quote does not belong to the position contract.")
                    market_protection_fields(
                        intent.side or "", quote, intent.details["takeProfitPrice"],
                        intent.details["takeProfitGoodTill"], intent.details["stopLossPrice"],
                        intent.details["stopLossGoodTill"],
                    )
                    current, _ = await read_protection_state(
                        intent.order_ref or "", self.position_detail, self.order_detail,
                    )
                    if intent.prior_position is None or not same_protection_state(
                        intent.prior_position, current,
                    ):
                        raise ValueError("Position or prior protection changed; prepare again.")
                    if (
                        quote.freshness.timestamp_ms is not None
                        and time.time() - quote.freshness.timestamp_ms / 1000
                        > self.settings.quote_max_age_seconds
                    ):
                        raise ValueError("The quote became stale during position verification.")
                    self._require_resolved_position(intent.order_ref or "", intent_id)
                    self._lifecycle.validate_dispatch_binding(pending)
                    if time.time() >= intent.expires_at:
                        raise ValueError("The prepared intent has expired; prepare again.")
                    if mutation_request(intent, pending.client_order_id)["body"] != body:
                        raise PermissionError("The submission differs from the approved request.")
                except (PermissionError, ValueError) as error:
                    raise _SubmissionGuardRejected(str(error)) from None
                except (ApiError, TimeoutError):
                    raise _SubmissionGuardRejected(
                        "Current position and quote could not be verified; prepare again."
                    ) from None

            try:
                response = await self._authenticated_request(
                    "POST", self._fxserver_base(), "editDealOcoPair",
                    json=body, before_send=before_send,
                )
            except _SubmissionGuardRejected as error:
                result = ExecutionResult(
                    intent_id=intent_id, state=ExecutionState.REJECTED,
                    operation=intent.operation, client_order_id=pending.client_order_id,
                    reference=intent.order_ref, message=f"Protection submission blocked: {error}",
                    confirmation_evidence="LOCAL_GUARD_REJECTION",
                    protection=ProtectionEvidence(requested=dict(intent.details)),
                )
            except (ApiError, TimeoutError) as error:
                result = self._error_result(
                    intent_id=intent_id, operation=intent.operation,
                    client_order_id=pending.client_order_id, error=error,
                )
                result.reference = intent.order_ref
                result.protection = ProtectionEvidence(requested=dict(intent.details))
            else:
                payload = self._optional_response_json(response)
                response_refs = {}
                if response.status_code == 200 and isinstance(payload, dict):
                    for prefix, key in (("takeProfit", "limitOrderRef"),
                                        ("stopLoss", "stopOrderRef")):
                        reference = protection_reference(payload.get(key))
                        if reference is not None:
                            response_refs[prefix] = reference
                result = ExecutionResult(
                    intent_id=intent_id, state=ExecutionState.UNKNOWN,
                    operation=intent.operation, client_order_id=pending.client_order_id,
                    reference=intent.order_ref,
                    message="Protection change submitted; verify the same intent. Do not resubmit.",
                    details={"submission_status_code": response.status_code,
                             "response_order_refs": response_refs},
                    protection=ProtectionEvidence(requested=dict(intent.details)),
                )
            finally:
                self._submission_in_progress.discard(intent_id)
            self._store_result(intent_id, result)
            if result.state == ExecutionState.REJECTED:
                return result
            return await self._reconcile_result(intent_id, max_attempts=1)

    async def _check_position_protection(
        self, result: ExecutionResult, pending: _PendingIntent,
    ) -> ExecutionResult:
        intent = pending.intent
        try:
            current, orders = await read_protection_state(
                intent.order_ref or "", self.position_detail, self.order_detail,
            )
        except ValueError:
            return result.model_copy(update={
                "protection": ProtectionEvidence(requested=dict(intent.details)),
                "next_safe_action": "MANUAL_REVIEW",
                "message": "Position identity or linked protection is unavailable or changed. "
                           "Review current account state; do not resubmit this intent.",
            })
        if intent.prior_position is None or not same_position(intent.prior_position, current):
            return result.model_copy(update={
                "protection": ProtectionEvidence(requested=dict(intent.details)),
                "next_safe_action": "MANUAL_REVIEW",
                "message": "Position closed, resized or changed after submission; review manually.",
            })
        evidence = assess_protection(intent.details, current.terms)
        response_refs = result.details.get("response_order_refs", {})
        correlated = correlated_protection(
            current, orders, response_refs, self._require_client_order_id(pending),
        ) if isinstance(response_refs, dict) else False
        if not correlated and same_protection_state(intent.prior_position, current):
            evidence = evidence.model_copy(update={
                "status": "UNKNOWN",
                "reason": "Original protection is still reported; the submitted change "
                          "has not been verified. Check the same intent; do not resubmit.",
            })
        verified = evidence.status == "VERIFIED" and correlated
        review = (
            evidence.status == "MISMATCH"
            or result.details.get("protection_review_required") is True
        ) and not verified
        return result.model_copy(update={
            "state": ExecutionState.EXECUTED if verified else ExecutionState.UNKNOWN,
            "protection": evidence, "reconciled": verified,
            "confirmation_evidence": "MATCHED_POSITION_PROTECTION" if verified else "NONE",
            "details": dict(result.details, protection_readback=current.model_dump(mode="json"),
                            protection_review_required=review, correlation_verified=correlated),
            "next_safe_action": "NONE" if verified else "MANUAL_REVIEW" if review else
                                "CHECK_EXECUTION_STATUS",
            "message": "Requested position SL/TP and expiry policies verified from linked orders."
                       if verified else "Protection change is unconfirmed. Do not resubmit. "
                       + (evidence.reason if evidence.status != "VERIFIED" else
                          "Matching terms alone do not correlate this submission."),
        })

    async def prepare_edit_order(
        self,
        order_ref: str,
        price: float | None,
        amount: float | None,
        good_till: int | None,
        take_profit_price: float | None,
        take_profit_good_till: int | None,
        stop_loss_price: float | None,
        stop_loss_good_till: int | None,
        ttl_seconds: int,
        *,
        key_by_client_order_id: bool = False,
    ) -> OrderIntent:
        normalized = order_ref.strip()
        if not normalized:
            raise ValueError("order_ref must not be empty.")
        values = {
            "price": price,
            "amount": amount,
            "goodTill": good_till,
            "takeProfitPrice": take_profit_price,
            "takeProfitGoodTill": take_profit_good_till,
            "stopLossPrice": stop_loss_price,
            "stopLossGoodTill": stop_loss_good_till,
        }
        if all(value is None for value in values.values()):
            raise ValueError("At least one editable order field must be provided.")
        for name in (
            "price",
            "amount",
            "takeProfitPrice",
            "stopLossPrice",
        ):
            value = values[name]
            if value is not None and (
                isinstance(value, bool) or not math.isfinite(value) or value <= 0
            ):
                raise ValueError(f"{name} must be a finite number greater than zero.")
        for name in ("goodTill", "takeProfitGoodTill", "stopLossGoodTill"):
            value = values[name]
            if value is not None and (type(value) is not int or value not in {0, 1, 2}):
                raise ValueError(f"{name} must be 0, 1, or 2.")

        details: dict[str, Any] = {"orderNo": normalized}
        details.update({name: value for name, value in values.items() if value is not None})
        self._require_resolved_order(normalized)
        prior = await self._working_order(normalized)
        self._require_resolved_order(normalized, client_order_id=prior.client_order_id)
        await self._validate_pending_terms(prior, details)
        quote_snapshot = await self.latest_quote(prior.contract)
        self._validate_pending_quote(prior.contract, quote_snapshot)
        edited_order_fields(prior, details, quote_snapshot)
        intent = OrderIntent(
            intent_id=secrets.token_urlsafe(18),
            confirmation_token=secrets.token_urlsafe(24),
            operation="edit_order",
            contract=prior.contract,
            side=prior.side,
            amount=float(amount if amount is not None else prior.amount),
            order_ref=normalized,
            prior_order=prior,
            quote=quote_snapshot,
            execution_price_source="PENDING_ENTRY_PRICE",
            expires_at=time.time() + max(30, min(ttl_seconds, 300)),
            confirmation_required=self.settings.require_confirmation,
            details=details,
        )
        return await self._lifecycle.save_prepared(
            intent, secrets.randbelow(2_000_000_000) + 1,
            key_by_client_order_id=key_by_client_order_id,
        )

    async def execute_edit_order(
        self, intent_id: str, confirmation_token: str, approved: bool
    ) -> ExecutionResult:
        pending = self._prepare_mutation_execution(
            intent_id, confirmation_token, approved, "edit_order"
        )
        return await self._execute_pending_mutation(pending)

    async def prepare_cancel_order(
        self, order_ref: str, comment: str, ttl_seconds: int
    ) -> OrderIntent:
        normalized = order_ref.strip()
        if not normalized:
            raise ValueError("order_ref must not be empty.")
        normalized_comment = comment.strip()
        if not normalized_comment:
            raise ValueError("comment must not be empty.")
        self._require_resolved_order(normalized)
        prior = await self._working_order(normalized)
        self._require_resolved_order(normalized, client_order_id=prior.client_order_id)
        intent = OrderIntent(
            intent_id=secrets.token_urlsafe(18),
            confirmation_token=secrets.token_urlsafe(24),
            operation="cancel_order",
            contract=prior.contract,
            side=prior.side,
            amount=prior.amount,
            order_ref=normalized,
            prior_order=prior,
            execution_price_source="SERVER_LATEST_PRICE",
            expires_at=time.time() + max(30, min(ttl_seconds, 300)),
            confirmation_required=self.settings.require_confirmation,
            details={"orderNo": normalized, "comment": normalized_comment},
        )
        return await self._save_prepared(intent, None)

    async def execute_cancel_order(
        self, intent_id: str, confirmation_token: str, approved: bool
    ) -> ExecutionResult:
        pending = self._prepare_mutation_execution(
            intent_id, confirmation_token, approved, "cancel_order"
        )
        return await self._execute_pending_mutation(pending)

    async def _order_snapshot(self) -> dict[str, list[dict[str, Any]]]:
        response = await self._authenticated_request(
            "GET", self._webproxy_base(), "getOrderToday",
        )
        payload = self._response_json(response, "Order snapshot")
        keys = ("workingOrders", "executedOrders", "cancelledOrders")
        if not isinstance(payload, dict) or any(
            not isinstance(payload.get(key), list) for key in keys
        ):
            raise ApiError("Order snapshot had an unexpected shape.")
        references = []
        try:
            for key in keys:
                for record in payload[key]:
                    if not isinstance(record, dict):
                        raise ValueError("Malformed order record.")
                    references.append(order_reference(record))
                    order_client_id(record)
            if len(references) != len(set(references)):
                raise ValueError("Conflicting order statuses.")
        except ValueError as error:
            raise ApiError("Order snapshot contains unreliable identity or statuses.") from error
        return {key: payload[key] for key in keys}

    async def _read_pending_order(self, reference: str) -> tuple[PendingOrderState, str] | None:
        snapshot = await self._order_snapshot()
        for index, (key, records) in enumerate(snapshot.items(), 1):
            matches = [record for record in records if order_reference(record) == reference]
            if not matches:
                continue
            summary = matches[0]
            detail = await self.order_detail(reference, index)
            if detail is None:
                return None
            try:
                state = read_order_state(detail)
                if state.order_ref != reference:
                    raise ValueError("Order detail belongs to another reference.")
                summary_id = order_client_id(summary)
                if state.client_order_id is None and summary_id is not None:
                    state.client_order_id = summary_id
                    detail = dict(detail, clientOrderId=summary_id)
                # Compare every reported summary field, including aliases, before
                # using detail to supply fields absent from the account snapshot.
                merged = read_order_state(dict(detail, **summary))
                if merged != state:
                    raise ValueError("Order detail and account snapshot disagree.")
            except ValueError as error:
                raise ApiError("Order read-back has incomplete or conflicting terms.") from error
            return state, key
        return None

    async def _working_order(self, reference: str) -> PendingOrderState:
        observed = await self._read_pending_order(reference)
        if observed is None or observed[1] != "workingOrders":
            raise ValueError("The original order is not confirmed working; nothing submitted.")
        return observed[0]

    def _require_resolved_order(
        self, reference: str, intent_id: str | None = None, *, client_order_id: str | None = None,
    ) -> None:
        for key, pending in self._intents.items():
            result = self._results.get(key)
            if (
                key != intent_id and result is not None and result.state == ExecutionState.UNKNOWN
                and matches_account_binding(self.settings, pending.intent.account_binding)
                and pending.intent.operation in {"pending_order", "edit_order", "cancel_order"}
                and (reference in {pending.intent.order_ref, result.reference} or (
                    pending.intent.operation == "pending_order" and client_order_id is not None
                    and client_order_id == str(pending.client_order_id)
                ))
            ):
                raise ValueError("Order execution is unresolved; check the original intent.")

    @staticmethod
    def _validate_pending_quote(contract: str, current: Quote) -> None:
        if current.contract != contract or current.freshness.status != "FRESH":
            raise ValueError("A fresh quote for the exact contract is required.")

    async def _validate_pending_terms(
        self, state: PendingOrderState, changes: dict[str, Any],
    ) -> None:
        available = [item for item in await self.contract_settings() if
                     str(item.get("market", item.get("contractCode", ""))).strip().upper()
                     == state.contract]
        if len(available) != 1:
            raise ValueError("The exact account contract settings are unavailable or ambiguous.")
        validate_pending_amount(available[0], changes.get("amount", state.amount))

    async def _guard_pending_submission(self, pending: _PendingIntent) -> None:
        intent = pending.intent
        self._lifecycle.validate_dispatch_binding(pending)
        if time.time() > intent.expires_at:
            raise ValueError("The prepared intent has expired; nothing submitted.")
        if intent.operation in {"edit_order", "cancel_order"}:
            if intent.prior_order is None:
                raise ValueError("Legacy order intent has no bound prior state; review manually.")
            self._require_resolved_order(intent.order_ref or "", intent.intent_id)
            current = await self._working_order(intent.order_ref or "")
            self._require_resolved_order(
                current.order_ref, intent.intent_id, client_order_id=current.client_order_id,
            )
            if not same_order(intent.prior_order, current):
                raise ValueError("The original order terms or identity changed; nothing submitted.")
            if intent.operation == "cancel_order":
                return
            await self._validate_pending_terms(current, intent.details)
            current_quote = await self.latest_quote(intent.contract)
            self._validate_pending_quote(intent.contract, current_quote)
            edited_order_fields(current, intent.details, current_quote)
        else:
            available = [item for item in await self.contract_settings() if
                         str(item.get("market", item.get("contractCode", ""))).strip().upper()
                         == intent.contract]
            if len(available) != 1:
                raise ValueError("Exact account contract settings are unavailable or ambiguous.")
            validate_pending_amount(available[0], intent.amount)
            current_quote = await self.latest_quote(intent.contract)
            self._validate_pending_quote(intent.contract, current_quote)
            fields = intent.details
            pending_order_fields(
                intent.contract, intent.amount, intent.side or "",
                "LIMIT" if fields["limitOrStop"] else "STOP", fields["price"], fields["goodTill"],
                current_quote, fields.get("takeProfitPrice"), fields.get("takeProfitGoodTill"),
                fields.get("stopLossPrice"), fields.get("stopLossGoodTill"),
            )

    async def _execute_pending_mutation(self, pending: _PendingIntent) -> ExecutionResult:
        intent = pending.intent
        lock = self._order_locks.setdefault(intent.order_ref or intent.intent_id, asyncio.Lock())
        async with lock:
            if existing := self._results.get(intent.intent_id):
                return existing
            await self._guard_pending_submission(pending)
            request = mutation_request(intent, pending.client_order_id)
            self._record_submission(pending)

            async def before_send() -> None:
                try:
                    await self._guard_pending_submission(pending)
                    self._lifecycle.validate_dispatch_binding(pending)
                    if time.time() > intent.expires_at:
                        raise ValueError("The prepared intent has expired; nothing submitted.")
                    if mutation_request(intent, pending.client_order_id) != request:
                        raise ValueError("The approved request changed; nothing submitted.")
                except (ValueError, PermissionError) as error:
                    raise _SubmissionGuardRejected(str(error)) from error

            try:
                response = await self._authenticated_request(
                    "POST", self._fxserver_base(), request["path"], json=request["body"],
                    before_send=before_send,
                )
            except _SubmissionGuardRejected as error:
                result = ExecutionResult(
                    intent_id=intent.intent_id, state=ExecutionState.REJECTED,
                    operation=intent.operation, client_order_id=pending.client_order_id,
                    reference=intent.order_ref, message=str(error),
                    confirmation_evidence="LOCAL_GUARD_REJECTION",
                )
            except (ApiError, TimeoutError) as error:
                result = self._error_result(
                    intent_id=intent.intent_id, operation=intent.operation,
                    client_order_id=pending.client_order_id, error=error,
                )
                result.reference = intent.order_ref
            else:
                if intent.operation == "cancel_order" and response.status_code == 200:
                    result = ExecutionResult(
                        intent_id=intent.intent_id, state=ExecutionState.EXECUTED,
                        operation=intent.operation, reference=intent.order_ref,
                        message="Cancellation confirmed by the API.",
                        details={"submission_status_code": 200},
                    )
                else:
                    payload = self._optional_response_json(response)
                    value = payload.get("orderNo") if isinstance(payload, dict) else None
                    receipt = value.strip() if isinstance(value, str) and value.strip() else None
                    if response.status_code != 200 or (
                        intent.order_ref is not None and receipt != intent.order_ref
                    ) or (
                        intent.operation == "pending_order" and receipt is not None
                        and self._pending_order_claimed(pending, receipt)
                    ):
                        receipt = None
                    result = ExecutionResult(
                        intent_id=intent.intent_id, state=ExecutionState.UNKNOWN,
                        operation=intent.operation, client_order_id=pending.client_order_id,
                        reference=intent.order_ref or receipt,
                        message="Pending operation awaits read-back. Do not retry or replace it.",
                        details={"submission_status_code": response.status_code,
                                 "receipt_reference": receipt},
                    )
            finally:
                self._submission_in_progress.discard(intent.intent_id)
            self._store_result(intent.intent_id, result)
            if result.state != ExecutionState.UNKNOWN:
                return result
        return await self._reconcile_result(intent.intent_id, max_attempts=1)

    def execution_for_review(
        self, intent_id: str, confirmation_token: str, operation: str,
    ) -> OrderIntent:
        """Return verified, unsubmitted terms for the server's human review dialog."""
        pending = self._prepare_mutation_execution(intent_id, confirmation_token, True, operation)
        if intent_id in self._results:
            raise PermissionError(
                "This intent was already submitted. Use get_execution_status; do not execute again."
            )
        return pending.intent.model_copy(deep=True)

    def discard_reviewed_intent(self, reviewed: OrderIntent) -> None:
        """Revoke an unsubmitted review without deleting changed or unresolved journal state."""
        self._lifecycle.discard_reviewed(reviewed)

    def order_review(
        self, operations: tuple[str, ...], client_order_id: int,
    ) -> tuple[str, str]:
        pending = self._intents.get(str(client_order_id))
        if (pending is None or pending.client_order_id != client_order_id
                or pending.intent.operation not in operations):
            raise ValueError("No preview for this operation and client order ID.")
        return pending.intent.operation, pending.intent.confirmation_token

    def cancellation_review_token(self, intent_id: str) -> str:
        pending = self._intents.get(intent_id)
        if (pending is None or pending.intent.operation != "cancel_order"
                or pending.client_order_id is not None):
            raise ValueError("No cancellation preview for this intent ID.")
        return pending.intent.confirmation_token

    def _prepare_mutation_execution(
        self, intent_id: str, confirmation_token: str, approved: bool, operation: str
    ) -> _PendingIntent:
        return self._lifecycle.prepare_execution(intent_id, confirmation_token, approved, operation)

    def _fxserver_base(self) -> str:
        client = self._require_client()
        fxserver_url = getattr(client, "fxserver_url", None)
        if not isinstance(fxserver_url, str) or not fxserver_url:
            raise RuntimeError("Trader API client does not expose the FxServer REST base URL.")
        return fxserver_url

    @staticmethod
    def _optional_response_json(response: Any) -> Any:
        try:
            return response.json()
        except (AttributeError, ValueError):
            return None

    async def _check_pending_change(
        self, result: ExecutionResult, pending: _PendingIntent,
    ) -> ExecutionResult:
        return await check_pending_change(result, pending, self._read_pending_order)

    def execution_status(self, intent_id: str) -> ExecutionResult | None:
        result = self._results.get(intent_id)
        if result is None:
            return None
        return self._binding_checked_result(result, intent_id)

    def _binding_checked_result(self, result: ExecutionResult, intent_id: str) -> ExecutionResult:
        return self._binding.checked_result(
            result, intent_id, self._intents.get(intent_id), self.settings,
        )

    async def refresh_execution_status(self, intent_id: str) -> ExecutionResult | None:
        result = self.execution_status(intent_id)
        if result is not self._results.get(intent_id):
            return result
        if result is None or result.state != ExecutionState.UNKNOWN:
            return result
        if result.operation == "market_order" and result.details.get("netting") is True:
            return result
        return await self._reconcile_result(intent_id)

    async def _reconcile_result(
        self, intent_id: str, *, max_attempts: int = MAX_ATTEMPTS
    ) -> ExecutionResult:
        return await self._lifecycle.reconcile(
            intent_id, self._check_execution, max_attempts=max_attempts,
        )

    async def refresh_client_order_status(self, client_order_id: int) -> ExecutionResult | None:
        matches = {
            key for key, pending in self._intents.items()
            if pending.client_order_id == client_order_id
        }
        matches.update(
            key for key, result in self._results.items()
            if result.client_order_id == client_order_id
        )
        if len(matches) > 1:
            raise ValueError("The journal has conflicting records for this client order ID.")
        if not matches:
            return None
        key = matches.pop()
        pending = self._intents.get(key)
        result = self._results.get(key)
        if pending is not None and (
            pending.client_order_id != client_order_id
            or (result is not None and result.client_order_id != client_order_id)
        ):
            raise ValueError("The journal has conflicting records for this client order ID.")
        return await self.refresh_execution_status(key)

    async def _check_execution(
        self, result: ExecutionResult, pending: _PendingIntent
    ) -> ExecutionResult:
        verified = self._binding_checked_result(result, result.intent_id)
        if verified is not result:
            return verified
        if pending.intent.operation == "market_order":
            if pending.intent.details:
                return await self._check_protected_market(result, pending)
            reconciled = await self._reconcile_market_deal(pending)
            if reconciled:
                result = result.model_copy(update={
                    "state": ExecutionState.EXECUTED,
                    "reference": reconciled,
                    "message": "Market order reconciled from account state.",
                    "reconciled": True,
                    "confirmation_evidence": "MATCHED_ACCOUNT_POSITION",
                })
        elif pending.intent.operation == "pending_order":
            match = await self._pending_order_state(pending)
            if match is not None:
                reference, order_status = match
                result = result.model_copy(update={
                    "state": ExecutionState.EXECUTED, "reference": reference,
                    "message": (
                        f"Pending order submission confirmed in {order_status.lower()} orders. "
                        "This is not position or fill confirmation."
                    ),
                    "reconciled": True, "confirmation_evidence": "MATCHED_PENDING_ORDER",
                    "details": dict(result.details, order_status=order_status),
                })
        elif pending.intent.operation == "position_protection":
            result = await self._check_position_protection(result, pending)
        elif pending.intent.operation == "liquidation":
            result = await reconcile_liquidation(
                pending.intent, result, self.position_detail, self._execution_positions,
                self._liquidation_read,
            )
        elif pending.intent.operation in {"cancel_order", "edit_order"}:
            result = await self._check_pending_change(result, pending)
        return self._binding_checked_result(result, result.intent_id)

    async def _check_protected_market(
        self, result: ExecutionResult, pending: _PendingIntent,
    ) -> ExecutionResult:
        mismatch_seen = result.details.get("protection_review_required") is True or (
            result.protection is not None and result.protection.status == "MISMATCH"
        )
        if mismatch_seen:
            result.next_safe_action = "MANUAL_REVIEW"
        reference = result.reference
        if reference is None:
            reference = await self._reconcile_market_deal(pending)
            if reference is None:
                return result
            # Retain discovered identity even when the following protection read fails.
            result.reference = reference
            result.details = dict(result.details, entry_confirmation="MATCHED_ACCOUNT_POSITION")
        detail = await self._require_client().get_position_detail(reference)
        if (
            not isinstance(detail, dict) or _record_ref(detail) != reference
            or not _record_matches_trade(
                detail, contract=pending.intent.contract, amount=pending.intent.amount,
                buy=pending.intent.side == "BUY",
            )
            or _record_client_order_id(detail) not in {None, str(pending.client_order_id)}
            or self._market_reference_claimed(pending, reference)
        ):
            return self._binding_checked_result(result, result.intent_id)
        readback_details = {
            key: value for key, value in result.details.items()
            if key not in {"protection_order_refs", "position_protection"}
        }
        readback_details["protection_readback_source"] = "POSITION_DETAIL"
        evidence = assess_protection(pending.intent.details, detail)
        prefixes = [
            prefix for prefix in ("takeProfit", "stopLoss")
            if prefix + "Price" in pending.intent.details
        ]
        if any(prefix + "Order" in detail for prefix in ("takeProfit", "stopLoss")):
            position_evidence = evidence
            order_refs: dict[str, str] = {}
            orders: dict[str, dict[str, Any] | None] = {}
            for prefix in prefixes:
                attached = detail.get(prefix + "Order")
                order_ref = _record_ref(attached) if isinstance(attached, dict) else None
                if order_ref is not None and order_ref.isdecimal() and int(order_ref) > 0:
                    order_refs[prefix] = order_ref
            if len(set(order_refs.values())) == len(order_refs):
                for prefix, order_ref in order_refs.items():
                    orders[prefix] = await self.order_detail(order_ref, 1)
            # The position may be closed, resized or reprotected during these reads.
            current = await self._require_client().get_position_detail(reference)
            observed: dict[str, Any] = {}
            if (
                isinstance(current, dict) and _record_ref(current) == reference
                and _record_matches_trade(
                    current, contract=pending.intent.contract, amount=pending.intent.amount,
                    buy=pending.intent.side == "BUY",
                )
                and _record_client_order_id(current) in {None, str(pending.client_order_id)}
                and not self._market_reference_claimed(pending, reference)
            ):
                for prefix, order in orders.items():
                    attached = current.get(prefix + "Order")
                    if isinstance(attached, dict) and _record_ref(attached) == order_refs[prefix]:
                        observed.update(linked_protection_fields(
                            order, pending.intent, prefix=prefix,
                            order_ref=order_refs[prefix], position_ref=reference,
                        ))
            evidence = assess_protection(pending.intent.details, observed)
            evidence.reason = evidence.reason.replace(
                "position detail", "linked working order detail",
            )
            if evidence.status == "VERIFIED" and position_evidence.status != "VERIFIED":
                evidence.reason += " Position protection fields were incomplete or inconsistent."
            readback_details = dict(
                readback_details, protection_readback_source="LINKED_WORKING_ORDER_DETAIL",
                protection_order_refs=order_refs,
                position_protection=position_evidence.model_dump(mode="json"),
            )
        verified = evidence.status == "VERIFIED"
        review_required = not verified and (mismatch_seen or evidence.status == "MISMATCH")
        result = result.model_copy(update={
            "protection": evidence,
            "state": ExecutionState.EXECUTED if verified else ExecutionState.UNKNOWN,
            "reconciled": verified,
            "confirmation_evidence": "MATCHED_POSITION_PROTECTION" if verified else "NONE",
            "details": dict(readback_details, protection_review_required=review_required),
            "next_safe_action": (
                "NONE" if verified else
                "MANUAL_REVIEW" if review_required else
                "CHECK_EXECUTION_STATUS"
            ),
            "message": (
                "Market entry and requested protection confirmed from read-back."
                if verified else
                "An entry reference is known, but requested protection is not verified. "
                "Do not resubmit or automatically modify/close the position. " + evidence.reason
            ),
        })
        return self._binding_checked_result(result, result.intent_id)

    async def _pending_order_state(self, pending: _PendingIntent) -> tuple[str, str] | None:
        if self._pending_order_claimed(pending):
            return None
        payload = await self._order_snapshot()
        candidates: list[tuple[dict[str, Any], str, str, int]] = []
        client_order_id = str(self._require_client_order_id(pending))
        receipt = self._results[pending.intent.intent_id].details.get("receipt_reference")
        for key, status, order_type in (
            ("workingOrders", "WORKING", 1), ("executedOrders", "EXECUTED", 2),
            ("cancelledOrders", "CANCELLED", 3),
        ):
            records = payload[key]
            refs = _position_refs(records)
            for record, reference in zip(records, refs, strict=True):
                record_id = order_client_id(record)
                if record_id == client_order_id or (
                    reference == receipt and record_id is None
                ):
                    candidates.append((record, reference, status, order_type))
        # Similar terms alone cannot establish ownership of an order after a missing response.
        if len(candidates) != 1:
            return None
        record, reference, status, order_type = candidates[0]
        if self._pending_order_claimed(pending, reference) or not matches_pending_order(
            record, pending.intent, summary_only=True,
        ):
            return None
        detail_fields = {"limitOrStop", "good"}
        detail_fields.update(
            key.replace("GoodTill", "Good") for key in pending.intent.details
            if key.startswith(("takeProfit", "stopLoss"))
        )
        if not detail_fields.issubset(record):
            detail = await self.order_detail(reference, order_type)
            if detail is None:
                return None
            try:
                if (order_reference(detail) != reference
                        or order_client_id(detail) not in {None, client_order_id}):
                    return None
            except ValueError as error:
                raise ApiError("Order detail has an unreliable reference or client ID.") from error
            record = detail
        if self._pending_order_claimed(pending, reference):
            return None
        return (reference, status) if matches_pending_order(record, pending.intent) else None

    def _pending_order_claimed(
        self, pending: _PendingIntent, reference: str | None = None,
    ) -> bool:
        for intent_id, other in self._intents.items():
            if intent_id == pending.intent.intent_id:
                continue
            if not matches_account_binding(self.settings, other.intent.account_binding):
                continue
            if (
                pending.client_order_id is not None
                and other.client_order_id == pending.client_order_id
            ):
                return True
            result = self._results.get(intent_id)
            if (
                reference is not None and result is not None
                and result.operation == "pending_order" and result.state == ExecutionState.EXECUTED
                and result.reference is not None and result.reference.strip() == reference
            ):
                return True
        return False

    async def _reconcile_market_deal(self, pending: _PendingIntent) -> str | None:
        response = await self._authenticated_request(
            "GET", self._webproxy_base(), "getOrderToday",
        )
        payload = self._response_json(response, "Order snapshot")
        if not isinstance(payload, dict):
            raise ApiError("Order snapshot had an unexpected shape.")
        candidates: list[dict[str, Any]] = []
        foreign_refs: set[str] = set()
        client_order_id = self._require_client_order_id(pending)
        for key in ("workingOrders", "executedOrders", "cancelledOrders"):
            records = payload.get(key, [])
            if not isinstance(records, list) or not all(isinstance(item, dict) for item in records):
                raise ApiError("Order snapshot had an unexpected shape.")
            references = _position_refs(records)
            records = [dict(record, ref=reference) for record, reference in zip(
                records, references, strict=True,
            )]
            foreign_refs.update(
                record["ref"] for record in records
                if _record_client_order_id(record) not in {None, str(client_order_id)}
            )
            candidates.extend(
                record for record in records
                if _record_client_order_id(record) == str(client_order_id)
                and _record_matches_trade(
                    record, contract=pending.intent.contract,
                    amount=pending.intent.amount, buy=pending.intent.side == "BUY",
                )
            )
        excluded_refs = pending.position_refs_before_submission
        if not candidates and excluded_refs is not None:
            # Validate the complete snapshot before deciding that one new position is unique.
            positions = await self._execution_positions()
            candidates = [
                position for position in positions
                if _record_ref(position) not in excluded_refs
                and _record_ref(position) not in foreign_refs
                and _record_client_order_id(position) in {None, str(client_order_id)}
                and not self._market_reference_claimed(pending, position["ref"])
                and (
                    _record_client_order_id(position) == str(client_order_id)
                    or not self._has_competing_market_execution(pending)
                )
                and _record_matches_trade(
                    position, contract=pending.intent.contract,
                    amount=pending.intent.amount, buy=pending.intent.side == "BUY",
                )
            ]
        # Without a pre-write baseline, only an explicit order-ID match is reliable.
        reference = _unique_record_ref(candidates)
        if reference is None or reference in foreign_refs:
            return None
        if pending.intent.details and reference in (excluded_refs or ()):
            return None
        detail = await self._require_client().get_position_detail(reference)
        if detail is None or _record_client_order_id(detail) not in {None, str(client_order_id)}:
            return None
        explicit_match = any(
            _record_client_order_id(record) == str(client_order_id) for record in candidates
        )
        if pending.intent.details and not (
            explicit_match or _record_client_order_id(detail) == str(client_order_id)
        ):
            return None
        # The journal may change during the detail read. Recheck ownership after the last await.
        if self._market_reference_claimed(pending, reference) or (
            not explicit_match and self._has_competing_market_execution(pending)
        ):
            return None
        return reference

    def _market_reference_claimed(self, pending: _PendingIntent, reference: str) -> bool:
        return any(
            intent_id != pending.intent.intent_id
            and result.operation == "market_order"
            and result.state in {ExecutionState.EXECUTED, ExecutionState.UNKNOWN}
            and result.reference is not None
            and result.reference.strip() == reference
            for intent_id, result in self._results.items()
        )

    def _has_competing_market_execution(self, pending: _PendingIntent) -> bool:
        for intent_id, other in self._intents.items():
            result = self._results.get(intent_id)
            if intent_id == pending.intent.intent_id or result is None:
                continue
            if result.state != ExecutionState.UNKNOWN or other.intent.operation != "market_order":
                continue
            if (
                other.intent.contract.upper() == pending.intent.contract.upper()
                and other.intent.side == pending.intent.side
                and math.isclose(
                    other.intent.amount, pending.intent.amount, rel_tol=1e-9, abs_tol=1e-9,
                )
            ):
                return True
        return False

    async def _liquidation_read(self, path: str, params: dict[str, str]) -> Any:
        response = await self._authenticated_request(
            "GET", self._webproxy_base(), path, params=params,
        )
        return self._response_json(response, "Liquidation read-back")


def _position_refs(positions: object) -> tuple[str, ...]:
    if not isinstance(positions, list):
        raise ApiError("Position snapshot had an unexpected shape.")
    references: list[str] = []
    for record in positions:
        if not isinstance(record, dict):
            raise ApiError("Position snapshot did not contain reliable references.")
        reference = None
        for key in ("ref", "orderNo", "dealRef", "orderRef", "order_no", "id"):
            value = record.get(key)
            if value is None or (isinstance(value, str) and not value.strip()):
                continue
            if isinstance(value, bool) or not isinstance(value, (str, int)):
                raise ApiError("Position snapshot did not contain reliable references.")
            reference = str(value).strip()
            break
        if reference is None:
            raise ApiError("Position snapshot did not contain reliable references.")
        references.append(reference)
    return tuple(references)


def _validate_contract_trade_rules(settings: dict[str, Any], amount: float) -> None:
    if settings.get("tradable") is False or settings.get("enabled") is False:
        raise ValueError("Contract is not tradable for this account.")

    contract_size = _positive_number(settings.get("contractSize"), default=1.0)
    lots = amount / contract_size
    minimum = _positive_number(settings.get("minTradeLot"), default=0.0)
    increment = _positive_number(settings.get("minLotIncrementUnit"), default=0.0)
    if lots < minimum - 1e-9:
        raise ValueError(f"amount is below the minimum trade lot ({minimum}).")
    if increment and abs((lots - minimum) / increment - round((lots - minimum) / increment)) > 1e-8:
        raise ValueError(f"amount must use lot increments of {increment}.")
    limits = [
        _positive_number(settings.get(name), default=0.0)
        for name in ("maxLotPerTrade", "maxOrderLot", "tradeLimitLot")
    ]
    maximum = min(limit for limit in limits if limit > 0) if any(limits) else 0.0
    if maximum and lots > maximum + 1e-9:
        raise ValueError(f"amount exceeds the maximum trade lot ({maximum}).")


def _positive_number(value: Any, *, default: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) and number > 0 else default


def _history_params(begin_date: str, end_date: str, currency: str) -> dict[str, str]:
    begin = begin_date.strip()
    end = end_date.strip()
    if not begin or not end:
        raise ValueError("begin_date and end_date must not be empty.")
    params = {"beginDate": begin, "endDate": end}
    if currency.strip():
        params["currency"] = currency.strip()
    return params


def _record_matches_ref(record: object, order_ref: str) -> bool:
    if not isinstance(record, dict):
        return False
    wanted = str(order_ref).strip()
    return any(
        str(record.get(key, "")).strip() == wanted
        for key in ("orderNo", "orderRef", "order_no", "ref", "id", "dealRef")
    )


def _response_reference(payload: object) -> str | None:
    if not isinstance(payload, dict):
        return None
    for key in ("orderNo", "orderRef", "order_no", "ref"):
        value = payload.get(key)
        if value is not None and str(value).strip():
            return str(value)
    return None
