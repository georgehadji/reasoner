// @vitest-environment jsdom
import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';

vi.mock('next/navigation', () => ({ useRouter: () => ({ push: vi.fn() }) }));
vi.mock('@/hooks/useFeatureFlags', () => ({ isEnabled: () => true }));

import { CommandPalette } from './CommandPalette';

const noop = () => {};
const renderPalette = (isOpen: boolean) =>
  render(
    <CommandPalette
      isOpen={isOpen}
      onClose={noop}
      onNew={noop}
      onClearComposer={noop}
      onToggleSidebar={noop}
      onToggleNeuro={noop}
      onToggleTier={noop}
      tier="budget"
      onCopyLastResponse={noop}
    />,
  );

describe('CommandPalette', () => {
  // The closed palette stays mounted (only faded out) so it can animate, and its
  // input was still a Tab stop: keyboard users landed on a field they could not see.
  it('takes the closed palette out of focus and the accessibility tree', () => {
    const { container } = renderPalette(false);
    expect(container.querySelector('dialog')?.open).toBe(false);
  });

  // Closing made the focused input inert, so keyboard focus fell to <body>.
  it('returns focus to whatever opened it when it closes', async () => {
    const opener = document.createElement('button');
    document.body.appendChild(opener);
    opener.focus();
    const props = {
      onClose: noop, onNew: noop, onClearComposer: noop, onToggleSidebar: noop,
      onToggleNeuro: noop, onToggleTier: noop, tier: 'budget', onCopyLastResponse: noop,
    };
    const { rerender } = render(<CommandPalette isOpen {...props} />);
    const input = screen.getByRole('combobox', { name: 'Search commands' });
    await waitFor(() => expect(document.activeElement).toBe(input));

    rerender(<CommandPalette isOpen={false} {...props} />);
    expect(document.activeElement).toBe(opener);
    opener.remove();
  });

  it('opens as a modal dialog', () => {
    const { container } = renderPalette(true);
    expect(container.querySelector('dialog')?.open).toBe(true);
  });

  // Audit 8 WS9-2: a document-wide Enter handler ran the highlighted command
  // even when Tab had moved focus to another one.
  it('leaves Enter on a focused command to that command', () => {
    const onNew = vi.fn();
    const onClearComposer = vi.fn();
    render(
      <CommandPalette
        isOpen onClose={noop} onNew={onNew} onClearComposer={onClearComposer}
        onToggleSidebar={noop} onToggleNeuro={noop} onToggleTier={noop}
        tier="budget" onCopyLastResponse={noop}
      />,
    );
    const second = screen.getByRole('option', { name: /clear composer/i });
    second.focus();
    fireEvent.keyDown(second, { key: 'Enter' });
    expect(onNew).not.toHaveBeenCalled();
  });

  it('runs the highlighted command on Enter in the search field', () => {
    const onClearComposer = vi.fn();
    render(
      <CommandPalette
        isOpen onClose={noop} onNew={noop} onClearComposer={onClearComposer}
        onToggleSidebar={noop} onToggleNeuro={noop} onToggleTier={noop}
        tier="budget" onCopyLastResponse={noop}
      />,
    );
    const input = screen.getByRole('combobox', { name: 'Search commands' });
    fireEvent.keyDown(input, { key: 'ArrowDown' });
    expect(input.getAttribute('aria-activedescendant')).toBe('command-option-clear');
    fireEvent.keyDown(input, { key: 'Enter' });
    expect(onClearComposer).toHaveBeenCalledOnce();
  });

  it('ignores arrows and Enter when nothing matches', () => {
    const onClose = vi.fn();
    render(
      <CommandPalette
        isOpen onClose={onClose} onNew={noop} onClearComposer={noop}
        onToggleSidebar={noop} onToggleNeuro={noop} onToggleTier={noop}
        tier="budget" onCopyLastResponse={noop}
      />,
    );
    const input = screen.getByRole('combobox', { name: 'Search commands' });
    fireEvent.change(input, { target: { value: 'zzzz' } });
    fireEvent.keyDown(input, { key: 'ArrowDown' });
    fireEvent.keyDown(input, { key: 'Enter' });
    expect(onClose).not.toHaveBeenCalled();
    expect(input.getAttribute('aria-activedescendant')).toBeNull();
  });

  it('starts each opening from an empty search', () => {
    const props = {
      onClose: noop, onNew: noop, onClearComposer: noop, onToggleSidebar: noop,
      onToggleNeuro: noop, onToggleTier: noop, tier: 'budget' as const, onCopyLastResponse: noop,
    };
    const { rerender } = render(<CommandPalette isOpen {...props} />);
    const input = screen.getByRole('combobox', { name: 'Search commands' }) as HTMLInputElement;
    fireEvent.change(input, { target: { value: 'pricing' } });
    expect(screen.getAllByRole('option')).toHaveLength(1);

    rerender(<CommandPalette isOpen={false} {...props} />);
    rerender(<CommandPalette isOpen {...props} />);
    expect(input.value).toBe('');
    expect(screen.getAllByRole('option').length).toBeGreaterThan(1);
  });
});
