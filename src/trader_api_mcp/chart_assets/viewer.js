"use strict";

const $ = (id) => document.getElementById(id);
const form = $("selection");
const initial = new URLSearchParams(location.search);
let chart;
let series;
let lastCandle;
let loadVersion = 0;
const date = (seconds) => new Date(seconds * 1000).toISOString().replace("T", " ").slice(0, 19);

function showOhlc(candle) {
  ["open", "high", "low", "close"].forEach((field) => {
    $(field[0]).textContent = candle ? String(candle[field]) : "--";
  });
  $("candle-time").textContent = candle ? `${date(candle.time)} UTC` : "--";
}

async function json(path) {
  const response = await fetch(path, { headers: { "X-Chart-Viewer": "1" }, cache: "no-store" });
  if (!response.ok) throw new Error("Chart request unavailable. Check the selection or reconnect the MCP host.");
  return response.json();
}

function unavailable(message) {
  if (series) series.setData([]);
  lastCandle = undefined;
  showOhlc();
  $("empty").hidden = false;
  $("empty").textContent = message;
  $("quality").textContent = "Unavailable";
  $("quality").dataset.status = "UNAVAILABLE";
  $("bar-count").textContent = "";
  $("range").textContent = "--";
  $("checked").textContent = "--";
}

async function load() {
  const version = ++loadVersion;
  const query = new URLSearchParams(new FormData(form));
  $("refresh").disabled = true;
  unavailable("Loading candles...");
  $("quality").textContent = "Loading";
  $("warning").hidden = true;
  $("series-title").textContent = `${$("contract").value.toUpperCase()} / ${$("period").selectedOptions[0].textContent}`;
  document.title = `${$("series-title").textContent} | mFT Candles`;
  try {
    const data = await json(`/api/chart?${query}`);
    if (version !== loadVersion) return;
    history.replaceState(null, "", `/?${query}`);
    const warnings = [...data.warnings];
    if (data.status !== "AVAILABLE" || !data.candles.length) {
      unavailable(warnings.join(" ") || "No validated completed candles available.");
      return;
    }
    series.setData(data.candles);
    const precision = Math.min(10, Math.max(2, ...data.candles.flatMap((candle) =>
      [candle.open, candle.high, candle.low, candle.close].map((value) => {
        const parts = String(value).split(".");
        return parts[1] ? parts[1].length : 0;
      }))));
    series.applyOptions({ priceFormat: { type: "price", precision, minMove: 10 ** -precision } });
    chart.timeScale().fitContent();
    lastCandle = data.candles[data.candles.length - 1];
    showOhlc(lastCandle);
    $("empty").hidden = true;
    $("quality").textContent = `${data.freshness.status} at check`;
    $("quality").dataset.status = data.freshness.status;
    $("range").textContent = `${date(data.candles[0].time)} - ${date(lastCandle.time)} UTC`;
    $("checked").textContent = data.freshness.checked_at_ms
      ? `Checked ${date(data.freshness.checked_at_ms / 1000)} UTC` : "Check time unreported";
    $("bar-count").textContent = `/ ${data.candles.length} of ${data.request.count} candles`;
    if (data.irregular_intervals) warnings.push(`Interval breaks: ${data.irregular_intervals}.`);
    $("warning").textContent = warnings.join(" ");
    $("warning").hidden = !warnings.length;
  } catch (error) {
    if (version === loadVersion) unavailable(error.message);
  } finally {
    if (version === loadVersion) $("refresh").disabled = false;
  }
}

async function start() {
  try {
    if (!window.LightweightCharts) throw new Error("Chart renderer unavailable. Reinstall the MCP package.");
    const periods = await json("/api/periods");
    periods.forEach(({ value, label }) => $("period").add(new Option(label, value)));
    $("contract").value = initial.get("contract") || "";
    $("period").value = initial.get("period_type") || "1";
    $("count").value = initial.get("count") || "200";
    chart = LightweightCharts.createChart($("chart"), {
      autoSize: true,
      layout: { background: { color: "#ffffff" }, textColor: "#52616b", fontFamily: "system-ui", fontSize: 11 },
      grid: { vertLines: { color: "#f0f3f5" }, horzLines: { color: "#eef1f3" } },
      rightPriceScale: { borderColor: "#dce2e6", minimumWidth: 64 },
      timeScale: {
        borderColor: "#dce2e6", timeVisible: true, secondsVisible: false,
        lockVisibleTimeRangeOnResize: true,
      },
      localization: { timeFormatter: (time) => `${date(time)} UTC` },
    });
    series = chart.addSeries(LightweightCharts.CandlestickSeries, {
      upColor: "#16816a", downColor: "#d14d5c", borderVisible: false,
      wickUpColor: "#16816a", wickDownColor: "#d14d5c",
    });
    chart.subscribeCrosshairMove((event) => showOhlc(event.seriesData.get(series) || lastCandle));
    form.addEventListener("submit", (event) => { event.preventDefault(); load(); });
    $("period").addEventListener("change", () => { if (form.reportValidity()) load(); });
    if (form.reportValidity()) await load();
    else unavailable("Select an exact API contract code.");
  } catch (error) {
    unavailable(error.message);
    $("refresh").disabled = true;
  }
}

start();
