'use client';

import React, { useRef, useState, useEffect, useLayoutEffect, useCallback } from 'react';
import { useAppStore } from '@/stores/app-store';
import { EXAMPLE_PROMPTS, LIMITS, TIMING, API } from '@/lib/config';
import { cn, isComposing } from '@/lib/utils';
import { isEnabled } from '@/hooks/useFeatureFlags';
import { ArrowUp, Sparkles, Plus, X, FileText, Image as ImageIcon, Upload, Lock, Square, ShieldCheck, ChevronDown, Loader2 } from 'lucide-react';
import { methodsByCost, type MethodSlug } from '@/lib/methods';
import { Tooltip } from '@/components/ui/Tooltip';

interface ComposerProps {
  running: boolean;
  onSubmit: () => void;
  onStop: () => void;
  /** The method is being chosen: the wait is the composer's, so it says so itself. */
  checking?: boolean;
  centered?: boolean;
  /** Centered layout only: takes the example prompts' place, e.g. a question about this run. */
  prompt?: React.ReactNode;
}

const ALLOWED_TYPES = [
  'application/pdf',
  'text/plain',
  'text/markdown',
  'image/png',
  'image/jpeg',
  'image/jpg',
  'image/webp',
];

/* Pill toggles in the toolbar. 40px tall — the WCAG 2.5.5 floor — and the
   active state is a shape (the leading dot), not only a hue, so it survives
   monochrome and colour blindness. `aria-pressed` carries it to AT. On a phone
   the glyphs go and the padding tightens, so all four options fit one row from
   390px; the method select keeps 16px text there or iOS zooms the page. */
const TOGGLE_BASE =
  'flex h-[var(--space-10)] cursor-pointer items-center gap-[var(--space-2)] rounded-[var(--radius-pill)] px-[var(--space-3)] text-[length:var(--text-xs)] font-medium leading-[var(--lh-ui)] transition-colors duration-[var(--dur-micro)] max-sm:px-[var(--space-2)]';
const TOGGLE_ON = 'bg-[var(--accent-dim)] text-[var(--accent)]';
const TOGGLE_OFF = 'text-[var(--text-muted)] hover:bg-[var(--surface-2)] hover:text-[var(--text)]';

function ActiveDot() {
  return <span aria-hidden="true" className="h-1.5 w-1.5 rounded-[var(--radius-pill)] bg-[var(--accent)]" />;
}

function formatFileSize(bytes: number): string {
  if (bytes < 1024) return `${bytes}B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)}KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)}MB`;
}

interface AttachmentChipProps {
  att: { id: string; type: string; previewUrl?: string; name: string; size: number };
  onRemove: (id: string) => void;
}

function AttachmentChip({ att, onRemove }: AttachmentChipProps) {
  const isImage = att.type.startsWith('image/');
  return (
    <div className="group inline-flex items-center gap-[var(--space-2)] rounded-[var(--radius)] border border-[var(--border)] bg-[var(--surface-2)] px-[var(--space-3)] py-[var(--space-1)] text-[length:var(--text-xs)] leading-[var(--lh-ui)] text-[var(--text-muted)] transition-colors duration-[var(--dur-micro)] hover:border-[var(--border-strong)]">
      {isImage && att.previewUrl ? (
        // eslint-disable-next-line @next/next/no-img-element -- blob: object URL; next/image cannot optimise it
        <img src={att.previewUrl} alt="" className="h-5 w-5 rounded-[var(--radius-sm)] object-cover" />
      ) : (
        <FileText className="h-4 w-4 shrink-0" aria-hidden="true" />
      )}
      <span className="max-w-[18ch] truncate" title={att.name}>{att.name}</span>
      <span className="nums-tabular font-mono text-[length:var(--text-2xs)] text-[var(--text-subtle)]">
        {formatFileSize(att.size)}
      </span>
      <button
        type="button"
        onClick={() => onRemove(att.id)}
        className="min-touch cursor-pointer rounded-[var(--radius-pill)] text-[var(--text-subtle)] transition-colors duration-[var(--dur-micro)] hover:bg-[var(--red-bg)] hover:text-[var(--red)]"
        aria-label={`Remove ${att.name}`}
      >
        <X className="h-3.5 w-3.5" aria-hidden="true" />
      </button>
    </div>
  );
}

export const Composer = React.memo(ComposerComponent);

function ComposerComponent({ running, onSubmit, onStop, checking, centered, prompt }: ComposerProps) {
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const composerText = useAppStore((s) => s.composerText);
  const setComposerText = useAppStore((s) => s.setComposerText);
  const attachments = useAppStore((s) => s.attachments);
  const addAttachment = useAppStore((s) => s.addAttachment);
  const removeAttachment = useAppStore((s) => s.removeAttachment);
  const tier = useAppStore((s) => s.tier);
  const toggleTier = useAppStore((s) => s.toggleTier);
  const westernOnly = useAppStore((s) => s.westernOnly);
  const toggleWesternOnly = useAppStore((s) => s.toggleWesternOnly);
  const isImageMode = useAppStore((s) => s.isImageMode);
  const toggleImageMode = useAppStore((s) => s.toggleImageMode);
  const method = useAppStore((s) => s.method);
  const setMethod = useAppStore((s) => s.setMethod);
  const getAutoPreset = useAppStore((s) => s.getAutoPreset);
  const hasContent = composerText.trim().length > 0 || attachments.length > 0;

  const [estimate, setEstimate] = useState<{ tokens: number; cost: string; duration: number } | null>(null);
  const [isDragging, setIsDragging] = useState(false);
  const [fileError, setFileError] = useState<string | null>(null);
  const fileErrorTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const estimateReqIdRef = useRef(0);

  function showFileError(message: string) {
    if (fileErrorTimerRef.current) clearTimeout(fileErrorTimerRef.current);
    setFileError(message);
    fileErrorTimerRef.current = setTimeout(() => setFileError(null), 4000);
  }

  const fetchEstimate = useCallback(async (text: string, preset: string) => {
    if (!text.trim() || text.trim().length < 3) { setEstimate(null); return; }
    const reqId = ++estimateReqIdRef.current;
    try {
      const { fetchWithCsrf } = await import('@/lib/security-client');
      const resp = await fetchWithCsrf(API.ESTIMATE, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ problem: text, preset }),
      });
      if (!resp.ok) return;
      const data = await resp.json();
      if (reqId !== estimateReqIdRef.current) return;
      setEstimate({
        tokens: (data.estimated_tokens_input || 0) + (data.estimated_tokens_output || 0),
        cost: data.estimated_cost_usd?.toFixed(3) || '0.000',
        duration: data.estimated_duration_seconds || 0,
      });
    } catch {
      if (reqId === estimateReqIdRef.current) setEstimate(null);
    }
  }, []);

  useEffect(() => {
    if (!isEnabled('cost-transparency')) return;
    const preset = getAutoPreset();
    const timer = setTimeout(() => fetchEstimate(composerText, preset), TIMING.estimateDebounceMs);
    return () => clearTimeout(timer);
  }, [composerText, tier, westernOnly, method, getAutoPreset, fetchEstimate]);

  // From the text, not the change event: an example, a restored question and the
  // clear after a send change it too, and used to leave the box at its old height.
  useLayoutEffect(() => {
    const el = textareaRef.current;
    if (!el) return;
    el.style.height = 'auto';
    el.style.height = Math.min(el.scrollHeight, 200) + 'px';
  }, [composerText]);

  function handleKeyDown(e: React.KeyboardEvent<HTMLTextAreaElement>) {
    if (isComposing(e.nativeEvent)) return;
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      // Never a stop: a message typed ahead used to cancel the paid run (hunt
      // 2026-12-31 #7). Escape and the Stop button do that.
      if (!running) onSubmit();
    } else if (e.key === 'Escape') {
      onStop();
    }
  }

  function processFiles(files: Iterable<File> | null) {
    if (!files) return;
    let count = attachments.length;
    const problems: string[] = [];
    for (const file of files) {
      if (count >= LIMITS.maxAttachments) { problems.push(`Only ${LIMITS.maxAttachments} files fit in one message.`); break; }
      if (file.size > LIMITS.maxFileSizeBytes) { problems.push(`"${file.name}" is over ${formatFileSize(LIMITS.maxFileSizeBytes)}.`); continue; }
      if (!ALLOWED_TYPES.includes(file.type)) { problems.push(`"${file.name}" can't be read. Use PDF, TXT, MD, PNG, JPG or WebP.`); continue; }
      addAttachment(file);
      count++;
    }
    if (problems.length > 0) showFileError(problems.join(' '));
    else setFileError(null);
  }

  function handleFileSelect(e: React.ChangeEvent<HTMLInputElement>) {
    processFiles(e.target.files);
    if (fileInputRef.current) fileInputRef.current.value = '';
  }

  function clearFileError() {
    if (fileError) setFileError(null);
    if (fileErrorTimerRef.current) clearTimeout(fileErrorTimerRef.current);
  }

  function handleDragOver(e: React.DragEvent) {
    if (!isEnabled('drag-drop')) return;
    e.preventDefault(); e.stopPropagation(); setIsDragging(true);
  }
  function handleDragLeave(e: React.DragEvent) {
    if (!isEnabled('drag-drop')) return;
    e.preventDefault(); e.stopPropagation(); setIsDragging(false);
  }
  function handleDrop(e: React.DragEvent) {
    if (!isEnabled('drag-drop')) return;
    e.preventDefault(); e.stopPropagation(); setIsDragging(false);
    processFiles(e.dataTransfer.files);
  }
  function handlePaste(e: React.ClipboardEvent) {
    if (!isEnabled('drag-drop')) return;
    const files: File[] = [];
    for (const item of Array.from(e.clipboardData?.items ?? [])) {
      if (item.kind === 'file') { const f = item.getAsFile(); if (f) files.push(f); }
    }
    if (files.length > 0) {
      e.preventDefault();
      processFiles(files);
    }
  }

  /* ── Toolbar buttons ──────────────────────────────────── */
  function renderAttachButton() {
    const disabled = attachments.length >= LIMITS.maxAttachments || running;
    return (
      <Tooltip control text="Attach files (PDF, TXT, MD, images)">
        <button
          type="button"
          onClick={() => fileInputRef.current?.click()}
          disabled={disabled}
          className={cn(
            'min-touch cursor-pointer rounded-[var(--radius-pill)] text-[var(--text-muted)] transition-colors duration-[var(--dur-micro)]',
            disabled
              ? 'cursor-not-allowed opacity-40'
              : 'hover:bg-[var(--surface-2)] hover:text-[var(--text)]',
          )}
          aria-label="Attach files"
        >
          <Plus className="h-5 w-5" aria-hidden="true" />
        </button>
      </Tooltip>
    );
  }

  function renderWesternToggle() {
    return (
      <Tooltip control text={westernOnly ? 'Western-only: US and EU models' : 'Use only US and EU models'}>
        <button
          type="button"
          onClick={toggleWesternOnly}
          className={cn(TOGGLE_BASE, westernOnly ? TOGGLE_ON : TOGGLE_OFF)}
          aria-pressed={westernOnly}
        >
          {westernOnly && <ActiveDot />}
          <ShieldCheck className="h-3 w-3 max-sm:hidden" aria-hidden="true" />
          Western
        </button>
      </Tooltip>
    );
  }

  function renderTierToggle() {
    const isPremium = tier === 'premium';
    const isLocked = false;
    const costNum = estimate ? parseFloat(estimate.cost) : NaN;
    const costDisplay = Number.isFinite(costNum) ? costNum.toFixed(3) : '0.000';
    const tooltipText = isLocked
      ? 'Premium requires a Pro subscription'
      : estimate
        ? isPremium
          ? `Premium: ~$${costDisplay}`
          : `Budget: ~$${costDisplay}`
        : isPremium ? 'Switch to Budget' : 'Switch to Premium';

    return (
      <Tooltip control text={tooltipText}>
        <button
          type="button"
          onClick={() => { if (!isLocked) toggleTier(); }}
          disabled={isLocked && !isPremium}
          className={cn(
            TOGGLE_BASE,
            isPremium
              ? TOGGLE_ON
              : isLocked
                ? 'cursor-not-allowed border-[var(--border)] text-[var(--text-subtle)] opacity-50'
                : TOGGLE_OFF,
          )}
          aria-pressed={isPremium}
          aria-disabled={isLocked && !isPremium}
        >
          {/* The glyph identifies the control and must persist; the dot is
              additive state. Swapping the icon out meant turning Premium on
              deleted the only thing that said "Premium". */}
          {isPremium && <ActiveDot />}
          {isLocked && !isPremium ? <Lock className="h-3 w-3" aria-hidden="true" /> : <Sparkles className="h-3 w-3 max-sm:hidden" aria-hidden="true" />}
          Premium
        </button>
      </Tooltip>
    );
  }

  /* Native <select>: keyboard, screen-reader and mobile pickers come free.
     Empty value = "Auto", HyperGate picks the method. */
  function renderMethodSelect() {
    return (
      <Tooltip control text={method ? 'Method fixed for this question' : 'Reasoner picks the method'}>
        <div className="relative flex items-center">
          {method && (
            <span className="pointer-events-none absolute left-[var(--space-3)] max-sm:left-[var(--space-2)] flex">
              <ActiveDot />
            </span>
          )}
          <select
            value={method ?? ''}
            onChange={(e) => setMethod((e.target.value || null) as MethodSlug | null)}
            aria-label="Reasoning method"
            className={cn(
              TOGGLE_BASE,
              // As wide as the chosen method, not as the longest one in the list.
              'appearance-none bg-transparent pr-[var(--space-8)] max-sm:pr-[var(--space-6)] [field-sizing:content]',
              method ? cn(TOGGLE_ON, 'pl-[var(--space-6)] max-sm:pl-[var(--space-5)]') : TOGGLE_OFF,
            )}
          >
            <option value="">Auto method</option>
            <optgroup label="Cheapest first">
              {methodsByCost(tier).map((m) => (
                <option key={m.slug} value={m.slug}>{m.label}</option>
              ))}
            </optgroup>
          </select>
          <ChevronDown
            aria-hidden="true"
            className={cn('pointer-events-none absolute right-[var(--space-3)] max-sm:right-[var(--space-2)] top-1/2 h-3 w-3 -translate-y-1/2', method ? 'text-[var(--accent)]' : 'text-[var(--text-muted)]')}
          />
        </div>
      </Tooltip>
    );
  }

  function renderImageModeToggle() {
    return (
      <Tooltip control text={isImageMode ? 'Image mode — switch to reasoning' : 'Switch to image generation'}>
        <button
          type="button"
          onClick={toggleImageMode}
          className={cn(TOGGLE_BASE, isImageMode ? TOGGLE_ON : TOGGLE_OFF)}
          aria-pressed={isImageMode}
        >
          {isImageMode && <ActiveDot />}
          <ImageIcon className="h-3 w-3 max-sm:hidden" aria-hidden="true" />
          Image
        </button>
      </Tooltip>
    );
  }

  /* ── Send / Stop button ───────────────────────────────── */
  function renderActionButton() {
    if (running) {
      return (
        <button
          type="button"
          onClick={onStop}
          className="min-touch cursor-pointer rounded-[var(--radius-pill)] bg-[var(--accent-2-dim)] text-[var(--text-2)] transition-colors duration-[var(--dur-micro)] hover:bg-[color-mix(in_oklab,var(--accent-2)_24%,transparent)]"
          aria-label="Stop generating"
        >
          <Square className="h-3.5 w-3.5 fill-current" aria-hidden="true" />
        </button>
      );
    }
    return (
      <button
        type="button"
        onClick={onSubmit}
        disabled={!hasContent}
        className={cn(
          'min-touch rounded-[var(--radius-pill)] font-semibold transition-colors duration-[var(--dur-micro)]',
          hasContent
            ? 'cursor-pointer bg-[var(--accent)] text-[var(--accent-text)] hover:bg-[var(--accent-hover)]'
            : 'cursor-not-allowed bg-[var(--surface-3)] text-[var(--text-subtle)]',
        )}
        aria-label={isImageMode ? 'Generate image' : 'Send message'}
      >
        <ArrowUp className="h-4 w-4" aria-hidden="true" />
      </button>
    );
  }

  /* ── Input box ────────────────────────────────────────── */
  /* State ladder, weakest to strongest: rest → hover (border only) →
     focus-within (accent border + 3px accent ring). Focus
     must never be quieter than hover, or keyboard users lose the caret. */
  const inputBox = (minH: number, placeholder: string) => (
    <div
      aria-busy={running}
      className={cn(
        'relative rounded-[var(--radius-xl)] border bg-[var(--surface)] transition-[border-color,box-shadow,background-color] duration-[var(--dur-state)] ease-[var(--ease-standard)]',
        isDragging
          ? 'border-[var(--accent)]'
          : running
            // Busy is --accent-2, not --accent: the focus ring below is
            // --accent, and when both used it the two states were
            // indistinguishable.
            ? 'border-[var(--accent-2)] shadow-[0_0_0_3px_var(--accent-2-dim)]'
            : 'border-[var(--border)] hover:border-[var(--border-strong)]',
        // Outside the ternary on purpose. The `running` branch previously
        // carried no focus-within rule at all, so focusing the textarea during
        // a run produced zero visual change (WCAG 2.4.7) — the textarea also
        // sets focus:outline-none, so nothing else drew a ring.
        !isDragging &&
          'focus-within:border-[var(--accent)] focus-within:shadow-[0_0_0_3px_var(--accent-dim)]',
      )}
      onDragOver={handleDragOver}
      onDragLeave={handleDragLeave}
      onDrop={handleDrop}
      onPaste={handlePaste}
    >
      {isDragging && (
        <div className="absolute inset-0 z-10 flex items-center justify-center rounded-[var(--radius-xl)] border-2 border-dashed border-[var(--accent)] bg-[var(--accent-dim)]">
          <div className="flex items-center gap-[var(--space-2)] text-[length:var(--text-sm)] font-medium text-[var(--accent)]">
            <Upload className="h-5 w-5" aria-hidden="true" />
            Drop files here
          </div>
        </div>
      )}

      {fileError && (
        <div
          role="alert"
          className="mx-[var(--space-3)] mt-[var(--space-2)] rounded-[var(--radius)] border border-[var(--red-border)] bg-[var(--red-bg)] px-[var(--space-3)] py-[var(--space-2)] text-[length:var(--text-sm)] leading-[var(--lh-ui)] text-[var(--red)]"
        >
          {fileError}
        </div>
      )}
      <textarea
        ref={textareaRef}
        value={composerText}
        onChange={(e) => { setComposerText(e.target.value); clearFileError(); }}
        onKeyDown={handleKeyDown}
        placeholder={placeholder}
        rows={1}
        aria-label={isImageMode ? 'Describe the image to generate' : 'Problem'}
        className="w-full resize-none bg-transparent px-[var(--space-5)] pt-[var(--space-4)] text-[length:var(--text-base)] leading-[var(--lh-body)] text-[var(--text)] transition-[height] duration-[var(--dur-micro)] ease-[var(--ease-standard)] placeholder:text-[var(--text-muted)] placeholder:transition-colors placeholder:duration-[var(--dur-micro)] focus:outline-none"
        style={{ minHeight: minH }}
      />

      {attachments.length > 0 && (
        <div className="flex flex-wrap gap-[var(--space-2)] px-[var(--space-5)] pb-[var(--space-2)] pt-[var(--space-2)]">
          {attachments.map((att) => (
            <AttachmentChip key={att.id} att={att} onRemove={removeAttachment} />
          ))}
        </div>
      )}

      {/* Toolbar sits inside the slab, on its floor — not a bordered tray.
          Left is "what goes in", right is "how it runs" then send. A phone has
          no room for one row, so the run options take the first and attach and
          send share the second. */}
      <div className="flex flex-wrap items-center gap-x-[var(--space-1)] px-[var(--space-3)] pb-[var(--space-3)] pt-[var(--space-2)]">
        {renderAttachButton()}
        <div className="flex flex-wrap items-center gap-x-[var(--space-1)] max-sm:-order-1 max-sm:w-full sm:ml-auto sm:justify-end">
          {!isImageMode && renderMethodSelect()}
          {renderTierToggle()}
          {renderWesternToggle()}
          {renderImageModeToggle()}
        </div>
        <div className="max-sm:ml-auto">{renderActionButton()}</div>
      </div>

      {/* Lives in the shell, not the bottom-bar branch: the centered layout
          returned before ever rendering it, so on the empty state the attach
          button opened nothing at all. */}
      <input
        ref={fileInputRef}
        type="file"
        accept=".pdf,.txt,.md,.png,.jpg,.jpeg,.webp"
        multiple
        className="hidden"
        onChange={handleFileSelect}
      />
    </div>
  );

  /* One line: the wait while a method is chosen, else the keys that work now.
     A touch keyboard has no Shift+Enter or Esc, so the keys are not shown there. */
  const statusLine = checking ? (
    <span role="status" className="inline-flex items-center gap-[var(--space-2)] text-[length:var(--text-xs)] text-[var(--text-2)]">
      <Loader2 className="h-3.5 w-3.5 animate-spin motion-reduce:animate-none" aria-hidden="true" />
      Choosing a method…
    </span>
  ) : (
    <span className="pointer-coarse:hidden">
      {running ? 'Esc to stop' : `Enter to ${isImageMode ? 'generate' : 'send'} · Shift+Enter for a new line`}
    </span>
  );

  /* ── Centered (empty state) layout ───────────────────── */
  if (centered) {
    return (
      <div className="flex min-h-full w-full flex-col items-center justify-center px-[var(--gutter)] py-[var(--space-8)]">
        <div className="w-full max-w-[var(--width-chat)]">
          {/* Says what the product does instead of greeting: a clock-based
              "Good morning" and "How can I help you today?" made this the
              same empty state as every chat assistant, which Reasoner is not. */}
          <h1 className="font-display text-[length:var(--text-2xl)] leading-[var(--lh-display)] tracking-[var(--tracking-tight)] text-[var(--text)]">
            {isImageMode ? 'What should we picture?' : 'Name one problem.'}
          </h1>
          <p className="mb-[var(--space-6)] mt-[var(--space-2)] max-w-[60ch] text-[length:var(--text-base)] leading-[var(--lh-body)] text-[var(--text-2)]">
            {isImageMode
              ? 'Describe what you want to see, and it is drawn by an image model.'
              : 'A hard one goes to rival labs at once. A critic from another lab scores the answers, and each claim comes back labelled verified, hypothesis or unknown.'}
          </p>

          {inputBox(96, isImageMode ? 'Describe the image you want to generate…' : 'A decision, a plan to test, a claim to check…')}

          <div className="mt-[var(--space-2)] min-h-[var(--space-5)] text-[length:var(--text-xs)] leading-[var(--lh-ui)] text-[var(--text-subtle)]">
            {statusLine}
          </div>

          {prompt ? <div className="mt-[var(--space-4)]">{prompt}</div> : !isImageMode && (
            <ul className="-ml-[var(--space-2)] mt-[var(--space-4)] flex list-none flex-col items-start gap-[var(--space-1)]" aria-label="Example problems">
              {EXAMPLE_PROMPTS.slice(0, 4).map((prompt) => (
                <li key={prompt} className="max-w-full">
                  <button
                    type="button"
                    onClick={() => {
                      setComposerText(prompt);
                      textareaRef.current?.focus();
                    }}
                    className="min-h-[var(--space-10)] max-w-full cursor-pointer rounded-[var(--radius)] px-[var(--space-2)] text-left text-[length:var(--text-sm)] leading-[var(--lh-ui)] text-[var(--text-2)] underline decoration-[var(--border-strong)] underline-offset-4 transition-colors duration-[var(--dur-micro)] hover:text-[var(--text)] hover:decoration-[var(--text)]"
                  >
                    {prompt}
                  </button>
                </li>
              ))}
            </ul>
          )}
        </div>
      </div>
    );
  }

  /* ── Bottom-bar layout ───────────────────────────────── */
  return (
    <div className="w-full px-[var(--gutter)] pb-[var(--space-4)] pt-[var(--space-2)]">
      <div className="mx-auto max-w-[var(--width-chat)]">
        {inputBox(28, isImageMode ? 'Describe the image you want to generate…' : 'Reply to Reasoner…')}

        <div className="mt-[var(--space-2)] flex flex-wrap items-center justify-center gap-x-[var(--space-2)] text-center text-[length:var(--text-2xs)] leading-[var(--lh-ui)] text-[var(--text-subtle)]">
          {statusLine}
          <span>Answers are AI-written. Check what matters.</span>
          {isEnabled('cost-transparency') && estimate && (
            <span className="nums-tabular font-mono">
              ~{estimate.tokens.toLocaleString()} tokens · ~${estimate.cost} · ~{estimate.duration}s
            </span>
          )}
        </div>
      </div>
    </div>
  );
}
