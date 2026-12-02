import { NextRequest, NextResponse } from 'next/server';
import {
  getApiBaseUrl,
  validateUpstreamUrl,
  neuroKeyHeader,
  rateLimit,
  sanitizeRequestHeaders,
  sanitizeResponseHeaders,
  upstreamFetch,
} from '@/lib/security-server';
import { API } from '@/lib/config';

export async function GET(request: NextRequest) {
  try {
    const limit = rateLimit(request, 'neuro-sessions');
    if (!limit.allowed) {
      return new NextResponse('Too Many Requests', {
        status: 429,
        headers: { 'Retry-After': String(limit.retryAfter) },
      });
    }
    const { searchParams } = new URL(request.url);
    const apiBase = validateUpstreamUrl(getApiBaseUrl());
    const upstream = new URL(`${apiBase}${API.NEURO_SESSIONS}`);
    searchParams.forEach((value, key) => {
      upstream.searchParams.set(key, value);
    });

    const resp = await upstreamFetch(request, upstream.toString(), {
      // No cookie forwarding. sanitizeRequestHeaders' allowlist deliberately
      // omits `cookie`, and these two routes were the only ones bypassing it.
      // The Neuro backend authenticates on X-Neuro-Key alone (neuro/server.py
      // require_neuro_key, which reads request.headers) and touches no cookie
      // anywhere, so the browser's session and CSRF cookies were being handed
      // to a component that never reads them.
      // Authorization is forwarded (sanitizeRequestHeaders' allowlist, as in
      // neuro/recall): without it the backend saw every caller as anonymous,
      // so a signed-in user's session list came back empty.
      headers: { ...sanitizeRequestHeaders(request.headers), ...neuroKeyHeader() },
    });

    // Every other proxy route returns sanitizeResponseHeaders(resp). These two
    // returned `resp.headers` raw, which forwarded hop-by-hop headers the proxy
    // must terminate (transfer-encoding, connection) and, worse, omitted the
    // `Cache-Control: no-store, private` that helper sets. A session list is
    // per-user data; without no-store an intermediary may cache one user's
    // sessions and serve them to the next.
    return new Response(resp.body, {
      status: resp.status,
      headers: sanitizeResponseHeaders(resp),
    });
  } catch (err) {
    console.error('Neuro sessions proxy error:', err instanceof Error ? err.message : err);
    return NextResponse.json(
      { error: 'Proxy error', entries: [], total: 0 },
      { status: 502 }
    );
  }
}
