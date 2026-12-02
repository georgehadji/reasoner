import { afterEach, describe, expect, it, vi } from 'vitest';

vi.mock('@/lib/security-server', () => ({
  getApiBaseUrl: () => 'http://backend:8000',
  validateUpstreamUrl: (url: string) => url,
  proxyTopologyUndeclared: () => false,
  upstreamFetch: (_req: unknown, url: string, init: RequestInit) => fetch(url, init),
}));

import { NextRequest } from 'next/server';

import { GET } from './route';

const req = () => new NextRequest('http://localhost/api/health');

afterEach(() => vi.unstubAllGlobals());

describe('GET /api/health', () => {
  it('asks the backend health endpoint, not its root', async () => {
    const fetchMock = vi.fn(async () => new Response('{"status":"healthy","checks":{}}', { status: 200 }));
    vi.stubGlobal('fetch', fetchMock);

    const resp = await GET(req());

    expect(fetchMock).toHaveBeenCalledWith('http://backend:8000/api/health', expect.any(Object));
    expect(await resp.json()).toEqual({ status: 'healthy', checks: {} });
  });

  it('answers 503 unhealthy when the backend cannot be reached', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => { throw new Error('ECONNREFUSED'); }));

    const resp = await GET(req());

    expect(resp.status).toBe(503);
    expect(await resp.json()).toEqual({ status: 'unhealthy', error: 'Backend unreachable' });
  });
});
