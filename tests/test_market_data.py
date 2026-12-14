import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from requests.exceptions import ConnectionError, HTTPError, Timeout

from trader_api_mcp.backend import TraderBackend
from trader_api_mcp.config import Settings
from trader_api_mcp.health_check import _failure_details
from trader_api_mcp.market_data import ObservedPriceSession, assess_bars
from trader_api_mcp.models import Freshness, Quote
from trader_api_mcp.price_session import PriceTransportError, QuoteUnavailableError
from trader_api_mcp.trader_client import ApiError, Bar, TraderApiClient


def settings(tmp_path) -> Settings:
    return Settings(
        environment="demo", api_key="key", username="user", trade_key="trade",
        web_proxy_url="https://example.invalid", fxserver_rest_url="https://example.invalid",
        fxserver_ws_url="wss://example.invalid", price_agent_ws_url="wss://example.invalid",
        chart_server_url="https://example.invalid", enable_trading=True,
        require_confirmation=True, journal_path=str(tmp_path / "journal.json"),
    )


def bar(start_seconds: int, **overrides) -> dict:
    return {"time_ms": start_seconds * 1000, "open": 1.0, "high": 2.0,
            "low": 0.5, "close": 1.5, **overrides}


def assess(bars: list[dict], now: float = 190, period: int = 1):
    return assess_bars("LLG", period, 200, bars, now=now, grace_seconds=30)


@pytest.mark.parametrize(("now", "state"), [(180, "FRESH"), (190, "FRESH"),
                                             (210, "FRESH"), (210.001, "STALE")])
def test_bar_age_uses_completion_time_and_publication_grace(now, state) -> None:
    result = assess([bar(60)], now=now)
    assert result.freshness.status == state
    assert result.freshness.timestamp_ms == 120_000
    assert result.freshness.age_seconds == pytest.approx(now - 120)
    assert result.freshness.max_age_seconds == 90


@pytest.mark.parametrize(("bars", "reason"), [
    ([bar(180)], "not completed"),
    ([bar(60), bar(60)], "duplicated"),
    ([bar(60), bar(0)], "out of order"),
    ([bar(60, close=float("nan"))], "Invalid bar price"),
    ([bar(60, low=2)], "price range"),
    ([bar(60, time_ms=True)], "timestamp"),
])
def test_invalid_bars_are_never_fresh(bars, reason) -> None:
    result = assess(bars)
    assert result.freshness.status == "UNKNOWN"
    assert reason in result.freshness.reason


def test_empty_bars_are_unavailable_and_monthly_age_is_unknown() -> None:
    assert assess([]).freshness.status == "UNAVAILABLE"
    assert assess([bar(60)], period=5).freshness.status == "UNKNOWN"


def test_recent_tail_does_not_hide_interval_breaks() -> None:
    result = assess([bar(0), bar(120)], now=200)
    assert result.freshness.status == "FRESH"
    assert result.irregular_intervals == 1


def test_one_contract_updates_do_not_refresh_another_and_wall_clock_is_not_age(tmp_path) -> None:
    clock = [0.0]
    wall = [1000.0]
    session = ObservedPriceSession(
        settings(tmp_path), clock=lambda: clock[0], wall_clock=lambda: wall[0],
    )
    assert session.quote_freshness("LLG", 30).status == "UNKNOWN"
    session._record_price_update(SimpleNamespace(contract_codes=[" llg "]))
    clock[0] = 31
    wall[0] = 900  # A wall-clock correction must not make the quote young again.
    session._record_price_update(SimpleNamespace(contract_codes=["USDJPY"]))
    gold = session.quote_freshness("LLG", 30)
    assert gold.status == "STALE"
    assert gold.age_seconds == 31
    assert gold.timestamp_ms == 1_000_000
    assert gold.timestamp_basis == "LOCAL_RECEIVE_TIME"
    assert session.quote_freshness("USDJPY", 30).status == "FRESH"


async def test_close_forgets_observations(tmp_path) -> None:
    session = ObservedPriceSession(settings(tmp_path))
    session._record_price_update(SimpleNamespace(contract_codes=["LLG"]))
    await session.close()
    assert session.quote_freshness("LLG", 30).status == "UNKNOWN"


async def test_concurrent_price_connects_share_login_and_ignore_old_callbacks(tmp_path) -> None:
    login_started = asyncio.Event()
    allow_login = asyncio.Event()
    clients = []
    loop = asyncio.get_running_loop()
    original_handler = loop.get_exception_handler()

    class Client:
        def init(self, config):
            pass

        async def login(self):
            clients.append(self)
            login_started.set()
            await allow_login.wait()

        def add_price_listener(self, callback):
            self.on_price = callback
            return "price-listener"

        def add_event_listener(self, callback):
            self.on_event = callback
            return "event-listener"

    session = ObservedPriceSession(settings(tmp_path), client_factory=Client)
    try:
        first = asyncio.create_task(session.connect())
        await login_started.wait()
        second = asyncio.create_task(session.connect())
        await asyncio.sleep(0)
        allow_login.set()
        await asyncio.gather(first, second)

        assert len(clients) == 1
        clients[0].on_price(SimpleNamespace(contract_codes=["LLG"]))
        assert session.quote_freshness("LLG", 30).status == "FRESH"
        await session.close()
        assert loop.get_exception_handler() == original_handler

        await session.connect()
        clients[0].on_price(SimpleNamespace(contract_codes=["LLG"]))
        clients[0].on_event(SimpleNamespace(type="ConnectionEvent", fx_server_connected=False))
        assert session.quote_freshness("LLG", 30).status == "UNKNOWN"
        assert session._background_error is None
        clients[1].on_price(SimpleNamespace(contract_codes=["LLG"]))
        assert session.quote_freshness("LLG", 30).status == "FRESH"
        await session.close()
        assert loop.get_exception_handler() == original_handler
    finally:
        await session.close()
        loop.set_exception_handler(original_handler)


async def test_quote_timeout_does_not_cancel_shared_login(tmp_path) -> None:
    login_started = asyncio.Event()
    login_reply = asyncio.get_running_loop().create_future()
    login_count = 0

    class Client:
        def init(self, config):
            pass

        async def login(self):
            nonlocal login_count
            login_count += 1
            login_started.set()
            await login_reply

        def add_price_listener(self, callback):
            self.on_price = callback
            return "listener"

        def get_price_info(self, contract):
            self.on_price(SimpleNamespace(contract_codes=[contract]))
            return SimpleNamespace(bid=1.0, ask=1.1, tag="tag")

    session = ObservedPriceSession(settings(tmp_path), client_factory=Client)
    short = asyncio.create_task(session.get_quote("GBP", timeout_seconds=0.02))
    long = asyncio.create_task(session.get_quote("GBP", timeout_seconds=2))
    try:
        await asyncio.wait_for(login_started.wait(), timeout=1)
        with pytest.raises(PriceTransportError, match="connection timed out") as raised:
            await asyncio.wait_for(asyncio.shield(short), timeout=0.3)
        assert _failure_details(RuntimeError(str(raised.value))) == ("error", "category=transport")
        assert not login_reply.done()
        assert not long.done()
        login_reply.set_result(None)
        assert (await long).tag == "tag"
        assert login_count == 1
    finally:
        if not login_reply.done():
            login_reply.set_result(None)
        await asyncio.gather(short, long, return_exceptions=True)
        await session.close()


async def test_quote_uses_only_remaining_budget_after_login(tmp_path) -> None:
    class Client:
        def init(self, config):
            pass

        async def login(self):
            await asyncio.sleep(0.2)

        def add_price_listener(self, callback):
            return "listener"

        def get_price_info(self, contract):
            return None

    session = ObservedPriceSession(settings(tmp_path), client_factory=Client)
    try:
        with pytest.raises(QuoteUnavailableError, match="No fresh quote"):
            await asyncio.wait_for(session.get_quote("GBP", timeout_seconds=0.4), timeout=0.55)
    finally:
        await session.close()


async def test_sdk_connection_message_omits_query_and_credentials(monkeypatch, caplog):
    from fxserverclientpython import websocket_client

    client = websocket_client.WebSocketClient(
        "wss://sample:fixture@example.invalid/prices?token=fixture", Mock(),
    )
    monkeypatch.setattr(websocket_client.websockets, "connect", AsyncMock())
    monkeypatch.setattr(client, "receive_loop", AsyncMock())
    with caplog.at_level("INFO", logger=websocket_client.__name__):
        await client.connect()
        await client.receive_task
    assert "Connected to wss://example.invalid/prices" in caplog.messages
    assert "fixture" not in caplog.text


async def test_slow_token_exchange_is_shared_without_blocking_quote_deadline(
    tmp_path, monkeypatch,
) -> None:
    from fxserverclientpython import FxServerClientLib

    exchange_started = asyncio.Event()
    allow_exchange = asyncio.Event()
    requests = []
    login = AsyncMock()

    async def exchange(request):
        requests.append(request)
        exchange_started.set()
        await allow_exchange.wait()
        return httpx.Response(200, json={"access_token": "synthetic-access-token"})

    async def sdk_login(client):
        await login(client._login_request)

    def listener(client, callback):
        client.on_price = callback
        return "listener"

    def price(client, contract):
        client.on_price(SimpleNamespace(contract_codes=[contract]))
        return SimpleNamespace(bid=1.0, ask=1.1, tag="tag")

    http_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: http_client(
        **kwargs, transport=httpx.MockTransport(exchange),
    ))
    monkeypatch.setattr(FxServerClientLib, "__init__", lambda *_: None)
    monkeypatch.setattr(FxServerClientLib, "init", FxServerClientLib.user_config_validation)
    monkeypatch.setattr(FxServerClientLib, "login", sdk_login)
    monkeypatch.setattr(FxServerClientLib, "add_price_listener", listener)
    monkeypatch.setattr(FxServerClientLib, "add_event_listener", None)
    monkeypatch.setattr(FxServerClientLib, "get_price_info", price)

    session = ObservedPriceSession(settings(tmp_path))
    long = asyncio.create_task(session.get_quote("GBP", timeout_seconds=2))
    try:
        await asyncio.wait_for(exchange_started.wait(), timeout=1)
        with pytest.raises(PriceTransportError, match="connection timed out"):
            await asyncio.wait_for(session.get_quote("GBP", timeout_seconds=0.02), timeout=0.3)
        login.assert_not_awaited()
        allow_exchange.set()
        assert (await long).tag == "tag"
        assert len(requests) == 1
        request = requests[0]
        assert request.method == "POST"
        assert str(request.url) == "https://example.invalid/api/tokens/auth"
        assert request.headers["Authorization"] == "Bearer key"
        assert request.headers["Cookie"] == "CompanyName=ebl"
        login.assert_awaited_once()
        assert login.await_args.args[0].username == "user"
        assert login.await_args.args[0].password_token == "synthetic-access-token"
        assert login.await_args.args[0].login_type == 1
        await session.close()

        async def rejected_exchange(request):
            return httpx.Response(502, text="sensitive token exchange response")

        monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: http_client(
            **kwargs, transport=httpx.MockTransport(rejected_exchange),
        ))
        with pytest.raises(PriceTransportError) as raised:
            await session.get_quote("GBP")
        error = str(raised.value)
        assert "sensitive" not in error
        assert _failure_details(RuntimeError(error)) == (
            "error", "category=authentication_or_transport",
        )
        login.assert_awaited_once()
    finally:
        allow_exchange.set()
        await asyncio.gather(long, return_exceptions=True)
        await session.close()


@pytest.mark.parametrize("close", [True, False], ids=["close", "startup-timeout"])
async def test_interrupted_startup_does_not_attach_late_sdk_login(
    tmp_path, monkeypatch, close,
) -> None:
    loop = asyncio.get_running_loop()
    original_handler = loop.get_exception_handler()
    login_started = asyncio.Event()
    login_reply = loop.create_future()
    listener = Mock()

    async def login():
        login_started.set()
        await login_reply

    client = SimpleNamespace(init=Mock(), login=login, add_price_listener=listener)
    session = ObservedPriceSession(settings(tmp_path), client_factory=lambda: client)
    if not close:
        monkeypatch.setattr("trader_api_mcp.price_session.PRICE_CONNECT_TIMEOUT_SECONDS", 0.05)
    connection = asyncio.create_task(session.connect())
    try:
        await asyncio.wait_for(login_started.wait(), timeout=1)
        if close:
            await asyncio.wait_for(session.close(), timeout=0.3)
        with pytest.raises(PriceTransportError, match="closed during startup|connection timed out"):
            await asyncio.wait_for(connection, timeout=0.3)
        assert loop.get_exception_handler() == original_handler
        assert not login_reply.done()
        login_reply.set_result(None)
        await asyncio.sleep(0)
        listener.assert_not_called()
        assert session.quote_freshness("GBP", 30).status == "UNKNOWN"
        with pytest.raises(PriceTransportError, match="requires a process restart"):
            await session.connect()
        client.init.assert_called_once()
    finally:
        if not login_reply.done():
            login_reply.set_result(None)
        await asyncio.gather(connection, return_exceptions=True)
        await session.close()


async def test_sdk_listener_tracks_quiet_contract_on_active_stream(tmp_path) -> None:
    class Client:
        listener = None
        initial = True

        def init(self, config):
            assert config["valid_generated_token"] == "test-key"

        async def login(self):
            return {}

        def add_price_listener(self, callback):
            self.listener = callback
            return "listener"

        def get_price_info(self, contract):
            if self.initial:
                self.initial = False
                self.listener(SimpleNamespace(contract_codes=["LLG"]))
            return SimpleNamespace(bid=1.0, ask=1.1, tag="opaque")

    clock = [100.0]
    client = Client()
    session = ObservedPriceSession(
        replace(settings(tmp_path), api_key="test-key"),
        client_factory=lambda: client, clock=lambda: clock[0],
    )
    backend = TraderBackend(settings(tmp_path))
    backend._price_session = session
    try:
        assert (await backend.latest_quote("LLG")).freshness.status == "FRESH"
        clock[0] += 31
        client.listener(SimpleNamespace(contract_codes=["USDJPY"]))
        result = await backend.latest_quote("LLG")
        assert result.bid == 1.0
        assert result.freshness.status == "STALE"
        assert result.freshness.age_seconds == 31
    finally:
        await session.close()


async def test_freshness_is_attached_to_cached_quote_not_its_fetch_time(tmp_path) -> None:
    backend = TraderBackend(settings(tmp_path))
    clock = [0.0]
    session = ObservedPriceSession(backend.settings, clock=lambda: clock[0])
    session._record_price_update(SimpleNamespace(contract_codes=["LLG"]))
    session.get_quote = AsyncMock(return_value=SimpleNamespace(
        contract="LLG", bid=1.0, ask=1.1, tag="opaque-tag",
    ))
    backend._price_session = session
    clock[0] = 31
    quote = await backend.latest_quote(" llg ")
    assert quote.freshness.status == "STALE"
    assert quote.freshness.age_seconds == 31
    session.get_quote.assert_awaited_once_with("LLG")


@pytest.mark.parametrize("state", ["STALE", "UNKNOWN", "UNAVAILABLE"])
async def test_unverified_quote_cannot_prepare_a_trade(tmp_path, state) -> None:
    backend = TraderBackend(settings(tmp_path))
    backend.contract_settings = AsyncMock(return_value=[{"market": "LLG"}])
    backend.latest_quote = AsyncMock(return_value=Quote(
        contract="LLG", bid=1, ask=1.1, price_tag_present=True,
        freshness=Freshness(status=state),
    ))
    with pytest.raises(ValueError, match="fresh per-contract quote"):
        await backend.prepare_market_order("LLG", 10, "BUY", 120)
    assert not backend._intents
    assert not (tmp_path / "journal.json").exists()


async def test_fresh_quote_can_prepare_but_does_not_submit(tmp_path) -> None:
    backend = TraderBackend(settings(tmp_path))
    backend.contract_settings = AsyncMock(return_value=[{"market": "LLG"}])
    backend.latest_quote = AsyncMock(return_value=Quote(
        contract="LLG", bid=1, ask=1.1, price_tag_present=True,
        freshness=Freshness(status="FRESH"),
    ))
    backend._client = SimpleNamespace(add_deal=AsyncMock())
    intent = await backend.prepare_market_order("LLG", 10, "BUY", 120)
    assert intent.quote.freshness.status == "FRESH"
    backend._client.add_deal.assert_not_awaited()


async def test_status_keeps_sources_independent_and_never_infers_closed(tmp_path) -> None:
    backend = TraderBackend(settings(tmp_path))
    backend.latest_quote = AsyncMock(side_effect=TimeoutError("No fresh quote received"))
    backend.historical_bars = AsyncMock(return_value=assess([bar(60)], now=220))
    backend.trading_hours = AsyncMock(return_value=[])
    result = await backend.market_status("LLG", 1)
    assert result.market_state == "UNKNOWN"
    assert result.quote.status == "UNAVAILABLE"
    assert result.bars.status == "STALE"
    assert result.trading_hours == []
    assert set(result.errors) == {"quote"}


async def test_recent_data_does_not_prove_open_and_schedule_failure_is_separate(tmp_path) -> None:
    backend = TraderBackend(settings(tmp_path))
    backend.latest_quote = AsyncMock(return_value=Quote(
        contract="LLG", bid=1, ask=1.1, price_tag_present=True,
        freshness=Freshness(status="FRESH"),
    ))
    backend.historical_bars = AsyncMock(return_value=assess([bar(60)]))
    backend.trading_hours = AsyncMock(side_effect=ApiError("sensitive server body", 502))
    result = await backend.market_status("LLG", 1)
    assert result.market_state == "UNKNOWN"
    assert result.quote.status == result.bars.status == "FRESH"
    assert result.trading_hours is None
    assert "sensitive" not in result.model_dump_json()


@pytest.mark.parametrize("error_type", [HTTPError, ConnectionError, Timeout])
async def test_sdk_exchange_failure_preserves_other_market_sources(tmp_path, error_type) -> None:
    class Client:
        def init(self, config):
            raise error_type("sensitive token exchange response")

    session = ObservedPriceSession(
        settings(tmp_path),
        client_factory=Client,
    )
    backend = TraderBackend(settings(tmp_path))
    backend._price_session = session
    backend.historical_bars = AsyncMock(return_value=assess([bar(60)]))
    backend.trading_hours = AsyncMock(return_value=[])
    try:
        result = await backend.market_status("LLG", 1)
        assert result.quote.status == "UNAVAILABLE"
        assert result.bars.status == "FRESH"
        assert result.trading_hours == []
        assert set(result.errors) == {"quote"}
        assert "sensitive" not in result.model_dump_json()
        backend.historical_bars.assert_awaited_once()
        backend.trading_hours.assert_awaited_once()
        with pytest.raises(ApiError, match="Price Agent") as raised:
            await backend.latest_quote("LLG")
        assert "sensitive" not in str(raised.value)
    finally:
        await session.close()


@pytest.mark.parametrize("invalid_json", [False, True])
async def test_chart_parsing_failure_preserves_other_market_sources(tmp_path, invalid_json) -> None:
    def payload():
        if invalid_json:
            raise ValueError("sensitive invalid JSON response")
        return [{"time": 10**18, "open": 1, "high": 2, "low": .5, "close": 1.5}]

    client = TraderApiClient(
        web_proxy_url="https://example.invalid", fxserver_url="https://example.invalid",
        chart_server_url="https://example.invalid", api_key="test-key",
    )
    client._chart_codes = {"LLG": "LLG"}
    client._request = AsyncMock(return_value=SimpleNamespace(json=payload))
    backend = TraderBackend(settings(tmp_path))
    backend._client = client
    backend.latest_quote = AsyncMock(return_value=Quote(
        contract="LLG", bid=1, ask=1.1, price_tag_present=True,
        freshness=Freshness(status="FRESH"),
    ))
    backend.trading_hours = AsyncMock(return_value=[])
    try:
        result = await backend.market_status("LLG", 1)
        assert result.quote.status == "FRESH"
        assert result.bars.status == "UNAVAILABLE"
        assert result.trading_hours == []
        assert set(result.errors) == {"bars"}
        assert "sensitive" not in result.model_dump_json()
        backend.trading_hours.assert_awaited_once()
        with pytest.raises(ApiError, match="Historical bars") as raised:
            await backend.historical_bars("LLG", 1, 2)
        assert "sensitive" not in str(raised.value)
    finally:
        await client.__aexit__()


@pytest.mark.parametrize("source", ["quote", "bars"])
@pytest.mark.parametrize("error_type", [RuntimeError, asyncio.CancelledError])
async def test_market_adapters_preserve_unexpected_errors_and_cancellation(
    tmp_path, source, error_type,
) -> None:
    backend = TraderBackend(settings(tmp_path))
    if source == "quote":
        backend._price_session = SimpleNamespace(get_quote=AsyncMock(side_effect=error_type()))
        call = backend.latest_quote("LLG")
    else:
        backend._client = SimpleNamespace(get_completed_bars=AsyncMock(side_effect=error_type()))
        call = backend.historical_bars("LLG", 1, 2)
    with pytest.raises(error_type):
        await call


async def test_historical_tool_returns_bars_with_evidence(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("trader_api_mcp.backend.time.time", lambda: 190)
    backend = TraderBackend(replace(settings(tmp_path), bar_grace_seconds=30))
    backend._client = SimpleNamespace(get_completed_bars=AsyncMock(return_value=[
        Bar(time_ms=60_000, open=1, high=2, low=.5, close=1.5),
    ]))
    result = await backend.historical_bars("LLG", 1, 200)
    assert result.bars[0]["time_ms"] == 60_000
    assert result.freshness.status == "FRESH"
    assert result.requested_count == 200


async def test_mcp_serializes_freshness_and_unknown_market_status(tmp_path, monkeypatch) -> None:
    import trader_api_mcp.server as server_module

    backend = TraderBackend(settings(tmp_path))
    backend.start = AsyncMock()
    backend.latest_quote = AsyncMock(return_value=Quote(
        contract="LLG", bid=1, ask=1.1, price_tag_present=True,
        freshness=Freshness(status="STALE", age_seconds=45),
    ))
    backend.historical_bars = AsyncMock(return_value=assess([bar(60)]))
    backend.trading_hours = AsyncMock(return_value=[])
    monkeypatch.setattr(server_module, "TraderBackend", lambda _: backend)
    server = server_module.create_server(settings(tmp_path))
    _, result = await server.call_tool("get_market_status", {"contract": "LLG"})
    assert result["market_state"] == "UNKNOWN"
    assert result["quote"]["status"] == "STALE"
    assert result["bars"]["status"] == "FRESH"
    _, result = await server.call_tool("get_historical_bars", {"contract": "LLG"})
    assert result["bars"][0]["time_ms"] == 60_000
    assert result["freshness"]["timestamp_basis"] == "BAR_END_TIME"
