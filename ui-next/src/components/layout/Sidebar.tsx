'use client';

import React, { useEffect, useMemo, useRef, useState } from 'react';
import { useAppStore } from '@/stores/app-store';
import { ConversationSummary } from '@/lib/types';
import {
  Plus,
  PanelLeft,
  Trash2,
  Brain,
  History,
  Play,
  Search,
  CheckCircle2,
  AlertTriangle,
  HelpCircle,
  Loader2,
} from 'lucide-react';
import { NeuroPanel } from './NeuroPanel';
import { Tooltip } from '@/components/ui/Tooltip';
import { API, LIMITS } from '@/lib/config';
import { cn } from '@/lib/utils';

interface SidebarProps {
  conversations: ConversationSummary[];
  /** Set while older conversations are stored than the list holds. */
  onLoadMore?: () => void;
  loadingMore?: boolean;
  onLoad: (conv: ConversationSummary) => void;
  onDelete: (id: string) => void;
  onNew: () => void;
  onResume?: (conv: ConversationSummary) => void;
  conversationId?: string | null;
  /** The open conversation's last run was Western-only (its memory store is separate). */
  western?: boolean;
  lastUserPrompt?: string;
  lastAssistantResponse?: string;
  lastRunId?: string;
}

function formatDateGroup(dateStr: string): string {
  const date = new Date(dateStr);
  const now = new Date();
  const isSameDay = (a: Date, g: Date) =>
    a.getFullYear() === g.getFullYear() &&
    a.getMonth() === g.getMonth() &&
    a.getDate() === g.getDate();
  const yesterday = new Date(now);
  yesterday.setDate(yesterday.getDate() - 1);
  const startOfWeek = new Date(now);
  startOfWeek.setDate(now.getDate() - now.getDay());
  if (isSameDay(date, now)) return 'Today';
  if (isSameDay(date, yesterday)) return 'Yesterday';
  if (date >= startOfWeek) return 'This week';
  return 'Older';
}

function MemoryStatus() {
  // 'loading' is distinct from 'unknown': the old initial value was 'unknown',
  // which renders red "Memory unavailable", so every page load flashed a
  // failure state until /neuro/health resolved.
  const [status, setStatus] = useState<'loading' | 'ok' | 'degraded' | 'unknown'>('loading');
  useEffect(() => {
    let mounted = true;
    fetch(API.NEURO_HEALTH)
      .then((r) => { if (!r.ok) throw new Error(); return r.json(); })
      .then((d) => { if (mounted) setStatus(d.status === 'ok' ? 'ok' : 'degraded'); })
      .catch(() => { if (mounted) setStatus('unknown'); });
    return () => { mounted = false; };
  }, []);

  /* Shape carries the state as well as hue: a coloured dot alone is invisible
     to a red/green-blind user and to a monochrome print. */
  const { StatusIcon, statusTone, statusLabel } =
    status === 'ok'
      ? { StatusIcon: CheckCircle2, statusTone: 'text-[var(--text)]', statusLabel: 'Memory healthy' }
      : status === 'degraded'
      ? { StatusIcon: AlertTriangle, statusTone: 'text-[var(--text-muted)]', statusLabel: 'Memory degraded' }
      : status === 'loading'
      ? { StatusIcon: Loader2, statusTone: 'text-[var(--text-subtle)]', statusLabel: 'Checking memory…' }
      : { StatusIcon: HelpCircle, statusTone: 'text-[var(--red)]', statusLabel: 'Memory unavailable' };

  return (
    <Tooltip text={statusLabel}>
      <div className="flex cursor-default items-center gap-2 rounded-[var(--radius)] px-2 py-1.5 text-[length:var(--text-xs)] leading-[var(--lh-ui)] text-[var(--text-muted)]">
        <Brain className="h-3.5 w-3.5" aria-hidden="true" />
        <span>Memory</span>
        <StatusIcon className={cn('ml-auto h-3.5 w-3.5', statusTone)} aria-hidden="true" />
        <span className="sr-only">{statusLabel}</span>
      </div>
    </Tooltip>
  );
}

function SidebarComponent({
  conversations,
  onLoadMore,
  loadingMore,
  onLoad,
  onDelete,
  onNew,
  onResume,
  conversationId,
  western,
  lastUserPrompt,
  lastAssistantResponse,
  lastRunId,
}: SidebarProps) {
  const collapsed = useAppStore((s) => s.sidebarCollapsed);
  const toggleSidebar = useAppStore((s) => s.toggleSidebar);
  const neuroPanelOpen = useAppStore((s) => s.neuroPanelOpen);
  const toggleNeuroPanel = useAppStore((s) => s.toggleNeuroPanel);
  const [query, setQuery] = useState('');
  const [activeTag, setActiveTag] = useState<string | null>(null);
  const asideRef = useRef<HTMLElement>(null);
  const floatingRef = useRef<HTMLButtonElement>(null);
  const wasCollapsed = useRef(collapsed);

  /* Below `sm` the sidebar is a modal drawer over the conversation, so it has
     to behave like one: trap Tab, close on Escape, give focus back to whatever
     opened it. Above `sm` it is a static panel and none of that applies —
     hence the media query rather than a blanket trap.
     Capture phase + stopPropagation so Escape closes the drawer and does NOT
     also reach the global shortcut handler, which reads Escape as "stop the
     running pipeline".
     ponytail: the breakpoint is read once per open, not on resize — a resize
     mid-drawer is a device rotation away, and the backdrop still closes on tap. */
  useEffect(() => {
    const justOpened = wasCollapsed.current && !collapsed;
    wasCollapsed.current = collapsed;

    if (collapsed) return;
    if (!window.matchMedia('(max-width: 639px)').matches) return;

    const root = asideRef.current;
    const focusable = () =>
      Array.from(
        root?.querySelectorAll<HTMLElement>(
          'a[href], button:not([disabled]), input, select, textarea, [tabindex]:not([tabindex="-1"])',
        ) ?? [],
      ).filter((el) => el.offsetWidth > 0 || el.offsetHeight > 0);

    // Only pull focus when the drawer was actually opened — never on page load.
    if (justOpened) focusable()[0]?.focus();

    function onKeyDown(e: KeyboardEvent) {
      if (e.key === 'Escape') {
        e.preventDefault();
        e.stopPropagation();
        toggleSidebar();
        return;
      }
      if (e.key !== 'Tab') return;
      const items = focusable();
      if (items.length === 0) return;
      const first = items[0];
      const last = items[items.length - 1];
      if (e.shiftKey && document.activeElement === first) {
        e.preventDefault();
        last.focus();
      } else if (!e.shiftKey && document.activeElement === last) {
        e.preventDefault();
        first.focus();
      }
    }

    document.addEventListener('keydown', onKeyDown, true);
    return () => document.removeEventListener('keydown', onKeyDown, true);
  }, [collapsed, toggleSidebar]);

  /* Focus restore, on the CLOSE commit rather than the open effect's cleanup.
     The previous version snapshotted `document.activeElement` inside the open
     effect — but the only thing that opens the drawer on mobile is the
     floating toggle, which is rendered `{collapsed && …}`. React unmounts it
     before that effect runs, so the snapshot was already <body> and the
     restore was a no-op on the one path it existed for. Here the toggle has
     been re-mounted by the time this runs, so there is something to focus. */
  const wasOpen = useRef(!collapsed);
  const autoClosed = useRef(false);
  useEffect(() => {
    // Its own ref, not `wasCollapsed`: the trap effect above already writes
    // that one and runs first, so reading it here would always compare equal.
    const justClosed = wasOpen.current && collapsed;
    wasOpen.current = !collapsed;
    if (!justClosed) return;
    if (autoClosed.current) {
      autoClosed.current = false;
      return;
    }
    if (!window.matchMedia('(max-width: 639px)').matches) return;
    floatingRef.current?.focus();
  }, [collapsed]);

  /* A phone opens on the conversation, never on the drawer: the persisted
     "open" state is a desktop panel, and below `sm` it would cover the page
     on every load. Mount only. `autoClosed` tells the restore above this close
     was not the user's, so it does not pull focus onto the toggle on load.
     A flag, not a reset of `wasOpen`: StrictMode re-runs that effect and
     would set it back. */
  useEffect(() => {
    if (!window.matchMedia('(max-width: 639px)').matches) return;
    if (useAppStore.getState().sidebarCollapsed) return;
    autoClosed.current = true;
    toggleSidebar();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const methodTags = useMemo(
    () => Array.from(new Set(conversations.map((c) => c.method).filter(Boolean))),
    [conversations],
  );

  /* One row per conversation, dated by its latest turn but named by its first
     question: "And the cost?" says nothing about which conversation it is.
     Search reads every turn, so a follow-up is still a way to find it. */
  const filtered = useMemo(() => {
    const threads = new Map<string, { latest: ConversationSummary; first: ConversationSummary; text: string }>();
    conversations.forEach((c) => {
      const key = c.conversation_id || c.id;
      const thread = threads.get(key);
      if (!thread) {
        threads.set(key, { latest: c, first: c, text: c.problem });
        return;
      }
      const at = new Date(c.timestamp);
      if (at > new Date(thread.latest.timestamp)) thread.latest = c;
      if (at < new Date(thread.first.timestamp)) thread.first = c;
      thread.text += `\n${c.problem}`;
    });
    const needle = query.trim().toLowerCase();
    return Array.from(threads.values())
      .filter(({ latest, text }) =>
        (!needle || text.toLowerCase().includes(needle)) &&
        (!activeTag || latest.method === activeTag || latest.preset === activeTag))
      .map(({ latest, first }) => ({ conv: latest, name: first.problem }));
  }, [conversations, query, activeTag]);

  /** On a phone the drawer covers the conversation, so choosing one closes it. */
  const closeDrawer = () => {
    if (window.matchMedia('(max-width: 639px)').matches && !useAppStore.getState().sidebarCollapsed) toggleSidebar();
  };

  const grouped = useMemo(() => {
    const map = new Map<string, typeof filtered>();
    filtered.forEach((c) => {
      const g = formatDateGroup(c.conv.timestamp);
      if (!map.has(g)) map.set(g, []);
      map.get(g)!.push(c);
    });
    return ['Today', 'Yesterday', 'This week', 'Older']
      .filter((g) => map.has(g))
      .map((g) => ({ group: g, items: map.get(g)! }));
  }, [filtered]);

  return (
    <>
      {/* Mobile backdrop */}
      {!collapsed && (
        <div
          className="fixed inset-0 z-40 bg-[var(--scrim)] backdrop-blur-sm sm:hidden"
          onClick={toggleSidebar}
          aria-hidden="true"
        />
      )}

      <aside
        ref={asideRef}
        id="app-sidebar"
        aria-label="Conversations"
        /* Collapsed is `w-0 overflow-hidden`, which hides the panel visually but
           leaves every control in the tag order — Tag walked through an invisible
           sidebar. `inert` takes the whole subtree out of focus and a11y. */
        inert={collapsed}
        className={cn(
          'fixed left-0 top-0 z-50 flex h-full flex-col bg-[var(--sidebar-bg)] transition-[width] duration-[var(--dur-scene)] ease-[var(--ease-entrance)] sm:static',
          collapsed ? 'w-0 overflow-hidden' : 'w-[var(--sidebar-w)]',
        )}
      >
        {/* Header — the rail owns its own ground, so nothing here needs a
            border or a filled button to separate itself from the page. */}
        <div className="flex items-center justify-between gap-1 px-2 pb-1 pt-2">
          <Tooltip control text="Collapse sidebar">
            <button
              type="button"
              onClick={toggleSidebar}
              className="flex h-10 w-10 cursor-pointer items-center justify-center rounded-[var(--radius)] text-[var(--text-muted)] transition-colors duration-[var(--dur-micro)] ease-[var(--ease-standard)] hover:bg-[var(--sidebar-hover)] hover:text-[var(--text)]"
              aria-label="Collapse sidebar"
              aria-expanded={!collapsed}
              aria-controls="app-sidebar"
            >
              <PanelLeft className="h-4 w-4" aria-hidden="true" />
            </button>
          </Tooltip>
        </div>

        <div className="px-2 pb-2">
          <button
            type="button"
            onClick={() => { onNew(); closeDrawer(); }}
            className="flex h-10 w-full cursor-pointer items-center gap-2 rounded-[var(--radius)] px-2 text-left text-[length:var(--text-sm)] font-medium leading-[var(--lh-ui)] text-[var(--accent)] transition-colors duration-[var(--dur-micro)] ease-[var(--ease-standard)] hover:bg-[var(--sidebar-hover)]"
          >
            <Plus className="h-4 w-4 shrink-0" aria-hidden="true" />
            New problem
          </button>

          {/* History / Memory: two peer views of the rail, so they read as a
              segmented control rather than two more buttons in a stack. */}
          <div className="mt-1 flex gap-0.5 rounded-[var(--radius)] bg-[var(--sidebar-hover)] p-0.5">
            <button
              type="button"
              onClick={() => neuroPanelOpen && toggleNeuroPanel()}
              aria-pressed={!neuroPanelOpen}
              className={cn(
                'flex h-10 flex-1 cursor-pointer items-center justify-center gap-1.5 rounded-[var(--radius-sm)] px-2 text-[length:var(--text-xs)] font-medium leading-[var(--lh-ui)] transition-colors duration-[var(--dur-state)] ease-[var(--ease-standard)]',
                !neuroPanelOpen
                  ? 'bg-[var(--surface)] text-[var(--text)] shadow-[var(--shadow)]'
                  : 'text-[var(--text-muted)] hover:text-[var(--text)]',
              )}
            >
              <History className="h-3.5 w-3.5" aria-hidden="true" />
              History
            </button>
            <button
              type="button"
              onClick={() => !neuroPanelOpen && toggleNeuroPanel()}
              aria-pressed={neuroPanelOpen}
              className={cn(
                'flex h-10 flex-1 cursor-pointer items-center justify-center gap-1.5 rounded-[var(--radius-sm)] px-2 text-[length:var(--text-xs)] font-medium leading-[var(--lh-ui)] transition-colors duration-[var(--dur-state)] ease-[var(--ease-standard)]',
                neuroPanelOpen
                  ? 'bg-[var(--surface)] text-[var(--text)] shadow-[var(--shadow)]'
                  : 'text-[var(--text-muted)] hover:text-[var(--text)]',
              )}
            >
              <Brain className="h-3.5 w-3.5" aria-hidden="true" />
              Memory
            </button>
          </div>
        </div>

        <div className="flex flex-1 flex-col gap-3 overflow-y-auto px-2 pb-2 scrollbar-thin">
          {neuroPanelOpen ? (
            <NeuroPanel
              conversationId={conversationId}
              western={western}
              lastUserPrompt={lastUserPrompt}
              lastAssistantResponse={lastAssistantResponse}
              lastRunId={lastRunId}
            />
          ) : (
            <>
              {/* Search */}
              <div className="relative">
                <Search className="pointer-events-none absolute left-3 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-[var(--text-muted)]" aria-hidden="true" />
                <input
                  type="search"
                  value={query}
                  onChange={(e) => setQuery(e.target.value)}
                  placeholder="Search conversations…"
                  aria-label="Search conversations"
                  className="input-smooth h-10 w-full rounded-[var(--radius)] border border-transparent bg-[var(--sidebar-field)] pl-9 pr-3 text-[length:var(--text-sm)] pointer-coarse:text-[length:var(--text-base)] leading-[var(--lh-ui)] text-[var(--text)] placeholder:text-[var(--text-muted)] focus:border-[var(--border-strong)]"
                />
              </div>

              {/* Method filter tags */}
              {methodTags.length > 0 && (
                <div className="flex flex-wrap gap-1.5">
                  {activeTag && (
                    <button
                      type="button"
                      onClick={() => setActiveTag(null)}
                      className="flex h-10 cursor-pointer items-center rounded-[var(--radius-pill)] px-3 text-[length:var(--text-xs)] leading-[var(--lh-ui)] text-[var(--text-muted)] transition-colors duration-[var(--dur-micro)] ease-[var(--ease-standard)] hover:bg-[var(--sidebar-hover)] hover:text-[var(--text)]"
                    >
                      Clear ×
                    </button>
                  )}
                  {methodTags.slice(0, LIMITS.maxTagDisplay).map((tag) => (
                    <button
                      key={String(tag)}
                      type="button"
                      onClick={() => setActiveTag(tag === activeTag ? null : tag ?? null)}
                      aria-pressed={activeTag === tag}
                      className={cn(
                        'flex h-10 cursor-pointer items-center rounded-[var(--radius-pill)] px-3 text-[length:var(--text-xs)] leading-[var(--lh-ui)] font-medium transition-colors duration-[var(--dur-state)] ease-[var(--ease-standard)]',
                        activeTag === tag
                          ? 'bg-[var(--accent)] text-[var(--accent-text)]'
                          : 'bg-[var(--sidebar-hover)] text-[var(--text-muted)] hover:bg-[var(--sidebar-active)] hover:text-[var(--text)]',
                      )}
                    >
                      {String(tag).replace(/_/g, '-')}
                    </button>
                  ))}
                </div>
              )}

              {/* Empty state */}
              {filtered.length === 0 && (
                /* One plain line at the list's own edge, not a centred icon
                   and two captions. A search with no hits says so, rather
                   than claiming there is no history at all. --text-muted, not
                   --text-subtle: subtle measures 4.29:1 on --sidebar-bg. */
                <p className="px-[var(--space-2)] py-[var(--space-4)] text-[length:var(--text-sm)] leading-[var(--lh-ui)] text-[var(--text-muted)]">
                  {query.trim() || activeTag ? 'Nothing matches this search.' : 'Problems you run are listed here.'}
                </p>
              )}

              {/* Grouped list */}
              <div className="flex flex-col gap-5">
                {grouped.map(({ group, items }) => (
                  <div key={group}>
                    <div className="mb-1 px-2 text-[length:var(--text-xs)] font-medium leading-[var(--lh-ui)] text-[var(--text-muted)]">
                      {group}
                    </div>
                    <div className="flex flex-col gap-0.5">
                      {items.map(({ conv, name }) => {
                        const title =
                          name.length > LIMITS.titleTruncateChars
                            ? name.slice(0, LIMITS.titleTruncateChars) + '…'
                            : name;
                        const isCurrent =
                          !!conversationId &&
                          (conv.conversation_id === conversationId || conv.id === conversationId);
                        return (
                          /* The row used to be role="button" with two real
                             buttons inside it. `button` has presentational
                             children in ARIA, so Resume and Delete were
                             stripped from the a11y tree entirely. A plain
                             container with a real button for the title fixes
                             that and hands back native Enter/Space, so the
                             hand-rolled onKeyDown and both stopPropagation
                             calls go away with it. */
                          <div
                            key={conv.id}
                            className={cn(
                              'group relative flex items-center rounded-[var(--radius)]',
                              'transition-colors duration-[var(--dur-state)] ease-[var(--ease-standard)]',
                              isCurrent
                                ? 'bg-[var(--sidebar-active)]'
                                : 'hover:bg-[var(--sidebar-hover)]',
                            )}
                          >
                            {/* `title` rather than <Tooltip>: Tooltip wraps its
                                children in a focusable span, which on a real
                                button is a duplicate tab stop — three per row.
                                The native tooltip also renders in the top
                                layer, so it is not clipped by this scroller.
                                aria-label carries the untruncated problem and
                                still contains the visible text (WCAG 2.5.3). */}
                            <button
                              type="button"
                              onClick={() => { onLoad(conv); closeDrawer(); }}
                              aria-current={isCurrent ? 'true' : undefined}
                              aria-label={name}
                              title={name}
                              className={cn(
                                'flex h-10 w-full cursor-pointer items-center rounded-[var(--radius)] px-2 text-left',
                                'text-[length:var(--text-sm)] leading-[var(--lh-ui)]',
                                onResume && conv.pipeline_id && conv.kind === 'pipeline'
                                  ? 'pointer-coarse:pr-[var(--space-20)]'
                                  : 'pointer-coarse:pr-[var(--space-10)]',
                                isCurrent
                                  ? 'font-medium text-[var(--text)]'
                                  : 'text-[var(--text-2)] group-hover:text-[var(--text)]',
                              )}
                            >
                              <span className="truncate">{title}</span>
                            </button>

                            {/* Actions float over the row's tail rather than
                                taking layout width, so the title measures the
                                same hovered or not — as a flex sibling it made
                                every title re-truncate on hover. A touch
                                screen has no hover, so there they always show
                                and the title makes room. */}
                            <div
                              className={cn(
                                'pointer-events-none absolute inset-y-0 right-0 flex items-center rounded-r-[var(--radius)] pl-2 opacity-0',
                                'transition-opacity duration-[var(--dur-micro)] ease-[var(--ease-standard)]',
                                'focus-within:pointer-events-auto focus-within:opacity-100 group-hover:pointer-events-auto group-hover:opacity-100',
                                'pointer-coarse:pointer-events-auto pointer-coarse:bg-transparent pointer-coarse:opacity-100',
                                isCurrent ? 'bg-[var(--sidebar-active)]' : 'bg-[var(--sidebar-hover)]',
                              )}
                            >
                              {onResume && conv.pipeline_id && conv.kind === 'pipeline' && (
                                <button
                                  type="button"
                                  onClick={() => { onResume(conv); closeDrawer(); }}
                                  title="Resume pipeline"
                                  className="flex h-10 w-10 cursor-pointer items-center justify-center rounded-[var(--radius)] text-[var(--text-muted)] transition-colors duration-[var(--dur-micro)] ease-[var(--ease-standard)] hover:text-[var(--accent)]"
                                  aria-label={`Resume pipeline for "${title}"`}
                                >
                                  <Play className="h-4 w-4" aria-hidden="true" />
                                </button>
                              )}
                              <button
                                type="button"
                                onClick={() => {
                                  if (window.confirm(`Delete the whole conversation "${title}"? Every question and answer in it is removed from this device. This cannot be undone.`)) onDelete(conv.id);
                                }}
                                title="Delete conversation"
                                className="flex h-10 w-10 cursor-pointer items-center justify-center rounded-[var(--radius)] text-[var(--text-muted)] transition-colors duration-[var(--dur-micro)] ease-[var(--ease-standard)] hover:text-[var(--red)]"
                                aria-label={`Delete conversation "${title}"`}
                              >
                                <Trash2 className="h-4 w-4" aria-hidden="true" />
                              </button>
                            </div>
                          </div>
                        );
                      })}
                    </div>
                  </div>
                ))}
              </div>

              {onLoadMore && (
                <button
                  type="button"
                  onClick={onLoadMore}
                  disabled={loadingMore}
                  className="flex h-10 w-full shrink-0 cursor-pointer items-center rounded-[var(--radius)] px-2 text-left text-[length:var(--text-sm)] leading-[var(--lh-ui)] text-[var(--text-muted)] transition-colors duration-[var(--dur-micro)] ease-[var(--ease-standard)] hover:bg-[var(--sidebar-hover)] hover:text-[var(--text)]"
                >
                  {loadingMore ? 'Loading…' : 'Load older conversations'}
                </button>
              )}
            </>
          )}
        </div>

        {/* Footer */}
        <div className="border-t border-[var(--border)] p-2">
          <MemoryStatus />
        </div>
      </aside>

      {/* Floating toggle when collapsed */}
      {collapsed && (
        <button
          ref={floatingRef}
          type="button"
          onClick={toggleSidebar}
          aria-label="Open sidebar"
          aria-expanded={!collapsed}
          aria-controls="app-sidebar"
          title="Open sidebar"
          /* Was `hidden sm:flex`, which left phone users with no way to
             reopen the drawer once closed. Top-left at every width: the chat
             header makes room for it (`ml-14`). Mid-edge sat on top of the
             centred composer on a phone. */
          className="fixed left-3 top-[var(--space-2)] z-50 flex h-11 w-11 cursor-pointer items-center justify-center rounded-[var(--radius)] border border-[var(--border)] bg-[var(--surface)] text-[var(--text-muted)] transition-colors duration-[var(--dur-micro)] ease-[var(--ease-standard)] hover:border-[var(--border-strong)] hover:bg-[var(--surface-2)] hover:text-[var(--text)]"
        >
          <PanelLeft className="h-4 w-4" aria-hidden="true" />
        </button>
      )}
    </>
  );
}

export const Sidebar = React.memo(SidebarComponent, (prev, next) => {
  return (
    // By identity: a full page keeps its length when a row is added or deleted.
    prev.conversations === next.conversations &&
    !prev.onLoadMore === !next.onLoadMore &&
    prev.loadingMore === next.loadingMore &&
    prev.conversationId === next.conversationId &&
    prev.western === next.western &&
    prev.lastUserPrompt === next.lastUserPrompt &&
    prev.lastAssistantResponse === next.lastAssistantResponse &&
    prev.lastRunId === next.lastRunId
  );
});
