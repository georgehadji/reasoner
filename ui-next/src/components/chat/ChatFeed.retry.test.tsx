import { fireEvent, render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { ChatFeed, type ChatFeedMessage } from './ChatFeed';

const first: ChatFeedMessage = { id: 'u1', role: 'user', content: 'First question' };
const second: ChatFeedMessage = { id: 'u2', role: 'user', content: 'Second question' };
const error: ChatFeedMessage = { id: 'e1', role: 'error', content: 'It failed', errorRetryable: true };

function show(messages: ChatFeedMessage[]) {
  const onRetry = vi.fn();
  const onEditRetry = vi.fn();
  render(<ChatFeed messages={messages} onRetry={onRetry} onEditRetry={onEditRetry} />);
  return { onRetry, onEditRetry };
}

describe('ChatFeed retry buttons', () => {
  it('hand over the question that failed, not a later one', () => {
    const { onRetry, onEditRetry } = show([first, error, second]);

    fireEvent.click(screen.getByRole('button', { name: 'Edit & Retry' }));
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));

    expect(onEditRetry).toHaveBeenCalledWith(first);
    expect(onRetry).toHaveBeenCalledWith(first);
  });

  it('offers no one-click retry when the question had files', () => {
    show([{ ...first, attachments: [{ id: 'f', name: 'plan.pdf', size: 1, type: 'application/pdf' }] }, error]);

    expect(screen.getByRole('button', { name: 'Edit & Retry' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Retry' })).toBeNull();
  });

  it('offers neither when there is no question', () => {
    show([error]);
    expect(screen.queryByRole('button', { name: /retry/i })).toBeNull();
  });
});
