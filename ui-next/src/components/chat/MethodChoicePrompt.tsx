'use client';

import { useEffect, useRef } from 'react';
import { Check, X } from 'lucide-react';
import { GateResponse } from '@/lib/types';

function prettyMethod(method: string): string {
  return method.replace(/_/g, '-').replace(/\b\w/g, (l) => l.toUpperCase());
}

export interface MethodChoicePromptProps {
  decision: GateResponse;
  alwaysAuto: boolean;
  onChoose: (preset: string) => void;
  onToggleAlwaysAuto: () => void;
  onCancel: () => void;
}

/**
 * Shown when HyperGate's confidence in its top method pick is below
 * HYPERGATE_METHOD_THRESHOLD. Lets the user confirm the suggested method,
 * pick a runner-up, or opt out of being asked again.
 */
export function MethodChoicePrompt({
  decision,
  alwaysAuto,
  onChoose,
  onToggleAlwaysAuto,
  onCancel,
}: MethodChoicePromptProps) {
  const topPreset = decision.preset;
  const candidates = [
    { method: decision.method || '', confidence: decision.confidence, rationale: decision.reasoning || '', preset: topPreset },
    ...decision.alternatives,
  ].filter((c) => c.method && c.preset);

  /* Focus the suggested method: the user just pressed Enter in the composer,
     so a second Enter confirms it instead of resubmitting the problem. */
  const firstRef = useRef<HTMLButtonElement>(null);
  const boxRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    firstRef.current?.focus({ preventScroll: true });
    boxRef.current?.scrollIntoView?.({ block: 'nearest' });
  }, []);

  return (
    <div ref={boxRef} className="flex w-full scroll-mb-[var(--space-4)] justify-center">
      <div className="w-full max-w-3xl rounded-[var(--radius-xl)] border border-[var(--border)] bg-[var(--surface-2)] p-4">
        <div className="mb-3 flex items-center justify-between">
          <div className="text-[length:var(--text-sm)] font-medium text-[var(--text)]">
            {candidates.length > 1 ? 'More than one method fits. Pick one:' : 'No method stood out. Start with this one?'}
          </div>
          <button
            type="button"
            onClick={onCancel}
            className="min-touch -my-[var(--space-2)] shrink-0 cursor-pointer rounded-[var(--radius-pill)] text-[var(--text-subtle)] transition-colors hover:bg-[var(--surface-3)] hover:text-[var(--text)]"
            aria-label="Cancel"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <div className="flex flex-col gap-2">
          {candidates.map((c, i) => (
            <button
              key={c.method}
              ref={i === 0 ? firstRef : undefined}
              type="button"
              onClick={() => onChoose(c.preset!)}
              className="group flex w-full items-start gap-3 rounded-[var(--radius-lg)] border border-[var(--border)] bg-[var(--surface)] px-3 py-2.5 text-left transition-colors hover:border-[var(--accent)] hover:bg-[var(--surface-3)]"
            >
              <div className="mt-0.5 flex h-5 w-5 shrink-0 items-center justify-center rounded-full border border-[var(--border)] text-[length:var(--text-2xs)] text-[var(--text-muted)] group-hover:border-[var(--accent)]">
                {i === 0 ? <Check className="h-3 w-3" /> : i + 1}
              </div>
              <div className="min-w-0 flex-1">
                <div className="flex items-center gap-2">
                  <span className="text-[length:var(--text-sm)] font-medium text-[var(--text)]">{prettyMethod(c.method)}</span>
                  {i === 0 && (
                    <span className="rounded-full bg-[color-mix(in_oklab,var(--accent)_15%,transparent)] px-2 py-0.5 text-[length:var(--text-2xs)] font-medium text-[var(--accent)]">
                      Suggested
                    </span>
                  )}
                  {/* Zero means the gate could not classify at all; its
                      rationale is then an internal fallback note, not a reason. */}
                  {c.confidence > 0 && (
                    <span className="text-[length:var(--text-2xs)] text-[var(--text-subtle)]">{Math.round(c.confidence * 100)}% confidence</span>
                  )}
                </div>
                {c.rationale && c.confidence > 0 && (
                  <div className="mt-0.5 text-[length:var(--text-xs)] text-[var(--text-muted)]">{c.rationale}</div>
                )}
              </div>
            </button>
          ))}
        </div>

        <label className="mt-1 inline-flex min-h-10 cursor-pointer items-center gap-2 text-[length:var(--text-xs)] text-[var(--text-muted)]">
          <input
            type="checkbox"
            checked={alwaysAuto}
            onChange={onToggleAlwaysAuto}
            className="h-3.5 w-3.5 cursor-pointer rounded border-[var(--border)]"
          />
          Always pick for me
        </label>
      </div>
    </div>
  );
}
