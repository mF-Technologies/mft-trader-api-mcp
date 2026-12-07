"""Authenticated loopback transport for a shared local MCP server."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import sys
from collections.abc import Callable, Iterator
from contextlib import asynccontextmanager, contextmanager, nullcontext
from importlib import metadata
from pathlib import Path
from typing import Any

import uvicorn
from dotenv import dotenv_values
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.types import ASGIApp, Receive, Scope, Send

from .approval import account_binding
from .config import ConfigError, Settings

TOKEN_ENV = "TRADER_MCP_LOCAL_HTTP_TOKEN"
TRADE_TOKEN_ENV = "TRADER_MCP_LOCAL_HTTP_TRADE_TOKEN"
CONTROL_TOKEN_ENV = "TRADER_MCP_LOCAL_HTTP_CONTROL_TOKEN"
CONTROL_LEASE_ENV = "TRADER_MCP_LOCAL_HTTP_CONTROL_LEASE"
ACCOUNT_HEADER = "X-MFT-Context-Binding"
MODE_HEADER = "X-MFT-Access-Mode"
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43,128}\Z")

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl


class ServerLeaseBusy(ConfigError):
    pass


@contextmanager
def server_lease(path: Path) -> Iterator[None]:
    if path.is_symlink():
        raise ConfigError("The local HTTP server lease must not be a symbolic link.")
    with path.open("a+b") as lease:
        try:
            if sys.platform == "win32":
                lease.seek(0)
                msvcrt.locking(lease.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ServerLeaseBusy("The local HTTP server lease is already in use.") from exc
        try:
            yield
        finally:
            if sys.platform == "win32":
                lease.seek(0)
                msvcrt.locking(lease.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lease, fcntl.LOCK_UN)


def build_identity() -> str:
    root = Path(__file__).resolve().parent
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*.py")):
        digest.update(path.relative_to(root).as_posix().encode("utf-8") + b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    for dependency in ("mcp", "uvicorn", "httpx", "anyio", "python-dotenv", "pydantic",
                       "trader-api-examples", "fxserverclientpython", "talipp"):
        try:
            installed = metadata.version(dependency)
        except metadata.PackageNotFoundError:
            installed = "missing"
        digest.update(f"{dependency}={installed}\0".encode())
    return digest.hexdigest()


def local_binding(settings: Settings) -> str:
    account = account_binding(settings).fingerprint
    journal = str(Path(settings.journal_path).expanduser().resolve())
    message = json.dumps(
        ["local-http-v2", account, journal, settings.quote_max_age_seconds,
         settings.bar_grace_seconds], separators=(",", ":"), allow_nan=False,
    ).encode()
    return hmac.new(settings.api_key.encode(), message, hashlib.sha256).hexdigest()


def http_token(*, trading: bool = False) -> str:
    """Read the shared secret without placing it in command-line arguments."""
    name = TRADE_TOKEN_ENV if trading else TOKEN_ENV
    token = os.environ.get(name, "")
    if not _TOKEN.fullmatch(token):
        raise ConfigError(
            f"{name} must contain a random URL-safe token of 43 to 128 characters."
        )
    other = os.environ.get(TOKEN_ENV if trading else TRADE_TOKEN_ENV, "")
    if other and hmac.compare_digest(token.encode("ascii"), other.encode("utf-8")):
        raise ConfigError("Read-only and trading HTTP tokens must be different.")
    return token


def trading_guard(env_file: Path, settings: Settings, token: str, *,
                  journal_override: Path | None = None) -> Callable[[], None]:
    """Fail closed if a managed trading server's account or token changes."""
    def check() -> None:
        try:
            if env_file.is_symlink():
                raise ValueError("symbolic link")
            before = env_file.read_bytes()
            current = Settings.from_env(env_file=env_file)
            if journal_override is not None:
                from dataclasses import replace
                current = replace(current, journal_path=str(journal_override))
            stored = dotenv_values(env_file, interpolate=False, encoding="utf-8-sig")
            stored_token = stored.get(TRADE_TOKEN_ENV)
            if (env_file.read_bytes() != before or not current.enable_trading
                    or not current.require_confirmation
                    or not hmac.compare_digest(local_binding(current), local_binding(settings))
                    or not isinstance(stored_token, str)
                    or not hmac.compare_digest(
                        stored_token.encode("utf-8"), token.encode("ascii")
                    )):
                raise ValueError("trading settings changed")
        except (OSError, UnicodeError, ValueError) as exc:
            raise PermissionError(
                "Local HTTP trading settings or token changed; stop and restart the server."
            ) from exc
    return check


class LocalHttpAuth:
    def __init__(
        self, app: ASGIApp, token: str, port: int, account: str, *, trading: bool = False,
        shutdown: Callable[[], None] | None = None,
        control_token: str | None = None, build: str | None = None,
        lease_managed: bool = False,
        validate_trading: Callable[[], None] | None = None,
    ) -> None:
        self.app = app
        self.token = token.encode("ascii")
        self.account = account.encode("ascii")
        self.mode = b"trading" if trading else b"read-only"
        self.shutdown = shutdown
        self.control_token = control_token.encode("ascii") if control_token else None
        self.build = build
        self.lease_managed = lease_managed
        self.validate_trading = validate_trading
        self.hosts = {f"127.0.0.1:{port}".encode(), f"localhost:{port}".encode()}
        if port == 80:
            self.hosts.update({b"127.0.0.1", b"localhost"})
        self.origins = {b"http://" + host for host in self.hosts}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = scope.get("headers", [])

        def values(name: bytes) -> list[bytes]:
            return [value for key, value in headers if key.lower() == name]

        hosts = values(b"host")
        origins = values(b"origin")
        authorizations = values(b"authorization")
        if (len(hosts) != 1 or hosts[0].lower() not in self.hosts or len(origins) > 1
                or (origins and origins[0].lower() not in self.origins)):
            await self._reject(send, 403)
            return
        parts = authorizations[0].split() if len(authorizations) == 1 else []
        is_control = (len(parts) == 2 and parts[0].lower() == b"bearer"
                      and self.control_token is not None
                      and hmac.compare_digest(parts[1], self.control_token))
        if is_control and scope.get("path") == "/_mft/control":
            if scope.get("method") == "GET":
                body = json.dumps({
                    "protocol": 3, "build": self.build,
                    "account": self.account.decode("ascii"),
                    "mode": self.mode.decode("ascii"),
                    "client": hashlib.sha256(self.token).hexdigest(),
                    "lease": self.lease_managed,
                }).encode("ascii")
                await self._response(send, 200, body)
                return
            if scope.get("method") == "POST" and self.shutdown is not None:
                await self._response(send, 202, b"stopping")
                self.shutdown()
                return
        if (len(parts) != 2 or parts[0].lower() != b"bearer"
                or not hmac.compare_digest(parts[1], self.token)):
            await self._reject(send, 401)
            return
        accounts = values(ACCOUNT_HEADER.lower().encode("ascii"))
        modes = values(MODE_HEADER.lower().encode("ascii"))
        if (len(accounts) != 1 or not hmac.compare_digest(accounts[0], self.account)
                or len(modes) != 1 or not hmac.compare_digest(modes[0], self.mode)):
            await self._reject(send, 403)
            return
        if self.validate_trading is not None:
            try:
                self.validate_trading()
            except PermissionError:
                await self._reject(send, 403)
                return
        if self.control_token is not None and scope.get("path") == "/_mft/stop":
            await self._reject(send, 403)
            return
        if scope.get("path") == "/_mft/health" and scope.get("method") == "GET":
            await self._response(send, 200, b"mft-local-http-v1")
            return
        if (scope.get("path") == "/_mft/stop" and scope.get("method") == "POST"
                and self.shutdown is not None):
            await self._response(send, 202, b"stopping")
            self.shutdown()
            return
        await self.app(scope, receive, send)

    @staticmethod
    async def _reject(send: Send, status: int) -> None:
        headers = [(b"content-type", b"text/plain"), (b"cache-control", b"no-store")]
        if status == 401:
            headers.append((b"www-authenticate", b"Bearer"))
        await send({"type": "http.response.start", "status": status,
                    "headers": headers})
        await send({"type": "http.response.body", "body": b"Forbidden"})

    @staticmethod
    async def _response(send: Send, status: int, body: bytes) -> None:
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"text/plain"), (b"cache-control", b"no-store")]})
        await send({"type": "http.response.body", "body": body})


def run_http(server: FastMCP, port: int, token: str, account: str, *, trading: bool,
             control_token: str | None = None,
             validate_trading: Callable[[], None] | None = None) -> None:
    if control_token and (not _TOKEN.fullmatch(control_token)
                          or hmac.compare_digest(control_token, token)):
        raise ConfigError("The control token must be valid and different from the client token.")
    hosts = [f"127.0.0.1:{port}", f"localhost:{port}"]
    if port == 80:
        hosts.extend(["127.0.0.1", "localhost"])
    server.settings.transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True, allowed_hosts=hosts,
        allowed_origins=["http://" + host for host in hosts],
    )
    app = server.streamable_http_app()
    transport_lifespan = app.router.lifespan_context
    backend_lifespan = server.settings.lifespan
    lease_path = os.environ.get(CONTROL_LEASE_ENV)

    @asynccontextmanager
    async def shared_lifespan(application: Any) -> Any:
        if backend_lifespan is None:
            raise RuntimeError("HTTP server has no backend lifecycle.")
        lease = server_lease(Path(lease_path)) if lease_path else nullcontext()
        with lease:
            async with backend_lifespan(server), transport_lifespan(application):
                yield

    app.router.lifespan_context = shared_lifespan
    service = uvicorn.Server(uvicorn.Config(
        LocalHttpAuth(app, token, port, account, trading=trading,
                      shutdown=lambda: setattr(service, "should_exit", True),
                      control_token=control_token, build=build_identity(),
                      lease_managed=bool(lease_path), validate_trading=validate_trading),
        host="127.0.0.1", port=port, access_log=False, proxy_headers=False,
    ))
    service.run()
