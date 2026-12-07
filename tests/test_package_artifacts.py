from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "verify_package_installation.py"
spec = importlib.util.spec_from_file_location("package_verification", SCRIPT)
assert spec is not None and spec.loader is not None
verification = importlib.util.module_from_spec(spec)
spec.loader.exec_module(verification)


@pytest.fixture(scope="module")
def built_artifacts(tmp_path_factory):
    root = tmp_path_factory.mktemp("package-source")
    shutil.copytree(ROOT / "src", root / "src", ignore=shutil.ignore_patterns("__pycache__"))
    for name in ("pyproject.toml", "README.md", ".gitignore", "LICENSE"):
        shutil.copyfile(ROOT / name, root / name)
    for name in (".env", "local-issues/private.md", "runtime/journal.json", "docs/private.md"):
        canary = root / name
        canary.parent.mkdir(parents=True, exist_ok=True)
        canary.write_text("PRIVATE-PACKAGE-CANARY", encoding="utf-8")
    subprocess.run([sys.executable, "-m", "build", "--no-isolation"], cwd=root,
                   check=True, capture_output=True, text=True)
    return root / "dist"


def test_artifacts_exclude_private_files_and_keep_dependencies_git_free(built_artifacts):
    report = verification.inspect_artifacts(built_artifacts)
    assert report["version"]
    assert len(report["artifacts"]) == 2
    assert report["license_expression"] == "Apache-2.0"
    for artifact in built_artifacts.iterdir():
        if artifact.suffix == ".whl":
            with zipfile.ZipFile(artifact) as archive:
                assert all(b"PRIVATE-PACKAGE-CANARY" not in archive.read(name)
                           for name in archive.namelist())
        else:
            with tarfile.open(artifact) as archive:
                for entry in archive:
                    if entry.isfile():
                        source = archive.extractfile(entry)
                        assert source is not None
                        assert b"PRIVATE-PACKAGE-CANARY" not in source.read()


def test_verifier_rejects_private_wheel_entry(built_artifacts, tmp_path):
    for artifact in built_artifacts.iterdir():
        shutil.copyfile(artifact, tmp_path / artifact.name)
    wheel = next(tmp_path.glob("*.whl"))
    with zipfile.ZipFile(wheel, "a") as archive:
        archive.writestr("local-issues/private.md", "private")
    with pytest.raises(ValueError, match="Unexpected wheel entry"):
        verification.inspect_artifacts(tmp_path)


def test_verifier_rejects_missing_declared_wheel_license(built_artifacts, tmp_path):
    for artifact in built_artifacts.iterdir():
        if artifact.suffix != ".whl":
            shutil.copyfile(artifact, tmp_path / artifact.name)
            continue
        with (
            zipfile.ZipFile(artifact) as source,
            zipfile.ZipFile(tmp_path / artifact.name, "w") as target,
        ):
            for name in source.namelist():
                if not name.endswith("/licenses/LICENSE"):
                    target.writestr(name, source.read(name))
    with pytest.raises(ValueError, match="must include the declared LICENSE"):
        verification.inspect_artifacts(tmp_path)


def test_dependency_license_observations_preserve_unknown_and_omit_full_text():
    unknown = verification.observed_license({"name": "unlicensed-metadata-sdk"})
    assert unknown["expression"] is None
    assert unknown["declaration"] is None
    assert unknown["classifiers"] == []
    declared = verification.observed_license({
        "license_expression": "MIT", "license": "MIT", "license_files": ["LICENSE"],
        "classifier": ["License :: OSI Approved :: MIT License", "Programming Language :: Python"],
    })
    assert declared["expression"] == "MIT"
    assert declared["declaration"] == "MIT"
    assert declared["files"] == ["LICENSE"]
    assert declared["classifiers"] == ["License :: OSI Approved :: MIT License"]
    long_text = verification.observed_license({"license": "Apache license\n" * 100})
    assert long_text["declaration"] is None
    assert long_text["long_declaration_omitted"] is True


def test_clean_install_environment_excludes_host_credentials_and_git(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADER_API_KEY", "must-not-inherit")
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-inherit")
    monkeypatch.setenv("PYTHONPATH", str(ROOT / "src"))
    monkeypatch.setenv("PIP_EXTRA_INDEX_URL", "https://example.invalid/private")
    environment = verification.isolated_environment(Path(sys.executable), tmp_path)
    assert "TRADER_API_KEY" not in environment
    assert "OPENAI_API_KEY" not in environment
    assert "PYTHONPATH" not in environment
    assert "PIP_EXTRA_INDEX_URL" not in environment
    assert shutil.which("git", path=environment["PATH"]) is None
