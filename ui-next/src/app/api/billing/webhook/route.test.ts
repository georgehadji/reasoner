/** Audit 8 WS9-5: the billing routes catch their own errors, so a timeout must still read as 504. */
import { afterEach, describe, expect, it, vi } from 'vitest';
import { NextRequest } from 'next/server';

import { POST } from './route';

afterEach(() => vi.unstubAllGlobals());

describe('POST /api/billing/webhook', () => {
  it('answers 504 when the backend times out, 502 when it fails', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    const call = () => POST(new NextRequest('http://localhost/api/billing/webhook', { method: 'POST', body: '{}' }));

    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new DOMException('slow', 'TimeoutError')));
    expect((await call()).status).toBe(504);

    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new TypeError('fetch failed')));
    expect((await call()).status).toBe(502);
  });
});
