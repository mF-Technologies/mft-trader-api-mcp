"""Update the generated MCP entry in a user's Codex config."""

import os
import tempfile
import tomllib
from collections.abc import MutableMapping
from pathlib import Path

import tomlkit

from .config import ConfigError
from .host_config import SERVER_NAME

_HTTP_SETTINGS = {
    "url", "auth", "bearer_token_env_var", "http_headers", "env_http_headers",
    "http_headers_helper", "oauth", "scopes",
}
_STDIO_SETTINGS = {"command", "args", "env", "env_vars", "cwd"}


def codex_config_path() -> Path:
    location = os.environ.get("CODEX_HOME")
    directory = Path(location).expanduser() if location else Path.home() / ".codex"
    return (directory / "config.toml").absolute()


def _read_config(path: Path) -> bytes | None:
    if path.is_symlink():
        raise ConfigError("The Codex config is a symbolic link.")
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _merged_config(original: bytes | None, entry: str) -> bytes:
    source = (original or b"").decode("utf-8")
    expected = tomllib.loads(source)
    servers = expected.setdefault("mcp_servers", {})
    if not isinstance(servers, dict):
        raise ConfigError("Codex mcp_servers must be a TOML table.")
    generated = tomllib.loads(entry)["mcp_servers"][SERVER_NAME]
    document = tomlkit.parse(source)
    if "mcp_servers" not in document:
        document["mcp_servers"] = tomlkit.table(is_super_table=True)
    table = document["mcp_servers"]
    if not isinstance(table, MutableMapping):
        raise ConfigError("Codex mcp_servers must be a TOML table.")
    previous = servers.setdefault(SERVER_NAME, {})
    if not isinstance(previous, dict):
        raise ConfigError("The existing Trader API MCP entry must be a TOML table.")
    if SERVER_NAME not in table:
        table[SERVER_NAME] = generated
    else:
        target = table[SERVER_NAME]
        if not isinstance(target, MutableMapping):
            raise ConfigError("The existing Trader API MCP entry must be a TOML table.")
        # When switching to stdio, remove HTTP connection settings but keep tool policies.
        if "url" in previous:
            for key in _HTTP_SETTINGS & previous.keys():
                del previous[key]
                del target[key]
        elif "url" in generated:
            for key in _STDIO_SETTINGS & previous.keys():
                del previous[key]
                del target[key]
        target.update(generated)
    previous.update(generated)
    rendered = tomlkit.dumps(document)
    if tomllib.loads(rendered) != expected:
        raise ConfigError("The merge would change other Codex settings.")
    return rendered.encode("utf-8")


def merge_codex_config(path: Path, entry: str) -> Path | None:
    original = _read_config(path)
    try:
        merged = _merged_config(original, entry)
    except (UnicodeError, ValueError, tomlkit.exceptions.TOMLKitError) as exc:
        raise ConfigError("The existing Codex config could not be parsed and merged.") from exc
    if original == merged:
        return None

    path.parent.mkdir(parents=True, exist_ok=True)
    staged = None
    backup = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=path.parent, prefix=".mcp-config-", delete=False,
        ) as stream:
            staged = Path(stream.name)
            stream.write(merged)

        if original is None:
            # Linking the prepared file fails if another process has created this path.
            path.hardlink_to(staged)
        else:
            with tempfile.NamedTemporaryFile(
                dir=path.parent, prefix="config.toml.", suffix=".bak", delete=False,
            ) as stream:
                backup = Path(stream.name)
                stream.write(original)
            if _read_config(path) != original:
                raise ConfigError("Codex config changed during setup. Run setup again.")
            staged.replace(path)
        return backup
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)
