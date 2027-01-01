'use client';

import { useState, useCallback, useEffect, useRef, memo, type CSSProperties } from 'react';
import { Copy, Check, Sparkles, FileText, Wand2, Download, X, ThumbsUp, ThumbsDown, ChevronDown } from 'lucide-react';
import { ChatMessage, MemoryBadge } from './ChatMessage';
import { MarkdownRenderer } from './MarkdownRenderer';
import { StreamingMarkdown } from './StreamingMarkdown';
import { PhaseRenderer } from '@/components/phases/PhaseRenderer';
import { AnswerFirstRun } from '@/components/phases/AnswerFirstRun';
import { answerMarkdown, findAnswer } from '@/lib/answer';
import { RunProgress } from './RunProgress';
import { ErrorMessage } from './ErrorMessage';
import { WidgetRenderer } from '@/components/widgets/WidgetRenderer';
import { TokenCount, Attachment } from '@/lib/types';
import { TIMING } from '@/lib/config';
import { copyToClipboard, cn } from '@/lib/utils';
import { isEnabled } from '@/hooks/useFeatureFlags';
import { ManifestationVisuals } from './ManifestationVisuals';

/* ── Message entrance ──────────────────────────────────────────
   One transition token for every row that lands in the feed, so a
   user turn, an error and an assistant turn arrive with the same
   gesture. `both` holds the from-state through the stagger delay, so
   a batch restored from history fades in rather than popping.
   prefers-reduced-motion removes it twice over: the global !important
   block collapses the duration, and motion-reduce drops the animation.
   ────────────────────────────────────────────────────────────── */
const ENTER = 'animate-[fade-up_var(--dur-component)_var(--ease-entrance)_both] motion-reduce:animate-none';

/* Capped at four steps (160ms): a stagger is a cadence for a batch, not
   a queue — message #40 must not wait 1.6s to appear. */
const enterDelay = (i: number): CSSProperties => ({
  animationDelay: `calc(var(--stagger-step) * ${Math.min(i, 4)})`,
});

export interface RenderedPhase {
  index: number;
  phase: number;
  name: string;
  data: unknown;
}

export interface ChatFeedMessage {
  id: string;
  /** The run that wrote this answer, so a memory saved from it can be traced. */
  runId?: string;
  role: 'user' | 'assistant' | 'error' | 'info';
  content: string;
  attachments?: Attachment[];
  phases?: RenderedPhase[];
  isStreaming?: boolean;
  /** The run stopped, was cut off or failed: `content` is not a finished answer. */
  failed?: boolean;
  currentPhaseName?: string;
  /** Id of the phase now running; cleared when it completes. */
  currentPhase?: number;
  /** The run's method, once the backend's `start` frame names it. */
  method?: string;
  /** HyperGate's reason for picking the method. */
  methodNote?: string;
  /** Epoch ms when the run was submitted, for the elapsed timer. */
  startedAt?: number;
  tokens?: TokenCount;
  duration?: number;
  cost?: number;
  meta?: { original?: string; enhanced?: string };
  activeAgents?: { name: string; task: string }[];
  streamingContent?: string;
  phaseModels?: string[];
  images?: { data: string; model?: string }[]; // multiple generated images
  widgets?: { widget_type: string; name: string; result: Record<string, unknown>; citations?: string[] }[];
  loadingKind?: 'image-generation';
  loadingPrompt?: string;
  errorType?: string | null;
  errorRetryable?: boolean | null;
  errorRetryAfter?: number | null;
  memoryCount?: number;
  researchSteps?: { step_type: string; queries: string[]; plan: string; urls: string[] }[];
}

interface ChatFeedProps {
  messages: ChatFeedMessage[];
  onScrollToBottom?: () => void;
  showNewContentIndicator?: boolean;
  phaseOpenMode?: 'auto' | 'expand' | 'collapse';
  errorPhases?: number[];
  onFeedback?: (messageId: string, rating: 'up' | 'down') => void;
  onContinueGenerating?: () => void;
  /** Both get the question whose run failed. */
  onRetry?: (question: ChatFeedMessage) => void;
  onEditRetry?: (question: ChatFeedMessage) => void;
  currentPhaseName?: string;
}

function ImageGenerationIndicator({ prompt }: { prompt?: string }) {
  const [progress, setProgress] = useState(0);

  useEffect(() => {
    // Average image gen is 15-40s. We'll target ~25s for the fake progress
    // but slow down as it gets closer to 99% to wait for real data.
    const duration = TIMING.imageGenProgressDurationMs;
    // A bar redrawing ten times a second is exactly the sustained motion the
    // preference is about. Stepping once a second lands in the same place at
    // the same time — `step` is derived from the interval — it just stops
    // being an animation.
    const reduced = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    const interval = reduced ? 1000 : TIMING.imageGenProgressIntervalMs;
    const step = interval / duration;
    const timer = setInterval(() => {
      setProgress((p) => {
        if (p >= 0.98) return p;
        // Ease out - slow down as we approach the end
        const remaining = 1 - p;
        const slowdown = Math.max(0.2, remaining);
        return p + step * slowdown;
      });
    }, interval);
    return () => clearInterval(timer);
  }, []);

  const percent = Math.round(progress * 100);

  return (
    <div className="mb-[var(--space-2)] w-full max-w-[var(--width-content)] overflow-hidden rounded-[var(--radius)] border border-[var(--border)] bg-[var(--surface)] p-[var(--space-4)] shadow-[var(--shadow)]">
      <div className="relative overflow-hidden rounded-[var(--radius)] border border-[var(--border)] bg-[var(--surface)]/[0.8] p-[var(--space-5)] backdrop-blur">
        <div className="relative mb-[var(--space-4)] flex flex-wrap items-center justify-between gap-[var(--space-3)]">
          <div className="flex items-center gap-[var(--space-2)] text-[length:var(--text-xs)] font-semibold leading-[var(--lh-ui)] text-[var(--text-muted)]">
            <Wand2 className="h-3.5 w-3.5" aria-hidden="true" />
            Rendering image
          </div>
          <div className="inline-flex items-center gap-[var(--space-1)] rounded-[var(--radius-pill)] border border-[var(--border)] bg-[var(--surface-2)] px-[var(--space-3)] py-[var(--space-1)] text-[length:var(--text-xs)] font-medium text-[var(--text)]">
            <span
              className="h-[var(--space-2)] w-[var(--space-2)] rounded-[var(--radius-pill)] bg-[var(--accent)] animate-[skeleton-pulse_var(--dur-pulse)_var(--ease-standard)_infinite] motion-reduce:animate-none"
              aria-hidden="true"
            />
            <span className="nums-tabular">{percent}%</span>
          </div>
        </div>

        <ManifestationVisuals progress={progress} />

        {/* `progressbar` takes presentational children, so anything inside it is
            stripped from the accessibility tree. With the role on the wrapper,
            the "Sampling models…/Diffusing…" status below was silently dropped
            and a screen reader heard only the percentage. The role belongs on
            the track, which has no text of its own to lose. */}
        <div className="relative mt-[var(--space-5)] flex flex-col gap-[var(--space-3)]">
          <div
            className="h-[var(--space-2)] overflow-hidden rounded-[var(--radius-pill)] bg-[var(--surface-2)]"
            role="progressbar"
            aria-valuenow={percent}
            aria-valuemin={0}
            aria-valuemax={100}
            aria-label={prompt ? `Generating image: ${prompt}` : 'Generating image'}
          >
            <div
              className="h-full bg-[var(--accent)] transition-[width] duration-[var(--dur-state)] ease-linear motion-reduce:transition-none"
              style={{ width: `${progress * 100}%` }}
            />
          </div>
          <div className="flex flex-wrap items-center justify-between gap-[var(--space-3)] text-[length:var(--text-xs)] leading-[var(--lh-ui)] text-[var(--text-muted)]">
            <span>{progress < 0.3 ? 'Sampling models...' : progress < 0.7 ? 'Diffusing...' : 'Rendering...'}</span>
            <span className="font-medium text-[var(--text-muted)]">Working…</span>
          </div>
        </div>
      </div>
    </div>
  );
}

const ACTION =
  'inline-flex min-h-[var(--space-10)] items-center gap-[var(--space-1)] rounded-[var(--radius-sm)] px-[var(--space-2)] transition-colors duration-[var(--dur-micro)] hover:text-[var(--text)]';

/* Icon swap AND label swap — neither the tick nor the accent hue does the
   work alone. The live region says what landed on the clipboard. */
function CopyAction({ text, label, ariaLabel, doneLabel }: { text: string; label: string; ariaLabel: string; doneLabel: string }) {
  const [copied, setCopied] = useState(false);

  async function handleCopy() {
    const ok = await copyToClipboard(text);
    if (ok) {
      setCopied(true);
      setTimeout(() => setCopied(false), TIMING.copiedFeedbackMs);
    }
  }

  return (
    <>
      <button type="button" onClick={handleCopy} className={ACTION} aria-label={copied ? doneLabel : ariaLabel}>
        {copied ? (
          <>
            <Check className="h-3.5 w-3.5 text-[var(--text)]" aria-hidden="true" /> Copied
          </>
        ) : (
          <>
            <Copy className="h-3.5 w-3.5" aria-hidden="true" /> {label}
          </>
        )}
      </button>
      <span role="status" className="sr-only">
        {copied ? doneLabel : ''}
      </span>
    </>
  );
}

function downloadMarkdown(text: string, name: string) {
  const url = URL.createObjectURL(new Blob([text], { type: 'text/markdown;charset=utf-8' }));
  const a = document.createElement('a');
  a.href = url;
  a.download = name;
  a.click();
  URL.revokeObjectURL(url);
}

function answerFileName(answer: string): string {
  const title = /^#{1,2}\s+(.+)$/m.exec(answer)?.[1] ?? 'answer';
  const slug = title.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 60);
  return `${slug || 'answer'}.md`;
}

function MessageActions({
  content,
  answer,
  tokens,
  cost,
  messageId,
  onFeedback,
}: {
  content: string;
  /** The answer alone, when the run has one; the full run stays one click away. */
  answer?: string;
  tokens?: TokenCount;
  cost?: number;
  messageId?: string;
  onFeedback?: (messageId: string, rating: 'up' | 'down') => void;
}) {
  const [feedbackGiven, setFeedbackGiven] = useState<'up' | 'down' | null>(null);

  function handleFeedback(rating: 'up' | 'down') {
    if (!messageId || !onFeedback) return;
    setFeedbackGiven(rating);
    onFeedback(messageId, rating);
  }

  const showTokens = tokens && (tokens.total ?? 0) > 0;
  const showFeedback = isEnabled('feedback-loop') && messageId && onFeedback;

  return (
    <div className="mt-[var(--space-2)] flex flex-wrap items-center justify-center gap-[var(--space-3)] text-[length:var(--text-xs)] text-[var(--text-muted)]">
      {answer ? (
        <>
          <CopyAction text={answer} label="Copy answer" ariaLabel="Copy answer" doneLabel="Answer copied to clipboard" />
          <CopyAction text={content} label="Copy full run" ariaLabel="Copy full run" doneLabel="Full run copied to clipboard" />
          <button
            type="button"
            onClick={() => downloadMarkdown(answer, answerFileName(answer))}
            className={ACTION}
            aria-label="Download answer as Markdown"
          >
            <Download className="h-3.5 w-3.5" aria-hidden="true" /> .md
          </button>
        </>
      ) : (
        <CopyAction text={content} label="Copy" ariaLabel="Copy response" doneLabel="Response copied to clipboard" />
      )}

      {showTokens ? (
        <span className="nums-tabular font-mono text-[length:var(--text-xs)] text-[var(--text-muted)]">
          {(tokens.input ?? 0).toLocaleString()} in · {(tokens.output ?? 0).toLocaleString()} out · {(tokens.total ?? 0).toLocaleString()} total
        </span>
      ) : null}
      {cost !== undefined && cost > 0 ? (
        <span className="nums-tabular font-mono text-[length:var(--text-xs)] text-[var(--text-muted)]">
          ${cost.toFixed(4)}
        </span>
      ) : null}
      {showFeedback && (
        <div className="flex items-center gap-[var(--space-1)]">
          <button
            type="button"
            onClick={() => handleFeedback('up')}
            className={cn(
              'min-touch rounded-[var(--radius-pill)] transition-colors duration-[var(--dur-micro)]',
              feedbackGiven === 'up'
                ? 'bg-[var(--accent-dim)] text-[var(--accent)]'
                : 'text-[var(--text-muted)] hover:bg-[var(--surface-2)] hover:text-[var(--text)]',
            )}
            aria-label="Rate this response helpful"
            aria-pressed={feedbackGiven === 'up'}
            disabled={feedbackGiven !== null}
          >
            <ThumbsUp className="h-3.5 w-3.5" aria-hidden="true" />
          </button>
          <button
            type="button"
            onClick={() => handleFeedback('down')}
            className={cn(
              'min-touch rounded-[var(--radius-pill)] transition-colors duration-[var(--dur-micro)]',
              feedbackGiven === 'down'
                ? 'bg-[var(--red-bg)] text-[var(--red)]'
                : 'text-[var(--text-muted)] hover:bg-[var(--surface-2)] hover:text-[var(--text)]',
            )}
            aria-label="Rate this response unhelpful"
            aria-pressed={feedbackGiven === 'down'}
            disabled={feedbackGiven !== null}
          >
            <ThumbsDown className="h-3.5 w-3.5" aria-hidden="true" />
          </button>
          <span role="status" className="sr-only">
            {feedbackGiven === 'up' ? 'Rated helpful' : feedbackGiven === 'down' ? 'Rated unhelpful' : ''}
          </span>
        </div>
      )}
    </div>
  );
}

// Not gated on sign-in: it submits "Continue" through the composer, which an
// anonymous caller can already do by typing. The server decides who may run.
export function ContinueButton({ onContinue }: { onContinue?: () => void }) {
  if (!isEnabled('continue-generating') || !onContinue) return null;

  return (
    <div className="mt-[var(--space-3)] flex justify-center">
      <button
        type="button"
        onClick={onContinue}
        className="inline-flex min-h-[var(--space-10)] items-center gap-[var(--space-2)] rounded-[var(--radius-sm)] border border-[var(--border)] bg-[var(--surface)] px-[var(--space-4)] py-[var(--space-2)] text-[length:var(--text-xs)] font-medium text-[var(--text-subtle)] transition-colors duration-[var(--dur-micro)] hover:border-[var(--border-strong)] hover:text-[var(--text)]"
      >
        <ChevronDown className="h-3.5 w-3.5" aria-hidden="true" />
        Continue reasoning…
      </button>
    </div>
  );
}

function ChatFeedComponent({
  messages,
  onScrollToBottom,
  showNewContentIndicator,
  phaseOpenMode = 'auto',
  errorPhases = [],
  onFeedback,
  onContinueGenerating,
  onRetry,
  onEditRetry,
  currentPhaseName,
}: ChatFeedProps) {
  const [selectedImage, setSelectedImage] = useState<{ data: string; model?: string; alt: string } | null>(null);
  /* A modal <dialog> traps Tab, closes on Escape, returns focus to the
     thumbnail that opened it, and is display:none while closed — the four
     things the hand-rolled version was doing, except it never trapped Tab, so
     focus walked out of the lightbox into the conversation behind it. It also
     picks up the `html:has(dialog[open])` scroll lock in globals.css, which a
     plain overlay div could not: the feed scrolled behind the open image and
     the page was left somewhere else once it closed. Same pattern as
     SiteHeader's nav drawer. */
  const lightboxRef = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const el = lightboxRef.current;
    if (!el) return;
    if (selectedImage && !el.open) el.showModal();
    if (!selectedImage && el.open) el.close();
  }, [selectedImage]);
  // Track how many phases are allowed to render for each assistant message.
  // Key: message id, Value: number of visible phases (default 1 so first phase shows immediately)
  const [visiblePhaseCounts, setVisiblePhaseCounts] = useState<Record<string, number>>({});

  const handlePhaseComplete = useCallback((msgId: string, phaseIndex: number) => {
    setVisiblePhaseCounts((prev) => {
      const current = prev[msgId] ?? 1;
      // Only advance if this is the currently visible phase
      if (phaseIndex === current - 1) {
        return { ...prev, [msgId]: current + 1 };
      }
      return prev;
    });
  }, []);

  const getDownloadName = useCallback((model?: string) => {
    const suffix = (model || 'generated-image').replace(/[^a-z0-9_-]+/gi, '-').replace(/^-+|-+$/g, '').toLowerCase();
    return `${suffix || 'generated-image'}.png`;
  }, []);

  const lastAssistant = messages.filter((m) => m.role === 'assistant').at(-1);
  const liveText = currentPhaseName
    ? `Running ${currentPhaseName}`
    : lastAssistant?.isStreaming
      ? 'Thinking…'
      : '';

  return (
    /* The column lives here, not on each message. Previously the feed was
       full-bleed and every child set its own max-width, so an assistant turn
       centred itself while the user bubble beside it aligned to the right
       edge of a 1440px window — the two never shared a rule. */
    <div className="relative mx-auto flex w-full max-w-[var(--width-chat)] flex-col gap-[var(--space-6)] px-[var(--gutter)] py-[var(--space-6)]">
      {/* ARIA live region for screen readers */}
      <div aria-live="polite" aria-atomic="true" className="sr-only">
        {liveText}
      </div>
      {messages.map((msg, i) => {
        // A run refused before any reply leaves its streaming placeholder
        // empty. Rendering it put a Copy button that copied nothing between
        // the prompt and the error; the error message says all there is.
        if (
          msg.role === 'assistant' &&
          !msg.isStreaming &&
          !msg.content?.trim() &&
          !msg.phases?.length &&
          !msg.images?.length
        ) {
          return null;
        }
        if (msg.role === 'user') {
          return (
            <div
              key={msg.id}
              data-turn
              className={cn('flex w-full scroll-mt-[var(--space-6)] flex-col items-end gap-[var(--space-2)]', ENTER)}
              style={enterDelay(i)}
            >
              {msg.attachments && msg.attachments.length > 0 && (
                <div className="flex flex-wrap justify-end gap-[var(--space-2)] px-[var(--space-1)]">
                  {msg.attachments.map((att) => (
                    <div
                      key={att.id}
                      className="inline-flex items-center gap-[var(--space-2)] rounded-[var(--radius)] border border-[var(--border)] bg-[var(--surface-2)] px-[var(--space-3)] py-[var(--space-1)] text-[length:var(--text-sm)] leading-[var(--lh-ui)] text-[var(--text-muted)]"
                    >
                      {att.previewUrl ? (
                        <img src={att.previewUrl} alt="" className="h-5 w-5 rounded-[var(--radius-sm)] object-cover" />
                      ) : (
                        <FileText className="h-4 w-4 shrink-0" aria-hidden="true" />
                      )}
                      <span className="max-w-[18ch] truncate" title={att.name}>{att.name}</span>
                      <span className="nums-tabular font-mono text-[length:var(--text-2xs)] text-[var(--text-muted)]">
                        {(att.size / 1024 / 1024).toFixed(1)}MB
                      </span>
                    </div>
                  ))}
                </div>
              )}
              <ChatMessage role="user">{msg.content}</ChatMessage>
            </div>
          );
        }
        if (msg.role === 'error') {
          const question = messages.slice(0, i).findLast((m) => m.role === 'user');
          // Sent files are not kept, so a one-click retry would run without them.
          const canRetry = msg.errorRetryable && question && !question.attachments?.length;
          return (
            <div key={msg.id} className={cn('flex w-full justify-start', ENTER)} style={enterDelay(i)}>
              <ErrorMessage
                content={msg.content}
                errorType={msg.errorType}
                retryable={msg.errorRetryable}
                onRetry={onRetry && canRetry ? () => onRetry(question) : undefined}
                onEditRetry={onEditRetry && question ? () => onEditRetry(question) : undefined}
              />
            </div>
          );
        }
        if (msg.role === 'info') {
          const isEnhancedPrompt = msg.meta?.enhanced;
          if (isEnhancedPrompt) {
            return (
              <div key={msg.id} className={cn('flex w-full justify-center', ENTER)} style={enterDelay(i)}>
                <div className="w-full max-w-[var(--width-content)] rounded-[var(--radius)] border border-[var(--border)] bg-[var(--surface-2)] px-[var(--space-4)] py-[var(--space-3)]">
                  <div className="mb-[var(--space-2)] flex items-center gap-[var(--space-2)] text-[length:var(--text-xs)] font-medium leading-[var(--lh-ui)] text-[var(--text-muted)]">
                    <Sparkles className="h-3.5 w-3.5" aria-hidden="true" />
                    Prompt Enhanced
                  </div>
                  <div className="mb-[var(--space-2)] text-[length:var(--text-sm)] leading-[var(--lh-body)] text-[var(--text-muted)] line-through">
                    {msg.meta?.original}
                  </div>
                  <div className="text-[length:var(--text-sm)] font-medium leading-[var(--lh-body)] text-[var(--text)]">
                    {msg.meta?.enhanced}
                  </div>
                </div>
              </div>
            );
          }
          return (
            <div key={msg.id} className={cn('flex w-full justify-center', ENTER)} style={enterDelay(i)}>
              <div role="status" className="max-w-[min(100%,var(--measure))] rounded-[var(--radius-pill)] border border-[var(--border)] bg-[var(--surface-2)] px-[var(--space-4)] py-[var(--space-2)] text-[length:var(--text-sm)] leading-[var(--lh-ui)] text-[var(--text-muted)]">
                {msg.content}
              </div>
            </div>
          );
        }

        const visibleCount = visiblePhaseCounts[msg.id] ?? 1;
        const phases = msg.phases || [];
        const visiblePhases = phases.slice(0, visibleCount);
        const forceOpen = phaseOpenMode === 'expand' ? true : phaseOpenMode === 'collapse' ? false : null;
        // Answer first once the run is done; while it streams, pipeline order.
        const found = msg.isStreaming ? null : findAnswer(phases);

        return (
          <div key={msg.id} className={cn('flex w-full flex-col items-center', ENTER)} style={enterDelay(i)}>
            <ChatMessage role="assistant">
              {msg.memoryCount !== undefined && msg.memoryCount > 0 && (
                <MemoryBadge count={msg.memoryCount} />
              )}
              {msg.loadingKind === 'image-generation' ? (
                <ImageGenerationIndicator prompt={msg.loadingPrompt} />
              ) : msg.isStreaming && (
                <RunProgress
                  method={msg.method}
                  methodNote={msg.methodNote}
                  phases={phases}
                  currentPhase={msg.currentPhase}
                  currentPhaseName={msg.currentPhaseName}
                  models={msg.phaseModels}
                  agents={msg.activeAgents}
                  researchSteps={msg.researchSteps}
                  startedAt={msg.startedAt}
                  errorPhases={errorPhases}
                />
              )}
              {msg.images && msg.images.length > 0 && (
                <div className="mb-[var(--space-4)] grid w-full gap-[var(--space-4)] [grid-template-columns:repeat(auto-fit,minmax(min(100%,var(--width-card-min)),1fr))]">
                  {msg.images.map((img, idx) => (
                    <figure
                      key={idx}
                      className="overflow-hidden rounded-[var(--radius)] border border-[var(--border)] bg-[var(--surface-2)] shadow-[var(--shadow)]"
                    >
                      <button
                        type="button"
                        onClick={() => setSelectedImage({ data: img.data, model: img.model, alt: `Generated image ${idx + 1}` })}
                        className="block w-full cursor-zoom-in"
                        aria-label={`Open generated image ${idx + 1} at full size`}
                      >
                        <img
                          src={img.data}
                          alt={`Generated image ${idx + 1}`}
                          className="h-full w-full max-h-[var(--image-max-h)] object-contain"
                          loading="lazy"
                        />
                      </button>
                      <figcaption className="flex flex-wrap items-center justify-between gap-[var(--space-3)] border-t border-[var(--border)] px-[var(--space-3)] py-[var(--space-2)] text-[length:var(--text-xs)] leading-[var(--lh-ui)] text-[var(--text-muted)]">
                        <span className="min-w-0 [overflow-wrap:anywhere]">
                          LLM model used:{' '}
                          <span className="font-mono font-medium text-[var(--text)]">{img.model || 'unknown'}</span>
                        </span>
                        <a
                          href={img.data}
                          download={getDownloadName(img.model)}
                          onClick={(event) => event.stopPropagation()}
                          className="inline-flex min-h-[var(--space-10)] shrink-0 items-center gap-[var(--space-1)] rounded-[var(--radius-pill)] border border-[var(--border)] px-[var(--space-3)] font-sans text-[length:var(--text-2xs)] font-medium text-[var(--text)] transition-colors duration-[var(--dur-micro)] hover:border-[var(--border-strong)] hover:bg-[var(--surface)]"
                        >
                          <Download className="h-3 w-3" aria-hidden="true" />
                          Download
                        </a>
                      </figcaption>
                    </figure>
                  ))}
                </div>
              )}
              {msg.widgets && msg.widgets.length > 0 && (
                <div className="mb-[var(--space-4)] flex w-full flex-col gap-[var(--space-3)]">
                  {msg.widgets.map((widget, idx) => (
                    <WidgetRenderer key={idx} widget={widget} />
                  ))}
                </div>
              )}
              {msg.isStreaming && msg.streamingContent ? (
                <div className="prose-serif prose-measure mt-[var(--space-4)] whitespace-pre-wrap text-[var(--text)]">
                  {msg.streamingContent}
                  <span
                    className="ml-0.5 inline-block h-[1em] w-0.5 animate-cursor-blink rounded-[var(--radius-sm)] bg-[var(--accent)] align-middle"
                    aria-hidden="true"
                  />
                </div>
              ) : msg.streamingContent ? (
                <div className="prose-serif prose-measure">
                  <StreamingMarkdown text={msg.streamingContent} isStreaming={false} />
                </div>
              ) : found ? (
                <AnswerFirstRun
                  found={found}
                  phases={phases}
                  forceOpen={forceOpen}
                  errorPhases={errorPhases}
                  duration={msg.duration}
                  cost={msg.cost}
                />
              ) : msg.isStreaming ? null : phases.length > 0 ? (
                <div className="w-full">
                  {visiblePhases.map((phase, idx) => {
                    return (
                      <div
                        key={`${msg.id}-${phase.phase}-${idx}`}
                        className="animate-phase-reveal motion-reduce:animate-none"
                        style={{ animationDelay: `calc(var(--stagger-step) * ${Math.min(idx, 4)})` }}
                      >
                        <PhaseRenderer
                          phase={phase}
                          onComplete={() => handlePhaseComplete(msg.id, idx)}
                          forceOpen={forceOpen}
                          errorPhases={errorPhases}
                        />
                      </div>
                    );
                  })}
                </div>
              ) : (
                <div className="prose-serif prose-measure">
                  <MarkdownRenderer>{msg.content || ' '}</MarkdownRenderer>
                </div>
              )}
            </ChatMessage>
            {/* Copy and rate a finished run only: mid-run there is nothing whole to copy. */}
            {msg.role === 'assistant' && !msg.isStreaming && (
              <>
                <MessageActions
                  content={msg.isStreaming ? (msg.streamingContent || msg.content) : msg.content}
                  answer={found ? answerMarkdown(found) : undefined}
                  tokens={msg.isStreaming ? undefined : msg.tokens}
                  cost={msg.isStreaming ? undefined : msg.cost}
                  messageId={msg.id}
                  onFeedback={msg.isStreaming ? undefined : onFeedback}
                />
                {msg.id === messages.filter((m) => m.role === 'assistant' && !m.isStreaming).at(-1)?.id &&
                  !messages.some((m) => m.isStreaming) &&
                  msg.phases?.some((p) => p.name?.toLowerCase().includes('synthesis')) && (
                  <ContinueButton onContinue={onContinueGenerating} />
                )}
              </>
            )}
          </div>
        );
      })}

      {/* No `display` utility on the <dialog> itself — setting one overrides the
          UA's `display:none` and leaves the closed dialog on screen. The scrim
          is a child that does the centring instead, exactly as SiteHeader does. */}
      <dialog
        ref={lightboxRef}
        aria-label="Generated image preview"
        onClose={() => setSelectedImage(null)}
        onClick={(event) => { if (event.target === event.currentTarget) setSelectedImage(null); }}
        className="m-0 h-full max-h-none w-full max-w-none border-0 bg-[var(--overlay)] p-0 text-[var(--text)]"
      >
        <div
          className="flex h-full items-center justify-center p-[var(--space-4)]"
          onClick={(event) => { if (event.target === event.currentTarget) setSelectedImage(null); }}
        >
          {/* Entry animation only. The old exit cross-fade required the node to
              stay painted while closed, which is what forced the hand-rolled
              inert/pointer-events dance in the first place. */}
          <div
            className="animate-phase-reveal relative flex max-h-full w-full max-w-[var(--width-wide)] flex-col overflow-hidden rounded-[var(--radius)] border border-[var(--border)] bg-[var(--surface)] shadow-[var(--shadow-lg)]"
          >
            <div className="flex items-center justify-between gap-[var(--space-3)] border-b border-[var(--border)] px-[var(--space-4)] py-[var(--space-3)]">
              <div className="min-w-0">
                <div className="text-[length:var(--text-xs)] font-semibold leading-[var(--lh-ui)] text-[var(--text-muted)]">
                  Generated image
                </div>
                <div className="text-[length:var(--text-sm)] [overflow-wrap:anywhere] leading-[var(--lh-ui)] text-[var(--text)]">
                  LLM model used:{' '}
                  <span className="font-mono">{selectedImage?.model || 'unknown'}</span>
                </div>
              </div>
              <div className="flex items-center gap-[var(--space-2)]">
                <a
                  href={selectedImage?.data}
                  download={getDownloadName(selectedImage?.model)}
                  className="inline-flex min-h-[var(--space-10)] items-center gap-[var(--space-2)] rounded-[var(--radius-pill)] border border-[var(--border)] px-[var(--space-3)] text-[length:var(--text-sm)] font-medium text-[var(--text)] transition-colors duration-[var(--dur-micro)] hover:border-[var(--border-strong)] hover:bg-[var(--surface-2)]"
                >
                  <Download className="h-3.5 w-3.5" aria-hidden="true" />
                  Download
                </a>
                <button
                  type="button"
                  onClick={() => setSelectedImage(null)}
                  className="min-touch rounded-[var(--radius-pill)] border border-[var(--border)] text-[var(--text)] transition-colors duration-[var(--dur-micro)] hover:bg-[var(--surface-2)]"
                  aria-label="Close image preview"
                >
                  <X className="h-4 w-4" aria-hidden="true" />
                </button>
              </div>
            </div>
            <div className="flex items-center justify-center bg-[var(--surface-2)] p-[var(--space-4)]">
              <img
                src={selectedImage?.data}
                alt={selectedImage?.alt ?? ''}
                className="max-h-[78vh] w-auto max-w-full object-contain"
              />
            </div>
          </div>
        </div>
      </dialog>

      {/* Sticky, not fixed: the scroller sets `contain: paint`, which makes it
          the containing block of a fixed child, so the button scrolled away
          with the text it floats over. */}
      <div className="pointer-events-none sticky bottom-[var(--space-4)] z-30 -mt-[var(--space-6)] flex h-0 items-end justify-center">
      <button
        type="button"
        onClick={onScrollToBottom}
        inert={!showNewContentIndicator}
        className={cn(
          'inline-flex min-h-[var(--space-10)] shrink-0 items-center rounded-[var(--radius-pill)] border border-[var(--border)] bg-[var(--surface)] px-[var(--space-4)] text-[length:var(--text-sm)] font-medium text-[var(--text)] shadow-[var(--shadow)] transition-[opacity,transform,background-color] duration-[var(--dur-state)] ease-[var(--ease-standard)] hover:bg-[var(--surface-2)]',
          showNewContentIndicator
            ? 'pointer-events-auto translate-y-0 opacity-100'
            : 'translate-y-4 opacity-0 pointer-events-none',
        )}
      >
        New content below ↓
      </button>
      </div>
    </div>
  );
}

export const ChatFeed = memo(ChatFeedComponent);
