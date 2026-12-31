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

# Words people put next to "stock", "price" or "quote" that are not a company:
# "in stock", "chicken stock", "the best stock to buy", "a stock split".
_NOT_A_TICKER = (
    r'(?!(?:a|an|the|this|that|these|those|my|our|your|his|her|its|their|any|some|no|each|every|all|which|what'
    r'|whose|of|in|on|at|to|for|from|by|as|is|are|was|and|or|not|out|with|into|per|how|do|does|can|if|it'
    r'|best|good|better|new|old|top|hot|cheap|high|low|more|most|less|current|latest|average|fair|full|real|live'
    r'|single|common|penny|growth|value|tech|bank|dead|safety|rolling|film|card|paper|seed|food|house|us'
    r'|buy|sell|get|show|me|check|find|give|tell|pick|trade|own|hold|keep|have|has|need|want'
    r'|beef|bone|chicken|fish|ham|lamb|pork|soup|veal|vegetable|turkey|mushroom|shrimp|seafood)\b)'
)
# A bare "price"/"quote" or a word after "stock" says little about finance
# ("price of milk", "stock photo"), so there the ticker must be in capitals.
_CAPITAL_TICKER = r'((?-i:[A-Z]{1,5}))\b'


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
        re.compile(rf'(?:stock|share) price\s+(?:for|of)\s+{_NOT_A_TICKER}([a-z]+)', re.I),
        # Without for/of the next word is the symbol only when none came before:
        # "AAPL stock price now" is not a quote for NOW.
        re.compile(
            r'(?:^\s*|\b(?:the|a|get|show|me|check|find|buy|sell|for|of)\s+)'
            rf'(?:(?:stock|share) price|stock(?!\s+price))\s+(?:(?:for|of)\s+)?{_CAPITAL_TICKER}',
            re.I,
        ),
        re.compile(rf'\b{_NOT_A_TICKER}([a-z]+)\s+(?:stock|share) price\b', re.I),
        re.compile(rf'\b{_NOT_A_TICKER}([a-z]{{1,5}})\s+stock\b', re.I),
        re.compile(rf'\b(?:price|quote)\s+(?:(?:for|of)\s+)?{_CAPITAL_TICKER}', re.I),
        re.compile(r'\$([a-z]{1,5})\b', re.I),  # e.g., $AAPL
        re.compile(rf'\b(?:ticker|symbol)\s*:?\s*{_NOT_A_TICKER}([a-z]{{1,5}})\b', re.I),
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
