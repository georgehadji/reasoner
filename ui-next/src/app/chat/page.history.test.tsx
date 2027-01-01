// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';

/**
 * The sidebar lists conversations; storage holds one record per turn. These run
 * the real page, sidebar, history hook and db.ts over an in-memory IndexedDB.
 */

type Row = { id: string; conversation_id: string; timestamp: string };

const rows = vi.hoisted(() => new Map<string, unknown>());

vi.mock('idb', () => {
  const all = () => [...rows.values()] as Row[];
  const byThread = (key: string) =>
    all().filter((r) => r.conversation_id === key).sort((a, b) => (a.id < b.id ? -1 : 1));
  const index = (name: string) => ({
    getAll: async (key: string) => byThread(key),
    getAllKeys: async (key: string) => byThread(key).map((r) => r.id),
    openCursor: async (range: { upper: string } | null) => {
      if (name !== 'timestamp') throw new Error(`no cursor on ${name}`);
      const sorted = all()
        .filter((r) => !range || r.timestamp < range.upper)
        .sort((a, b) => (a.timestamp < b.timestamp ? 1 : -1));
      const at = (n: number): unknown =>
        n < sorted.length
          ? { key: sorted[n].timestamp, value: sorted[n], continue: async () => at(n + 1) }
          : null;
      return at(0);
    },
  });
  const store = {
    index,
    get: async (id: string) => rows.get(id),
    delete: async (id: string) => { rows.delete(id); },
  };
  return {
    deleteDB: vi.fn(),
    openDB: async () => ({
      get: async (_s: string, id: string) => rows.get(id),
      put: async (_s: string, value: Row) => { rows.set(value.id, value); },
      delete: async (_s: string, id: string) => { rows.delete(id); },
      transaction: () => ({ store, objectStore: () => store, done: Promise.resolve() }),
    }),
  };
});

vi.mock('next/navigation', () => ({ useRouter: () => ({ push: vi.fn(), replace: vi.fn() }) }));
vi.mock('@/hooks/useServerStatus', () => ({ useServerStatus: () => true }));
vi.mock('@/hooks/useScrollAnchor', () => ({
  useScrollAnchor: () => ({ scrollRef: { current: null }, bottomRef: { current: null }, scrollToBottom: vi.fn() }),
}));
vi.mock('@/components/layout/Composer', () => ({ Composer: () => null }));
vi.mock('@/components/layout/UserMenu', () => ({ UserMenu: () => null }));
vi.mock('@/components/layout/EmailVerifyBanner', () => ({ EmailVerifyBanner: () => null }));
vi.mock('@/components/chat/ChatFeed', () => ({
  ChatFeed: ({ messages }: { messages: { id: string; role: string; content: string }[] }) => (
    <ol data-testid="feed">{messages.map((m) => <li key={m.id}>{m.content}</li>)}</ol>
  ),
}));

import ChatPage from './page';
import { useAppStore } from '@/stores/app-store';

/** Turn `n` was asked n minutes after the start of the day. */
function turn(id: string, thread: string, n: number) {
  rows.set(id, {
    id,
    conversation_id: thread,
    turn_number: 1,
    timestamp: new Date(Date.UTC(2026, 11, 1, 0, n)).toISOString(),
    problem: `question ${id}`,
    response_content: `answer ${id}`,
    phases: [],
    errors: [],
    preset: 'debate-budget',
    method: 'debate',
    total_tokens: null,
    kind: 'pipeline',
  });
}

/** A conversation's row is named by its first question. */
const row = (id: string) => screen.queryByRole('button', { name: `question ${id}` });

beforeEach(() => {
  rows.clear();
  Object.defineProperty(globalThis, 'IDBKeyRange', {
    configurable: true,
    value: { upperBound: (upper: string) => ({ upper }) },
  });
  window.matchMedia = vi.fn(() => ({
    matches: false, addEventListener: vi.fn(), removeEventListener: vi.fn(),
  })) as never;
  vi.stubGlobal('fetch', vi.fn(async () => new Response('{"status":"ok"}')));
  vi.stubGlobal('confirm', vi.fn(() => true));
  useAppStore.setState({ history: [], user: null, sidebarCollapsed: false, neuroPanelOpen: false });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe('conversation history on the chat page', () => {
  it('opening a conversation shows every turn, oldest first', async () => {
    // Ids sort against the time order, as the index returns them by id.
    turn('b', 'b', 1);
    turn('a', 'b', 2);
    render(<ChatPage />);

    fireEvent.click(await screen.findByRole('button', { name: 'question b' }));

    await waitFor(() => expect(screen.getByTestId('feed').textContent).toContain('answer a'));
    expect([...screen.getByTestId('feed').children].map((li) => li.textContent)).toEqual([
      'question b', 'answer b', 'question a', 'answer a',
    ]);
  });

  it('deleting a conversation removes all of its turns and no other conversation', async () => {
    turn('t1', 't1', 1);
    turn('t2', 't1', 2);
    turn('other', 'other', 3);
    render(<ChatPage />);
    await waitFor(() => expect(row('t1')).not.toBeNull());

    fireEvent.click(screen.getByRole('button', { name: 'Delete conversation "question t1"' }));

    await waitFor(() => expect(row('t1')).toBeNull());
    expect([...rows.keys()]).toEqual(['other']);
    expect(row('other')).not.toBeNull();
  });

  it('declining the confirmation keeps the conversation', async () => {
    vi.mocked(window.confirm).mockReturnValue(false);
    turn('t1', 't1', 1);
    turn('t2', 't1', 2);
    render(<ChatPage />);
    await waitFor(() => expect(row('t1')).not.toBeNull());

    // Flushes the async delete a missing guard would start.
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Delete conversation "question t1"' }));
    });

    expect(window.confirm).toHaveBeenCalledWith(expect.stringContaining('"question t1"'));
    expect([...rows.keys()]).toEqual(['t1', 't2']);
    expect(row('t1')).not.toBeNull();
  });

  it('a deleted row leaves the list when an older one takes its place', async () => {
    for (let n = 0; n < 60; n++) turn(`c${n}`, `c${n}`, n);
    render(<ChatPage />);
    await waitFor(() => expect(row('c59')).not.toBeNull());

    fireEvent.click(screen.getByRole('button', { name: 'Delete conversation "question c59"' }));

    await waitFor(() => expect(rows.has('c59')).toBe(false));
    await waitFor(() => expect(row('c59')).toBeNull());
    expect(row('c9')).not.toBeNull();
  });

  it('conversations past the first page can be reached', async () => {
    for (let n = 0; n < 60; n++) turn(`c${n}`, `c${n}`, n);
    render(<ChatPage />);
    await waitFor(() => expect(row('c59')).not.toBeNull());
    expect(row('c0')).toBeNull();

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Load older conversations' }));
    });

    await waitFor(() => expect(row('c0')).not.toBeNull());
    expect(screen.queryByRole('button', { name: 'Load older conversations' })).toBeNull();
  });
});
