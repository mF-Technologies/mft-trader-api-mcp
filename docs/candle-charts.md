# Candle charts

Ask your local AI host:

> Show a USDJPY M5 candle chart with 200 completed candles. Do not trade.

Use the exact API contract code available to your account. The host calls
`open_candle_chart` and returns a local browser link. Open it on the computer
running the MCP adapter. Change **Contract**, **Period** or **Candles** and select
**Refresh**; changing Period also loads that selection. Scroll and zoom directly
on the chart. Values and timestamps are displayed in UTC.

This is an adapter-owned historical viewer, not the mF terminal chart. It does
not submit trades, change broker candles or stream executable quotes. A stale
snapshot remains labelled; interval breaks and short responses are shown without
fabricating candles. Invalid, unverified or unavailable completed history is not
plotted. Calendar-month charts are unavailable until completion can be verified.

The viewer listens only on `127.0.0.1` and ends with the MCP process. Old links
stop working after that process restarts. A server running on another computer
does not deliver a chart to your computer through its localhost link. Embedded
display and other AI hosts require separate actual-surface acceptance; creating
a link alone does not certify that the host showed the chart.

## Maintainers

The adapter reuses its existing ChartServer completed-history reader. No account
settings, credentials, terminal endpoints or execution tools are exposed by the
HTTP viewer. Reads require its same-origin request header, exact loopback Host,
and compatible Origin/fetch metadata. It is not a multi-user or remote service.
Opening is explicit; ordinary account and quote reads do not start a listener.

The renderer is the standalone production build of TradingView Lightweight
Charts 5.2.1 (Apache-2.0). The refresh icon is Lucide 0.468.0 (ISC). Pinned assets,
licenses and the upstream NOTICE ship inside the Python package, so viewing
does not download scripts from a CDN or require Node/npm. The visible attribution
links to TradingView. See [upstream documentation](https://tradingview.github.io/lightweight-charts/docs)
and the [release tag](https://github.com/tradingview/lightweight-charts/tree/v5.2.1).

`python scripts/update_chart_assets.py` reproduces the vendored subset from
integrity-pinned npm archives and the versioned upstream NOTICE. Review versions,
archive digests, NOTICE and browser behavior together when upgrading. The existing
sdist/wheel build includes these assets; verify their presence and installed use.

Synthetic HTTP tests cover the viewer boundary, not live ChartServer availability
or native AI selection. Verify actual browser desktop/mobile canvas rendering,
symbol/period changes and unavailable-data states separately. No financial
mutation is needed for chart acceptance.
