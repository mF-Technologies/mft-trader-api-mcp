import hashlib
import os
import subprocess
import sys
import tomllib

import pytest

from scripts.build_installers import PACKAGE_INDEX, ROOT, UV_VERSION, render


@pytest.fixture
def candidate(tmp_path):
    with (ROOT / "pyproject.toml").open("rb") as project_file:
        version = tomllib.load(project_file)["project"]["version"]
    wheel = tmp_path / f"mft_trader_api_mcp-{version}-py3-none-any.whl"
    wheel.write_bytes(b"candidate bytes")
    return wheel, f"https://downloads.example.invalid/v{version}/{wheel.name}"


def test_render_binds_both_installers_to_exact_candidate(candidate, tmp_path):
    wheel, url = candidate
    render(wheel, url, tmp_path)
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    for name in ("install.ps1", "install.sh"):
        script = (tmp_path / name).read_bytes()
        for expected in (wheel.name, url, digest, PACKAGE_INDEX):
            assert expected.encode() in script
        assert b"@WHEEL_" not in script
        assert b"\r" not in script


@pytest.mark.parametrize("url", [
    "http://example.invalid/{name}",
    "https://example.invalid/other.whl",
    "https://example.invalid/{name}?token=example",
    "https://example.invalid/'{name}",
])
def test_render_rejects_unsafe_or_inconsistent_url(candidate, tmp_path, url):
    wheel, _ = candidate
    output = tmp_path / "output"
    with pytest.raises(ValueError, match="clean HTTPS URL"):
        render(wheel, url.format(name=wheel.name), output)
    assert not output.exists()


@pytest.mark.skipif(sys.platform != "linux", reason="Exercises a Linux shell installer")
@pytest.mark.parametrize("bundled", [False, True])
def test_linux_bootstrap_installs_uv_reuses_candidate_and_stops_on_corruption(
    candidate, tmp_path, bundled,
):
    wheel, url = candidate
    installer_dir = tmp_path / "installer"
    render(wheel, None if bundled else url, installer_dir)
    home = tmp_path / "test user"
    home.mkdir()
    (home / ".mft-trader-api").mkdir()
    account = home / ".mft-trader-api" / ".env"
    account.write_text("existing account")
    bin_dir = tmp_path / "fixture-bin"
    bin_dir.mkdir()
    mocks = {
        "curl": """#!/bin/sh
while [ "$1" != --output ]; do shift; done
case "$3" in
    */install.sh) cp "$FIXTURE_UV_INSTALLER" "$2" ;;
    *.whl) cp "$FIXTURE_WHEEL" "$2" ;;
    *) exit 1 ;;
esac
printf '%s\\n' "$3" >> "$FIXTURE_DOWNLOADS"
""",
        "uv-install": """#!/bin/sh
mkdir -p "$UV_UNMANAGED_INSTALL"
cp "$FIXTURE_UV" "$UV_UNMANAGED_INSTALL/uv"
""",
        "mock-uv": f"""#!/bin/sh
case "$*" in
    --version) printf 'uv {UV_VERSION}\\n' ;;
    'tool install '*)
        printf '%s\\n' "$@" > "$FIXTURE_INSTALL_ARGS"
        mkdir -p "$UV_TOOL_BIN_DIR"
        cp "$FIXTURE_SETUP" "$UV_TOOL_BIN_DIR/trader-api-mcp-setup"
        ;;
    'tool dir --bin --no-config') printf '%s\\n' "$UV_TOOL_BIN_DIR" ;;
    'tool update-shell --no-config')
        if [ -f "$FIXTURE_PATH" ]; then exit 1; fi
        printf '%s\\n' "$UV_TOOL_BIN_DIR" > "$FIXTURE_PATH"
        ;;
    *) exit 31 ;;
esac
""",
        "mock-setup": """#!/bin/sh
[ "$(command -v trader-api-mcp-setup)" = "$UV_TOOL_BIN_DIR/trader-api-mcp-setup" ] || exit 32
printf '%s\\n' "$@" > "$FIXTURE_ARGS"
""",
    }
    for name, script in mocks.items():
        path = bin_dir / name
        path.write_text(script, encoding="utf-8")
        path.chmod(0o700)
    downloads = tmp_path / "downloads"
    arguments = tmp_path / "setup-args"
    install_arguments = tmp_path / "install-args"
    tool_bin = tmp_path / "tool bin"
    path_record = tmp_path / "path"
    env = dict(
        os.environ, HOME=str(home), PATH=f"{bin_dir}:/usr/bin:/bin",
        FIXTURE_UV_INSTALLER=str(bin_dir / "uv-install"), FIXTURE_UV=str(bin_dir / "mock-uv"),
        FIXTURE_WHEEL=str(wheel), FIXTURE_DOWNLOADS=str(downloads), FIXTURE_ARGS=str(arguments),
        UV_TOOL_BIN_DIR=str(tool_bin), FIXTURE_INSTALL_ARGS=str(install_arguments),
        FIXTURE_PATH=str(path_record), FIXTURE_SETUP=str(bin_dir / "mock-setup"),
    )
    command = ["/bin/sh", str(installer_dir / "install.sh")]
    for attempt in range(2):
        result = subprocess.run(command, capture_output=True, text=True, timeout=15, env=env)
        assert result.returncode == 0, result.stderr
        if attempt:
            assert "If a new terminal cannot find the commands" in result.stderr
    expected = [f"https://astral.sh/uv/{UV_VERSION}/install.sh"]
    if not bundled:
        expected.append(url)
    assert downloads.read_text().splitlines() == expected
    pinned_wheel, = (home / ".mft-trader-api" / "packages").glob("*/*.whl")
    args = install_arguments.read_text().splitlines()
    assert args[:6] == ["tool", "install", "--no-config", "--managed-python", "--python", "3.12"]
    assert args[-3:] == ["--index-strategy", "first-index", str(pinned_wheel)]
    assert path_record.read_text().strip() == str(tool_bin)
    assert not arguments.read_text().strip()
    result = subprocess.run(command + ["--http-port", "8766"], capture_output=True, text=True,
                            timeout=15, env=env)
    assert result.returncode == 0, result.stderr
    assert arguments.read_text().splitlines() == ["--http-port", "8766"]
    arguments.unlink()
    pinned_wheel.write_bytes(b"corrupt local copy")
    corrupt_source = installer_dir / wheel.name if bundled else wheel
    corrupt_source.write_bytes(b"corrupt source wheel")
    result = subprocess.run(command, capture_output=True, text=True, timeout=15, env=env)
    assert result.returncode == 1
    assert "SHA-256 mismatch" in result.stderr
    assert not arguments.exists()
    assert account.read_text() == "existing account"


@pytest.mark.skipif(sys.platform != "win32", reason="Exercises the Windows PowerShell installer")
@pytest.mark.parametrize("bundled", [False, True])
def test_windows_bootstrap_reuses_candidate_and_stops_on_corruption(candidate, tmp_path, bundled):
    wheel, url = candidate
    installer_dir = tmp_path / "installer"
    render(wheel, None if bundled else url, installer_dir)
    profile = tmp_path / "test user"
    profile.mkdir()
    (profile / ".mft-trader-api").mkdir()
    account = profile / ".mft-trader-api" / ".env"
    account.write_text("existing account")
    args_file = tmp_path / "setup-args"
    downloads = tmp_path / "downloads"
    fixture = tmp_path / "uv-fixture.exe"
    install_args = tmp_path / "install-args"
    tool_bin = tmp_path / "tool bin"
    path_record = tmp_path / "path"
    wrapper = tmp_path / "run-installer.ps1"
    wrapper.write_text(r"""
$ErrorActionPreference = 'Stop'
if (-not (Test-Path -LiteralPath $env:FIXTURE_UV)) {
    $source = @"
using System;
using System.IO;
public class UvFixture {
    public static int Main(string[] args) {
        var toolBin = Environment.GetEnvironmentVariable("UV_TOOL_BIN_DIR");
        if (args.Length == 1 && args[0] == "--version") {
            Console.WriteLine("uv $env:FIXTURE_UV_VERSION");
            return 0;
        }
        if (args.Length >= 2 && args[0] == "tool") {
            if (args[1] == "install") {
                File.WriteAllLines(
                    Environment.GetEnvironmentVariable("FIXTURE_INSTALL_ARGS"), args);
                Directory.CreateDirectory(toolBin);
                File.Copy(Environment.GetEnvironmentVariable("FIXTURE_UV"),
                    Path.Combine(toolBin, "trader-api-mcp-setup.exe"), true);
                return 0;
            }
            if (args[1] == "dir") {
                Console.WriteLine(toolBin);
                return 0;
            }
            if (args[1] == "update-shell") {
                File.WriteAllText(Environment.GetEnvironmentVariable("FIXTURE_PATH"), toolBin);
                return 0;
            }
            return 31;
        }
        if (System.Reflection.Assembly.GetExecutingAssembly().Location ==
                Path.Combine(toolBin, "trader-api-mcp-setup.exe")) {
            if (!Environment.GetEnvironmentVariable("PATH").StartsWith(toolBin + ";")) return 32;
            File.WriteAllLines(Environment.GetEnvironmentVariable("FIXTURE_ARGS"), args);
            return 0;
        }
        return 33;
    }
}
"@
    Add-Type -TypeDefinition $source -OutputAssembly $env:FIXTURE_UV -OutputType ConsoleApplication
}
function curl.exe {
    $Uri = $args[-1]
    $OutFile = $args[([Array]::IndexOf($args, '--output') + 1)]
    switch -Wildcard ($Uri) {
        'https://astral.sh/*/install.ps1' {
            @'
if ($env:PSModulePath -notlike "*$(Join-Path $PSHOME 'Modules')*") { exit 29 }
New-Item -ItemType Directory -Path $env:UV_UNMANAGED_INSTALL -Force | Out-Null
Copy-Item -LiteralPath $env:FIXTURE_UV -Destination (Join-Path $env:UV_UNMANAGED_INSTALL 'uv.exe')
'@ | Set-Content -LiteralPath $OutFile
        }
        '*.whl' {
            if ($env:FIXTURE_FAIL_DOWNLOAD) {
                $global:LASTEXITCODE = 22
                return
            }
            Copy-Item -LiteralPath $env:FIXTURE_WHEEL -Destination $OutFile
        }
        default { throw "Unexpected fixture URL $Uri" }
    }
    Add-Content -LiteralPath $env:FIXTURE_DOWNLOADS -Value $Uri
    $global:LASTEXITCODE = 0
}
function Get-FileHash { throw 'The Utility module hash command is unavailable in this shell.' }
$Forward = @()
if ($env:FIXTURE_ALTERNATE_PORT) { $Forward = @('--http-port', '8766') }
& $env:FIXTURE_INSTALLER @Forward
exit $LASTEXITCODE
""", encoding="ascii")
    system_root = os.environ["SYSTEMROOT"]
    system32 = os.path.join(system_root, "System32")
    command = [
        os.path.join(system32, "WindowsPowerShell", "v1.0", "powershell.exe"),
        "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(wrapper),
    ]
    env = dict(
        os.environ, USERPROFILE=str(profile), PATH=system32,
        FIXTURE_UV=str(fixture), FIXTURE_UV_VERSION=UV_VERSION,
        FIXTURE_WHEEL=str(wheel), FIXTURE_DOWNLOADS=str(downloads), FIXTURE_ARGS=str(args_file),
        UV_TOOL_BIN_DIR=str(tool_bin), FIXTURE_INSTALL_ARGS=str(install_args),
        FIXTURE_PATH=str(path_record),
        FIXTURE_INSTALLER=str(installer_dir / "install.ps1"),
    )
    env.pop("PSMODULEPATH", None)
    env.pop("OS", None)
    for _ in range(2):
        result = subprocess.run(command, capture_output=True, text=True, timeout=30, env=env)
        assert result.returncode == 0, result.stderr
    expected = [f"https://astral.sh/uv/{UV_VERSION}/install.ps1"]
    if not bundled:
        expected.append(url)
    assert downloads.read_text().splitlines() == expected
    pinned_wheel, = (profile / ".mft-trader-api" / "packages").glob("*/*.whl")
    args = install_args.read_text().splitlines()
    assert args[:6] == ["tool", "install", "--no-config", "--managed-python", "--python", "3.12"]
    assert args[-3:] == ["--index-strategy", "first-index", str(pinned_wheel)]
    assert path_record.read_text() == str(tool_bin)
    assert not args_file.read_text().strip()
    result = subprocess.run(command, capture_output=True, text=True, timeout=30,
                            env=dict(env, FIXTURE_ALTERNATE_PORT="1"))
    assert result.returncode == 0, result.stderr
    assert args_file.read_text().splitlines() == ["--http-port", "8766"]
    args_file.unlink()
    pinned_wheel.write_bytes(b"corrupt local copy")
    if not bundled:
        failed_env = dict(env, FIXTURE_FAIL_DOWNLOAD="1")
        result = subprocess.run(command, capture_output=True, text=True, timeout=30, env=failed_env)
        assert result.returncode == 1
        assert "Download failed" in result.stderr
        assert not args_file.exists()
    corrupt_source = installer_dir / wheel.name if bundled else wheel
    corrupt_source.write_bytes(b"corrupt source wheel")
    result = subprocess.run(command, capture_output=True, text=True, timeout=30, env=env)
    assert result.returncode == 1
    assert "SHA-256 mismatch" in result.stderr
    assert not args_file.exists()
    assert account.read_text() == "existing account"
