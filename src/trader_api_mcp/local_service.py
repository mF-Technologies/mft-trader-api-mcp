"""Manage a loopback server and launch clients with its private token."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import os
import re
import secrets
import socket
import stat
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from importlib import import_module
from pathlib import Path

import httpx
from dotenv import dotenv_values

from . import health_check
from .account_files import create_private_account_file
from .config import ConfigError, Settings, default_account_file
from .execution.state import ExecutionJournal
from .local_http import (
    ACCOUNT_HEADER,
    CONTROL_LEASE_ENV,
    CONTROL_TOKEN_ENV,
    MODE_HEADER,
    TOKEN_ENV,
    TRADE_TOKEN_ENV,
    ServerLeaseBusy,
    build_identity,
    local_binding,
    server_lease,
)
from .onboarding import stage_account_settings

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl


_STARTUP_TIMEOUT_SECONDS = 15
DEFAULT_HTTP_PORT = 8765
HTTP_PORT_ENV = "TRADER_MCP_HTTP_PORT"


class PortUnavailable(ConfigError):
    pass


class ServiceNotResponding(ConfigError):
    pass


class JournalInUse(ConfigError):
    pass


class MissingControlCredential(ConfigError):
    pass


class ServiceStopped(ConfigError):
    pass


def saved_port(env_file: Path) -> int | None:
    value = dotenv_values(env_file, interpolate=False, encoding="utf-8-sig").get(HTTP_PORT_ENV)
    if value is None or not str(value).strip():
        return None
    try:
        port = int(str(value).strip())
    except ValueError as error:
        raise ConfigError(f"{HTTP_PORT_ENV} must be an integer port.") from error
    if not 1 <= port <= 65535:
        raise ConfigError(f"{HTTP_PORT_ENV} must be between 1 and 65535.")
    return port


def set_saved_port(env_file: Path, port: int) -> None:
    if not 1 <= port <= 65535:
        raise ConfigError("HTTP port must be between 1 and 65535.")
    current = saved_port(env_file)
    if current == port:
        return
    original = env_file.read_bytes()
    has_bom = original.startswith(b"\xef\xbb\xbf")
    text = original.decode("utf-8-sig")
    newline = "\r\n" if "\r\n" in text else "\n"
    pattern = re.compile(rf"^(\s*{re.escape(HTTP_PORT_ENV)}\s*=).*?(\r?\n)?$")
    lines = text.splitlines(keepends=True)
    for index, line in enumerate(lines):
        match = pattern.match(line)
        if match:
            lines[index] = f"{match.group(1)}{port}{match.group(2) or ''}"
            break
    else:
        if text and not text.endswith(("\n", "\r")):
            lines.append(newline)
        lines.append(f"{HTTP_PORT_ENV}={port}{newline}")
    updated = "".join(lines).encode("utf-8")
    env_file.write_bytes((b"\xef\xbb\xbf" if has_bom else b"") + updated)


def find_free_port(preferred: int = DEFAULT_HTTP_PORT) -> int:
    for candidate in (preferred, 0):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            if sys.platform == "win32":
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            try:
                probe.bind(("127.0.0.1", candidate))
            except OSError:
                if candidate == 0:
                    break
                continue
            return int(probe.getsockname()[1])
    raise PortUnavailable("No free local HTTP port is available.")


def resolve_port(env_file: Path, explicit: int | None = None) -> int:
    if explicit is not None:
        if not 1 <= explicit <= 65535:
            raise ConfigError("HTTP port must be between 1 and 65535.")
        return explicit
    return saved_port(env_file) or DEFAULT_HTTP_PORT


def select_setup_port(env_file: Path, explicit: int | None = None) -> int:
    """Reuse an owned listener, otherwise avoid an occupied saved/default port."""
    if explicit is not None:
        return resolve_port(env_file, explicit)
    preferred = saved_port(env_file) or DEFAULT_HTTP_PORT
    if saved_port(env_file) is not None:
        try:
            control = load_control(env_file, preferred)
            if _control(preferred, control, "GET") is not None:
                return preferred
        except (ConfigError, OSError):
            pass
    return find_free_port(preferred)


@contextmanager
def _token_creation_lock(path: Path) -> Iterator[None]:
    identity = hashlib.sha256(str(path.resolve()).encode()).hexdigest()[:24]
    lock_path = path.parent / f".env.local-http-{identity}.lock"
    if lock_path.is_symlink():
        raise ConfigError("The local HTTP setup lock must not be a symbolic link.")
    with lock_path.open("a+b") as lease:
        try:
            if sys.platform == "win32":
                lease.seek(0)
                msvcrt.locking(lease.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ConfigError("Local HTTP setup is already running for this account.") from exc
        try:
            yield
        finally:
            if sys.platform == "win32":
                lease.seek(0)
                msvcrt.locking(lease.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lease, fcntl.LOCK_UN)


def _private_values(path: Path) -> dict[str, str | None]:
    if path.is_symlink():
        raise ConfigError("The local HTTP token file must not be a symbolic link.")
    try:
        if os.name == "nt":
            security = import_module("win32security")
            api = import_module("win32api")
            con = import_module("win32con")
            handle = security.OpenProcessToken(api.GetCurrentProcess(), con.TOKEN_QUERY)
            try:
                owner = security.GetTokenInformation(handle, security.TokenUser)[0]
            finally:
                handle.Close()
            descriptor = security.GetNamedSecurityInfo(
                str(path), security.SE_FILE_OBJECT, security.DACL_SECURITY_INFORMATION,
            )
            acl = descriptor.GetSecurityDescriptorDacl()
            if acl is None or acl.GetAceCount() != 1:
                raise ConfigError("The local HTTP token file is not private.")
            header, _, sid = acl.GetAce(0)
            if header[0] != security.ACCESS_ALLOWED_ACE_TYPE or sid != owner:
                raise ConfigError("The local HTTP token file is not private.")
        else:
            info = path.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != getattr(os, "getuid")()  # noqa: B009
                    or info.st_mode & 0o077):
                raise ConfigError("The local HTTP token file is not private.")
        return dict(dotenv_values(path, interpolate=False, encoding="utf-8-sig"))
    except FileNotFoundError as exc:
        raise ConfigError("The account settings file is missing.") from exc


def _valid_token(token: str | None) -> str:
    alphabet = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_"
    if token is None or len(token) != 43 or any(c not in alphabet for c in token):
        raise ConfigError("The local HTTP token file is invalid; inspect it before continuing.")
    return token


def load_token(path: Path, *, create: bool = False, trading: bool = False) -> str:
    name = TRADE_TOKEN_ENV if trading else TOKEN_ENV
    other_name = TOKEN_ENV if trading else TRADE_TOKEN_ENV
    token = _private_values(path).get(name)
    if token is None and create:
        with _token_creation_lock(path), stage_account_settings(path) as draft:
            token = dotenv_values(
                draft.path, interpolate=False, encoding="utf-8-sig",
            ).get(name)
            if token is None:
                token = secrets.token_urlsafe(32)
                original = draft.path.read_bytes()
                with draft.path.open("ab") as staged:
                    if original and not original.endswith((b"\n", b"\r")):
                        staged.write(b"\n")
                    staged.write(f"{name}={token}\n".encode("ascii"))
                draft.save(draft.path.read_bytes())
    if token is None:
        raise ConfigError("Local HTTP setup has not created a token in the account file.")
    token = _valid_token(token)
    other = _private_values(path).get(other_name)
    if other and secrets.compare_digest(token, _valid_token(other)):
        raise ConfigError("Read-only and trading HTTP tokens must be different.")
    return token


def control_path(env_file: Path, port: int) -> Path:
    env_file = env_file.expanduser()
    directory = env_file.parent.resolve()
    # Keep the identity stable when the account file changes or is removed.
    account_path = os.path.normcase(str(directory / env_file.name))
    identity = hashlib.sha256(account_path.encode("utf-8")).hexdigest()
    return directory / ".mft-local-http" / str(port) / identity / ".env"


def load_control(env_file: Path, port: int, *, create: bool = False) -> str:
    path = control_path(env_file, port)
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
        with suppress(FileExistsError):
            token = secrets.token_urlsafe(32)
            create_private_account_file(path, f"{CONTROL_TOKEN_ENV}={token}\n".encode("ascii"))
    elif not path.exists() and not path.is_symlink():
        legacy = path.parent.parent / ".env"
        if legacy.exists():
            raise ConfigError(
                "A legacy management credential exists for this port. "
                "If its server is running, stop it using the previously installed version."
            )
        raise MissingControlCredential(
            "No management credential exists for this account file and port."
        )
    return _valid_token(_private_values(path).get(CONTROL_TOKEN_ENV))


def _fetch(port: int, headers: dict[str, str], method: str, path: str) -> httpx.Response | None:
    try:
        with httpx.Client(trust_env=False, timeout=1) as client:
            response = client.request(method, f"http://127.0.0.1:{port}{path}", headers=headers)
    except (httpx.ConnectError, httpx.ConnectTimeout):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            if sys.platform == "win32":
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            else:
                # Match the Unix asyncio listener's treatment of closed connections.
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                probe.bind(("127.0.0.1", port))
            except OSError as bind_error:
                raise PortUnavailable(
                    "The selected port is occupied or unavailable. Select a free --port."
                ) from bind_error
        return None
    except httpx.ReadTimeout as exc:
        raise ServiceNotResponding(
            "Local HTTP service did not respond; inspect the listener before retrying."
        ) from exc
    except httpx.HTTPError as exc:
        raise ConfigError(
            "Local HTTP service did not respond; inspect the listener before retrying."
        ) from exc
    return response


def _request(settings: Settings, port: int, token: str, method: str, path: str) -> int | None:
    headers = {"Authorization": f"Bearer {token}", ACCOUNT_HEADER: local_binding(settings),
               MODE_HEADER: "read-only"}
    response = _fetch(port, headers, method, path)
    if response is None:
        return None
    if (path == "/_mft/health" and response.status_code == 200
            and response.text != "mft-local-http-v1"):
        raise ConfigError("An unexpected service answered on the selected port.")
    return response.status_code


def _control(port: int, token: str, method: str) -> dict[str, str] | None:
    response = _fetch(port, {"Authorization": f"Bearer {token}"}, method, "/_mft/control")
    if response is None:
        return None
    if method == "POST" and response.status_code == 202:
        return {}
    if response.status_code != 200 or method != "GET":
        raise ConfigError(
            "The selected port belongs to another or unmanaged service. "
            "Check the listener or select a free --port."
        )
    try:
        data = response.json()
    except ValueError as exc:
        raise ConfigError("The selected port returned invalid service information.") from exc
    if (not isinstance(data, dict) or data.get("protocol") != 3 or data.get("lease") is not True
            or not all(isinstance(data.get(key), str)
                       for key in ("build", "account", "mode", "client"))):
        raise ConfigError("The selected port returned invalid service information.")
    return {key: data[key] for key in ("build", "account", "mode", "client")}


def _matches(info: dict[str, str], settings: Settings, token: str) -> None:
    mode = "trading" if settings.enable_trading else "read-only"
    if info["account"] != local_binding(settings) or info["mode"] != mode:
        raise ConfigError(
            "The selected port belongs to another service or account, or its settings changed; "
            "stop it first."
        )
    if info["build"] != build_identity():
        raise ConfigError("An older or different server is running; "
                          "stop it before starting this version.")
    if info["client"] != hashlib.sha256(token.encode("ascii")).hexdigest():
        raise ConfigError("The server has a different client token; stop it before reconnecting.")


def stop(env_file: Path, port: int) -> None:
    control_token = load_control(env_file, port)
    if _control(port, control_token, "GET") is None:
        raise ConfigError("No matching managed local HTTP server is running.")
    if _control(port, control_token, "POST") is None:
        raise ConfigError("No matching local HTTP server accepted the stop request.")
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        with suppress(ServerLeaseBusy), server_lease(
            control_path(env_file, port).parent / ".server.lock",
        ):
            return
        time.sleep(0.1)
    raise ConfigError("Stop was requested but the server is still shutting down; check status.")


def start(env_file: Path, settings: Settings, port: int) -> str:
    directory = control_path(env_file, port).parent
    directory.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + _STARTUP_TIMEOUT_SECONDS
    # The server holds a separate lease for its lifetime. This one covers
    # credential creation and the period before the listener becomes ready.
    while True:
        try:
            with server_lease(directory / ".startup.lock"):
                return _start(env_file, settings, port)
        except ServerLeaseBusy as exc:
            if time.monotonic() >= deadline:
                raise ConfigError(
                    "Another local HTTP startup is still in progress. "
                    "Check status before trying again."
                ) from exc
            time.sleep(0.1)


def _start(env_file: Path, settings: Settings, port: int) -> str:
    token = load_token(env_file, create=True, trading=settings.enable_trading)
    control_token = load_control(env_file, port, create=True)
    if secrets.compare_digest(token, control_token):
        raise ConfigError("Client and control tokens must be different.")
    state = _control(port, control_token, "GET")
    if state is not None:
        _matches(state, settings, token)
        return "already running"
    journal = ExecutionJournal(settings.journal_path)
    try:
        journal.acquire()
    except RuntimeError as exc:
        raise JournalInUse(
            "The execution journal is in use. Close the stdio host or stop the Local HTTP server "
            "on its original port before retrying. Keep the original journal."
        ) from exc
    finally:
        journal.release()
    child_env = os.environ.copy()
    token_name = TRADE_TOKEN_ENV if settings.enable_trading else TOKEN_ENV
    child_env.pop(TOKEN_ENV if settings.enable_trading else TRADE_TOKEN_ENV, None)
    child_env[token_name] = token
    child_env[CONTROL_TOKEN_ENV] = control_token
    child_env[CONTROL_LEASE_ENV] = str(control_path(env_file, port).parent / ".server.lock")
    command = [sys.executable, "-m", "trader_api_mcp.server", "--env-file", str(env_file),
               "--transport", "http", "--http-port", str(port)]
    if not settings.enable_trading:
        command.append("--read-only")
    windows = sys.platform == "win32"
    # Keep the managed server out of a visible console window on Windows.
    # CREATE_NO_WINDOW is intentionally used without DETACHED_PROCESS; the
    # latter can create a separate black console for Python child processes.
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if windows else 0
    process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, env=child_env, creationflags=flags,
                               start_new_session=not windows)
    try:
        deadline = time.monotonic() + _STARTUP_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            try:
                state = _control(port, control_token, "GET")
            except (PortUnavailable, ServiceNotResponding):
                state = None
            if state is not None:
                _matches(state, settings, token)
                return "started"
            if process.poll() is not None:
                raise ConfigError("Local HTTP server could not start; check the port "
                                  "and account settings.")
            time.sleep(0.1)
        raise ConfigError("Local HTTP startup timed out; check status before trying again.")
    except BaseException:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=5)
        raise


def _running_token(env_file: Path, settings: Settings, port: int) -> str:
    try:
        control_token = load_control(env_file, port)
    except MissingControlCredential:
        if _fetch(port, {}, "GET", "/_mft/health") is not None:
            raise
        state = None
    else:
        state = _control(port, control_token, "GET")
    if state is None:
        raise ServiceStopped("No matching local HTTP server is running.")
    token = load_token(env_file, trading=settings.enable_trading)
    _matches(state, settings, token)
    return token


def doctor(env_file: Path, port: int) -> int:
    try:
        settings = Settings.from_env(env_file=env_file, read_only=True)
    except (ConfigError, OSError, UnicodeError):
        print("Local HTTP: skipped. Run setup and select a valid account file.")
        print("Trader API: skipped. The account settings are missing or invalid.")
        return 2

    service_ready = False
    try:
        _running_token(env_file, settings, port)
    except ServiceStopped:
        print("Local HTTP: stopped. Run the launch command from setup to start it.")
    except ConfigError as exc:
        print(f"Local HTTP: check failed. {exc}")
    except (OSError, UnicodeError):
        print("Local HTTP: check failed. Check access to the local settings and port.")
    else:
        service_ready = True
        print("Local HTTP: running (read-only).")

    try:
        result = asyncio.run(asyncio.wait_for(
            health_check.run(env_file, account_only=True), timeout=120,
        ))
    except ConfigError:
        print("Trader API: skipped. Review the required account fields in setup.")
        return 2
    except TimeoutError:
        print("Trader API: timed out. Check your connection and try again.")
        return 1
    except Exception as exc:  # noqa: BLE001 - classify failures at the CLI boundary
        _, details = health_check._failure_details(exc)
        print(f"Trader API: check failed ({details}). Review account settings and connectivity.")
        return 1
    if result:
        print("Trader API: check failed. Review the error category and your setup settings.")
        return 1
    print("Trader API: account connection passed.")
    return 0 if service_ready else 1


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("start", "status", "stop", "launch", "doctor"))
    parser.add_argument("--env-file", type=Path, help="Defaults to ~/.mft-trader-api/.env.")
    parser.add_argument("--port", type=int)
    parser.add_argument("--allow-trading", action="store_true",
                        help="Use explicitly enabled trading settings and a separate token.")
    args, client = parser.parse_known_args(argv)
    if args.port is not None and not 1 <= args.port <= 65535:
        parser.error("port must be between 1 and 65535")
    if args.action != "launch" and client:
        parser.error("client commands are only supported by launch")
    command = client[1:] if client[:1] == ["--"] else client
    if args.action == "launch" and not command:
        parser.error("Provide the AI client command after --.")
    if args.action == "doctor" and args.allow_trading:
        parser.error("doctor checks read-only access")
    try:
        env_file = (args.env_file or default_account_file()).expanduser().absolute()
        port = resolve_port(env_file, args.port)
        if args.action == "stop":
            stop(env_file, port)
            print("Local HTTP server stopped.")
            return
        if args.action == "doctor":
            raise SystemExit(doctor(env_file, port))
        settings = Settings.from_env(env_file=env_file, read_only=not args.allow_trading)
        if args.allow_trading and not settings.enable_trading:
            raise ConfigError("Trading is not enabled in the selected account settings.")
        if args.action == "start":
            print(f"Local HTTP server {start(env_file, settings, port)} on port {port}.")
            return
        if args.action == "launch" and not settings.enable_trading:
            start(env_file, settings, port)
        token = _running_token(env_file, settings, port)
        if args.action == "status":
            mode = "trading" if settings.enable_trading else "read-only"
            print(f"Local HTTP server is running ({mode}).")
            return
        child_env = os.environ.copy()
        child_env.pop(CONTROL_TOKEN_ENV, None)
        child_env.pop(CONTROL_LEASE_ENV, None)
        child_env.pop(TOKEN_ENV if settings.enable_trading else TRADE_TOKEN_ENV, None)
        child_env[TRADE_TOKEN_ENV if settings.enable_trading else TOKEN_ENV] = token
        raise SystemExit(subprocess.call(command, env=child_env))
    except (ConfigError, OSError, UnicodeError) as exc:
        parser.exit(2, f"Local HTTP: {exc}\n")


if __name__ == "__main__":
    main()
