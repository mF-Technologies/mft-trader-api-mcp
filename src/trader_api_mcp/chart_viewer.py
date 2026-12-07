from __future__ import annotations

import asyncio
import contextlib
import socket
from collections.abc import Awaitable, Callable, Iterator
from importlib.resources import files
from urllib.parse import urlencode

import uvicorn
from pydantic import ValidationError
from requests.exceptions import RequestException
from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from trader_api_examples.api import ApiError

from .charts import PERIOD_LABELS, CandleChart, ChartRequest, ChartView, chart_data
from .models import HistoricalBars

HistoryReader = Callable[[str, int, int], Awaitable[HistoricalBars]]
ASSETS = {
    "index.html": "text/html",
    "viewer.css": "text/css",
    "viewer.js": "text/javascript",
    "lightweight-charts.js": "text/javascript",
    "LICENSE.lightweight-charts": "text/plain",
    "NOTICE.lightweight-charts": "text/plain",
    "refresh-cw.svg": "image/svg+xml",
    "LICENSE.lucide": "text/plain",
}


class _ViewerServer(uvicorn.Server):
    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        # The stdio host owns signals and the adapter lifespan.
        yield


class ChartViewer:
    """A lazy, read-only loopback surface owned by the MCP process."""

    def __init__(self, history_reader: HistoryReader) -> None:
        self._read = history_reader
        self._server: _ViewerServer | None = None
        self._task: asyncio.Task[None] | None = None
        self._socket: socket.socket | None = None
        self._start_lock = asyncio.Lock()
        self._read_lock = asyncio.Lock()
        self._initial: dict[ChartRequestKey, CandleChart] = {}
        self.base_url = ""

    async def load(self, request: ChartRequest) -> CandleChart:
        try:
            async with asyncio.timeout(35), self._read_lock:
                history = await self._read(request.contract, request.period_type, request.count)
            return chart_data(request, history)
        except (ApiError, RequestException, TimeoutError, ValueError, OSError):
            return CandleChart(
                request=request,
                warnings=["History unavailable. Check the account's chart mapping and connection."],
            )

    async def open(self, request: ChartRequest) -> ChartView:
        data = await self.load(request)
        await self.start()
        # Bounded one-use snapshots avoid a second history fetch on initial navigation.
        if len(self._initial) >= 16:
            self._initial.pop(next(iter(self._initial)))
        self._initial[_key(request)] = data
        return ChartView(
            url=f"{self.base_url}/?{urlencode(request.model_dump())}", request=request,
            status=data.status, bar_count=len(data.candles) if data.status == "AVAILABLE" else 0,
            freshness=data.freshness, warnings=data.warnings,
        )

    async def start(self) -> None:
        async with self._start_lock:
            if self._task is not None and not self._task.done():
                return
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.bind(("127.0.0.1", 0))
            sock.setblocking(False)
            self._socket = sock
            self.base_url = f"http://127.0.0.1:{sock.getsockname()[1]}"
            self._server = _ViewerServer(uvicorn.Config(
                self.app(), log_config=None, log_level="critical", access_log=False,
                lifespan="off", timeout_keep_alive=2,
            ))
            self._task = asyncio.create_task(self._server.serve(sockets=[sock]))
            try:
                async with asyncio.timeout(5):
                    while not self._server.started:
                        if self._task.done():
                            await self._task
                            raise RuntimeError("Local chart viewer did not start.")
                        await asyncio.sleep(0.01)
            except BaseException:
                await self.close()
                raise

    async def close(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._task is not None:
            try:
                await asyncio.wait_for(asyncio.shield(self._task), timeout=5)
            except TimeoutError:
                self._task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._task
        if self._socket is not None:
            self._socket.close()
        self._initial.clear()
        self._task = None
        self._server = None
        self._socket = None

    def app(self) -> Starlette:
        app = Starlette(routes=[
            Route("/", self._asset),
            Route("/assets/{name}", self._asset),
            Route("/api/chart", self._chart),
            Route("/api/periods", self._periods),
        ])

        async def local_only(
            request: Request, call_next: Callable[[Request], Awaitable[Response]],
        ) -> Response:
            host = self.base_url.removeprefix("http://")
            # A host's external link must be able to open the top-level page.
            navigation = (
                request.url.path == "/" and request.method == "GET"
                and request.headers.get("sec-fetch-mode") == "navigate"
                and request.headers.get("sec-fetch-dest") == "document"
            )
            if (request.headers.get("host") != host
                    or (not navigation and (
                        request.headers.get("origin") not in {None, self.base_url}
                        or request.headers.get("sec-fetch-site") in {"cross-site", "same-site"}
                    ))):
                return Response(status_code=403)
            response: Response = await call_next(request)
            response.headers.update({
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "X-Content-Type-Options": "nosniff",
                "X-Frame-Options": "DENY",
                "Content-Security-Policy": (
                    "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                    "connect-src 'self'; img-src 'self' data:; font-src 'self'; "
                    "frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
                ),
            })
            return response

        app.add_middleware(BaseHTTPMiddleware, dispatch=local_only)
        return app

    async def _asset(self, request: Request) -> Response:
        name = request.path_params.get("name", "index.html")
        if name not in ASSETS:
            return Response(status_code=404)
        content = files("trader_api_mcp").joinpath("chart_assets", name).read_bytes()
        return Response(content, media_type=ASSETS[name])

    async def _periods(self, request: Request) -> Response:
        if request.headers.get("x-chart-viewer") != "1":
            return Response(status_code=403)
        return JSONResponse([
            {"value": key, "label": value} for key, value in PERIOD_LABELS.items()
        ])

    async def _chart(self, request: Request) -> Response:
        if request.headers.get("x-chart-viewer") != "1":
            return Response(status_code=403)
        try:
            query = request.query_params
            if (set(query) != {"contract", "period_type", "count"}
                    or len(query.multi_items()) != 3 or len(str(query)) > 160):
                return JSONResponse({"error": "Invalid chart selection."}, status_code=400)
            selection = ChartRequest(
                contract=query["contract"], period_type=int(query["period_type"]),
                count=int(query["count"]),
            )
        except (ValidationError, ValueError):
            return JSONResponse(
                {"error": "Invalid contract, period or candle count."}, status_code=400,
            )
        data = self._initial.pop(_key(selection), None)
        if data is None:
            data = await self.load(selection)
        return JSONResponse(data.model_dump(mode="json"))


ChartRequestKey = tuple[str, int, int]


def _key(request: ChartRequest) -> ChartRequestKey:
    return request.contract, request.period_type, request.count
