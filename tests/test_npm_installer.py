import json
import os
import shutil
import subprocess
import sys
import tomllib
from hashlib import sha256

import pytest

from scripts.build_installers import ROOT, render


def test_npm_bundle_requires_a_local_wheel(tmp_path):
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    wheel = tmp_path / f"mft_trader_api_mcp-{version}-py3-none-any.whl"
    wheel.write_bytes(b"test wheel")
    with pytest.raises(ValueError, match="requires a bundled wheel"):
        render(wheel, f"https://example.invalid/{wheel.name}", tmp_path / "npm", npm=True)
    assert not (tmp_path / "npm").exists()


@pytest.mark.skipif(sys.platform not in {"win32", "linux"}, reason="Supported installer OS")
def test_packed_npm_installer_forwards_input_args_and_exit(tmp_path):
    suffix = ".cmd" if sys.platform == "win32" else ""
    npm = shutil.which(f"npm{suffix}")
    npx = shutil.which(f"npx{suffix}")
    if not npm or not npx:
        pytest.skip("npm and npx are required for the tarball test")

    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    wheel = tmp_path / f"mft_trader_api_mcp-{version}-py3-none-any.whl"
    wheel.write_bytes(b"test wheel")
    stage = tmp_path / "npm stage"
    render(wheel, None, stage, npm=True)
    assert (stage / wheel.name).read_bytes() == wheel.read_bytes()
    for name in ("install.ps1", "install.sh"):
        assert sha256(wheel.read_bytes()).hexdigest() in (stage / name).read_text()

    # Replace the rendered scripts to test terminal forwarding without installing tools.
    (stage / "install.ps1").write_text(
        "Write-Output ([Console]::ReadLine() + '|' + $args[0])\nexit 23\n",
        encoding="ascii",
    )
    (stage / "install.sh").write_text(
        "IFS= read -r answer\nprintf '%s|%s\\n' \"$answer\" \"$1\"\nexit 23\n",
        encoding="ascii", newline="\n",
    )
    (stage / ".env").write_text("packlist canary", encoding="ascii")
    (stage / "unrelated.txt").write_text("packlist canary", encoding="ascii")
    (stage / "unrelated.whl").write_bytes(b"packlist canary")
    env = dict(os.environ, npm_config_cache=str(tmp_path / "npm cache"))
    packed = subprocess.run(
        [npm, "pack", "--offline", "--ignore-scripts", "--json",
         "--pack-destination", str(tmp_path)],
        cwd=stage, env=env, capture_output=True, text=True, check=True, timeout=45,
    )
    (metadata,) = json.loads(packed.stdout)
    assert metadata["name"] == "@mf-technologies/trader-api-mcp"
    assert metadata["version"] == version
    assert {entry["path"] for entry in metadata["files"]} == {
        "LICENSE", "README.md", "package.json", "install.cjs", "install.ps1", "install.sh",
        wheel.name,
    }
    tarball = tmp_path / metadata["filename"]
    result = subprocess.run(
        [npx, "--offline", "--yes", "--ignore-scripts", f"./{tarball.name}",
         "argument with spaces"],
        cwd=tmp_path, env=env, input="terminal input\n", capture_output=True, text=True, timeout=45,
    )
    assert result.returncode == 23, result.stderr
    assert result.stdout.strip() == "terminal input|argument with spaces"
