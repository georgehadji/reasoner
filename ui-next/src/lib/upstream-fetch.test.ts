/** Audit 8 WS9-5: an upstream that never answers gives 504 within the deadline. */
import { afterEach, describe, expect, it, vi } from 'vitest';

import { proxyErrorResponse, upstreamFetch } from './security-server';

afterEach(() => vi.unstubAllGlobals());

/** A backend that accepts the request and never answers, until aborted. */
function hangingFetch() {
  return vi.fn((_url: string, init: RequestInit) => new Promise<Response>((_resolve, reject) => {
    init.signal?.addEventListener('abort', () => reject(init.signal!.reason));
  }));
}

describe('upstreamFetch', () => {
  it('gives up after the deadline, and the proxy answers 504', async () => {
    vi.stubGlobal('fetch', hangingFetch());
    vi.spyOn(console, 'error').mockImplementation(() => {});
    const req = { signal: new AbortController().signal };
    const started = Date.now();

    const err = await upstreamFetch(req, 'http://backend/api/x', {}, 50).catch((e) => e);

    expect(Date.now() - started).toBeLessThan(2000);
    expect((err as DOMException).name).toBe('TimeoutError');
    expect(proxyErrorResponse(err, 'Test', undefined, req).status).toBe(504);
  });

  it('stops when the client leaves, which is not a timeout', async () => {
    vi.stubGlobal('fetch', hangingFetch());
    const ctrl = new AbortController();
    const pending = upstreamFetch(ctrl, 'http://backend/api/x', {}, 60_000).catch((e) => e);
    ctrl.abort();

    const err = await pending;
    expect((err as DOMException).name).toBe('AbortError');
    expect(proxyErrorResponse(err, 'Test', undefined, ctrl).status).toBe(499);
  });
});
