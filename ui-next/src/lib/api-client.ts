import { fetchWithCsrf } from './security-client';
import { API, LIMITS } from './config';
import { GateResponse } from './types';

const _widgetCache = new Map<string, { data: unknown; expiry: number }>();
const WIDGET_TTL_MS = 30_000;

function withWidgetCache<T>(fn: (...args: string[]) => Promise<T>, keyFn: (...args: string[]) => string) {
  return async (...args: string[]): Promise<T> => {
    const key = keyFn(...args);
    const cached = _widgetCache.get(key);
    if (cached && cached.expiry > Date.now()) {
      return cached.data as T;
    }
    const data = await fn(...args);
    _widgetCache.set(key, { data, expiry: Date.now() + WIDGET_TTL_MS });
    return data;
  };
}

export async function apiFetch(path: string, options: RequestInit = {}): Promise<Response> {
  return fetchWithCsrf(path, options);
}

async function fetchJSON<T>(url: string, options?: RequestInit): Promise<T> {
  const resp = await fetchWithCsrf(url, options);
  if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
  return resp.json() as Promise<T>;
}

/** Ask HyperGate which method it would pick, without running the pipeline. */
export async function fetchGateDecision(problem: string, preset: string): Promise<GateResponse> {
  return fetchJSON<GateResponse>(API.GATE, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ problem, preset }),
  });
}

function formatApiError(status: number, data: unknown): string {
  if (data && typeof data === 'object') {
    const payload = data as Record<string, unknown>;
    const detail = payload.detail;
    if (Array.isArray(detail)) {
      const messages = detail
        .map((item) => {
          if (!item || typeof item !== 'object') return null;
          const err = item as Record<string, unknown>;
          const loc = Array.isArray(err.loc)
            ? err.loc.filter((part) => part !== 'body').join('.')
            : '';
          const msg = typeof err.msg === 'string' ? err.msg : 'Invalid request';
          return loc ? `${loc}: ${msg}` : msg;
        })
        .filter(Boolean);
      if (messages.length > 0) {
        return `HTTP ${status}: ${messages.join('; ')}`;
      }
    }
    if (typeof detail === 'string') {
      return `HTTP ${status}: ${detail}`;
    }
    if (typeof payload.error === 'string') {
      return `HTTP ${status}: ${payload.error}`;
    }
  }
  return `HTTP ${status}`;
}

export async function clearCache() {
  const resp = await fetchWithCsrf(API.CACHE, { method: 'DELETE' });
  if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
}

/** Stop one run. Never call /api/stop without a run_id: that is the admin
 *  "stop every user's run", and a 403 for anyone else (UI-4). An anonymous
 *  run is stopped with the token its stream sent; it goes in a header, never the URL. */
export async function stopPipeline(runId: string, stopToken?: string | null) {
  await fetchWithCsrf(`${API.STOP}?run_id=${encodeURIComponent(runId)}`, {
    method: 'POST',
    headers: stopToken ? { 'X-Stop-Token': stopToken } : undefined,
  }).catch(() => {});
}

export async function fetchPresets() {
  return fetchJSON(API.PRESETS);
}

async function _fetchWeather(location: string) {
  return fetchJSON(`${API.WEATHER}?location=${encodeURIComponent(location)}`);
}
export const fetchWeather = withWidgetCache(_fetchWeather, (city: string) => `weather:${city}`);

async function _fetchStocks(symbol: string) {
  return fetchJSON(`${API.STOCKS}?symbol=${encodeURIComponent(symbol)}`);
}
export const fetchStocks = withWidgetCache(_fetchStocks, (symbol: string) => `stocks:${symbol}`);

async function _calculate(expression: string) {
  return fetchJSON(API.CALCULATE, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ expression }),
  });
}
export const calculate = withWidgetCache(_calculate, (expr: string) => `calc:${expr}`);

export async function resumePipelineStream(pipelineId: string, signal?: AbortSignal) {
  // The signal is what lets Stop end a resumed run (UI-1): it had none, so
  // Stop only flipped `running` while the billed stream carried on.
  const resp = await fetchWithCsrf(API.PIPELINE_RESUME(pipelineId), {
    method: 'POST',
    signal,
  });
  if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
  if (!resp.body) throw new Error('No response body');
  return resp.body;
}

/** `western`: the conversation's runs are Western-only, so its memory is in a separate store. */
export async function neuroSessions(agent_id?: string, limit = LIMITS.neuroSessionsLimit, offset = 0, western = false) {
  const params = new URLSearchParams();
  if (agent_id) params.set('agent_id', agent_id);
  params.set('limit', String(limit));
  params.set('offset', String(offset));
  if (western) params.set('western', 'true');
  return fetchJSON<{
    entries: Array<{
      timestamp: string;
      prompt_preview: string;
      response_preview: string;
      session_id: string;
    }>;
    total: number;
  }>(`${API.NEURO_SESSIONS}?${params}`);
}

export async function neuroRecall(query: string, agent_id?: string, western = false) {
  return fetchJSON<{ chunks: Array<{ content: string; source: string; relevance: number }>; total_found: number }>(API.NEURO_RECALL, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ prompt: query, agent_id, max_results: LIMITS.neuroRecallMaxResults, western }),
  });
}

export async function neuroLearn(prompt: string, response: string, agent_id?: string, run_id?: string, western = false) {
  return fetchJSON<{ status: string; session_id: string }>(API.NEURO_LEARN, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ prompt, response, agent_id, western, metadata: run_id ? { run_id } : undefined }),
  });
}

export async function searchWeb(query: string, sourceType = 'general', numResults = 10, smart = false) {
  return fetchJSON<{ query: string; source_type: string; results: Array<{ title: string; url: string; snippet?: string; content?: string; source?: string; group?: string }> }>(API.SEARCH, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ query, source_type: sourceType, num_results: numResults || LIMITS.webSearchNumResults, smart }),
  });
}

export interface UploadResult {
  success: boolean;
  file_id?: string;
  filename?: string;
  size?: number;
  mime_type?: string;
  text?: string;
  path?: string;
  error?: string;
}

export async function uploadFiles(files: File[]): Promise<{ success: boolean; files: UploadResult[]; error?: string }> {
  const formData = new FormData();
  files.forEach((file) => formData.append('file', file));

  const resp = await fetchWithCsrf(API.UPLOAD, {
    method: 'POST',
    body: formData,
  });

  const data = await resp.json();
  if (!resp.ok || !data.success) {
    const msg = data.error || `HTTP ${resp.status}`;
    throw new Error(msg);
  }

  return data;
}

export interface GenerateImageResult {
  success: boolean;
  images?: Array<{ image_data: string; model_used: string }>;
  enhanced_prompt?: string;
  rewritten_prompt?: string;
  error?: string;
}

export async function generateImageEnhancement(prompt: string, preset: 'budget' | 'premium' = 'budget'): Promise<GenerateImageResult> {
  const resp = await fetchWithCsrf(API.GENERATE_IMAGE, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ prompt, preset: `image-gen-${preset}`, preview_only: true, enhance: true }),
  });
  const data = await resp.json();
  if (!resp.ok || !data.success) {
    return { success: false, error: formatApiError(resp.status, data) };
  }
  return data;
}

export async function generateImage(
  prompt: string,
  preset: 'budget' | 'premium' = 'budget',
  enhance = true,
  referenceImages: string[] = [],
  numImages?: number,
): Promise<GenerateImageResult> {
  const body: Record<string, unknown> = { prompt, preset: `image-gen-${preset}`, enhance, reference_images: referenceImages };
  if (numImages !== undefined) body.num_images = numImages;
  const resp = await fetchWithCsrf('/api/generate-image', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  const data = await resp.json();
  if (!resp.ok || !data.success) {
    return { success: false, error: formatApiError(resp.status, data) };
  }
  return data;
}

/** "partial": a store failed, and the sign-in was kept so a repeat request can finish the erase. */
export async function deleteAccount(): Promise<{
  status: 'deleted' | 'partial';
  user_id?: string;
  erased?: string[];
  failed?: string[];
}> {
  const resp = await fetchWithCsrf(API.ACCOUNT_DELETE, { method: 'POST' });
  const data = await resp.json();
  if (!resp.ok) {
    // A failed subscription cancel (502) nests its message: detail = {error, subscriptions}.
    const detail = typeof data.detail === 'string' ? data.detail
      : typeof data.detail?.error === 'string' ? data.detail.error
      : typeof data.error === 'string' ? data.error : `HTTP ${resp.status}`;
    throw new Error(detail);
  }
  return data;
}

/** Send the /contact form. Rejects on any non-2xx, so the form never shows success for a dropped message. */
export async function submitContact(payload: {
  name: string;
  email: string;
  subject: string;
  message: string;
}) {
  return fetchJSON<{ status: string }>(API.CONTACT, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
}

export async function submitFeedback(payload: {
  conversation_id: string;
  message_id: string;
  rating: 'up' | 'down';
  reason?: 'incorrect' | 'outdated' | 'off_topic' | 'too_verbose' | 'unsafe' | 'other';
  comment?: string;
  context?: Record<string, unknown>;
}) {
  return fetchJSON<{ status: string }>(API.FEEDBACK, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
}
