"""Widget endpoints are rate-limited and keep blocking calls off the loop (OPS-6).

/api/stocks, /api/weather and /api/discover were anonymous with no rate limit,
and /api/widget/execute had CSRF only. Stock quotes (yahooquery) and
the asteval calculator ran synchronously on the event loop.
See docs/plans/audit-remediation-2026-10-20.md, OPS-6.
"""

from __future__ import annotations

import asyncio
import sys
import time
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from reasoner.api import dependencies, rate_limit_deps
from reasoner.api.auth_deps import require_csrf
from reasoner.api.routes import legacy_widgets, widgets
from reasoner.infrastructure.widgets.discover import DiscoverWidget
from reasoner.infrastructure.widgets.stocks import StockWidget
from reasoner.infrastructure.widgets.weather import WeatherWidget


class _Limiter:
    def __init__(self, allow: int):
        self.left = allow

    async def is_allowed(self, client_id):
        self.left -= 1
        return self.left >= 0, {"limit_minute": 1, "remaining_minute": 0, "retry_after": 60}


@pytest.fixture
def client(monkeypatch):
    app = FastAPI()
    app.include_router(legacy_widgets.router)
    app.include_router(widgets.router)
    app.dependency_overrides[dependencies.get_optional_user] = lambda: None
    app.dependency_overrides[require_csrf] = lambda: True
    monkeypatch.setattr(legacy_widgets, "_run", _fake_run)
    transport = httpx.ASGITransport(app=app)
    return httpx.AsyncClient(transport=transport, base_url="http://t")


_REAL_RUN = legacy_widgets._run


async def _fake_run(name, params):
    return {
        "stocks": lambda: {"symbol": params.get("symbol")},
        "weather": lambda: {
            "location": params.get("location"), "current": {}, "forecast": [], "source": "t"
        },
        "discover": lambda: {"results": []},
    }[name]()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method,path,body",
    [
        ("GET", "/api/stocks?symbol=ACME", None),
        ("GET", "/api/weather?location=Athens", None),
        ("GET", "/api/discover", None),
        ("POST", "/api/widget/execute", {"widget_type": "calculator", "params": {}}),
    ],
)
async def test_a_burst_past_the_limit_gets_429(client, monkeypatch, method, path, body):
    limiter = _Limiter(allow=1)
    monkeypatch.setattr(rate_limit_deps, "_get_rate_limiter_instance", lambda: limiter)
    async with client:
        first = await client.request(method, path, json=body)
        second = await client.request(method, path, json=body)
    assert first.status_code != 429
    assert second.status_code == 429


@pytest.mark.asyncio
async def test_a_slow_stock_fetch_does_not_block_the_loop(client, monkeypatch):
    limiter = _Limiter(allow=10)
    monkeypatch.setattr(rate_limit_deps, "_get_rate_limiter_instance", lambda: limiter)

    def _slow(self, symbol):
        time.sleep(0.6)  # yahooquery doing blocking network I/O
        return {}

    monkeypatch.setattr(legacy_widgets, "_run", _REAL_RUN)
    monkeypatch.setattr(StockWidget, "_fetch_stock_data_sync", _slow)
    gaps: list[float] = []

    async def ticker():
        last = time.monotonic()
        for _ in range(12):
            await asyncio.sleep(0.05)
            now = time.monotonic()
            gaps.append(now - last)
            last = now

    async with client:
        response, _ = await asyncio.gather(client.get("/api/stocks?symbol=ACME"), ticker())

    assert response.json() == {"symbol": "ACME"}
    assert max(gaps) < 0.4, f"the loop stalled for {max(gaps):.2f}s"


@pytest.mark.asyncio
async def test_a_looping_expression_is_refused_not_run():
    from reasoner.infrastructure.widgets.calculator import CalculatorWidget

    start = time.monotonic()
    result = await CalculatorWidget()._execute_impl({"expression": "x = 0\nwhile True: x += 1"})
    assert time.monotonic() - start < 3
    assert result["valid"] is False


@pytest.fixture
def yahoo(monkeypatch):
    class _Ticker:
        def __init__(self, symbol):
            self.symbol = symbol

        @property  # as in yahooquery: calling it raises TypeError
        def price(self):
            known = self.symbol == "AAPL"
            return {self.symbol: {"regularMarketPrice": 201.5} if known else "Quote not found"}

    monkeypatch.setitem(sys.modules, "yahooquery", SimpleNamespace(Ticker=_Ticker))


@pytest.mark.parametrize("symbol", ["AAPL", "aapl"])
async def test_a_stock_quote_is_returned(yahoo, symbol):
    data = await StockWidget()._execute_impl({"symbol": symbol})
    assert (data["symbol"], data["price"]) == ("AAPL", 201.5)


@pytest.mark.parametrize("params,error", [
    ({"symbol": "ZZZZ"}, "No quote for ZZZZ"),
    ({"symbol": None}, "Stock symbol not specified"),
])
async def test_no_quote_is_an_error(yahoo, params, error):
    assert await StockWidget()._execute_impl(params) == {"error": error}


@pytest.mark.parametrize("query,symbol", [
    ("stock price for AAPL", "AAPL"),
    ("AAPL stock price", "AAPL"),
    ("stock price of TSLA", "TSLA"),
    ("share price for MSFT", "MSFT"),
    ("AAPL stock", "AAPL"),
    ("stock AAPL", "AAPL"),
    ("$NVDA", "NVDA"),
    ("AAPL stock price now", "AAPL"),
    ("aapl stock today", "AAPL"),
    ("what is the stock price of AAPL", "AAPL"),
    ("get stock TSLA", "TSLA"),
])
def test_the_stock_symbol_is_read_from_the_query(query, symbol):
    assert StockWidget().extract_params(query)["symbol"] == symbol


# Hunt 2026-12-31: these looked up CHICKEN, IN, SPLIT, BEST and OF.
@pytest.mark.parametrize("query", [
    "how to make chicken stock", "is the new iphone in stock now", "what is a stock split",
    "What is the best stock to buy", "what is the price of milk", "a quote from Einstein", "use a stock photo",
])
async def test_everyday_words_are_not_tickers(query):
    assert not await StockWidget().detect(query)


@pytest.mark.parametrize("query,place", [
    ("weather in Zürich", "Zürich"),
    ("weather in Malmö", "Malmö"),
    ("weather in St. Louis", "St. Louis"),
    ("weather in Αθήνα", "Αθήνα"),
    ("weather forecast for Paris", "Paris"),
    ("forecast for New York", "New York"),
    ("weather London", "London"),
    ("What's the weather like in Athens?", "Athens"),
    ("weather in Paris tomorrow", "Paris"),
    ("How is the weather in New York today?", "New York"),
    ("what's the weather like today", "current location"),
    ("weather in Paris. What should I wear?", "Paris"),
    ("weather in Paris - thanks", "Paris"),
    ("weather in Stratford-upon-Avon", "Stratford-upon-Avon"),
    ("weather in L'Aquila", "L'Aquila"),
])
def test_the_place_is_read_whole(query, place):
    assert WeatherWidget().extract_params(query)["location"] == place


async def test_discover_keeps_the_published_date(monkeypatch):
    async def _search(self, query):
        return [{"title": "t", "url": query, "published_date": "2 days ago"}]

    monkeypatch.setattr(DiscoverWidget, "_search_web", _search)
    data = await DiscoverWidget()._execute_impl({"topic": "tech"})
    assert data["results"][0]["published"] == "2 days ago"
