import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import { Sidebar } from './Sidebar';
import { useAppStore } from '@/stores/app-store';
import type { ConversationSummary } from '@/lib/types';

const turn = (id: string, problem: string, minute: number) =>
  ({ id, conversation_id: 'c1', problem, timestamp: new Date(2026, 0, 1, 9, minute).toISOString(), preset: 'auto-budget', method: 'debate', kind: 'pipeline' }) as ConversationSummary;
const conversations = [turn('b', 'And the cost?', 5), turn('a', 'Should we move to microservices?', 1)];
const phone = (matches: boolean) =>
  vi.stubGlobal('matchMedia', () => ({ matches, addEventListener: vi.fn(), removeEventListener: vi.fn() }));

beforeEach(() => {
  vi.stubGlobal('fetch', vi.fn(() => Promise.reject(new Error('offline'))));
  useAppStore.setState({ sidebarCollapsed: false, neuroPanelOpen: false });
});

describe('Sidebar', () => {
  it('names a conversation by its first question, opens its latest turn and finds it by a follow-up', () => {
    phone(false);
    const onLoad = vi.fn();
    render(<Sidebar conversations={conversations} onLoad={onLoad} onDelete={vi.fn()} onNew={vi.fn()} />);
    expect(screen.queryByRole('button', { name: 'And the cost?' })).toBeNull();
    fireEvent.change(screen.getByRole('searchbox'), { target: { value: 'cost' } });
    fireEvent.click(screen.getByRole('button', { name: 'Should we move to microservices?' }));
    expect(onLoad).toHaveBeenCalledWith(conversations[0]);
    expect(useAppStore.getState().sidebarCollapsed).toBe(false);
  });

  it('closes the phone drawer once a conversation or a new problem is chosen', () => {
    phone(true);
    render(<Sidebar conversations={conversations} onLoad={vi.fn()} onDelete={vi.fn()} onNew={vi.fn()} />);
    for (const name of ['New problem', 'Should we move to microservices?']) {
      if (useAppStore.getState().sidebarCollapsed) fireEvent.click(screen.getByRole('button', { name: 'Open sidebar' }));
      expect(useAppStore.getState().sidebarCollapsed).toBe(false);
      fireEvent.click(screen.getByRole('button', { name }));
      expect(useAppStore.getState().sidebarCollapsed).toBe(true);
    }
  });
});
