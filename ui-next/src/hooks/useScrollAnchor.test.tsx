import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { useRef } from 'react';
import { act, render, screen } from '@testing-library/react';
import { useScrollAnchor } from './useScrollAnchor';

const intoView = vi.fn();
const scrollTo = vi.fn();
function Feed({ active, rows = 1, openedKey = 0 }: { active: boolean; rows?: number; openedKey?: number }) {
  const ref = useRef<HTMLDivElement>(null);
  const { showNewContentIndicator } = useScrollAnchor(ref, { active, openedKey });
  return (
    <div ref={ref} data-testid="feed" data-new={showNewContentIndicator}>
      <p data-turn>first</p><p data-turn>latest</p>
      {Array.from({ length: rows }, (_, i) => <i key={i} />)}
    </div>
  );
}
const scrollUp = () => {
  const el = screen.getByTestId('feed');
  Object.defineProperties(el, { scrollHeight: { value: 5000 }, clientHeight: { value: 500 } });
  act(() => { el.dispatchEvent(new Event('scroll')); });
};
const settle = () => act(() => new Promise((r) => setTimeout(r, 120)));

beforeEach(() => {
  Element.prototype.scrollIntoView = function (this: Element) { intoView(this.textContent); };
  Element.prototype.scrollTo = scrollTo as never;
});
afterEach(() => vi.clearAllMocks());

it('goes to the new message when a run starts, and to its question when it ends', () => {
  const { rerender } = render(<Feed active={false} />);
  scrollUp();
  rerender(<Feed active />);
  expect(scrollTo).toHaveBeenCalledWith({ top: 5000, behavior: 'instant' });
  rerender(<Feed active={false} />);
  expect(intoView).toHaveBeenCalledWith('latest');
});

it('leaves a reader who scrolled up where they are and says there is more', async () => {
  const { rerender } = render(<Feed active />);
  scrollUp();
  rerender(<Feed active rows={2} />);
  await settle();
  expect(screen.getByTestId('feed').dataset.new).toBe('true');
  rerender(<Feed active={false} rows={2} />);
  expect(intoView).not.toHaveBeenCalled();
});

it('does not call a page change new content between runs', async () => {
  const { rerender } = render(<Feed active={false} />);
  scrollUp();
  rerender(<Feed active={false} rows={3} />);
  await settle();
  expect(screen.getByTestId('feed').dataset.new).toBe('false');
});

it('shows the latest turn of a saved conversation when it opens', () => {
  const { rerender } = render(<Feed active={false} />);
  rerender(<Feed active={false} openedKey={1} />);
  expect(intoView).toHaveBeenCalledWith('latest');
});
