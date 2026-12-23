"""
Stock Widget

Provides real-time stock prices using Yahoo Finance.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from reasoner.infrastructure.widgets.protocol import BaseWidget, WidgetType

logger = logging.getLogger(__name__)


class StockWidget(BaseWidget):
    """
    Stock price widget using Yahoo Finance.
    
    Features:
    - Real-time stock prices
    - Price change and percentage
    - Market cap, volume
    - Day range
    """

    name = "stocks"
    widget_type = WidgetType.STOCKS
    description = "Real-time stock prices from Yahoo Finance"

    trigger_patterns = [
        re.compile(r'(?:stock|share) price\s+(?:for|of)\s+([a-z]+)', re.I),
        # Without for/of the next word is the symbol only when none came before:
        # "AAPL stock price now" is not a quote for NOW.
        re.compile(
            r'(?:^\s*|\b(?:the|a|get|show|me|check|find|buy|sell|for|of)\s+)'
            r'(?:(?:stock|share) price|stock(?!\s+price))\s+(?:(?:for|of)\s+)?([a-z]+)', re.I
        ),
        re.compile(r'([a-z]+)\s+(?:stock|stock price|share price)', re.I),
        re.compile(r'(?:price|quote)\s+(?:for\s+)?([a-z]{1,5})\b', re.I),
        re.compile(r'\$([a-z]{1,5})\b', re.I),  # e.g., $AAPL
        re.compile(r'(?:ticker|symbol)\s*:?\s*([a-z]{1,5})\b', re.I),
    ]

    def _extract_from_match(
        self,
        match: re.Match,
        query: str,
    ) -> dict[str, Any]:
        """Extract stock symbol from match."""
        symbol = None

        # Check for $ prefix (e.g., $AAPL)
        dollar_match = re.search(r'\$([a-z]{1,5})\b', query, re.I)
        if dollar_match:
            symbol = dollar_match.group(1)
        else:
            # Get from capture group
            if match.lastindex and match.lastindex >= 1:
                symbol = match.group(1)

        if symbol:
            return {'symbol': symbol.upper().strip()}

        return {'symbol': ''}

    async def _execute_impl(self, params: dict[str, Any]) -> dict[str, Any]:
        """Fetch stock data from Yahoo Finance."""
        symbol = (params.get('symbol') or '').upper()

        if not symbol:
            return {'error': 'Stock symbol not specified'}

        data = await self._fetch_stock_data(symbol)

        if 'error' in data:
            return data

        return {
            'symbol': symbol,
            **data,
        }

    async def _fetch_stock_data(self, symbol: str) -> dict[str, Any]:
        """Fetch stock data from Yahoo Finance, off the event loop."""
        return await asyncio.to_thread(self._fetch_stock_data_sync, symbol)

    def _fetch_stock_data_sync(self, symbol: str) -> dict[str, Any]:
        # yahooquery does blocking network I/O.
        try:
            from yahooquery import Ticker
        except ImportError:
            return {'error': 'Stock data unavailable (install yahooquery)'}
        try:
            price = Ticker(symbol).price  # a property, not a method
        except Exception:
            logger.warning("yahooquery lookup failed for %s", symbol, exc_info=True)
            return {'error': 'Stock data unavailable'}
        quote = price.get(symbol) if isinstance(price, dict) else None
        if not isinstance(quote, dict):
            # yahooquery reports an unknown symbol as a string, not an exception.
            return {'error': f'No quote for {symbol}'}
        return self._parse_yahoo_data(quote)

    def _parse_yahoo_data(self, quote: dict[str, Any]) -> dict[str, Any]:
        """Parse yahooquery data."""
        return {
            'price': quote.get('regularMarketPrice', 0),
            'change': quote.get('regularMarketChange', 0),
            'change_percent': quote.get('regularMarketChangePercent', 0),
            'currency': quote.get('currency', 'USD'),
            'market_cap': quote.get('marketCap'),
            'volume': quote.get('regularMarketVolume'),
            'previous_close': quote.get('regularMarketPreviousClose'),
            'open': quote.get('regularMarketOpen'),
            'day_high': quote.get('regularMarketDayHigh'),
            'day_low': quote.get('regularMarketDayLow'),
            'fifty_two_week_high': quote.get('fiftyTwoWeekHigh'),
            'fifty_two_week_low': quote.get('fiftyTwoWeekLow'),
            'source': 'Yahoo Finance',
        }
