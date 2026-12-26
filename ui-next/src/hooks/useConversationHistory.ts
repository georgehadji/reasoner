'use client';

import { useEffect, useRef, useState, useCallback } from 'react';
import { useAppStore } from '@/stores/app-store';
import {
  loadConversationsPage,
  saveConversation as dbSaveConversation,
  deleteConversation as dbDeleteConversation,
  clearAllConversations as dbClearAllConversations,
  ConversationPage,
} from '@/lib/db';
import { Conversation } from '@/lib/types';

export function useConversationHistory() {
  const history = useAppStore((s) => s.history);
  const setHistory = useAppStore((s) => s.setHistory);
  // History is per user (lib/db.ts). Reload when the user changes, or the
  // previous user's list stays on screen after sign-out (UI-5).
  const userId = useAppStore((s) => s.user?.id ?? null);

  const [page, setPage] = useState<ConversationPage | null>(null);
  const [loadingMore, setLoadingMore] = useState(false);
  // Bumped by every reload of the list: an older load that lands later is dropped.
  const loadSeq = useRef(0);

  useEffect(() => {
    let mounted = true;
    const seq = ++loadSeq.current;
    loadConversationsPage()
      .then((firstPage) => {
        if (!mounted || seq !== loadSeq.current) return;
        setPage(firstPage);
        setHistory(firstPage.items);
      })
      .catch((err) => {
        if (mounted) console.error(err);
      });
    return () => { mounted = false; };
  }, [setHistory, userId]);

  const loadMore = useCallback(async () => {
    if (!page?.nextCursor || loadingMore) return;
    setLoadingMore(true);
    const seq = loadSeq.current;
    try {
      const next = await loadConversationsPage(page.nextCursor);
      // The user or the first page changed: this page no longer follows the list.
      if (seq !== loadSeq.current) return;
      setPage((prev) => (prev ? { ...next, items: [...prev.items, ...next.items] } : next));
      // Current store state, not the render-time closure: a row deleted while this was in flight stays gone.
      setHistory([...useAppStore.getState().history, ...next.items]);
    } catch (e) {
      console.error(e);
    } finally {
      setLoadingMore(false);
    }
  }, [page, loadingMore, setHistory]);

  const refresh = async () => {
    const seq = ++loadSeq.current;
    const firstPage = await loadConversationsPage();
    if (seq !== loadSeq.current) return;
    setPage(firstPage);
    setHistory(firstPage.items);
  };

  const save = async (conversation: Conversation) => {
    await dbSaveConversation(conversation);
    await refresh();
  };

  const remove = async (id: string) => {
    await dbDeleteConversation(id);
    await refresh();
  };

  const clear = async () => {
    await dbClearAllConversations();
    await refresh();
  };

  return { history, page, loadingMore, loadMore, refresh, save, remove, clear };
}
