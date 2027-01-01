'use client';

import { TIMING } from '@/lib/config';
import { useRef, useCallback, useEffect, useLayoutEffect, useState } from 'react';

interface ScrollAnchorOptions {
  /** A run is streaming: follow it while the reader is at the bottom. */
  active: boolean;
  /** Changes when a saved conversation is opened, which shows its latest turn. */
  openedKey: number;
}

interface ScrollAnchor {
  showNewContentIndicator: boolean;
  dismissIndicator: () => void;
}

const THRESHOLD = TIMING.scrollAnchorThresholdPx;
const SCROLL_THROTTLE_MS = 80; // ~12fps: smooth enough, cheap enough

/**
 * Keeps the chat where the reader needs it.
 *
 * - Sending a message goes to it, wherever the reader had scrolled.
 * - While the run streams, the view follows the bottom unless the reader scrolls up.
 * - When the run ends, the view goes to the question, so the answer is read from
 *   its first line. Staying at the bottom showed the end of it.
 * - Between runs nothing scrolls and nothing counts as new: opening a section or
 *   copying text also changes the page.
 */
export function useScrollAnchor(
  containerRef: React.RefObject<HTMLElement | null>,
  { active, openedKey }: ScrollAnchorOptions,
): ScrollAnchor {
  const [showNewContentIndicator, setShowNewContentIndicator] = useState(false);
  const isNearBottomRef = useRef(true);
  const activeRef = useRef(active);

  const scrollToLatestTurn = useCallback(() => {
    const turns = containerRef.current?.querySelectorAll('[data-turn]');
    // Instant: the answer is still laying out here, and that can cut a smooth
    // scroll short with the question above the top edge.
    turns?.[turns.length - 1]?.scrollIntoView?.({ block: 'start', behavior: 'instant' });
  }, [containerRef]);

  useEffect(() => {
    const el = containerRef.current;
    if (!el) return;
    const checkPosition = () => {
      isNearBottomRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < THRESHOLD;
      if (isNearBottomRef.current) setShowNewContentIndicator(false);
    };
    el.addEventListener('scroll', checkPosition, { passive: true });
    return () => el.removeEventListener('scroll', checkPosition);
  }, [containerRef]);

  const wasActiveRef = useRef(active);
  useLayoutEffect(() => {
    activeRef.current = active;
    if (wasActiveRef.current === active) return;
    wasActiveRef.current = active;
    if (active) {
      isNearBottomRef.current = true;
      const el = containerRef.current;
      el?.scrollTo?.({ top: el.scrollHeight, behavior: 'instant' });
    } else if (isNearBottomRef.current) {
      scrollToLatestTurn();
    }
  }, [active, containerRef, scrollToLatestTurn]);

  useEffect(() => {
    if (openedKey > 0) scrollToLatestTurn();
  }, [openedKey, scrollToLatestTurn]);

  useEffect(() => {
    const el = containerRef.current;
    if (!el) return;

    let pendingRaf: number | null = null;
    let lastScrollTime = 0;

    const observer = new MutationObserver(() => {
      if (pendingRaf !== null || !activeRef.current) return;
      pendingRaf = requestAnimationFrame(() => {
        pendingRaf = null;
        const now = performance.now();
        if (!activeRef.current || now - lastScrollTime < SCROLL_THROTTLE_MS) return;
        lastScrollTime = now;
        if (isNearBottomRef.current) {
          // Instant: a smooth scroll is still moving when the next text lands.
          el.scrollTo({ top: el.scrollHeight, behavior: 'instant' });
        } else {
          setShowNewContentIndicator(true);
        }
      });
    });

    observer.observe(el, { childList: true, subtree: true });
    return () => {
      observer.disconnect();
      if (pendingRaf !== null) cancelAnimationFrame(pendingRaf);
    };
  }, [containerRef]);

  const dismissIndicator = useCallback(() => {
    setShowNewContentIndicator(false);
    if (!activeRef.current) {
      scrollToLatestTurn();
      return;
    }
    // Set now, not on arrival: text that lands mid-scroll must not bring the button back.
    isNearBottomRef.current = true;
    const el = containerRef.current;
    el?.scrollTo({ top: el.scrollHeight, behavior: 'instant' });
  }, [containerRef, scrollToLatestTurn]);

  return { showNewContentIndicator, dismissIndicator };
}
