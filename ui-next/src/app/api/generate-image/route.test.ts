/** A client that leaves mid-generation is not a server error (audit 8 Phase 9 review). */
import { afterEach, describe, expect, it, vi } from 'vitest';
import { NextRequest } from 'next/server';

vi.mock('@/lib/security-server', async (importActual) => ({
  ...(await importActual<typeof import('@/lib/security-server')>()),
  requireCsrfToken: vi.fn(async () => {}),
  rateLimit: vi.fn(() => ({ allowed: true, retryAfter: 0 })),
}));

import { POST } from './route';

afterEach(() => vi.unstubAllGlobals());

function request(signal?: AbortSignal) {
  return new NextRequest('http://localhost/api/generate-image', {
    method: 'POST',
    body: JSON.stringify({ prompt: 'a lighthouse' }),
    headers: { 'Content-Type': 'application/json' },
    signal,
  });
}

describe('POST /api/generate-image', () => {
  it('answers a client that left with 499 and logs nothing', async () => {
    const ctrl = new AbortController();
    vi.stubGlobal('fetch', vi.fn(async () => {
      ctrl.abort();
      throw new DOMException('aborted', 'AbortError');
    }));
    const log = vi.spyOn(console, 'error').mockImplementation(() => {});

    expect((await POST(request(ctrl.signal))).status).toBe(499);
    expect(log).not.toHaveBeenCalled();
  });

  it('still answers 504 when the backend times out', async () => {
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new DOMException('slow', 'TimeoutError')));
    expect((await POST(request())).status).toBe(504);
  });
});
