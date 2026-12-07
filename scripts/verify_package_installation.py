"""Inspect release artifacts and test a clean, Git-free installed environment.

Uses synthetic settings only. No live account, model call or trading operation
is required. Package downloads use explicit public sources with no credentials.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import venv
import zipfile
from email.parser import BytesParser
from pathlib import Path, PurePosixPath

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

PUBLIC_INDEX = "https://pypi.org/simple"
PRICE_INDEX = "https://mf-technologies.github.io/Python-package-repositories/simple/"
PROBE = Path(__file__).with_name("package_probe.py")


def inspect_artifacts(directory: Path) -> dict[str, object]:
    wheels = list(directory.glob("mft_trader_api_mcp-*.whl"))
    sources = list(directory.glob("mft_trader_api_mcp-*.tar.gz"))
    if len(wheels) != 1 or len(sources) != 1:
        raise ValueError("Use an artifact directory with exactly one MCP wheel and sdist.")
    artifacts: list[dict[str, object]] = []
    wheel_metadata = None
    for artifact in [wheels[0], sources[0]]:
        if artifact.suffix == ".whl":
            with zipfile.ZipFile(artifact) as archive:
                names = archive.namelist()
                for name in names:
                    parts = PurePosixPath(name).parts
                    if not parts or (
                        parts[0] != "trader_api_mcp" and not parts[0].endswith(".dist-info")
                    ):
                        raise ValueError(f"Unexpected wheel entry: {name}")
                metadata_files = [name for name in names if name.endswith(".dist-info/METADATA")]
                if len(metadata_files) != 1:
                    raise ValueError("Wheel must contain exactly one METADATA file.")
                wheel_metadata = BytesParser().parsebytes(archive.read(metadata_files[0]))
        else:
            with tarfile.open(artifact) as archive:
                names = [entry.name for entry in archive if entry.isfile()]
                for name in names:
                    parts = PurePosixPath(name).parts
                    allowed = (len(parts) == 2 and parts[1] in {
                        "pyproject.toml", "README.md", "PKG-INFO", ".gitignore", "LICENSE",
                    }) or (len(parts) >= 4 and parts[1:3] == ("src", "trader_api_mcp"))
                    if not allowed:
                        raise ValueError(f"Unexpected sdist entry: {name}")
                if not any(PurePosixPath(name).parts[1:] == ("LICENSE",) for name in names):
                    raise ValueError("Source distribution must include LICENSE.")
        for name in names:
            if any(part in {"local-issues", "runtime", "__pycache__", ".git"}
                   or part.startswith(".env") for part in PurePosixPath(name).parts):
                raise ValueError(f"Private or runtime entry in artifact: {name}")
        artifacts.append({
            "name": artifact.name,
            "sha256": hashlib.sha256(artifact.read_bytes()).hexdigest(),
            "files": len(names),
        })
    if wheel_metadata is None:
        raise ValueError("Missing wheel metadata.")
    if wheel_metadata.get("License-Expression") != "Apache-2.0":
        raise ValueError("MCP wheel must declare the approved Apache-2.0 license.")
    if "LICENSE" not in wheel_metadata.get_all("License-File", []):
        raise ValueError("MCP wheel must declare its LICENSE file.")
    with zipfile.ZipFile(wheels[0]) as archive:
        license_name = metadata_files[0].removesuffix("METADATA") + "licenses/LICENSE"
        if license_name not in archive.namelist():
            raise ValueError("MCP wheel must include the declared LICENSE file.")
    requirements = wheel_metadata.get_all("Requires-Dist", [])
    for requirement in requirements:
        parsed = Requirement(requirement)
        if parsed.url and not parsed.url.startswith("https://"):
            raise ValueError("Runtime dependencies must not require VCS or local source paths.")
    return {
        "version": wheel_metadata["Version"],
        "artifacts": artifacts,
        "requirements": requirements,
        "license_expression": wheel_metadata["License-Expression"],
    }


def observed_license(metadata: dict[str, object]) -> dict[str, object]:
    """Report declared metadata, without treating it as distribution approval."""
    declared = metadata.get("license")
    # Legacy metadata sometimes embeds the full license rather than an identifier.
    short_declaration = (
        isinstance(declared, str) and len(declared) <= 120 and "\n" not in declared
    )
    return {
        "expression": metadata.get("license_expression"),
        "declaration": declared if short_declaration else None,
        "long_declaration_omitted": bool(declared) and not short_declaration,
        "classifiers": [value for value in metadata.get("classifier", [])
                        if isinstance(value, str) and value.startswith("License ::")],
        "files": metadata.get("license_files", []),
    }


def isolated_environment(python: Path, scratch: Path) -> dict[str, str]:
    # Do not inherit account/model credentials, PYTHONPATH, pip settings or Git PATH entries.
    environment = {key: value for key, value in os.environ.items()
                   if key.upper() in {"SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "LANG"}}
    directories = [str(python.parent)]
    if os.name == "nt":
        system_root = Path(environment["SYSTEMROOT"])
        directories.extend([str(system_root / "System32"), str(system_root)])
    environment.update({
        "PATH": os.pathsep.join(directories),
        "TEMP": str(scratch), "TMP": str(scratch), "TMPDIR": str(scratch),
        "HOME": str(scratch), "USERPROFILE": str(scratch),
        "APPDATA": str(scratch / "appdata"), "LOCALAPPDATA": str(scratch / "localappdata"),
        "PIP_CONFIG_FILE": os.devnull,
        "PIP_DISABLE_PIP_VERSION_CHECK": "1",
    })
    if shutil.which("git", path=environment["PATH"]) is not None:
        raise ValueError("Clean-install environment unexpectedly exposes Git.")
    return environment


def run(command: list[str], cwd: Path, environment: dict[str, str], timeout: int) -> str:
    result = subprocess.run(command, cwd=cwd, env=environment, text=True,
                            capture_output=True, timeout=timeout, check=True)
    return result.stdout


def verify(directory: Path) -> dict[str, object]:
    report = inspect_artifacts(directory)
    wheel = next(directory.glob("mft_trader_api_mcp-*.whl")).resolve()
    with tempfile.TemporaryDirectory(prefix="mcp-package-check-") as temp:
        scratch = Path(temp)
        target = scratch / "installed"
        venv.EnvBuilder(with_pip=True).create(target)
        python = target / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        environment = isolated_environment(python, scratch)
        install_report = scratch / "pip-install.json"
        run([
            str(python), "-I", "-m", "pip", "install", "--isolated", "--no-cache-dir",
            "--only-binary=:all:", "--index-url", PUBLIC_INDEX,
            "--extra-index-url", PRICE_INDEX, "--report", str(install_report), str(wheel),
        ], scratch, environment, 600)
        run([str(python), "-I", "-m", "pip", "check"], scratch, environment, 30)
        install = json.loads(install_report.read_text(encoding="utf-8"))
        # Six launch formats and the packaged health check exceed the original two-host budget.
        probe = run([str(python), "-I", str(PROBE)], scratch, environment, 180)
        report["probe"] = json.loads(probe)
        license_metadata = {
            canonicalize_name(name): metadata
            for name, metadata in report["probe"].pop("license_metadata").items()
        }
        report["installed"] = [{
            "name": item["metadata"]["name"],
            "version": item["metadata"]["version"],
            "download": item["download_info"],
            "observed_license": observed_license(
                license_metadata[canonicalize_name(item["metadata"]["name"])],
            ),
        } for item in install["install"]]
        report["git_available"] = False
        report["python"] = install["environment"]["python_full_version"]
        report["platform"] = install["environment"]["sys_platform"]
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifact-dir", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    try:
        report = verify(args.artifact_dir.resolve())
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        # Only sanitized subprocess environments are used; no credentials enter the logs.
        detail = exc.stderr if isinstance(exc, subprocess.CalledProcessError) else str(exc)
        parser.exit(1, f"Package verification failed: {detail}\n")
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"PASS: installed MCP {report['version']} without Git; synthetic stdio checks passed")


if __name__ == "__main__":
    main()
