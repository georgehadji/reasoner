// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';

import type { Conversation, ConversationSummary } from '@/lib/types';

/**
 * What the page sends and saves for each kind of run (hunt 2026-12-31 #1, #6,
 * #7, #8). The page, composer and store are real; the network and storage are not.
 */
const saved = vi.hoisted(() => new Map<string, unknown>());
const mocked = vi.hoisted(() => ({ fetchWithCsrf: vi.fn(), uploadAttachments: vi.fn(async () => []) }));

vi.mock('@/lib/security-client', () => ({ fetchWithCsrf: mocked.fetchWithCsrf }));
vi.mock('@/lib/attachments', () => ({
  uploadAttachments: mocked.uploadAttachments, AttachmentUploadError: class extends Error {},
}));
vi.mock('@/lib/db', () => ({
  getHistoryOwner: () => null,
  saveConversation: async (c: Conversation) => { saved.set(c.id, c); return c.id; },
  loadConversation: async (id: string) => saved.get(id),
  loadConversationsByThread: async (id: string) =>
    [...saved.values()].filter((c) => (c as Conversation).conversation_id === id),
}));
vi.mock('next/navigation', () => ({ useRouter: () => ({ push: vi.fn(), replace: vi.fn() }) }));
vi.mock('@/hooks/useServerStatus', () => ({ useServerStatus: () => true }));
vi.mock('@/hooks/useConversationHistory', () => ({
  useConversationHistory: () => ({
    history: [], page: null, loadMore: vi.fn(), loadingMore: false, refresh: vi.fn(), remove: vi.fn(), clear: vi.fn(),
  }),
}));
vi.mock('@/hooks/useScrollAnchor', () => ({ useScrollAnchor: () => ({}) }));
vi.mock('@/components/layout/Sidebar', () => ({
  Sidebar: ({ onResume }: { onResume: (c: ConversationSummary) => void }) => (
    <button onClick={() => onResume([...saved.values()][0] as Conversation)}>resume</button>
  ),
}));
vi.mock('@/components/layout/UserMenu', () => ({ UserMenu: () => null }));
vi.mock('@/components/layout/EmailVerifyBanner', () => ({ EmailVerifyBanner: () => null }));
vi.mock('@/components/chat/ChatFeed', () => ({
  ChatFeed: ({ messages }: { messages: { id: string; role: string; content: string }[] }) => (
    <ol data-testid="feed">{messages.map((m) => <li key={m.id}>{`${m.role}: ${m.content}`}</li>)}</ol>
  ),
}));

import ChatPage from './page';
import { useAppStore } from '@/stores/app-store';

const encoder = new TextEncoder();
const frame = (ev: object) => encoder.encode(`data: ${JSON.stringify(ev)}\n\n`);
const answer = (text: string) => ({ type: 'phase_complete', phase: 5, name: 'Synthesis', data: { core_solution: text } });
const DONE = { type: 'done', errors: [], duration: 1 };

/** Each run answers with the next list of events; a run past the last one stays open. */
let runs: object[][];
const sent = () => mocked.fetchWithCsrf.mock.calls
  .filter(([url]) => /run|resume|stop|gate/.test(url as string))
  .map(([url, init]) => ({ url: url as string, body: JSON.parse((init?.body as string) || '{}') }));

beforeEach(() => {
  saved.clear();
  runs = [];
  mocked.fetchWithCsrf.mockReset().mockImplementation(async (url: string) => {
    if (!/run|resume/.test(url)) return Response.json({});
    const events = runs.shift();
    return new Response(new ReadableStream({
      start(c) { events?.forEach((ev) => c.enqueue(frame(ev))); if (events) c.close(); },
    }));
  });
  window.matchMedia = vi.fn(() => ({ matches: false, addEventListener: vi.fn(), removeEventListener: vi.fn() })) as never;
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({})));
  useAppStore.setState({
    user: null, running: false, composerText: '', attachments: [], isImageMode: false, autoMethodAlways: true, method: null,
  });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

const box = () => screen.getByRole('textbox') as HTMLTextAreaElement;
const feed = () => screen.getByTestId('feed').textContent;
async function send(text: string) {
  fireEvent.change(box(), { target: { value: text } });
  await act(async () => { fireEvent.keyDown(box(), { key: 'Enter' }); });
}
const idle = () => waitFor(() => expect(useAppStore.getState().running).toBe(false));

describe('follow-ups', () => {
  it.each(['Why?', 'Και στην Αθήνα;'])('"%s" continues the conversation', async (question) => {
    runs = [[answer('Open it.'), DONE], [answer('Because.'), DONE]];
    render(<ChatPage />);
    await send('Open a second shop?');
    await idle();
    await send(question);
    await idle();

    const [first, second] = sent();
    expect(first.url).toBe('/api/run');
    expect(second.url).toBe('/api/run-followup');
    expect(second.body.question).toBe(question);
    expect(second.body.history.map((t: { role: string }) => t.role)).toEqual(['user', 'assistant']);
    const records = [...saved.values()] as Conversation[];
    expect(records.map((c) => c.conversation_id)).toEqual([second.body.conversation_id, second.body.conversation_id]);
  });

  it('a retry after a failed first run starts fresh', async () => {
    runs = [[answer('Half'), { type: 'error', message: 'Provider down' }], [answer('Open it.'), DONE]];
    render(<ChatPage />);
    await send('Open a second shop?');
    await idle();
    await send('Open a second shop?');
    await idle();
    expect(sent().map((r) => r.url)).toEqual(['/api/run', '/api/run']);
  });
});

describe('resuming a saved run', () => {
  const stopped = {
    id: 'c1', conversation_id: 'c1', turn_number: 1, timestamp: '', problem: 'Open a second shop?', phases: [],
    errors: [], notes: ['Stopped.'], failed: true, preset: 'debate-budget', method: 'debate', total_tokens: null,
    kind: 'pipeline', pipeline_id: 'run-1',
  };

  it('saves the answer as a new turn of the same conversation', async () => {
    saved.set('c1', stopped);
    runs = [[{ type: 'resume_meta' }, answer('Open it.'), DONE]];
    render(<ChatPage />);
    await act(async () => { fireEvent.click(screen.getByText('resume')); });
    await idle();

    expect(sent()[0].url).toBe('/api/pipelines/run-1/resume-stream');
    const turn = [...saved.values()].at(-1) as Conversation;
    expect(turn).toMatchObject({
      conversation_id: 'c1', turn_number: 2, problem: 'Open a second shop?', preset: 'debate-budget', failed: false,
    });
    expect(turn.response_content).toContain('Open it.');
  });

  it('shows an error when the stream is cut', async () => {
    saved.set('c1', stopped);
    runs = [[answer('Half')]];
    render(<ChatPage />);
    await act(async () => { fireEvent.click(screen.getByText('resume')); });
    await idle();
    expect(feed()).toContain('error: Stream ended early');
    expect([...saved.values()].at(-1)).toMatchObject({ failed: true });
  });
});

describe('typing while a run is active', () => {
  it('Enter keeps the run and the text', async () => {
    render(<ChatPage />); // no events queued: the run stays open
    await send('Open a second shop?');
    await send('And Athens?');
    expect(useAppStore.getState().running).toBe(true);
    expect(box().value).toBe('And Athens?');
    expect(sent().map((r) => r.url)).toEqual(['/api/run']);

    await act(async () => { fireEvent.keyDown(box(), { key: 'Escape' }); });
    expect(useAppStore.getState().running).toBe(false);
  });

  it('a file added during a run is there for the next message', async () => {
    let finish!: () => void;
    mocked.fetchWithCsrf.mockImplementation(async () => new Response(new ReadableStream({
      start(c) { finish = () => { c.enqueue(frame(answer('Open it.'))); c.enqueue(frame(DONE)); c.close(); }; },
    })));
    render(<ChatPage />);
    act(() => useAppStore.getState().addAttachment(new File(['a'], 'sent.txt', { type: 'text/plain' })));
    await send('Open a second shop?');
    act(() => useAppStore.getState().addAttachment(new File(['b'], 'later.txt', { type: 'text/plain' })));
    await act(async () => { finish(); });
    await idle();
    expect(useAppStore.getState().attachments.map((a) => a.name)).toEqual(['later.txt']);
  });
});
