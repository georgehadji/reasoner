import { NextRequest, NextResponse } from 'next/server';
import {
  getApiBaseUrl,
  validateUpstreamUrl,
  sanitizeRequestHeaders,
  sanitizeResponseHeaders,
  readJsonBody,
  requireCsrfToken,
  rateLimit,
  ValidationError,
  upstreamFetch,
} from '@/lib/security-server';
import { API } from '@/lib/config';

export async function POST(req: NextRequest) {
  try {
    const limit = rateLimit(req, 'generate-image');
    if (!limit.allowed) {
      return new NextResponse('Too Many Requests', {
        status: 429,
        headers: { 'Retry-After': String(limit.retryAfter) },
      });
    }

    await requireCsrfToken(req);
    const apiBase = validateUpstreamUrl(getApiBaseUrl());
    const body = await readJsonBody(req);

    const headers = new Headers(sanitizeRequestHeaders(req.headers));
    headers.set('Content-Type', 'application/json');
    // 120s covers the 90s backend budget plus network overhead.
    const upstream = await upstreamFetch(req, `${apiBase}${API.GENERATE_IMAGE}`, {
      method: 'POST',
      headers,
      body: JSON.stringify(body),
    }, 120_000);

    return new Response(upstream.body, {
      status: upstream.status,
      headers: sanitizeResponseHeaders(upstream),
    });
  } catch (err) {
    // The client went away: nobody reads this response, so skip the error log.
    if (req.signal.aborted) return new Response(null, { status: 499 });
    if (err instanceof ValidationError) {
      return NextResponse.json({ error: err.message }, { status: 400 });
    }
    const isTimeout = (err as { name?: string } | null)?.name === 'TimeoutError';
    if (isTimeout) {
      return NextResponse.json(
        { error: 'Image generation timed out. Try a simpler prompt or fewer images.' },
        { status: 504 }
      );
    }
    console.error('Generate image proxy error:', err);
    return NextResponse.json({ error: 'Internal Server Error' }, { status: 500 });
  }
}
