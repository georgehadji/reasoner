import { fireEvent, render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { copyToClipboard } from '@/lib/utils';
import { ErrorMessage } from './ErrorMessage';

vi.mock('@/lib/utils', async (original) => ({ ...(await original<object>()), copyToClipboard: vi.fn(async () => true) }));

const STEP = "PhaseError: All Perspectives calls failed: Perspective 'systemic' failed: x-ai/grok-4.3 call failed (HTTP 503)";
const RUN = 'Pipeline processing error: RuntimeError (correlation_id=run-1). See server logs.';

describe('ErrorMessage', () => {
  it('says a failed run plainly and keeps the raw text for Copy details', () => {
    render(<ErrorMessage content={`${STEP}\n${RUN}`} />);

    const box = screen.getByRole('alert');
    expect(box).toHaveTextContent('The run could not finish');
    expect(box).not.toHaveTextContent(/grok|503|RuntimeError/);

    fireEvent.click(screen.getByRole('button', { name: 'Copy error details' }));
    expect(copyToClipboard).toHaveBeenCalledWith(`${STEP}\n${RUN}`);
  });

  it('does not say the run stopped when only a step failed', () => {
    render(<ErrorMessage content={STEP} />);
    expect(screen.getByRole('alert')).toHaveTextContent('One step of this run failed');
  });

  it('leaves a message written for the user as it is', () => {
    render(<ErrorMessage content="Rate limit reached. Try again in 30 seconds." />);
    expect(screen.getByRole('alert')).toHaveTextContent('Rate limit reached. Try again in 30 seconds.');
  });
});
