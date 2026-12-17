"""MCP server for Reasoner.

Another driving adapter, same as the HTTP layer: it translates MCP tool
calls into the same application-layer calls api/routes/agent.py makes, so a
run started from Claude Desktop is billed, cached, and owned exactly like one
started from curl. Nothing in this package may contain reasoning, routing,
pricing, or aggregation logic -- that all stays in application/services/,
shared with the HTTP adapter.

Requires the optional ``mcp`` extra (``pip install reasoner[mcp]``). Import
this package only where that dependency is expected: mcp_server.py, and the
optional HTTP-transport mount in api/__init__.py behind ENABLE_MCP_HTTP.
"""

from __future__ import annotations


def build_mcp_server(*, stdio: bool = False):
    """Construct the MCPServer (mcp 2) with every tool registered.

    Raises ImportError with a clear message if the ``mcp`` extra is not
    installed, rather than a bare traceback from a nested import.

    ``stdio=True`` only from mcp_server.py: such a server authenticates a call
    with no Authorization header as REASONER_API_KEY from its environment. The
    hosted /mcp mount keeps the default and refuses such a call.
    """
    try:
        from mcp.server.mcpserver import MCPServer
    except ImportError as exc:
        raise ImportError(
            "The MCP server requires the 'mcp' package. Install it with "
            "`pip install reasoner[mcp]` (or `pip install 'mcp>=2.3,<3'`)."
        ) from exc

    from reasoner.api.mcp.tools import register_tools

    server = MCPServer(
        name="reasoner",
        instructions=(
            "Delegate judgement calls -- decisions with more than one defensible "
            "answer -- to a multi-model reasoning pipeline. Generators from "
            "different labs propose competing answers, an independent critic "
            "scores them, survivors are stress-tested, and the synthesis labels "
            "every claim VERIFIED, HYPOTHESIS, or UNKNOWN. Do not use it for "
            "lookups, syntax questions, or summarisation -- reasoner_gate will "
            "say so if you are unsure. Runs cost real money and take 20-90s."
        ),
    )
    # Read by context._serves_stdio on every call.
    server.reasoner_stdio = stdio
    register_tools(server)
    return server


def serve_http_transport(app):
    """Serve the Streamable-HTTP transport at ``/mcp`` on ``app`` (ENABLE_MCP_HTTP).

    Its routes are added, not mounted: the transport app serves at /mcp itself,
    so ``app.mount("/mcp", ...)`` put the endpoint at /mcp/mcp. A mounted app's
    lifespan never runs either, and that lifespan starts the session manager, so
    every call was a 500: the app is kept on ``app.state.mcp_http_app`` and the
    api lifespan enters it. The SDK's DNS-rebinding guard pins Host to localhost
    unless told otherwise, which refused every hosted call; callers authenticate
    with the bearer header, as on the REST API.
    """
    from mcp.server.transport_security import TransportSecuritySettings

    mcp_app = build_mcp_server().streamable_http_app(
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    app.router.routes.extend(mcp_app.routes)
    app.state.mcp_http_app = mcp_app
    return mcp_app


__all__ = ["build_mcp_server", "serve_http_transport"]
