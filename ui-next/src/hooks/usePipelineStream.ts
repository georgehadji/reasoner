'use client';

import { useRef, useCallback, useEffect } from 'react';
import { fetchWithCsrf } from '@/lib/security-client';
import { readSSEStream } from '@/lib/sse-reader';
import { PhaseEvent, RunRequest, RunFollowupRequest } from '@/lib/types';
import { API } from '@/lib/config';
import { describeHttpError } from '@/lib/http-error';

export class PipelineError extends Error {
  status: number;
  body: string;
  constructor(status: number, body: string, message: string) {
    super(message);
    this.status = status;
    this.body = body;
    this.name = 'PipelineError';
  }
}

/**
 * Aborts are user-initiated (Stop button, unmount, a new run superseding the
 * old one). The browser surfaces them as a DOMException named 'AbortError'
 * ("signal is aborted without reason"), which must never reach the UI as a
 * pipeline error.
 */
function isAbortError(err: unknown): boolean {
  return typeof err === 'object' && err !== null && (err as { name?: string }).name === 'AbortError';
}

function getDevErrorMessage(status: number, text: string): string {
  if (status === 504) {
    return 'Backend unreachable. Run: uvicorn asgi:app --reload';
  }
  return describeHttpError(status, text);
}

export function usePipelineStream() {
  const abortControllerRef = useRef<AbortController | null>(null);

  useEffect(() => () => { abortControllerRef.current?.abort(); }, []);

  const streamEvents = useCallback(
    async (url: string, body: object | undefined, onEvent: (ev: PhaseEvent) => void, signal: AbortSignal) => {
      // Abort any in-flight stream before starting a new one. Hold the
      // controller locally: a superseding run replaces the ref outright.
      // `signal` is the run's own (useRunController); Stop aborts through it.
      abortControllerRef.current?.abort();
      const controller = new AbortController();
      abortControllerRef.current = controller;
      if (signal.aborted) controller.abort();
      const onRunAbort = () => controller.abort();
      signal.addEventListener('abort', onRunAbort, { once: true });
      // A stream is only complete once the server said so (done, error or cancelled).
      let sawTerminal = false;
      const track = (ev: PhaseEvent) => {
        if (ev.type === 'done' || ev.type === 'error' || ev.type === 'cancelled') sawTerminal = true;
        onEvent(ev);
      };

      try {
        const resp = await fetchWithCsrf(url, {
          method: 'POST',
          ...(body && { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }),
          signal: controller.signal,
        });

        if (!resp.ok) {
          const text = await resp.text().catch(() => '');
          const isDev = process.env.NODE_ENV !== 'production';
          const message = isDev && resp.status === 504
            ? getDevErrorMessage(resp.status, text)
            : describeHttpError(resp.status, text, resp.headers.get('retry-after'));
          // A 4xx is the server refusing (limit, auth, validation), not a fault;
          // console.error made Next's dev overlay pop the raw payload over it.
          (resp.status >= 500 ? console.error : console.warn)('Pipeline HTTP error:', resp.status, text);
          throw new PipelineError(resp.status, text, message);
        }
        // A resume the server cannot start answers 200 with JSON, not a stream.
        if (resp.headers.get('content-type')?.includes('application/json')) {
          const refusal = await resp.json().catch(() => null);
          throw new Error(refusal?.error || 'The server did not start the run');
        }
        if (!resp.body) throw new Error('No response body');

        await readSSEStream(resp.body, track, controller.signal);
        if (!sawTerminal && !controller.signal.aborted) throw new Error('Stream ended early');
      } catch (err) {
        if (controller.signal.aborted || isAbortError(err)) return;
        // Stop the request before reporting: an event handler that threw must
        // not leave the fetch running.
        controller.abort();
        throw err;
      } finally {
        signal.removeEventListener('abort', onRunAbort);
        if (abortControllerRef.current === controller) abortControllerRef.current = null;
      }
    },
    []
  );

  const startRun = useCallback(
    async (req: RunRequest, onEvent: (ev: PhaseEvent) => void, signal: AbortSignal) => {
      await streamEvents(API.RUN, req, onEvent, signal);
    },
    [streamEvents]
  );

  const startFollowup = useCallback(
    async (req: RunFollowupRequest, onEvent: (ev: PhaseEvent) => void, signal: AbortSignal) => {
      await streamEvents(API.RUN_FOLLOWUP, req, onEvent, signal);
    },
    [streamEvents]
  );

  const resumeRun = useCallback(
    async (pipelineId: string, onEvent: (ev: PhaseEvent) => void, signal: AbortSignal) => {
      await streamEvents(API.PIPELINE_RESUME(pipelineId), undefined, onEvent, signal);
    },
    [streamEvents]
  );

  // Stopping is useRunController's job: it aborts the run's signal and stops
  // the run on the server by run_id. The stop that lived here posted a bare
  // /api/stop, which is the admin "stop everyone" call (UI-4).
  return { startRun, startFollowup, resumeRun };
}
