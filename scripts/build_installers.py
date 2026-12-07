"""Render standalone installers for a versioned wheel."""

import argparse
import hashlib
import json
import re
import shutil
import tomllib
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = Path(__file__).with_name("installers")
NPM_TEMPLATES = Path(__file__).with_name("npm")
UV_VERSION = "0.12.3"
PACKAGE_INDEX = "https://mf-technologies.github.io/Python-package-repositories/simple/"


def render(wheel: Path, wheel_url: str | None, output_dir: Path, *, npm: bool = False) -> None:
    with (ROOT / "pyproject.toml").open("rb") as project_file:
        version = tomllib.load(project_file)["project"]["version"]
    expected = f"mft_trader_api_mcp-{version}-py3-none-any.whl"
    if wheel.name != expected or not wheel.is_file():
        raise ValueError(f"Supply the built wheel {expected}.")
    if npm and wheel_url is not None:
        raise ValueError("The npm package requires a bundled wheel.")
    if wheel_url is not None and (
        not re.fullmatch(r"https://[a-zA-Z0-9.-]+(?::[0-9]+)?/[a-zA-Z0-9./_-]+", wheel_url)
        or urlsplit(wheel_url).path.rsplit("/", 1)[-1] != wheel.name
    ):
        raise ValueError("Supply a clean HTTPS URL ending in the exact wheel filename.")

    values = {
        "@WHEEL_URL@": wheel_url or "",
        "@WHEEL_NAME@": wheel.name,
        "@WHEEL_SHA256@": hashlib.sha256(wheel.read_bytes()).hexdigest(),
        "@PACKAGE_INDEX@": PACKAGE_INDEX,
        "@UV_VERSION@": UV_VERSION,
    }
    output_dir.mkdir(parents=True, exist_ok=True)
    bundled_wheel = output_dir / wheel.name
    if wheel_url is None and wheel.resolve() != bundled_wheel.resolve():
        shutil.copyfile(wheel, bundled_wheel)
    for name in ("install.ps1", "install.sh"):
        script = (TEMPLATES / f"{name}.in").read_text(encoding="utf-8")
        for placeholder, value in values.items():
            script = script.replace(placeholder, value)
        (output_dir / name).write_text(script, encoding="utf-8", newline="\n")
    if npm:
        manifest = json.loads((NPM_TEMPLATES / "package.json").read_text(encoding="utf-8"))
        manifest["version"] = version
        manifest["files"].append(wheel.name)
        (output_dir / "package.json").write_text(
            json.dumps(manifest, indent=2) + "\n", encoding="utf-8", newline="\n",
        )
        shutil.copyfile(NPM_TEMPLATES / "install.cjs", output_dir / "install.cjs")
        shutil.copyfile(NPM_TEMPLATES / "README.md", output_dir / "README.md")
        shutil.copyfile(ROOT / "LICENSE", output_dir / "LICENSE")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wheel", required=True, type=Path)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--wheel-url", help="Approved HTTPS URL for the wheel")
    source.add_argument(
        "--bundled-wheel", action="store_true", help="Bundle the wheel with both installers",
    )
    parser.add_argument("--npm", action="store_true", help="Include the npm package entry point")
    parser.add_argument("--output-dir", required=True, type=Path)
    args = parser.parse_args()
    try:
        render(args.wheel, args.wheel_url, args.output_dir, npm=args.npm)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
