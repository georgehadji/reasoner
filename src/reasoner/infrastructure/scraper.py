"""
Reasoner - Web Scraper Module
Provides deep reading capabilities to fetch full page content and convert to markdown.
"""

from __future__ import annotations

import asyncio
import logging
import re
import threading
from typing import Any

import httpx

from reasoner.core.constants_limits import SCRAPE_MAX_BYTES
from reasoner.infrastructure.safe_fetch import safe_get
from reasoner.security.url_validator import UnsafeURLError

logger = logging.getLogger(__name__)

# Shared HTTP connection pool for all scrape operations.
# Lazily initialized on first use — avoids per-call client creation overhead.
_shared_scraper_client: httpx.AsyncClient | None = None
_scraper_client_lock: threading.Lock | None = None


def _get_scraper_client() -> httpx.AsyncClient:
    """
    Return the shared scraper HTTP client, creating it on first call.
    Thread-safe via double-checked locking.
    """
    global _shared_scraper_client, _scraper_client_lock
    if _shared_scraper_client is None:
        if _scraper_client_lock is None:
            _scraper_client_lock = threading.Lock()
        with _scraper_client_lock:
            if _shared_scraper_client is None:
                from reasoner.core.constants import TIMEOUTS

                _shared_scraper_client = httpx.AsyncClient(
                    limits=httpx.Limits(
                        max_keepalive_connections=10,
                        max_connections=100,
                        keepalive_expiry=60.0,
                    ),
                    timeout=TIMEOUTS.SCRAPER,
                    # safe_get follows redirects itself, re-checking each hop.
                    follow_redirects=False,
                )
    return _shared_scraper_client


async def close_scraper_client() -> None:
    """
    Close the shared scraper HTTP connection pool.
    Should be called during application shutdown to prevent resource leaks.
    Safe to call multiple times.
    """
    global _shared_scraper_client
    if _shared_scraper_client is not None:
        try:
            await _shared_scraper_client.aclose()
            logger.info("Shared scraper HTTP client closed successfully")
        except Exception as e:
            logger.error(f"Error closing shared scraper HTTP client: {e}")
        finally:
            _shared_scraper_client = None

# Simple HTML to Markdown conversion (lightweight alternative to turndown)
HTML_TAGS_TO_MARKDOWN = {
    '<h1>': '# ',
    '</h1>': '\n',
    '<h2>': '## ',
    '</h2>': '\n',
    '<h3>': '### ',
    '</h3>': '\n',
    '<h4>': '#### ',
    '</h4>': '\n',
    '<h5>': '##### ',
    '</h5>': '\n',
    '<h6>': '###### ',
    '</h6>': '\n',
    '<p>': '',
    '</p>': '\n\n',
    '<br>': '\n',
    '<br/>': '\n',
    '<br />': '\n',
    '<strong>': '**',
    '</strong>': '**',
    '<b>': '**',
    '</b>': '**',
    '<em>': '*',
    '</em>': '*',
    '<i>': '*',
    '</i>': '*',
    '<code>': '`',
    '</code>': '`',
    '<pre>': '```\n',
    '</pre>': '\n```\n',
    '<blockquote>': '> ',
    '</blockquote>': '\n',
    '<li>': '- ',
    '</li>': '\n',
    '<ul>': '',
    '</ul>': '\n',
    '<ol>': '',
    '</ol>': '\n',
}

# The page is attacker-controlled, up to SCRAPE_MAX_BYTES, and this runs on the
# event loop. A lazy `<!--.*?-->` rescans to the end of the page from every
# unclosed opener, so a page of bare "<!--" took seconds per 80 KB and stalled the
# worker. Every pass below scans the page once: openers and closers are literal
# searches, and no pattern can run past the next `<` it does not own.
_SPANS = [
    (re.compile(r"<script", re.IGNORECASE), re.compile(r"</script>", re.IGNORECASE)),
    (re.compile(r"<style", re.IGNORECASE), re.compile(r"</style>", re.IGNORECASE)),
    (re.compile(r"<!--"), re.compile(r"-->")),
]
# Links need their own pass. As plain replacements, `">` (the end of any
# attribute) was a table key: it ate the closing `>` of tags like `<div class="x">`,
# and the tag-stripper below then deleted everything up to the next real `>`.
_A_OPEN = re.compile(r"<a\s", re.IGNORECASE)
_A_CLOSE = re.compile(r"</a>", re.IGNORECASE)
_HREF = re.compile(r'href="([^"]*)"', re.IGNORECASE)
_TITLE_RE = re.compile(r"<title[^<>]*>([^<]+)</title>", re.IGNORECASE)
_META_TAG_RE = re.compile(r"<meta\b[^<>]*>", re.IGNORECASE)
_META_DESCRIPTION = re.compile(r'name=["\']description["\']', re.IGNORECASE)
_META_CONTENT = re.compile(r'content=["\']([^"\']+)["\']', re.IGNORECASE)


def _drop_spans(html: str, start: re.Pattern[str], end: re.Pattern[str]) -> str:
    """Remove each start..end span. An unclosed start is left as it was: no later span can close."""
    out, pos = [], 0
    while (m := start.search(html, pos)) is not None:
        close = end.search(html, m.end())
        if close is None:
            break
        out.append(html[pos:m.start()])
        pos = close.end()
    out.append(html[pos:])
    return "".join(out)


def _links_to_markdown(html: str) -> str:
    """Rewrite `<a href="u">text</a>` as `[text](u)`, scanning the page once."""
    out, pos = [], 0
    while (m := _A_OPEN.search(html, pos)) is not None:
        tag_end = html.find(">", m.end())
        if tag_end == -1:
            break
        href = _HREF.search(html, m.end(), tag_end)
        if href is None:
            out.append(html[pos:tag_end + 1])
            pos = tag_end + 1
            continue
        close = _A_CLOSE.search(html, tag_end + 1)
        if close is None:
            break
        out.append(html[pos:m.start()])
        out.append(f"[{html[tag_end + 1:close.start()]}]({href.group(1)})")
        pos = close.end()
    out.append(html[pos:])
    return "".join(out)


def _page_title(html: str) -> str:
    title_match = _TITLE_RE.search(html)
    if title_match:
        return title_match.group(1).strip()
    # Meta description as fallback
    for tag in _META_TAG_RE.finditer(html):
        if _META_DESCRIPTION.search(tag.group(0)):
            content = _META_CONTENT.search(tag.group(0))
            if content:
                return content.group(1).strip()
    return ""


def _simple_html_to_markdown(html: str) -> str:
    """Simple HTML to Markdown conversion, linear in the size of the page."""
    # Remove script and style tags with their content, then comments
    for start, end in _SPANS:
        html = _drop_spans(html, start, end)

    html = _links_to_markdown(html)

    # Basic tag replacements
    for tag, md in HTML_TAGS_TO_MARKDOWN.items():
        html = html.replace(tag, md)

    # Remove remaining HTML tags. Past the last `>` no tag can close, so the
    # tail is kept as is instead of being rescanned from each `<` in it.
    last = html.rfind(">") + 1
    html = re.sub(r"<[^>]+>", "", html[:last]) + html[last:]

    # Decode HTML entities
    html = html.replace('&nbsp;', ' ')
    html = html.replace('&amp;', '&')
    html = html.replace('&lt;', '<')
    html = html.replace('&gt;', '>')
    html = html.replace('&quot;', '"')
    html = html.replace('&#39;', "'")
    html = html.replace('&apos;', "'")

    # Clean up whitespace
    html = re.sub(r'\n{3,}', '\n\n', html)
    html = html.strip()

    return html


async def scrape_url(url: str, max_length: int = 10000) -> dict[str, Any]:
    """
    Fetch a URL and convert its content to markdown.
    
    Args:
        url: The URL to scrape
        max_length: Maximum length of the extracted content
        
    Returns:
        Dictionary with title, url, content (markdown), and success status
    """
    try:
        from reasoner.core.settings import settings
        client = _get_scraper_client()
        headers = {
            'User-Agent': settings.SCRAPE_USER_AGENT,
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            'Accept-Language': 'en-US,en;q=0.5',
        }

        response, body = await safe_get(client, url, headers=headers, max_bytes=SCRAPE_MAX_BYTES)
        html = body.decode(response.encoding or "utf-8", errors="replace")

        title = _page_title(html)

        # Convert to markdown
        markdown_content = _simple_html_to_markdown(html)

        # Truncate if too long
        if len(markdown_content) > max_length:
            markdown_content = markdown_content[:max_length] + "\n\n... (truncated)"

        return {
            "url": url,
            "title": title,
            "content": markdown_content,
            "success": True,
        }

    except UnsafeURLError as e:
        logger.warning("Blocked unsafe scrape URL %s: %s", url, e)
        return {"url": url, "title": "", "content": "", "success": False, "error": "URL blocked for security"}
    except httpx.TimeoutException:
        logger.error(f"Timeout scraping {url}")
        return {"url": url, "title": "", "content": "", "success": False, "error": "Timeout"}
    except httpx.HTTPStatusError as e:
        logger.error(f"HTTP error scraping {url}: {e}")
        return {"url": url, "title": "", "content": "", "success": False, "error": f"HTTP {e.response.status_code}"}
    except Exception as e:
        logger.error(f"Error scraping {url}: {e}")
        return {"url": url, "title": "", "content": "", "success": False, "error": str(e)}


async def scrape_urls(urls: list[str], max_length: int = 10000) -> list[dict[str, Any]]:
    """
    Scrape multiple URLs concurrently.
    
    Args:
        urls: List of URLs to scrape
        max_length: Maximum length of each extracted content
        
    Returns:
        List of result dictionaries
    """
    tasks = [scrape_url(url, max_length) for url in urls]
    results = await asyncio.gather(*tasks, return_exceptions=True)

    # Handle any exceptions that weren't caught
    processed_results = []
    for i, result in enumerate(results):
        if isinstance(result, Exception):
            processed_results.append({
                "url": urls[i],
                "title": "",
                "content": "",
                "success": False,
                "error": str(result),
            })
        else:
            processed_results.append(result)

    return processed_results
