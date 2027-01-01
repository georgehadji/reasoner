import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import { Composer } from './Composer';
import { useAppStore } from '@/stores/app-store';

const props = { running: false, onSubmit: vi.fn(), onStop: vi.fn() };
const pdf = (n: number) => new File(['x'], `f${n}.pdf`, { type: 'application/pdf' });

beforeEach(() => {
  useAppStore.setState({ composerText: '', attachments: [], tier: 'budget', westernOnly: false, isImageMode: false, method: null });
});

describe('Composer', () => {
  it('keeps keyboard focus on an option after it is switched', () => {
    render(<Composer {...props} />);
    const premium = screen.getByRole('button', { name: 'Premium' });
    premium.focus();
    fireEvent.click(premium);
    expect(premium).toHaveAttribute('aria-pressed', 'true');
    expect(document.activeElement).toBe(premium);
  });

  it('leaves Enter and Escape to an input method that is composing a word', () => {
    const onSubmit = vi.fn();
    const onStop = vi.fn();
    useAppStore.setState({ composerText: 'にほん' });
    render(<Composer {...props} onSubmit={onSubmit} onStop={onStop} />);
    const box = screen.getByRole('textbox', { name: 'Problem' });
    fireEvent.keyDown(box, { key: 'Enter', isComposing: true });
    fireEvent.keyDown(box, { key: 'Enter', keyCode: 229 });
    fireEvent.keyDown(box, { key: 'Escape', isComposing: true });
    expect(onSubmit).not.toHaveBeenCalled();
    expect(onStop).not.toHaveBeenCalled();
    fireEvent.keyDown(box, { key: 'Enter' });
    expect(onSubmit).toHaveBeenCalledOnce();
  });

  it('says so when more files are picked at once than fit', () => {
    const { container } = render(<Composer {...props} />);
    const input = container.querySelector('input[type="file"]')!;
    fireEvent.change(input, { target: { files: [1, 2, 3, 4, 5, 6].map(pdf) } });
    expect(useAppStore.getState().attachments).toHaveLength(5);
    expect(screen.getByRole('alert')).toHaveTextContent('Only 5 files fit in one message.');
  });

  it('names a pasted file it cannot read, in the page', () => {
    render(<Composer {...props} />);
    const file = new File(['x'], 'sheet.xlsx', { type: 'application/vnd.ms-excel' });
    fireEvent.paste(screen.getByRole('textbox'), { clipboardData: { items: [{ kind: 'file', getAsFile: () => file }] } });
    expect(screen.getByRole('alert')).toHaveTextContent('"sheet.xlsx" can\'t be read.');
  });

  it('shows a question about the run in place of the examples', () => {
    const { rerender } = render(<Composer {...props} centered />);
    expect(screen.getByRole('list', { name: 'Example problems' })).toBeInTheDocument();
    rerender(<Composer {...props} centered running checking />);
    expect(screen.getByRole('status')).toHaveTextContent('Choosing a method…');
    expect(screen.getByRole('button', { name: 'Stop generating' })).toBeInTheDocument();
    rerender(<Composer {...props} centered prompt={<p>Pick one</p>} />);
    expect(screen.getByText('Pick one')).toBeInTheDocument();
    expect(screen.queryByRole('list', { name: 'Example problems' })).toBeNull();
  });
});
