'use client';

import { useState, useCallback, useEffect, useRef } from 'react';
import type { LoadStatus } from '@/hooks/useAsyncAction';
import { Brain, Search, BookOpen, Loader2, Zap, Clock, ChevronDown, ChevronUp } from 'lucide-react';
import { Tooltip } from '@/components/ui/Tooltip';
import { neuroRecall, neuroLearn, neuroSessions } from '@/lib/api-client';
import { isComposing } from '@/lib/utils';

interface RecallChunk {
  content: string;
  source: string;
  relevance: number;
}

interface SessionEntry {
  timestamp: string;
  prompt_preview: string;
  response_preview: string;
  session_id: string;
}

interface NeuroPanelProps {
  /** Conversation ID to scope Neuro memory to the current thread */
  conversationId?: string | null;
  /** The conversation's runs use only US and EU models, so its memory is in the Western store */
  western?: boolean;
  /** Last user message for manual Learn */
  lastUserPrompt?: string;
  /** Last assistant response for manual Neuro Learn */
  lastAssistantResponse?: string;
  /** The run that wrote that response */
  lastRunId?: string;
}

/** One feature's lifecycle and its own error: recall, learn and recent no longer share one (U9). */
interface Feature { status: LoadStatus; error: string | null }
const READY: Feature = { status: 'ok', error: null };
const LOADING: Feature = { status: 'loading', error: null };
const failed = (error: string): Feature => ({ status: 'error', error });

/** What the backend did with a Learn request (neuro/server.py ingest). */
const LEARN_STATUS: Record<string, string> = {
  learned: 'Learned successfully',
  already_saved: 'Already in memory: the run saved this answer',
  dropped_health: 'Not saved: health topics are never stored',
  dropped_erased: 'Not saved: your data was erased recently',
  dropped_anonymous: 'Not saved: start a conversation first',
};

export function NeuroPanel({ conversationId, western = false, lastUserPrompt, lastAssistantResponse, lastRunId }: NeuroPanelProps) {
  const isMounted = useRef(true);
  useEffect(() => {
    isMounted.current = true;
    return () => { isMounted.current = false; };
  }, []);

  const [activeTab, setActiveTab] = useState<'search' | 'recent'>('search');

  // ── Search state ──
  const [query, setQuery] = useState('');
  const [recallResults, setRecallResults] = useState<RecallChunk[]>([]);
  const [recall, setRecall] = useState<Feature>(READY);
  const recallLoading = recall.status === 'loading';

  // ── Learn state ──
  const [learn, setLearn] = useState<Feature>(READY);
  const learnLoading = learn.status === 'loading';
  const [learnStatus, setLearnStatus] = useState<string | null>(null);

  // ── Recent state ──
  const [recentEntries, setRecentEntries] = useState<SessionEntry[]>([]);
  // Starts `loading`: the recent tab fetches on mount, so an empty first render is not "no entries".
  const [recent, setRecent] = useState<Feature>(LOADING);
  const recentLoading = recent.status === 'loading';
  const [recentOffset, setRecentOffset] = useState(0);
  const [hasMore, setHasMore] = useState(false);
  const [expandedEntry, setExpandedEntry] = useState<number | null>(null);

  // The error shown is the active tab's own.
  const error = activeTab === 'search' ? (recall.error ?? learn.error) : recent.error;

  const handleRecall = useCallback(async () => {
    if (!query.trim()) return;
    setRecall(LOADING);
    setRecallResults([]);
    try {
      const data = await neuroRecall(query.trim(), conversationId || undefined, western);
      setRecallResults(data.chunks || []);
      setRecall(READY);
    } catch (err) {
      setRecall(failed(err instanceof Error ? err.message : 'Recall failed'));
    }
  }, [query, conversationId, western]);

  const handleLearn = useCallback(async () => {
    if (!lastUserPrompt || !lastAssistantResponse) {
      setLearn(failed('No conversation turn available to learn from'));
      return;
    }
    setLearn(LOADING);
    setLearnStatus(null);
    try {
      const data = await neuroLearn(lastUserPrompt, lastAssistantResponse, conversationId || undefined, lastRunId, western);
      setLearnStatus(LEARN_STATUS[data.status] ?? `Status: ${data.status}`);
      setTimeout(() => setLearnStatus(null), 3000);
      setLearn(READY);
    } catch (err) {
      setLearn(failed(err instanceof Error ? err.message : 'Learn failed'));
    }
  }, [lastUserPrompt, lastAssistantResponse, lastRunId, conversationId, western]);

  const loadRecent = useCallback(async (offset = 0) => {
    setRecent(LOADING);
    try {
      const data = await neuroSessions(conversationId || undefined, 10, offset, western);
      if (!isMounted.current) return;
      const entries = data.entries || [];
      if (offset === 0) {
        setRecentEntries(entries);
      } else {
        setRecentEntries((prev) => [...prev, ...entries]);
      }
      setHasMore(entries.length === 10);
      setRecentOffset(offset + entries.length);
      setRecent(READY);
    } catch (err) {
      if (!isMounted.current) return;
      setRecent(failed(err instanceof Error ? err.message : 'Failed to load recent memory'));
    }
  }, [conversationId, western]);

  // Self-contained rather than calling `loadRecent(0)`: an Effect must not
  // synchronously trigger a setState chain, which is what calling the (also
  // setState-ing) `loadRecent` from here would do. `loadRecent` itself is
  // unchanged and still backs the "Load more" button below. See
  // https://react.dev/learn/you-might-not-need-an-effect#fetching-data.
  useEffect(() => {
    if (activeTab !== 'recent') return;
    let ignore = false;
    async function loadInitialPage() {
      setRecent(LOADING);
      try {
        const data = await neuroSessions(conversationId || undefined, 10, 0, western);
        if (ignore || !isMounted.current) return;
        const entries = data.entries || [];
        setRecentEntries(entries);
        setHasMore(entries.length === 10);
        setRecentOffset(entries.length);
        setRecent(READY);
      } catch (err) {
        if (ignore || !isMounted.current) return;
        setRecent(failed(err instanceof Error ? err.message : 'Failed to load recent memory'));
      }
    }
    loadInitialPage();
    return () => {
      ignore = true;
    };
  }, [activeTab, conversationId, western]);

  const canLearn = !!lastUserPrompt && !!lastAssistantResponse;

  return (
    <div className="flex flex-col gap-3">
      {/* Tab switcher */}
      <div className="flex gap-1">
        <button
          type="button"
          onClick={() => setActiveTab('search')}
          className={`flex flex-1 items-center justify-center gap-1.5 rounded-[var(--radius)] min-h-10 px-2 py-1.5 text-[length:var(--text-xs)] font-medium transition-colors ${
            activeTab === 'search'
              ? 'bg-[var(--surface-2)] text-[var(--text)]'
              : 'text-[var(--text-muted)] hover:bg-[var(--surface-2)]'
          }`}
        >
          <Search className="h-3.5 w-3.5" />
          Search
        </button>
        <button
          type="button"
          onClick={() => setActiveTab('recent')}
          className={`flex flex-1 items-center justify-center gap-1.5 rounded-[var(--radius)] min-h-10 px-2 py-1.5 text-[length:var(--text-xs)] font-medium transition-colors ${
            activeTab === 'recent'
              ? 'bg-[var(--surface-2)] text-[var(--text)]'
              : 'text-[var(--text-muted)] hover:bg-[var(--surface-2)]'
          }`}
        >
          <Clock className="h-3.5 w-3.5" />
          Recent
        </button>
      </div>

      {activeTab === 'search' ? (
        <>
          {/* Recall Section */}
          <div className="flex flex-col gap-2">
            <div className="flex items-center gap-1.5 text-[length:var(--text-xs)] font-medium text-[var(--text-muted)]">
              <Search className="h-3.5 w-3.5" />
              Recall Memory
            </div>
            <div className="flex gap-2">
              <input
                type="text"
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' && !isComposing(e.nativeEvent)) handleRecall();
                }}
                placeholder="Search past reasoning..."
                aria-label="Search past reasoning"
                className="h-10 min-w-0 flex-1 rounded-md border border-[var(--border)] bg-[var(--bg)] px-2.5 text-[length:var(--text-xs)] text-[var(--text)] placeholder:text-[var(--text-muted)] focus:border-[var(--border-strong)] focus:outline-none"
              />
              <button
                type="button"
                onClick={handleRecall}
                disabled={recallLoading || !query.trim()}
                className="inline-flex h-10 items-center gap-1 rounded-md border border-[var(--border)] bg-[var(--surface-2)] px-2.5 text-[length:var(--text-xs)] font-medium text-[var(--text)] transition-colors hover:bg-[var(--surface-3)] disabled:opacity-50"
              >
                {recallLoading ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Zap className="h-3.5 w-3.5" />}
                Recall
              </button>
            </div>
          </div>

          {/* Results */}
          {recallResults.length > 0 && (
            <div className="flex flex-col gap-2">
              {recallResults.map((chunk, idx) => (
                <div
                  key={idx}
                  className="rounded-[var(--radius-lg)] border border-[var(--border)] bg-[var(--surface-2)] p-2.5 text-[length:var(--text-xs)]"
                >
                  <div className="mb-1 flex items-center gap-2">
                    <span className="rounded-[var(--radius-sm)] bg-[var(--accent)] px-1.5 py-0.5 text-[length:var(--text-2xs)] font-medium text-[var(--accent-text)]">
                      {(chunk.relevance * 100).toFixed(0)}%
                    </span>
                    <Tooltip text={chunk.source}>
                      <span className="truncate text-[length:var(--text-2xs)] text-[var(--text-muted)]">
                        {chunk.source}
                      </span>
                    </Tooltip>
                  </div>
                  <div className="max-h-24 overflow-y-auto whitespace-pre-wrap text-[var(--text)] leading-relaxed">
                    {chunk.content}
                  </div>
                </div>
              ))}
            </div>
          )}

          {recallResults.length === 0 && !recallLoading && query && !recall.error && (
            <div className="text-[length:var(--text-xs)] text-[var(--text-muted)]">No memory chunks found.</div>
          )}

          {/* Learn Section */}
          <div className="mt-1 flex flex-col gap-2">
            <div className="flex items-center gap-1.5 text-[length:var(--text-xs)] font-medium text-[var(--text-muted)]">
              <BookOpen className="h-3.5 w-3.5" />
              Learn from Last Turn
            </div>
            <button
              type="button"
              onClick={handleLearn}
              disabled={learnLoading || !canLearn}
              className="inline-flex h-10 items-center justify-center gap-1.5 rounded-md border border-[var(--border)] bg-[var(--surface-2)] px-3 text-[length:var(--text-xs)] font-medium text-[var(--text)] transition-colors hover:bg-[var(--surface-3)] disabled:opacity-50"
            >
              {learnLoading ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Brain className="h-3.5 w-3.5" />}
              {canLearn ? 'Learn this turn' : 'No turn to learn'}
            </button>
            {learnStatus && (
              <div className="text-[length:var(--text-xs)] text-[var(--accent)]">{learnStatus}</div>
            )}
          </div>
        </>
      ) : (
        /* Recent tab */
        <div className="flex flex-col gap-2">
          <div className="flex items-center gap-1.5 text-[length:var(--text-xs)] font-medium text-[var(--text-muted)]">
            <Clock className="h-3.5 w-3.5" />
            Recent Memory
          </div>

          {recentEntries.length === 0 && !recentLoading && (
            <div className="text-[length:var(--text-xs)] text-[var(--text-muted)]">No recent entries found.</div>
          )}

          <div className="flex flex-col gap-2">
            {recentEntries.map((entry, idx) => (
              <div
                key={idx}
                className="rounded-[var(--radius-lg)] border border-[var(--border)] bg-[var(--surface-2)] p-2.5 text-[length:var(--text-xs)]"
              >
                <button
                  type="button"
                  onClick={() => setExpandedEntry(expandedEntry === idx ? null : idx)}
                  className="flex min-h-10 w-full items-center justify-between text-left"
                >
                  <span className="text-[length:var(--text-2xs)] text-[var(--text-muted)]">
                    {entry.timestamp ? new Date(entry.timestamp).toLocaleString() : 'Unknown time'}
                  </span>
                  {expandedEntry === idx ? (
                    <ChevronUp className="h-3.5 w-3.5 text-[var(--text-muted)]" />
                  ) : (
                    <ChevronDown className="h-3.5 w-3.5 text-[var(--text-muted)]" />
                  )}
                </button>
                <div className="mt-1 text-[var(--text)]">
                  <span className="font-medium">Q:</span> {entry.prompt_preview}
                </div>
                {expandedEntry === idx && (
                  <div className="mt-1 border-t border-[var(--border)] pt-1 text-[var(--text-subtle)]">
                    <span className="font-medium">A:</span> {entry.response_preview}
                  </div>
                )}
              </div>
            ))}
          </div>

          {hasMore && (
            <button
              type="button"
              onClick={() => loadRecent(recentOffset)}
              disabled={recentLoading}
              className="inline-flex h-10 items-center justify-center gap-1.5 rounded-md border border-[var(--border)] bg-[var(--surface-2)] px-3 text-[length:var(--text-xs)] font-medium text-[var(--text)] transition-colors hover:bg-[var(--surface-3)] disabled:opacity-50"
            >
              {recentLoading ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : 'Load more'}
            </button>
          )}
        </div>
      )}

      {/* Error */}
      {error && (
        <div className="rounded-[var(--radius)] border border-[var(--red-border)] bg-[var(--red-bg)] px-2.5 py-2 text-[length:var(--text-xs)] text-[var(--red)]">
          {error}
        </div>
      )}
    </div>
  );
}
