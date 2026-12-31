// @vitest-environment jsdom
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { renderHook } from '@testing-library/react';

/** SM-U3: docs/plans/implicit-state-machines-2026-11-11.md 1.3 */
const mocked = vi.hoisted(() => ({ fetchWithCsrf: vi.fn() }));
vi.mock('@/lib/security-client', () => ({ fetchWithCsrf: mocked.fetchWithCsrf }));

import { usePipelineStream } from './usePipelineStream';

function sse(lines: string[]) {
  const enc = new TextEncoder();
  return new Response(
    new ReadableStream({
      start(c) {
        for (const l of lines) c.enqueue(enc.encode(`data: ${l}\n\n`));
        c.close();
      },
    }),
    { status: 200 },
  );
}

// Braces: vitest runs a returned function as teardown, and the mock is one.
beforeEach(() => { mocked.fetchWithCsrf.mockReset(); });

describe('SM-U3 usePipelineStream terminal state', () => {
  it('SM-U3: a stream that closes without done/error must surface an error', async () => {
    mocked.fetchWithCsrf.mockResolvedValue(sse([JSON.stringify({ type: 'phase_start', phase: 1 })]));
    const { result } = renderHook(() => usePipelineStream());
    // bug: resolves as success having seen only a non-terminal event
    await expect(
      result.current.startRun({} as never, () => {}, new AbortController().signal),
    ).rejects.toThrow();
  });

  it('SM-U3: the run-signal abort listener is removed once the stream ends', async () => {
    mocked.fetchWithCsrf.mockResolvedValue(sse([JSON.stringify({ type: 'done' })]));
    const ac = new AbortController();
    const remove = vi.spyOn(ac.signal, 'removeEventListener');
    const { result } = renderHook(() => usePipelineStream());
    await result.current.startRun({} as never, () => {}, ac.signal);
    expect(remove).toHaveBeenCalledWith('abort', expect.any(Function)); // bug: never called
  });
});

describe('usePipelineStream error exit', () => {
  // Audit 8 WS9-4: a handler that threw left the fetch running.
  it('aborts the fetch when the event handler throws', async () => {
    mocked.fetchWithCsrf.mockResolvedValue(sse([JSON.stringify({ type: 'phase_start', phase: 1 })]));
    const { result } = renderHook(() => usePipelineStream());
    await expect(
      result.current.startRun({} as never, () => { throw new Error('handler failed'); }, new AbortController().signal),
    ).rejects.toThrow('handler failed');
    const { signal } = mocked.fetchWithCsrf.mock.calls[0][1] as RequestInit;
    expect(signal?.aborted).toBe(true);
  });
});

describe('resumeRun', () => {
  // Resume had a stream reader of its own, without the early-end check (hunt 2026-12-31 #6).
  const resume = (signal = new AbortController().signal) => {
    const { result } = renderHook(() => usePipelineStream());
    return result.current.resumeRun('p1', () => {}, signal);
  };

  it('reports a stream that ends early', async () => {
    mocked.fetchWithCsrf.mockResolvedValue(sse([JSON.stringify({ type: 'phase_start', phase: 1 })]));
    await expect(resume()).rejects.toThrow('Stream ended early');
  });

  it('reports the reason when the server refuses with JSON', async () => {
    mocked.fetchWithCsrf.mockResolvedValue(Response.json({ error: 'Pipeline p1 not found', can_resume: false }));
    await expect(resume()).rejects.toThrow('Pipeline p1 not found');
  });

  it('stops with the run signal', async () => {
    mocked.fetchWithCsrf.mockImplementation((_url: string, init: RequestInit) => new Promise((_ok, fail) => {
      init.signal!.addEventListener('abort', () => fail(new DOMException('aborted', 'AbortError')));
    }));
    const stop = new AbortController();
    const done = resume(stop.signal);
    stop.abort();
    await expect(done).resolves.toBeUndefined();
    expect(mocked.fetchWithCsrf.mock.calls[0][0]).toBe('/api/pipelines/p1/resume-stream');
  });
});
