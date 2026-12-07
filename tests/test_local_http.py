"""Synthetic Streamable HTTP integration; never connects to a trading account."""

import asyncio
import socket
from contextlib import asynccontextmanager
from dataclasses import replace

import httpx
import pytest
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.types import ElicitResult
from starlette.responses import PlainTextResponse
from test_human_approval import prepared  # noqa: F401

from trader_api_mcp import local_http
from trader_api_mcp import server as server_module
from trader_api_mcp.backend import TraderBackend
from trader_api_mcp.config import ConfigError, Settings
from trader_api_mcp.execution.state import ExecutionJournal
from trader_api_mcp.local_http import (
    ACCOUNT_HEADER,
    MODE_HEADER,
    TOKEN_ENV,
    TRADE_TOKEN_ENV,
    LocalHttpAuth,
    http_token,
    local_binding,
    run_http,
)
from trader_api_mcp.models import AccountSnapshot
from trader_api_mcp.server import create_server

TOKEN = "A" * 43


def headers_for(settings):
    return {"Authorization": f"Bearer {TOKEN}",
            ACCOUNT_HEADER: local_binding(settings),
            MODE_HEADER: "trading" if settings.enable_trading else "read-only"}


@pytest.fixture
def settings(tmp_path):
    return Settings(
        environment="unverified", api_key="fixture", username="fixture", trade_key="fixture",
        web_proxy_url="https://example.invalid", fxserver_rest_url="https://example.invalid",
        fxserver_ws_url="wss://example.invalid", price_agent_ws_url="wss://example.invalid",
        chart_server_url="https://example.invalid", enable_trading=False,
        require_confirmation=True, journal_path=str(tmp_path / "journal.json"),
    )


@asynccontextmanager
async def running_server(settings, monkeypatch, *, real_backend=False):
    lifecycle = {"starts": 0, "closes": 0}

    async def start(self):
        lifecycle["starts"] += 1
        self._client = object()

    async def close(self):
        lifecycle["closes"] += 1
        self._client = None

    async def snapshot(self):
        assert self._client is not None
        return AccountSnapshot(balance={"balance": 10000}, positions=[], orders={})

    if not real_backend:
        monkeypatch.setattr(TraderBackend, "start", start)
        monkeypatch.setattr(TraderBackend, "close", close)
        monkeypatch.setattr(TraderBackend, "account_snapshot", snapshot)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(128)
    port = sock.getsockname()[1]
    app = LocalHttpAuth(create_server(settings).streamable_http_app(), TOKEN, port,
                        local_binding(settings), trading=settings.enable_trading)
    service = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
    task = asyncio.create_task(service.serve(sockets=[sock]))
    try:
        async with asyncio.timeout(10):
            while not service.started:
                if task.done():
                    await task
                    raise RuntimeError("HTTP server stopped during startup")
                await asyncio.sleep(0.01)
        yield f"http://127.0.0.1:{port}/mcp", lifecycle
    finally:
        service.should_exit = True
        await task
        sock.close()


async def test_http_auth_and_origin_are_enforced(settings, monkeypatch):
    async with running_server(settings, monkeypatch) as (url, _):  # noqa: SIM117
        async with httpx.AsyncClient(trust_env=False) as http:
            assert (await http.post(url, json={})).status_code == 401
            wrong = await http.post(url, headers={"Authorization": "Bearer wrong"}, json={})
            assert wrong.status_code == 401
            headers = {"Authorization": f"Bearer {TOKEN}", "Origin": "https://attacker.invalid"}
            assert (await http.post(url, headers=headers, json={})).status_code == 403
            headers = {"Authorization": f"Bearer {TOKEN}", "Host": "attacker.invalid"}
            assert (await http.post(url, headers=headers, json={})).status_code == 403
            headers = [("Authorization", f"Bearer {TOKEN}"), ("Authorization", f"Bearer {TOKEN}")]
            assert (await http.post(url, headers=headers, json={})).status_code == 401
            headers = headers_for(settings)
            headers[ACCOUNT_HEADER] = local_binding(
                replace(settings, username="other"),
            )
            assert (await http.post(url, headers=headers, json={})).status_code == 403
            headers = headers_for(settings)
            headers[ACCOUNT_HEADER] = local_binding(
                replace(settings, journal_path=settings.journal_path + ".other"),
            )
            assert (await http.post(url, headers=headers, json={})).status_code == 403
            headers = headers_for(settings)
            headers[MODE_HEADER] = "trading"
            assert (await http.post(url, headers=headers, json={})).status_code == 403
            headers = headers_for(settings)
            headers.pop(ACCOUNT_HEADER)
            assert (await http.post(url, headers=headers, json={})).status_code == 403


async def test_default_http_port_accepts_normalized_host_header(settings):
    async def app(scope, receive, send):
        await PlainTextResponse("ok")(scope, receive, send)

    transport = httpx.ASGITransport(app=LocalHttpAuth(
        app, TOKEN, 80, local_binding(settings),
    ))
    async with httpx.AsyncClient(transport=transport) as http:
        response = await http.get("http://127.0.0.1/mcp", headers={
            **headers_for(settings), "Origin": "http://127.0.0.1",
            "Authorization": f"bearer {TOKEN}",
        })
    assert response.status_code == 200


async def test_read_only_client_cannot_use_trading_server(settings):
    async def app(scope, receive, send):
        await PlainTextResponse("ok")(scope, receive, send)

    trading_settings = replace(settings, enable_trading=True)
    transport = httpx.ASGITransport(app=LocalHttpAuth(
        app, "B" * 43, 8765, local_binding(trading_settings), trading=True,
    ))
    async with httpx.AsyncClient(transport=transport) as http:
        readonly = headers_for(settings)
        response = await http.get("http://127.0.0.1:8765/mcp", headers=readonly)
        assert response.status_code == 401
        readonly["Authorization"] = "Bearer " + "B" * 43
        response = await http.get("http://127.0.0.1:8765/mcp", headers=readonly)
        assert response.status_code == 403
        trading = headers_for(trading_settings)
        trading["Authorization"] = "Bearer " + "B" * 43
        response = await http.get("http://127.0.0.1:8765/mcp", headers=trading)
        assert response.status_code == 200


async def test_control_token_cannot_call_mcp_tools(settings):
    async def app(scope, receive, send):
        await PlainTextResponse("mcp")(scope, receive, send)

    stopped = []
    transport = httpx.ASGITransport(app=LocalHttpAuth(
        app, TOKEN, 8765, local_binding(settings), control_token="C" * 43,
        build="fixture-build", shutdown=lambda: stopped.append(True),
    ))
    async with httpx.AsyncClient(transport=transport) as http:
        control = {"Authorization": "Bearer " + "C" * 43}
        assert (await http.get("http://127.0.0.1:8765/mcp", headers=control)).status_code == 401
        response = await http.get("http://127.0.0.1:8765/_mft/control", headers=control)
        assert response.json()["build"] == "fixture-build"
        stopped_response = await http.post("http://127.0.0.1:8765/_mft/control", headers=control)
        assert stopped_response.status_code == 202
        assert stopped == [True]


async def test_two_http_sessions_share_server_and_disconnect_independently(settings, monkeypatch):
    async with running_server(settings, monkeypatch) as (url, lifecycle):
        headers = headers_for(settings)
        async with httpx.AsyncClient(headers=headers, trust_env=False) as first_http:  # noqa: SIM117
            async with httpx.AsyncClient(headers=headers, trust_env=False) as second_http:
                async with streamable_http_client(url, http_client=second_http) as (r2, w2, id2):
                    async with ClientSession(r2, w2) as second:
                        await second.initialize()
                        async with streamable_http_client(
                            url, http_client=first_http,
                        ) as (r1, w1, id1), ClientSession(r1, w1) as first:
                            await first.initialize()
                            assert id1() and id2() and id1() != id2()
                            a, b = await asyncio.gather(
                                first.call_tool("get_account_snapshot", {}),
                                second.call_tool("get_account_snapshot", {}),
                            )
                            assert not a.isError and not b.isError
                            assert a.structuredContent == b.structuredContent
                            assert lifecycle == {"starts": 1, "closes": 0}
                        result = await second.call_tool("get_account_snapshot", {})
                        assert not result.isError
                        assert result.structuredContent["balance"]["balance"] == 10000
                        assert lifecycle == {"starts": 1, "closes": 0}
        async with asyncio.timeout(5):
            while not lifecycle["closes"]:
                await asyncio.sleep(0.01)
        assert lifecycle == {"starts": 1, "closes": 1}


async def test_journal_lock_stays_owned_until_last_http_session(settings, monkeypatch):
    async with running_server(settings, monkeypatch, real_backend=True) as (url, _):
        headers = headers_for(settings)
        async with httpx.AsyncClient(headers=headers, trust_env=False) as first_http:  # noqa: SIM117
            async with httpx.AsyncClient(headers=headers, trust_env=False) as second_http:
                async with streamable_http_client(url, http_client=second_http) as (r2, w2, _):
                    async with ClientSession(r2, w2) as second:
                        await second.initialize()
                        async with streamable_http_client(
                            url, http_client=first_http,
                        ) as (r1, w1, _), ClientSession(r1, w1) as first:
                            await first.initialize()
                            with pytest.raises(RuntimeError, match="already in use"):
                                ExecutionJournal(settings.journal_path).acquire()
                        await second.list_tools()
                        with pytest.raises(RuntimeError, match="already in use"):
                            ExecutionJournal(settings.journal_path).acquire()
        contender = ExecutionJournal(settings.journal_path)
        async with asyncio.timeout(5):
            while True:
                try:
                    contender.acquire()
                    break
                except RuntimeError:
                    await asyncio.sleep(0.01)
        contender.release()


async def test_concurrent_reviews_go_to_the_requesting_http_sessions(prepared, monkeypatch):  # noqa: F811
    backend, first_intent = prepared
    second_intent = await backend._save_prepared(first_intent.model_copy(update={
        "intent_id": "second-intent", "confirmation_token": "second-token", "amount": 2000,
    }), 5678)
    monkeypatch.setattr(server_module, "TraderBackend", lambda _: backend)
    first_opened, second_opened = asyncio.Event(), asyncio.Event()
    messages = {}

    async def first_review(_context, params):
        messages["first"] = params.message
        first_opened.set()
        await second_opened.wait()
        return ElicitResult(action="accept", content={"approve": True})

    async def second_review(_context, params):
        messages["second"] = params.message
        second_opened.set()
        await first_opened.wait()
        return ElicitResult(action="decline")

    async with running_server(backend.settings, monkeypatch) as (url, _):
        headers = headers_for(backend.settings)
        async with httpx.AsyncClient(headers=headers, trust_env=False) as first_http:  # noqa: SIM117
            async with httpx.AsyncClient(headers=headers, trust_env=False) as second_http:
                async with streamable_http_client(url, http_client=first_http) as (r1, w1, _):
                    async with streamable_http_client(url, http_client=second_http) as (r2, w2, _):
                        async with ClientSession(r1, w1, elicitation_callback=first_review) as a:
                            async with ClientSession(
                                r2, w2, elicitation_callback=second_review,
                            ) as b:
                                await asyncio.gather(a.initialize(), b.initialize())

                                def args(intent):
                                    return {"intent_id": intent.intent_id,
                                            "confirmation_token": intent.confirmation_token,
                                            "approved": True}

                                async with asyncio.timeout(10):
                                    accepted, declined = await asyncio.gather(
                                        a.call_tool("execute_market_order", args(first_intent)),
                                        b.call_tool("execute_market_order", args(second_intent)),
                                    )
    assert not accepted.isError and declined.isError
    assert '"amount": 1000.0' in messages["first"]
    assert '"amount": 2000.0' in messages["second"]
    backend.execute_market_order.assert_awaited_once_with(
        first_intent.intent_id, first_intent.confirmation_token, True,
    )


@pytest.mark.parametrize("token", ["", "short", "x" * 42, "x" * 129, "x" * 42 + "!"])
def test_http_token_rejects_invalid_values(monkeypatch, token):
    monkeypatch.setenv(TOKEN_ENV, token)
    with pytest.raises(ConfigError):
        http_token()


def test_http_token_reads_environment(monkeypatch):
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    assert http_token() == TOKEN


def test_trading_and_read_only_tokens_are_independent(monkeypatch):
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    monkeypatch.setenv(TRADE_TOKEN_ENV, "B" * 43)
    assert http_token() == TOKEN
    assert http_token(trading=True) == "B" * 43
    monkeypatch.setenv(TRADE_TOKEN_ENV, TOKEN)
    with pytest.raises(ConfigError, match="must be different"):
        http_token(trading=True)


def test_server_http_uses_requested_port_and_read_only(settings, monkeypatch):
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    captured = {}

    def load(cls, **kwargs):
        captured["read_only"] = kwargs["read_only"]
        return settings

    monkeypatch.setattr(Settings, "from_env", classmethod(load))
    def capture(server, port, token, account, **kwargs):
        captured.update(port=port, token=token, account=account, **kwargs)

    monkeypatch.setattr(server_module, "run_http", capture)
    server_module.main(["--transport", "http", "--http-port", "8766", "--read-only"])
    assert captured == {"read_only": True, "port": 8766, "token": TOKEN,
                        "account": local_binding(settings), "trading": False,
                        "control_token": None}


def test_http_runner_configures_loopback_and_sdk_security(settings, monkeypatch):
    server = create_server(settings)
    captured = {}
    class FakeServer:
        def __init__(self, config):
            captured.update(host=config.host, port=config.port, proxy_headers=config.proxy_headers)

        def run(self):
            pass

    monkeypatch.setattr(uvicorn, "Server", FakeServer)
    run_http(server, 80, TOKEN, local_binding(settings), trading=False)
    assert captured["host"] == "127.0.0.1"
    assert captured["port"] == 80
    assert captured["proxy_headers"] is False
    assert server.settings.transport_security.enable_dns_rebinding_protection
    assert "127.0.0.1" in server.settings.transport_security.allowed_hosts


def test_build_identity_changes_when_runtime_dependency_changes(monkeypatch):
    monkeypatch.setattr(local_http.metadata, "version", lambda _: "1")
    first = local_http.build_identity()
    monkeypatch.setattr(local_http.metadata, "version", lambda _: "2")
    assert local_http.build_identity() != first


def test_server_http_rejects_missing_token(settings, monkeypatch, capsys):
    monkeypatch.delenv(TOKEN_ENV, raising=False)
    monkeypatch.setattr(Settings, "from_env", classmethod(lambda cls, **kwargs: settings))
    with pytest.raises(SystemExit) as error:
        server_module.main(["--transport", "http"])
    assert error.value.code == 2
    assert TOKEN_ENV in capsys.readouterr().err
