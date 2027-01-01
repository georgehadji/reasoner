'use client';

import { useState, useEffect, useRef, useMemo } from 'react';
import { useRouter } from 'next/navigation';
import {
  Sparkles,
  Trash2,
  PanelLeft,
  Brain,
  Copy,
  ArrowUpCircle,
  Command,
  CreditCard,
  Info,
  DatabaseZap,
} from 'lucide-react';
import { cn, isComposing } from '@/lib/utils';
import { isEnabled } from '@/hooks/useFeatureFlags';

interface CommandItem {
  id: string;
  label: string;
  icon: React.ReactNode;
  shortcut?: string;
  action: () => void;
}

interface CommandPaletteProps {
  isOpen: boolean;
  onClose: () => void;
  onNew: () => void;
  onClearComposer: () => void;
  onToggleSidebar: () => void;
  onToggleNeuro: () => void;
  onToggleTier: () => void;
  tier: string;
  onCopyLastResponse: () => void;
  /** Server-wide cache clear (DELETE /api/cache). Lives here, not in the
   *  sidebar footer, so a destructive action is never one stray tap away. */
  onClearCache?: () => void;
  recentCommands?: string[];
  onRecordCommand?: (id: string) => void;
}

export function CommandPalette({
  isOpen,
  onClose,
  onNew,
  onClearComposer,
  onToggleSidebar,
  onToggleNeuro,
  onToggleTier,
  tier,
  onCopyLastResponse,
  onClearCache,
  recentCommands = [],
  onRecordCommand,
}: CommandPaletteProps) {
  const inputRef = useRef<HTMLInputElement>(null);
  const [query, setQuery] = useState('');
  const [selectedIndex, setSelectedIndex] = useState(0);
  // Each opening starts from an empty search. Reset while rendering, when
  // `isOpen` turns true, rather than in the effect below (a second render).
  const [wasOpen, setWasOpen] = useState(isOpen);
  if (isOpen !== wasOpen) {
    setWasOpen(isOpen);
    if (isOpen) {
      setQuery('');
      setSelectedIndex(0);
    }
  }
  const router = useRouter();

  const commands: CommandItem[] = useMemo(
    () => [
      { id: 'new', label: 'New problem', icon: <Sparkles className="h-4 w-4" />, action: onNew },
      { id: 'clear', label: 'Clear composer', icon: <Trash2 className="h-4 w-4" />, shortcut: 'Ctrl+L', action: onClearComposer },
      { id: 'sidebar', label: 'Toggle sidebar', icon: <PanelLeft className="h-4 w-4" />, shortcut: 'B', action: onToggleSidebar },
      { id: 'neuro', label: 'Open Neuro panel', icon: <Brain className="h-4 w-4" />, action: onToggleNeuro },
      { id: 'tier', label: tier === 'premium' ? 'Switch to Budget' : 'Switch to Premium', icon: <ArrowUpCircle className="h-4 w-4" />, action: onToggleTier },
      { id: 'copy', label: 'Copy last response', icon: <Copy className="h-4 w-4" />, shortcut: 'Ctrl+Shift+C', action: onCopyLastResponse },
      { id: 'pricing', label: 'View Pricing', icon: <CreditCard className="h-4 w-4" />, action: () => { onClose(); router.push('/pricing'); } },
      { id: 'about', label: 'About Reasoner', icon: <Info className="h-4 w-4" />, action: () => { onClose(); router.push('/about'); } },
      { id: 'settings', label: 'Account Settings', icon: <Command className="h-4 w-4" />, action: () => { onClose(); router.push('/settings'); } },
      ...(onClearCache
        ? [{ id: 'clear-cache', label: 'Clear server cache', icon: <DatabaseZap className="h-4 w-4" />, action: onClearCache }]
        : []),
    ],
    [onNew, onClearComposer, onToggleSidebar, onToggleNeuro, onToggleTier, tier, onCopyLastResponse, onClearCache, router, onClose]
  );

  const filtered = useMemo(() => {
    const q = query.toLowerCase().trim();
    if (!q) return commands;
    return commands.filter((c) => c.label.toLowerCase().includes(q));
  }, [commands, query]);

  /* A modal <dialog>, as ShortcutModal uses: the browser traps Tab, turns
     Escape into a close, and keeps the closed palette out of focus and the
     accessibility tree. */
  const dialogRef = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const el = dialogRef.current;
    if (!el) return;
    if (!isOpen) {
      if (el.open) el.close();
      return;
    }
    const opener = document.activeElement as HTMLElement | null;
    if (!el.open) el.showModal();
    inputRef.current?.focus();
    return () => {
      // Hand focus back to the opener, unless the command just run moved it.
      const active = document.activeElement;
      if (!active || active === document.body || el.contains(active)) opener?.focus();
    };
  }, [isOpen]);

  const run = (cmd: CommandItem) => {
    cmd.action();
    onRecordCommand?.(cmd.id);
    onClose();
  };

  // Only the search field handles keys. A document-wide Enter handler ran the
  // highlighted command even when Tab had put focus on a different one.
  const onInputKeyDown = (e: React.KeyboardEvent<HTMLInputElement>) => {
    if (filtered.length === 0 || isComposing(e.nativeEvent)) return;
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      setSelectedIndex((i) => (i + 1) % filtered.length);
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      setSelectedIndex((i) => (i - 1 + filtered.length) % filtered.length);
    } else if (e.key === 'Enter') {
      e.preventDefault();
      const cmd = filtered[Math.min(selectedIndex, filtered.length - 1)];
      if (cmd) run(cmd);
    }
  };

  if (!isEnabled('command-palette')) return null;

  const optionId = (id: string) => `command-option-${id}`;
  const active = filtered[Math.min(selectedIndex, filtered.length - 1)];

  return (
    // No `display` utility on the <dialog>: it would override the UA's display:none while closed.
    <dialog
      ref={dialogRef}
      aria-label="Command palette"
      onClose={onClose}
      onClick={(e) => { if (e.target === e.currentTarget) onClose(); }}
      className="m-0 h-full max-h-none w-full max-w-none border-0 bg-[var(--scrim)] p-0 text-[var(--text)]"
    >
      <div
        className="flex h-full items-start justify-center p-4 pt-[20vh]"
        onClick={(e) => { if (e.target === e.currentTarget) onClose(); }}
      >
        <div className="animate-phase-reveal w-full max-w-lg overflow-hidden rounded-xl border border-[var(--border)] bg-[var(--surface)] shadow-[var(--shadow-lg)]">
          <div className="flex items-center gap-3 border-b border-[var(--border)] px-4 py-3">
            <Command className="h-4 w-4 text-[var(--text-muted)]" />
            <input
              ref={inputRef}
              type="text"
              value={query}
              onChange={(e) => {
                setQuery(e.target.value);
                setSelectedIndex(0);
              }}
              onKeyDown={onInputKeyDown}
              placeholder="Type a command..."
              aria-label="Search commands"
              role="combobox"
              aria-expanded="true"
              aria-controls="command-listbox"
              aria-activedescendant={active ? optionId(active.id) : undefined}
              className="-my-[var(--space-1)] flex-1 rounded-[var(--radius-sm)] bg-transparent px-[var(--space-2)] py-[var(--space-1)] text-[length:var(--text-sm)] text-[var(--text)] placeholder:text-[var(--text-muted)]"
            />
            <kbd className="rounded bg-[var(--surface-2)] px-1.5 py-0.5 text-[length:var(--text-2xs)] text-[var(--text-muted)]">ESC</kbd>
          </div>

          {recentCommands.length > 0 && !query && (
            <div className="px-2 py-2">
              <p className="mb-1 px-2 text-[length:var(--text-2xs)] font-medium text-[var(--text-muted)]">Recent</p>
              {recentCommands.map((id) => {
                const cmd = commands.find((c) => c.id === id);
                if (!cmd) return null;
                return (
                  <button
                    key={cmd.id}
                    type="button"
                    onClick={() => run(cmd)}
                    className="flex w-full items-center gap-3 rounded-lg px-2 py-2 text-left text-[length:var(--text-sm)] text-[var(--text)] transition-colors hover:bg-[var(--surface-2)]"
                  >
                    <span className="text-[var(--text-muted)]">{cmd.icon}</span>
                    <span>{cmd.label}</span>
                  </button>
                );
              })}
            </div>
          )}

          <div id="command-listbox" role="listbox" aria-label="Commands" className="max-h-[50vh] overflow-y-auto px-2 py-2">
            {filtered.map((cmd, idx) => (
              <button
                key={cmd.id}
                id={optionId(cmd.id)}
                type="button"
                role="option"
                aria-selected={cmd === active}
                onClick={() => run(cmd)}
                onMouseEnter={() => setSelectedIndex(idx)}
                className={cn(
                  'flex w-full items-center justify-between rounded-lg px-2 py-2 text-left text-[length:var(--text-sm)] transition-colors',
                  cmd === active ? 'bg-[var(--surface-2)] text-[var(--text)]' : 'text-[var(--text)] hover:bg-[var(--surface-2)]'
                )}
              >
                <div className="flex items-center gap-3">
                  <span className="text-[var(--text-muted)]">{cmd.icon}</span>
                  <span>{cmd.label}</span>
                </div>
                {cmd.shortcut && (
                  <kbd className="rounded bg-[var(--surface-3)] px-1.5 py-0.5 text-[length:var(--text-2xs)] text-[var(--text-muted)]">{cmd.shortcut}</kbd>
                )}
              </button>
            ))}
            {filtered.length === 0 && (
              <div className="px-2 py-4 text-center text-[length:var(--text-sm)] text-[var(--text-muted)]">No commands found</div>
            )}
          </div>
        </div>
      </div>
    </dialog>
  );
}
