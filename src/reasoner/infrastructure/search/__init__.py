"""Search adapters, and the HTTP client they send each request with."""

from __future__ import annotations

import functools

import httpx

# Loading the CA store takes most of the time to build a client and blocks the
# event loop (about 130 ms, measured on Windows), so one context serves them all.
_ssl_context = functools.cache(httpx.create_ssl_context)


def request_client(timeout: float) -> httpx.AsyncClient:
    """A client for one request; use it as ``async with``.

    Flows build an adapter per phase and never close it, so a client kept on the
    adapter left its connections open until garbage collection.
    """
    return httpx.AsyncClient(timeout=timeout, verify=_ssl_context())
