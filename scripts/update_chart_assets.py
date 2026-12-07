"""Fetch pinned, integrity-checked browser assets; no npm runtime is required."""

from __future__ import annotations

import base64
import hashlib
import io
import tarfile
from pathlib import Path
from urllib.request import urlopen

ASSETS = Path(__file__).resolve().parents[1] / "src/trader_api_mcp/chart_assets"
PACKAGES = [
    (
        "https://registry.npmjs.org/lightweight-charts/-/lightweight-charts-5.2.1.tgz",
        "IVwoK1RLFiLPubaKIjNbtjWLnpPMqiABSrTay6whmNa8L1+19292VtHJ+BWyPUuLCwF0tcQlhEWd1CLB2a1nsQ==",
        {
            "package/dist/lightweight-charts.standalone.production.js": "lightweight-charts.js",
            "package/LICENSE": "LICENSE.lightweight-charts",
        },
    ),
    (
        "https://registry.npmjs.org/lucide-static/-/lucide-static-0.468.0.tgz",
        "JvpWui2umxRyEVMoETfMzb+qKqibV/sdoqJbKmW1JLdkuhXluJKoO6NqCbvCK/vAbUuH5bTEFD4T6uECsrNcnA==",
        {
            "package/icons/refresh-cw.svg": "refresh-cw.svg",
            "package/LICENSE": "LICENSE.lucide",
        },
    ),
]


def main() -> None:
    for url, integrity, members in PACKAGES:
        with urlopen(url, timeout=30) as response:
            payload = response.read(20_000_001)
        if len(payload) > 20_000_000 or hashlib.sha512(payload).digest() != base64.b64decode(
            integrity,
        ):
            raise ValueError("Chart dependency integrity check failed.")
        with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as archive:
            for source, destination in members.items():
                member = archive.getmember(source)
                if not member.isfile() or member.size > 2_000_000:
                    raise ValueError("Unexpected chart dependency member.")
                data = archive.extractfile(member)
                if data is None:
                    raise ValueError("Missing chart dependency asset.")
                (ASSETS / destination).write_bytes(data.read())
                print(destination)
    # npm omits the upstream NOTICE; retain the exact file from the same release tag.
    with urlopen(
        "https://raw.githubusercontent.com/tradingview/lightweight-charts/v5.2.1/NOTICE",
        timeout=30,
    ) as response:
        notice = response.read(10_001)
    if hashlib.sha256(notice).hexdigest() != (
        "f76c6afab94884448f0426e30d6e9d555ca7247894cd3484e477d2f87513036e"
    ):
        raise ValueError("Chart NOTICE integrity check failed.")
    (ASSETS / "NOTICE.lightweight-charts").write_bytes(notice)


if __name__ == "__main__":
    main()
