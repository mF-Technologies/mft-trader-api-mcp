from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from trader_api_mcp.backend import TraderBackend, _PendingIntent
from trader_api_mcp.config import Settings
from trader_api_mcp.models import ExecutionResult, ExecutionState, Freshness, OrderIntent, Quote
from trader_api_mcp.pending_orders import read_order_state
from trader_api_mcp.trader_client import ApiError


@pytest.fixture(autouse=True)
def isolated_execution_journal(tmp_path, monkeypatch):
    # Legacy tests use the default relative journal; keep it outside the real runtime directory.
    monkeypatch.chdir(tmp_path)


def test_definitive_api_error_maps_to_rejected() -> None:
    error = ApiError("contract unavailable", status_code=400)

    result = TraderBackend._error_result(
        intent_id="intent",
        operation="market_order",
        client_order_id=10,
        error=error,
    )

    assert result.state is ExecutionState.REJECTED
    assert result.client_order_id == 10
    assert result.confirmation_evidence == "API_REJECTION"
    assert result.next_safe_action == "REVIEW_REJECTION"


def test_transient_api_error_maps_to_unknown_and_forbids_new_retry() -> None:
    error = ApiError("gateway timeout", status_code=504)

    result = TraderBackend._error_result(
        intent_id="intent",
        operation="liquidation",
        client_order_id=11,
        error=error,
    )

    assert result.state is ExecutionState.UNKNOWN
    assert "Do not retry" in result.message


@pytest.mark.parametrize("environment", ["demo", "live"])
def test_settings_keep_confirmation_as_a_required_policy(environment: str) -> None:
    settings = Settings(
        environment=environment,
        api_key="key",
        username="user",
        trade_key="trade",
        web_proxy_url="https://webproxy",
        fxserver_rest_url="https://fxserver",
        fxserver_ws_url="wss://fxserver/websocket",
        price_agent_ws_url="wss://price/websocket",
        chart_server_url="https://chart",
        enable_trading=False,
        require_confirmation=True,
    )

    settings.validate()


@pytest.mark.parametrize(
    ("settings", "amount", "message"),
    [
        ({"contractSize": 100, "minTradeLot": 0.1}, 5, "minimum"),
        ({"contractSize": 100, "minTradeLot": 0.1, "minLotIncrementUnit": 0.1}, 15, "increments"),
        ({"contractSize": 100, "maxOrderLot": 1}, 101, "maximum"),
        ({"enabled": False}, 1, "not tradable"),
    ],
)
def test_contract_trade_rules_reject_invalid_amounts(
    settings: dict[str, object], amount: float, message: str
) -> None:
    from trader_api_mcp.backend import _validate_contract_trade_rules

    with pytest.raises(ValueError, match=message):
        _validate_contract_trade_rules(settings, amount)


async def test_unknown_market_order_can_be_reconciled_later() -> None:
    backend = TraderBackend(
        Settings(
            environment="demo",
            api_key="key",
            username="user",
            trade_key="trade",
            web_proxy_url="https://webproxy",
            fxserver_rest_url="https://fxserver",
            fxserver_ws_url="wss://fxserver/websocket",
            price_agent_ws_url="wss://price/websocket",
            chart_server_url="https://chart",
            enable_trading=True,
            require_confirmation=True,
        )
    )
    intent = OrderIntent(
        intent_id="intent",
        confirmation_token="token",
        operation="market_order",
        contract="LLG",
        amount=10,
        side="BUY",
        expires_at=9999999999,
    )
    backend._intents["intent"] = _PendingIntent(intent=intent, client_order_id=42)
    backend._bind_pending(backend._intents["intent"])
    backend._results["intent"] = ExecutionResult(
        intent_id="intent",
        state=ExecutionState.UNKNOWN,
        operation="market_order",
        client_order_id=42,
        message="ambiguous",
    )

    class FakeClient:
        _web_api = "https://webproxy/api"

        async def _auth_headers(self):
            return {}

        async def _request(self, method, url, **kwargs):
            import httpx

            assert method == "GET"
            assert url.endswith("/getOrderToday")
            return httpx.Response(200, json={"executedOrders": [{
                "ref": "deal-42", "clientOrderId": 42,
                "contractCode": "LLG", "amount": 10, "buyOrSell": True,
            }]})

        async def get_position_detail(self, reference):
            return {"ref": reference}

    backend._client = FakeClient()

    result = await backend.refresh_execution_status("intent")

    assert result is not None
    assert result.state is ExecutionState.EXECUTED
    assert result.reference == "deal-42"
    assert result.reconciled is True


async def test_trading_hours_uses_authenticated_webproxy_route() -> None:
    backend = TraderBackend(
        Settings(
            environment="demo",
            api_key="key",
            username="user",
            trade_key="trade",
            web_proxy_url="https://webproxy/api",
            fxserver_rest_url="https://fxserver",
            fxserver_ws_url="wss://fxserver/websocket",
            price_agent_ws_url="wss://price/websocket",
            chart_server_url="https://chart",
            enable_trading=False,
            require_confirmation=True,
        )
    )

    class FakeResponse:
        def json(self) -> list[dict[str, int]]:
            return [
                {
                    "weekday": 2,
                    "startHour": 1,
                    "startMinute": 0,
                    "endHour": 23,
                    "endMinute": 0,
                }
            ]

    class FakeClient:
        _web_api = "https://webproxy/api"

        def __init__(self) -> None:
            self.requests: list[tuple[str, str, dict[str, dict[str, str]]]] = []

        async def _auth_headers(self) -> dict[str, str]:
            return {"Authorization": "Bearer test-access-token"}

        async def _request(
            self, method: str, url: str, **kwargs: dict[str, dict[str, str]]
        ) -> FakeResponse:
            self.requests.append((method, url, kwargs))
            return FakeResponse()

    client = FakeClient()
    backend._client = client

    result = await backend.trading_hours(" DCAUDI ")

    assert result[0]["weekday"] == 2
    assert client.requests == [
        (
            "GET",
            "https://webproxy/api/contractSetting/DCAUDI/tradingHour",
            {"headers": {"Authorization": "Bearer test-access-token"}},
        )
    ]


async def test_unknown_execution_journal_survives_backend_restart(tmp_path) -> None:
    journal_path = tmp_path / "runtime" / "executions.json"
    settings = Settings(
        environment="demo",
        api_key="key",
        username="user",
        trade_key="trade",
        web_proxy_url="https://webproxy",
        fxserver_rest_url="https://fxserver",
        fxserver_ws_url="wss://fxserver/websocket",
        price_agent_ws_url="wss://price/websocket",
        chart_server_url="https://chart",
        enable_trading=True,
        require_confirmation=True,
        journal_path=str(journal_path),
    )
    first = TraderBackend(settings)
    intent = OrderIntent(
        intent_id="intent",
        confirmation_token="token",
        operation="market_order",
        contract="LLG",
        amount=10,
        side="BUY",
        expires_at=9999999999,
    )
    first._intents["intent"] = _PendingIntent(intent=intent, client_order_id=42)
    first._bind_pending(first._intents["intent"])
    first._results["intent"] = ExecutionResult(
        intent_id="intent",
        state=ExecutionState.UNKNOWN,
        operation="market_order",
        client_order_id=42,
        message="ambiguous",
    )
    first._save_journal()

    second = TraderBackend(settings)
    second._load_journal()

    assert second._intents["intent"].client_order_id == 42
    assert second._results["intent"].state is ExecutionState.UNKNOWN


async def test_start_keeps_rest_available_without_connecting_price_stream(monkeypatch) -> None:
    import trader_api_mcp.backend as backend_module
    from trader_api_mcp import trader_client as api_module

    class FakeClient:
        def __init__(self, **_: object) -> None:
            pass

        async def __aexit__(self, *_: object) -> None:
            pass

    class FakePriceSession:
        connect_calls = 0

        def __init__(self, _: object) -> None:
            pass

        async def connect(self) -> None:
            self.connect_calls += 1

        async def close(self) -> None:
            pass

    monkeypatch.setattr(api_module, "TraderApiClient", FakeClient)
    monkeypatch.setattr(backend_module, "ObservedPriceSession", FakePriceSession)
    backend = TraderBackend(
        Settings(
            environment="demo",
            api_key="key",
            username="user",
            trade_key="trade",
            web_proxy_url="https://webproxy",
            fxserver_rest_url="https://fxserver",
            fxserver_ws_url="wss://fxserver/websocket",
            price_agent_ws_url="wss://price/websocket",
            chart_server_url="https://chart",
            enable_trading=False,
            require_confirmation=True,
        )
    )

    await backend.start()

    assert backend._client is not None
    assert backend._price_session is not None
    assert backend._price_session.connect_calls == 0


async def test_history_and_detail_tools_use_authenticated_webproxy_routes() -> None:
    backend = TraderBackend(
        Settings(
            environment="demo",
            api_key="key",
            username="user",
            trade_key="trade",
            web_proxy_url="https://webproxy",
            fxserver_rest_url="https://fxserver",
            fxserver_ws_url="wss://fxserver/websocket",
            price_agent_ws_url="wss://price/websocket",
            chart_server_url="https://chart",
            enable_trading=False,
            require_confirmation=True,
        )
    )

    class FakeResponse:
        def __init__(self, payload: object) -> None:
            self.payload = payload

        def json(self) -> object:
            return self.payload

    class FakeClient:
        _web_api = "https://webproxy/api"

        def __init__(self) -> None:
            self.requests: list[tuple[str, str, dict[str, object]]] = []

        async def _auth_headers(self) -> dict[str, str]:
            return {"Authorization": "Bearer test-access-token"}

        async def _request(self, method: str, url: str, **kwargs: object) -> FakeResponse:
            self.requests.append((method, url, kwargs))
            if url.endswith("executedOrder"):
                return FakeResponse([{"ref": "deal-1"}])
            if url.endswith("liquidation"):
                return FakeResponse([{"ref": "liq-1"}])
            return FakeResponse({"ref": "order-1"})

        async def get_position_detail(self, _: str) -> dict[str, str]:
            return {"ref": "position-1"}

    client = FakeClient()
    backend._client = client

    assert await backend.order_history("2026-10-01", "2026-10-02", "USD") == [
        {"ref": "deal-1"}
    ]
    assert await backend.deal_history("2026-10-01", "2026-10-02") == [{"ref": "liq-1"}]
    assert await backend.position_detail("position-1") == {"ref": "position-1"}
    assert await backend.order_detail("order-1", 2) == {"ref": "order-1"}
    assert client.requests == [
        (
            "GET",
            "https://webproxy/api/executedOrder",
            {
                "headers": {"Authorization": "Bearer test-access-token"},
                "params": {"beginDate": "2026-10-01", "endDate": "2026-10-02", "currency": "USD"},
            },
        ),
        (
            "GET",
            "https://webproxy/api/liquidation",
            {
                "headers": {"Authorization": "Bearer test-access-token"},
                "params": {"beginDate": "2026-10-01", "endDate": "2026-10-02"},
            },
        ),
        (
            "GET",
            "https://webproxy/api/getOrderDetail",
            {
                "headers": {"Authorization": "Bearer test-access-token"},
                "params": {"ref": "order-1", "type": "2"},
            },
        ),
    ]


def pending_reads(backend):
    prior = read_order_state({
        "ref": "order-1", "contract": "LLG", "buyOrSell": True, "amount": 10,
        "requestPrice": 99, "limitOrStop": False, "good": 1,
    })
    backend._working_order = AsyncMock(return_value=prior)
    backend.contract_settings = AsyncMock(return_value=[{
        "market": "LLG", "contractSize": 1, "minTradeLot": 1, "minLotIncrementUnit": 1,
    }])
    backend.latest_quote = AsyncMock(return_value=Quote(
        contract="LLG", bid=101, ask=102, price_tag_present=True,
        freshness=Freshness(status="FRESH"),
    ))
    return prior


@pytest.mark.contract_replay
async def test_cancel_order_confirms_empty_200_without_read_back() -> None:
    backend = TraderBackend(
        Settings(
            environment="demo",
            api_key="key",
            username="user",
            trade_key="trade",
            web_proxy_url="https://webproxy",
            fxserver_rest_url="https://fxserver",
            fxserver_ws_url="wss://fxserver/websocket",
            price_agent_ws_url="wss://price/websocket",
            chart_server_url="https://chart",
            enable_trading=True,
            require_confirmation=True,
        )
    )

    class EmptyResponse:
        status_code = 200

        def json(self) -> object:
            raise ValueError("empty body")

    class FakeClient:
        fxserver_url = "https://fxserver"
        _web_api = "https://webproxy/api"

        async def _auth_headers(self) -> dict[str, str]:
            return {"Authorization": "Bearer test-access-token"}

        async def _request(self, method: str, url: str, **kwargs: object) -> EmptyResponse:
            assert method == "POST"
            assert url == "https://fxserver/cancelOrder"
            assert kwargs["json"] == {"orderNo": "order-1", "comment": "user request"}
            return EmptyResponse()

    backend._client = FakeClient()
    pending_reads(backend)
    backend._read_pending_order = AsyncMock(side_effect=AssertionError("unexpected read-back"))
    intent = await backend.prepare_cancel_order("order-1", "user request", 120)

    with pytest.raises(PermissionError, match="Explicit user approval"):
        await backend.execute_cancel_order(intent.intent_id, intent.confirmation_token, False)

    result = await backend.execute_cancel_order(intent.intent_id, intent.confirmation_token, True)

    assert result.state is ExecutionState.EXECUTED
    assert result.reconciled is False
    assert result.reference == "order-1"
    assert result.confirmation_evidence == "BACKEND_REFERENCE"
    assert result.details["submission_status_code"] == 200
    assert result.reconciliation_attempts == 0
    assert result.next_safe_action == "NONE"
    assert await backend.refresh_execution_status(intent.intent_id) == result
    backend._read_pending_order.assert_not_awaited()


async def test_edit_order_without_reference_remains_unknown() -> None:
    backend = TraderBackend(
        Settings(
            environment="demo",
            api_key="key",
            username="user",
            trade_key="trade",
            web_proxy_url="https://webproxy",
            fxserver_rest_url="https://fxserver",
            fxserver_ws_url="wss://fxserver/websocket",
            price_agent_ws_url="wss://price/websocket",
            chart_server_url="https://chart",
            enable_trading=True,
            require_confirmation=True,
        )
    )

    class EmptyResponse:
        status_code = 202

        def json(self) -> object:
            raise ValueError("empty body")

    class FakeClient:
        fxserver_url = "https://fxserver"
        _web_api = "https://webproxy/api"

        async def _auth_headers(self) -> dict[str, str]:
            return {"Authorization": "Bearer test-access-token"}

        async def _request(self, method: str, url: str, **kwargs: object) -> EmptyResponse:
            if method == "GET":
                assert url == "https://webproxy/api/getOrderDetail"
                return EmptyResponse()
            assert method == "POST"
            assert url == "https://fxserver/editOrder"
            assert kwargs["json"]["orderNo"] == "order-1"  # type: ignore[index]
            return EmptyResponse()

    backend._client = FakeClient()
    pending_reads(backend)
    backend._read_pending_order = AsyncMock(return_value=None)
    intent = await backend.prepare_edit_order(
        "order-1", 100.5, None, None, None, None, None, None, 120
    )
    result = await backend.execute_edit_order(intent.intent_id, intent.confirmation_token, True)

    assert result.state is ExecutionState.UNKNOWN
    assert result.reference == "order-1"
    assert "Do not retry" in result.message


async def test_duplicate_edit_reconciles_after_restart_without_resubmitting(
    tmp_path: Path,
) -> None:
    settings = Settings(
        environment="demo",
        api_key="key",
        username="user",
        trade_key="trade",
        web_proxy_url="https://webproxy",
        fxserver_rest_url="https://fxserver",
        fxserver_ws_url="wss://fxserver/websocket",
        price_agent_ws_url="wss://price/websocket",
        chart_server_url="https://chart",
        enable_trading=True,
        require_confirmation=True,
        journal_path=str(tmp_path / "executions.json"),
    )

    class FakeClient:
        fxserver_url = "https://fxserver"
        _web_api = "https://webproxy/api"

        def __init__(self) -> None:
            self.submitted_ids: list[int] = []
            self.price = 99.0

        async def _auth_headers(self) -> dict[str, str]:
            return {"Authorization": "Bearer test-access-token"}

        async def _request(self, method: str, url: str, **kwargs: object):
            assert method == "POST"
            assert url == "https://fxserver/editOrder"
            body = kwargs["json"]
            assert isinstance(body, dict)
            self.submitted_ids.append(body["clientOrderId"])
            raise ApiError(
                "duplicate client order ID", status_code=409,
                error_code="DUPLICATE_CLIENT_ORDER_ID",
            )

    client = FakeClient()
    first = TraderBackend(settings)
    first._client = client
    prior = pending_reads(first)

    async def read_order(reference):
        state = prior.model_copy(deep=True)
        state.terms["price"] = client.price
        if client.price != 99:
            state.client_order_id = str(client.submitted_ids[0])
        return state, "workingOrders"

    first._read_pending_order = AsyncMock(side_effect=read_order)
    intent = await first.prepare_edit_order(
        "order-1", 100.5, None, None, None, None, None, None, 120
    )
    result = await first.execute_edit_order(intent.intent_id, intent.confirmation_token, True)
    assert result.state is ExecutionState.UNKNOWN
    assert client.submitted_ids == [result.client_order_id]

    restarted = TraderBackend(settings)
    restarted._load_journal()
    restarted._client = client
    restarted._read_pending_order = AsyncMock(side_effect=read_order)
    unchanged = await restarted.refresh_execution_status(intent.intent_id)
    assert unchanged is not None
    assert unchanged.state is ExecutionState.UNKNOWN

    client.price = 100.5
    reconciled = await restarted.refresh_execution_status(intent.intent_id)
    assert reconciled is not None
    assert reconciled.state is ExecutionState.EXECUTED
    assert reconciled.reference == "order-1"
    assert reconciled.reconciled is True
    assert reconciled.client_order_id == result.client_order_id
    assert client.submitted_ids == [result.client_order_id]

    persisted = TraderBackend(settings)
    persisted._load_journal()
    assert persisted.execution_status(intent.intent_id) == reconciled
