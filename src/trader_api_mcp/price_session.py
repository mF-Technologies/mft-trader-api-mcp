"""Manage the MCP price stream through the Price Agent SDK.

Adapted from the mFT Trader API Client Starter Kit (Apache-2.0).
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol, cast

import httpx

from .config import ConfigError, Settings


class PriceTransportError(TimeoutError):
    """Raised when the shared FxServer/Price Agent transport is unhealthy."""


class QuoteUnavailableError(TimeoutError):
    """Raised when one contract has no fresh quote on a healthy transport."""


PRICE_STREAM_STALE_SECONDS = 120.0
PRICE_CONNECT_TIMEOUT_SECONDS = 30.0
PRICE_CONNECT_TIMEOUT_MESSAGE = "Price stream connection timed out."


@dataclass(frozen=True)
class Quote:
    contract: str
    bid: float
    ask: float
    tag: str


def _is_quickjs_exception(error: BaseException) -> bool:
    error_type = type(error)
    return error_type.__module__ == "_quickjs" and error_type.__name__ == "JSException"


class PriceClient(Protocol):
    def init(self, config: dict[str, str]) -> None: ...
    async def login(self) -> Any: ...
    def get_price_info(self, contract: str) -> Any: ...


class PriceStreamSession:
    def __init__(
        self,
        config: Settings,
        *,
        client_factory: Callable[[], PriceClient] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config
        self._client_factory = client_factory
        self._clock = clock
        self._client: PriceClient | None = None
        self._connection_lock = asyncio.Lock()
        self._connection_task: asyncio.Task[None] | None = None
        self._login_task: asyncio.Task[Any] | None = None
        self._sdk_restart_required = False
        self._price_listener_id: str | None = None
        self._event_listener_id: str | None = None
        self._last_updates: dict[str, float] = {}
        self._last_stream_update: float | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._previous_exception_handler: (
            Callable[[asyncio.AbstractEventLoop, dict[str, Any]], object] | None
        ) = None
        self._background_error: BaseException | None = None

    def _validate(self) -> None:
        required = {
            "TRADER_API_FXSERVER_WS_URL": self.config.fxserver_ws_url,
            "TRADER_API_PRICE_AGENT_WS_URL": self.config.price_agent_ws_url,
            "TRADER_API_USERNAME": self.config.username,
            "TRADER_API_TRADE_KEY": self.config.trade_key,
            "TRADER_API_KEY": self.config.api_key,
        }
        missing = [name for name, value in required.items() if not value]
        if missing:
            raise ConfigError("Price client settings are missing: " + ", ".join(missing))

    async def _make_client(self) -> PriceClient:
        if self._client_factory is not None:
            return self._client_factory()
        try:
            from fxserverclientpython import (  # type: ignore[import-untyped]
                FxServerClientLib,
                LoginRequest,
            )
        except ImportError as error:
            raise ConfigError("The Price Agent SDK could not be imported.") from error

        # SDK 0.1.10 exchanges the token synchronously inside init(). Keep its
        # QuickJS setup on this loop and perform only the HTTP request asynchronously.
        base_url = self.config.web_proxy_url.rstrip("/")
        api_url = base_url if base_url.endswith("/api") else f"{base_url}/api"
        try:
            async with httpx.AsyncClient(
                cookies={"CompanyName": "ebl"}, follow_redirects=True, timeout=None
            ) as http:
                response = await http.post(
                    f"{api_url}/tokens/auth",
                    headers={
                        "Authorization": f"Bearer {self.config.api_key}",
                        "Content-Type": "application/json",
                        "User-Agent": "PythonLibrary",
                    },
                )
                response.raise_for_status()
                payload = response.json()
        except (httpx.HTTPError, ValueError) as error:
            raise PriceTransportError(
                "Price Agent authentication or connection request failed."
            ) from error
        token = payload.get("access_token") if isinstance(payload, dict) else None
        if not isinstance(token, str) or not token:
            raise PriceTransportError("Price Agent authentication returned no access token.")

        class PriceSdkClient(FxServerClientLib):  # type: ignore[misc]
            def construct_login_request(self, config: dict[str, str]) -> Any:
                return LoginRequest(username=config["username"], password_token=token, login_type=1)

        return cast(PriceClient, PriceSdkClient(asyncio.get_running_loop()))

    async def connect(self) -> None:
        async with self._connection_lock:
            if self._client is not None:
                return
            task = self._connection_task
            if task is None:
                if self._sdk_restart_required:
                    raise PriceTransportError(
                        "Price connection requires a process restart after interrupted SDK login."
                    )
                task = self._connection_task = asyncio.create_task(self._connect())
                task.add_done_callback(self._finish_connection)
        await asyncio.wait({task})
        if task.cancelled():
            raise PriceTransportError("Price connection closed during startup.")
        task.result()

    def _finish_connection(self, task: asyncio.Task[None]) -> None:
        if self._connection_task is task:
            self._connection_task = None
        if not task.cancelled():
            task.exception()

    def _finish_login(self, task: asyncio.Task[Any]) -> None:
        if self._login_task is task:
            self._login_task = None
        if not task.cancelled():
            task.exception()

    async def _connect(self) -> None:
        self._validate()
        budget = asyncio.timeout(PRICE_CONNECT_TIMEOUT_SECONDS)
        login: asyncio.Task[Any] | None = None
        try:
            async with budget:
                client = await self._make_client()
                loop = self._loop = asyncio.get_running_loop()
                self._previous_exception_handler = loop.get_exception_handler()
                self._background_error = None
                loop.set_exception_handler(self._handle_loop_exception)
                client.init(
                    {
                        "endpoint": self.config.fxserver_ws_url,
                        "price_agent_endpoint": self.config.price_agent_ws_url,
                        "trade_key": self.config.trade_key,
                        "webproxy_endpoint": self.config.web_proxy_url,
                        "username": self.config.username,
                        "valid_generated_token": self.config.api_key,
                    }
                )
                login = self._login_task = asyncio.create_task(client.login())
                login.add_done_callback(self._finish_login)
                # The SDK completes its own Future from JS, including after close.
                await asyncio.shield(login)
        except BaseException as error:
            self._restore_loop_exception_handler()
            timed_out = isinstance(error, TimeoutError) and budget.expired()
            if login is not None and (timed_out or isinstance(error, asyncio.CancelledError)):
                # The SDK has no safe logout for an abandoned login in this process.
                self._sdk_restart_required = True
            if timed_out:
                raise PriceTransportError(PRICE_CONNECT_TIMEOUT_MESSAGE) from error
            raise
        self._client = client
        self._last_updates.clear()
        self._last_stream_update = None

        def price_update(event: Any) -> None:
            if self._client is client:
                self._record_price_update(event)

        def server_event(event: Any) -> None:
            if self._client is client:
                self._record_server_event(event)

        add_listener = getattr(client, "add_price_listener", None)
        try:
            if add_listener is not None:
                self._price_listener_id = str(add_listener(price_update))
        except Exception:
            self._price_listener_id = None
        add_event_listener = getattr(client, "add_event_listener", None)
        try:
            if add_event_listener is not None:
                self._event_listener_id = str(add_event_listener(server_event))
        except Exception:
            self._event_listener_id = None

    async def close(self) -> None:
        async with self._connection_lock:
            task = self._connection_task
            try:
                if task is not None and not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            finally:
                self._connection_task = None
                # SDK 0.1.10 can crash during logout. The event loop owns final cleanup.
                self._client = None
                self._price_listener_id = None
                self._event_listener_id = None
                self._last_updates.clear()
                self._last_stream_update = None
                self._background_error = None
                self._restore_loop_exception_handler()

    def _record_price_update(self, event: Any) -> None:
        received_at = self._clock()
        self._last_stream_update = received_at
        for contract in getattr(event, "contract_codes", ()):
            self._last_updates[str(contract).strip().upper()] = received_at

    def _record_server_event(self, event: Any) -> None:
        if getattr(event, "type", "") != "ConnectionEvent":
            return
        fx_connected = bool(getattr(event, "fx_server_connected", True))
        price_connected = bool(getattr(event, "price_agent_connected", True))
        if not fx_connected or not price_connected:
            self._background_error = RuntimeError("FxServer or Price Agent reported a disconnect.")

    def _handle_loop_exception(
        self, loop: asyncio.AbstractEventLoop, context: dict[str, Any]
    ) -> None:
        exception = context.get("exception")
        if isinstance(exception, RuntimeError) and str(exception) == "Client is not connected":
            self._background_error = exception
            return
        if isinstance(exception, BaseException) and _is_quickjs_exception(exception):
            self._background_error = exception
            return
        if self._previous_exception_handler is not None:
            self._previous_exception_handler(loop, context)
        else:
            loop.default_exception_handler(context)

    def _restore_loop_exception_handler(self) -> None:
        if (
            self._loop is not None
            and self._loop.get_exception_handler() == self._handle_loop_exception
        ):
            self._loop.set_exception_handler(self._previous_exception_handler)
        self._loop = None
        self._previous_exception_handler = None

    def _raise_background_error(self) -> None:
        if self._background_error is not None:
            if _is_quickjs_exception(self._background_error):
                message = "Price transport JavaScript runtime failed; restart the process."
            elif str(self._background_error) == "Client is not connected":
                message = "Price transport background task disconnected; restart the process."
            else:
                message = "Price transport reported a disconnect; restart the process."
            raise PriceTransportError(message) from self._background_error

    async def get_quote(self, contract: str, *, timeout_seconds: float = 10) -> Quote:
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be greater than zero.")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_seconds
        self._raise_background_error()
        if self._client is None:
            budget = asyncio.timeout_at(deadline)
            try:
                async with budget:
                    await self.connect()
            except TimeoutError as error:
                if budget.expired():
                    raise PriceTransportError(PRICE_CONNECT_TIMEOUT_MESSAGE) from error
                raise
        if self._price_listener_id is None:
            raise PriceTransportError(
                "Price update listener is unavailable; refusing cached quote."
            )
        while loop.time() < deadline:
            self._raise_background_error()
            if self._client is None:
                break
            try:
                price = self._client.get_price_info(contract)
            except Exception as error:
                raise PriceTransportError(f"Price transport failed for {contract}.") from error
            last_update = self._last_updates.get(contract.strip().upper())
            if (
                self._price_listener_id is not None
                and self._last_stream_update is not None
                and self._clock() - self._last_stream_update > PRICE_STREAM_STALE_SECONDS
            ):
                raise PriceTransportError(
                    "Shared price stream stopped updating; restart the process."
                )
            if price is not None and last_update is not None:
                return Quote(
                    contract=contract,
                    bid=float(price.bid),
                    ask=float(price.ask),
                    tag=str(price.tag),
                )
            await asyncio.sleep(min(0.1, max(0.0, deadline - loop.time())))
        raise QuoteUnavailableError(f"No fresh quote received for {contract}.")
