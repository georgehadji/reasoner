'use client';

import { useState, useRef, useCallback, useReducer, useMemo, useEffect } from 'react';
import { useRouter } from 'next/navigation';
import { useAppStore } from '@/stores/app-store';

import { usePipelineStream } from '@/hooks/usePipelineStream';
import { useRunController, type RunTicket } from '@/hooks/useRunController';
import { useWebSocketPipeline } from '@/hooks/useWebSocketPipeline';
import { useServerStatus } from '@/hooks/useServerStatus';
import { useKeyboardShortcuts } from '@/hooks/useKeyboardShortcuts';
import { useConversationHistory } from '@/hooks/useConversationHistory';
import { useScrollAnchor } from '@/hooks/useScrollAnchor';
import { Sidebar } from '@/components/layout/Sidebar';
import { Composer } from '@/components/layout/Composer';
import { ShortcutModal } from '@/components/layout/ShortcutModal';
import { CommandPalette } from '@/components/layout/CommandPalette';
import { Tooltip } from '@/components/ui/Tooltip';
import { UserMenu } from '@/components/layout/UserMenu';
import { UpgradeModal } from '@/components/layout/UpgradeModal';
import { PipelineError } from '@/hooks/usePipelineStream';
import { describeHttpError } from '@/lib/http-error';
import { EmailVerifyBanner } from '@/components/layout/EmailVerifyBanner';
import { useIsLocalHost } from '@/lib/local-host';

import { ChatFeed, ChatFeedMessage, RenderedPhase } from '@/components/chat/ChatFeed';
import { ChatErrorBoundary } from '@/components/chat/ChatErrorBoundary';
import { PhaseEvent, ConversationSummary, RunFollowupRequest, GateResponse } from '@/lib/types';
import { METHOD_PHASES, LIMITS, PIPELINE_DEFAULTS } from '@/lib/config';
import { isWesternPreset } from '@/lib/methods';
import { buildMarkdownFromPhases } from '@/lib/markdown';
import { loadConversation, loadConversationsByThread, saveConversation } from '@/lib/db';
import {
  buildConversationRecord, conversationToMessages, followupHistory, isFollowup, lastAnswer, lastFinishedTurn, saveFailureNotice,
} from '@/lib/conversation-history';
import { AttachmentUploadError, uploadAttachments, type UploadedAttachment } from '@/lib/attachments';
import { copyToClipboard } from '@/lib/utils';
import { clearCache, generateImage, generateImageEnhancement, submitFeedback, fetchGateDecision } from '@/lib/api-client';
import { FactsPrompt } from '@/components/chat/FactsPrompt';
import { MethodChoicePrompt, MethodChoiceLoading } from '@/components/chat/MethodChoicePrompt';

const STOPPED_NOTE = 'Stopped. The run did not finish.';

// --- Reducer function for managing messages state ---
type MessagesAction =
  | { type: 'ADD_MESSAGES'; payload: ChatFeedMessage[] }
  | { type: 'UPDATE_MESSAGE'; payload: { messageId: string; updates: Partial<ChatFeedMessage> } }
  | { type: 'SET_MESSAGES'; payload: ChatFeedMessage[] }
  | { type: 'ADD_STREAMING_CONTENT'; payload: { messageId: string; text: string } }
  | { type: 'UPDATE_PHASE_DATA'; payload: { messageId: string; phaseIndex: number; data: unknown } }
  | { type: 'UPDATE_PHASE_MODELS'; payload: { messageId: string; phaseIndex: number; models: string[] | undefined } }
  | { type: 'APPEND_WIDGET'; payload: { messageId: string; widget: { widget_type: string; name: string; result: Record<string, unknown>; citations?: string[] } } }
  | { type: 'ADD_ACTIVE_AGENT'; payload: { messageId: string; agent: { name: string; task: string } } }
  | { type: 'REMOVE_ACTIVE_AGENT'; payload: { messageId: string; agentName: string } }
  | { type: 'SET_CURRENT_PHASE'; payload: { phase?: number; phaseName?: string } }
  | { type: 'SET_COMPLETED_PHASES'; payload: number[] }
  | { type: 'SET_ERROR_PHASES'; payload: number[] }
  | { type: 'SET_PHASE_DURATIONS'; payload: Record<number, number> }
  | { type: 'SET_IS_STREAMING'; payload: boolean }
  | { type: 'CLEAR_MESSAGES' }
  | { type: 'RESET_STATE' };

function messagesReducer(state: ChatFeedMessage[], action: MessagesAction): ChatFeedMessage[] {
  switch (action.type) {
    case 'ADD_MESSAGES':
      return [...state, ...action.payload];
    case 'UPDATE_MESSAGE': {
      const { messageId, updates } = action.payload;
      return state.map(msg =>
        msg.id === messageId ? { ...msg, ...updates } : msg
      );
    }
    case 'SET_MESSAGES':
      return action.payload;
    case 'ADD_STREAMING_CONTENT': {
      const { messageId, text } = action.payload;
      return state.map(msg =>
        msg.id === messageId ? { ...msg, streamingContent: (msg.streamingContent || '') + text } : msg
      );
    }
    case 'UPDATE_PHASE_DATA': {
      const { messageId, phaseIndex, data } = action.payload;
      return state.map(msg => {
        if (msg.id === messageId && msg.phases) {
          const phase = msg.phases[phaseIndex];
          if (phase) {
            const updatedPhase = { ...phase, data };
            const updatedPhases = [...msg.phases];
            updatedPhases[phaseIndex] = updatedPhase;
            return { ...msg, phases: updatedPhases };
          }
        }
        return msg;
      });
    }
    case 'UPDATE_PHASE_MODELS': {
      const { messageId, models } = action.payload;
      return state.map(msg =>
        msg.id === messageId ? { ...msg, phaseModels: models } : msg
      );
    }
    case 'APPEND_WIDGET': {
      const { messageId, widget } = action.payload;
      return state.map(msg =>
        msg.id === messageId ? { ...msg, widgets: [...(msg.widgets || []), widget] } : msg
      );
    }
    case 'ADD_ACTIVE_AGENT': {
      const { messageId, agent } = action.payload;
      return state.map(msg => {
        if (msg.id === messageId) {
          const currentAgents = msg.activeAgents || [];
          if (!currentAgents.find(a => a.name === agent.name)) {
            return { ...msg, activeAgents: [...currentAgents, agent] };
          }
        }
        return msg;
      });
    }
    case 'REMOVE_ACTIVE_AGENT': {
      const { messageId, agentName } = action.payload;
      return state.map(msg => {
        if (msg.id === messageId && msg.activeAgents) {
          return { ...msg, activeAgents: msg.activeAgents.filter(a => a.name !== agentName) };
        }
        return msg;
      });
    }
    case 'SET_CURRENT_PHASE': {
      // This action is primarily managed by the parent component's state,
      // but we can update the message if it represents the active streaming state.
      // The actual state update is in the parent component.
      // For simplicity here, we assume the parent updates its local state.
      // If this reducer were to manage phase state directly, it would need more logic.
      return state; // No direct state change in messages array for current phase number itself.
    }
    case 'SET_COMPLETED_PHASES': {
      // This action is also managed by the parent component's state.
      return state;
    }
    case 'SET_ERROR_PHASES': {
      // This action is also managed by the parent component's state.
      return state;
    }
    case 'SET_PHASE_DURATIONS': {
      // This action is also managed by the parent component's state.
      return state;
    }
    case 'SET_IS_STREAMING': {
      // This action is also managed by the parent component's state.
      return state;
    }
    case 'CLEAR_MESSAGES':
      return [];
    case 'RESET_STATE':
      return []; // Resetting messages to empty array
    default:
      return state;
  }
}

/** Resolve METHOD_PHASES by normalizing method name and falling back to multi-perspective. */
function getMethodPhases(method: string) {
  const normalized = method.replace(/_/g, '-');
  return METHOD_PHASES[normalized] || METHOD_PHASES['multi-perspective'] || [];
}

/** How often a running pipeline is saved while its phases arrive (audit 8 WS9-3). */
const RUN_SAVE_INTERVAL_MS = 2000;

const IMAGE_PROMPT_MAX_CHARS = LIMITS.imagePromptMaxChars;

/** Strip model-name prefixes like "DALL-E 3, Midjourney, Flux prompt:" or "**DALL-E 3, Midjourney, Flux Prompt:**" from enhanced prompts for display. */
function cleanDisplayPrompt(prompt: string): string {
  return prompt.replace(/^(?:\*{2})?[\w\s,'-]+prompt:\*{0,2}\s+/i, '');
}

function clampImagePrompt(prompt: string) {
  const trimmed = prompt.trim();
  if (trimmed.length <= IMAGE_PROMPT_MAX_CHARS) {
    return { prompt: trimmed, truncated: false };
  }
  return { prompt: trimmed.slice(0, IMAGE_PROMPT_MAX_CHARS), truncated: true };
}

function fileToDataUrl(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      if (typeof reader.result === 'string') {
        resolve(reader.result);
        return;
      }
      reject(new Error(`Failed to read ${file.name}`));
    };
    reader.onerror = () => reject(reader.error || new Error(`Failed to read ${file.name}`));
    reader.readAsDataURL(file);
  });
}

/** What a run needs to be shown and saved, whichever way it was started. */
interface RunTurn {
  assistantId: string;
  problem: string;
  preset: string;
  /** Shown until the `start` frame names the method that runs. */
  method: string;
  runId: string;
  /** The conversation before this turn. */
  priorMessages: ChatFeedMessage[];
}

/** The question and the pending answer a resumed run adds to the feed. */
function resumedTurn(summary: ConversationSummary): [ChatFeedMessage, ChatFeedMessage] {
  const now = Date.now();
  return [
    { id: 'u-resume-' + now, role: 'user', content: summary.problem },
    {
      id: 'a-resume-' + now, runId: summary.pipeline_id, role: 'assistant', content: '', phases: [],
      isStreaming: true, method: summary.method, startedAt: now,
    },
  ];
}

export default function ChatPage() {
  const router = useRouter();
  const user = useAppStore((s) => s.user);
  const running = useAppStore((s) => s.running);
  const setRunning = useAppStore((s) => s.setRunning);
  const composerText = useAppStore((s) => s.composerText);
  const setComposerText = useAppStore((s) => s.setComposerText);
  const attachments = useAppStore((s) => s.attachments);
  const removeAttachments = useAppStore((s) => s.removeAttachments);
  const isImageMode = useAppStore((s) => s.isImageMode);
  const tier = useAppStore((s) => s.tier);
  const getAutoPreset = useAppStore((s) => s.getAutoPreset);
  const toggleSidebar = useAppStore((s) => s.toggleSidebar);
  const toggleNeuroPanel = useAppStore((s) => s.toggleNeuroPanel);
  const toggleTier = useAppStore((s) => s.toggleTier);
  const recentCommands = useAppStore((s) => s.recentCommands);
  const addRecentCommand = useAppStore((s) => s.addRecentCommand);
  const collapsed = useAppStore((s) => s.sidebarCollapsed);
  const autoMethodAlways = useAppStore((s) => s.autoMethodAlways);
  const pickedMethod = useAppStore((s) => s.method);
  const toggleAutoMethodAlways = useAppStore((s) => s.toggleAutoMethodAlways);

  const {
    history, page: historyPage, loadMore: loadMoreHistory, loadingMore: loadingMoreHistory,
    refresh: refreshHistory, remove: removeHistory, clear: clearHistory,
  } = useConversationHistory();
  const { startRun, startFollowup, resumeRun } = usePipelineStream();
  const { connect: wsConnect, disconnect: wsDisconnect, sendStop: wsSendStop, status: wsStatus, lastError: wsLastError } = useWebSocketPipeline();
  // Owns the active run's ticket: its abort signal, run id and conversation id.
  const run = useRunController(wsSendStop);
  const serverOnline = useServerStatus();
  const [shortcutsOpen, setShortcutsOpen] = useState(false);
  const [commandPaletteOpen, setCommandPaletteOpen] = useState(false);
  const [showUpgradeModal, setShowUpgradeModal] = useState(false);
  const isLocal = useIsLocalHost();
  // REFACTOR: Replace useState with useReducer for messages state
  const [messages, dispatchMessages] = useReducer(messagesReducer, []);
  const scrollContainerRef = useRef<HTMLDivElement>(null);
  // `conversationIdRef` is the source of truth read from async SSE/event
  // callbacks (handleFeedback, onEvent, ...): those closures need the latest
  // value the instant it changes, without waiting for a re-render, so a ref
  // is correct there. `conversationId` mirrors it purely for render — refs
  // must never be read during render (`react-hooks/refs`) — and is updated
  // at every site that writes the ref, right below each write.
  const conversationIdRef = useRef<string | null>(null);
  const [conversationId, setConversationId] = useState<string | null>(null);
  // Whether the open conversation's last run was Western-only: the memory panel reads that store.
  const [westernRun, setWesternRun] = useState(false);


  const [errorPhases, setErrorPhases] = useState<number[]>([]);
  const [phaseOpenMode, setPhaseOpenMode] = useState<'auto' | 'expand' | 'collapse'>('auto');

  // HyperGate method-confirmation gate — set while /api/gate is in flight,
  // and when it returns a low-confidence decision needing user input.
  const [gateChecking, setGateChecking] = useState(false);
  const [pendingChoice, setPendingChoice] = useState<{ problem: string; decision: GateResponse } | null>(null);
  const chunkBufferRef = useRef('');
  const chunkFlushRafRef = useRef<number | null>(null);

  // Cleanup RAF timer on unmount to prevent dispatching to a dismounted reducer
  useEffect(() => {
    return () => {
      if (chunkFlushRafRef.current !== null) {
        cancelAnimationFrame(chunkFlushRafRef.current);
        chunkFlushRafRef.current = null;
      }
    };
  }, []);

  const findLastAssistant = (msgs: ChatFeedMessage[]) => {
    for (let i = msgs.length - 1; i >= 0; i--) {
      if (msgs[i].role === 'assistant' && !msgs[i].isStreaming) return msgs[i];
    }
    return undefined;
  };

  const {
    showNewContentIndicator,
    dismissIndicator,
  } = useScrollAnchor(scrollContainerRef);

  const copyLastResponse = () => {
    const last = messages.filter((m) => m.role === 'assistant' && !m.isStreaming).at(-1);
    if (!last?.content) return;
    void copyToClipboard(last.content).then((ok) => {
      if (!ok) {
        dispatchMessages({
          type: 'ADD_MESSAGES',
          payload: [{ id: 'info-copy-' + Date.now(), role: 'info', content: 'Could not copy to the clipboard.' }],
        });
      }
    });
  };

  const handleStop = useCallback(() => {
    // Escape in the composer reaches this twice; only the first press stops a run.
    const stopping = run.isActive() && messages.some((m) => m.isStreaming);
    run.stop();
    setRunning(false);
    // Stopping closes the stream, so the server's own `cancelled` frame never arrives.
    if (stopping) {
      dispatchMessages({ type: 'ADD_MESSAGES', payload: [{ id: 'info-' + Date.now(), role: 'info', content: STOPPED_NOTE }] });
    }
  }, [run, setRunning, messages, dispatchMessages]);

  useKeyboardShortcuts({
    onToggleSidebar: toggleSidebar,
    onShowShortcuts: () => setShortcutsOpen(true),
    onStop: handleStop,
    onClearComposer: () => setComposerText(''),
    onFocusComposer: () => {
      const textarea = document.querySelector('textarea');
      textarea?.focus();
    },
    onCopyLastResponse: copyLastResponse,
    onCommandPalette: () => setCommandPaletteOpen((v) => !v),
  });

  const resetRunView = useCallback(() => {
    setRunning(true);
    // Resetting state that's managed by the parent component's state, not in the reducer
    setErrorPhases([]);
    setPhaseOpenMode('auto');
    chunkBufferRef.current = '';
    if (chunkFlushRafRef.current !== null) {
      cancelAnimationFrame(chunkFlushRafRef.current);
      chunkFlushRafRef.current = null;
    }
  }, [setRunning]);

  // Audit 8 WS9-6: a failed save was only logged, so the user believed the
  // conversation was kept. Say so once per run.
  const saveFailureReporter = useCallback(() => {
    let saveFailureShown = false;
    return (err: unknown) => {
      console.error('Saving the conversation failed:', err);
      if (saveFailureShown) return;
      saveFailureShown = true;
      const notice = saveFailureNotice(err);
      dispatchMessages({ type: 'ADD_MESSAGES', payload: [{ id: 'info-save-' + Date.now(), role: 'info', content: notice.content }] });
      if (notice.offerClear && window.confirm('Storage on this device is full. Clear saved conversation history to make room?')) {
        clearHistory().catch(console.error);
      }
    };
  }, [clearHistory, dispatchMessages]);

  // The three run types (new, follow-up, resumed) differ only in how they
  // connect. Reading the stream, showing it and saving it is the same for all:
  // resume had a copy of its own that never saved (hunt 2026-12-31 #6).
  const executeRun = useCallback(async (
    ticket: RunTicket,
    turn: RunTurn,
    connect: (onEvent: (ev: PhaseEvent) => void) => Promise<void>,
  ) => {
    const { assistantId } = turn;
    let phases: RenderedPhase[] = [];
    // Local, like `phases`: `messages` is this render's snapshot and never sees the steps
    // dispatched during the run.
    let researchSteps: NonNullable<ChatFeedMessage['researchSteps']> = [];
    let finalErrors: string[] = [];
    // `done` lists every run error, including one an `error` frame already showed.
    const shownErrors = new Set<string>();
    let finalTokens = { input: 0, output: 0, total: 0 };
    // Track the method discovered from the 'start' event within this run
    let runMethod = turn.method;
    // Errors and stop notices seen before (or instead of) `done`.
    const runErrors: string[] = [];
    // Warnings and the stop notice. `done` lists warnings with the errors; these are not failures.
    const runNotes: string[] = [];
    let errorBox: { id: string; content: string } | null = null;
    let runDuration: number | undefined;
    let lastSaveAt = 0;
    const onSaveFailed = saveFailureReporter();
    // Stopped, cut off or fatally failed: its text is not an answer to follow up on.
    const runFailed = () => ticket.abort.signal.aborted || runErrors.length > 0 || runNotes.includes(STOPPED_NOTE);

    // Audit 8 WS9-3: the run used to be saved only on `done`, so a stopped or
    // failed run vanished on reload. Save while phases arrive (throttled) and
    // once more in `finally`. Same record id each time, so saves overwrite.
    const persistRun = (final: boolean) => {
      const errors = [...new Set([...finalErrors, ...runErrors])].filter((err) => !runNotes.includes(err));
      const notes = ticket.abort.signal.aborted ? [...runNotes, STOPPED_NOTE] : runNotes;
      // Nothing ran and nothing failed (a 429 that opened the upgrade modal):
      // there is nothing to keep, and an empty entry would clutter history.
      if (phases.length === 0 && errors.length === 0 && runNotes.length === 0) return;
      const record = buildConversationRecord({
        id: assistantId,
        // The thread this run started in, not whichever thread New/Load has
        // opened since (UI-3).
        conversationId: ticket.conversationId || assistantId,
        priorMessages: turn.priorMessages,
        problem: turn.problem,
        phases,
        errors,
        notes,
        failed: runFailed(),
        preset: turn.preset,
        method: runMethod,
        tokens: finalTokens,
        duration: runDuration,
        runId: turn.runId,
      }, buildMarkdownFromPhases);
      const saved = saveConversation(record, ticket.historyOwner);
      // Only the last save reloads the sidebar: a reload re-reads every record.
      (final ? saved.then(refreshHistory) : saved).catch(onSaveFailed);
    };

    // Shared event handler for SSE stream processing
    const onEvent = (ev: PhaseEvent) => {
      // Dispatch actions to the reducer based on event type
      switch (ev.type) {
        case 'connecting':
          if (ev.stop_token) ticket.stopToken = ev.stop_token;
          break;
        case 'start': {
          if (ev.auto_selected_method) {
            runMethod = ev.auto_selected_method;
          }
          const startMethod = ev.auto_selected_method || ev.method;
          if (startMethod) {
            dispatchMessages({ type: 'UPDATE_MESSAGE', payload: { messageId: assistantId, updates: { method: startMethod } } });
          }
          break;
        }
        case 'method_selected':
          // The run card's header carries the gate's choice and reason; it no
          // longer lands in the feed as a separate "Using: …" line.
          if (ev.action === 'pipeline' && ev.method) {
            const alts = (ev.alternatives || [])
              .map((a) => a.method.replace(/_/g, '-').replace(/\b\w/g, (l: string) => l.toUpperCase()))
              .join(', ');
            const classified = typeof ev.confidence === 'number' && ev.confidence > 0;
            const lowConfidence = classified && (ev.confidence as number) < 0.7;
            // Zero confidence means the gate could not classify; its reasoning
            // is then an internal fallback note, not a reason.
            const methodNote = [
              classified && ev.reasoning ? ev.reasoning : null,
              lowConfidence && alts ? `Also considered: ${alts}` : null,
            ].filter(Boolean).join(' · ') || undefined;
            dispatchMessages({
              type: 'UPDATE_MESSAGE',
              payload: { messageId: assistantId, updates: { method: ev.method, methodNote } },
            });
          }
          break;
        case 'prompt_enhanced':
          if (ev.enhanced) {
            dispatchMessages({
              type: 'ADD_MESSAGES',
              payload: [{
                id: 'info-enhance-' + Date.now(),
                role: 'info',
                content: `Prompt enhanced: "${ev.enhanced}"`,
                meta: { original: ev.original, enhanced: ev.enhanced },
              }],
            });
          }
          break;
        case 'phase_start':
          if (typeof ev.phase === 'number') {
            const methodPhases = getMethodPhases(runMethod);
            const displayName = ev.name || methodPhases.find((p) => p.id === ev.phase)?.name || '';
            const startModels = Array.isArray(ev.models) ? (ev.models as string[]) : undefined;
            // Update the assistant message to show current phase and models
            dispatchMessages({ type: 'UPDATE_MESSAGE', payload: { messageId: assistantId, updates: { currentPhase: ev.phase, currentPhaseName: displayName, phaseModels: startModels } } });
          }
          break;
        case 'agent_start':
          if (ev.agent) {
            dispatchMessages({ type: 'ADD_ACTIVE_AGENT', payload: { messageId: assistantId, agent: { name: ev.agent, task: ev.task || ev.agent } } });
          }
          break;
        case 'agent_complete':
          if (ev.agent) {
            dispatchMessages({ type: 'REMOVE_ACTIVE_AGENT', payload: { messageId: assistantId, agentName: ev.agent } });
          }
          break;
        case 'text_chunk':
          if (typeof ev.text === 'string') {
            chunkBufferRef.current += ev.text;
            if (chunkFlushRafRef.current === null) {
              chunkFlushRafRef.current = requestAnimationFrame(() => {
                const buffered = chunkBufferRef.current;
                chunkBufferRef.current = '';
                chunkFlushRafRef.current = null;
                if (buffered) {
                  dispatchMessages({ type: 'ADD_STREAMING_CONTENT', payload: { messageId: assistantId, text: buffered } });
                }
              });
            }
          }
          break;
        case 'research_step_emitted': {
          const step = {
            step_type: String(ev.step_type || 'reasoning'),
            queries: Array.isArray(ev.queries) ? ev.queries : [],
            plan: String(ev.plan || ''),
            urls: Array.isArray(ev.urls) ? ev.urls : [],
          };
          researchSteps = [...researchSteps, step];
          dispatchMessages({
            type: 'UPDATE_MESSAGE',
            payload: {
              messageId: assistantId,
              updates: {
                researchSteps,
              },
            },
          });
          break;
        }
        case 'phase_complete':
          if (typeof ev.phase === 'number') {
            const methodPhases = getMethodPhases(runMethod);
            const displayName = ev.name || methodPhases.find((p) => p.id === ev.phase)?.name || '';
            const phaseNum = ev.phase;
            const phaseData = ev.data ?? {};
            const renderedPhase: RenderedPhase = {
              index: phases.length,
              phase: phaseNum,
              name: displayName,
              data: phaseData,
            };
            phases = [...phases, renderedPhase];

            const phaseModels = (phaseData as Record<string, unknown>).models as string[] | undefined;
            
            // Update the assistant message with completed phase and markdown content
            const phaseCompleteUpdates: Partial<ChatFeedMessage> = {
              content: buildMarkdownFromPhases(phases),
              phases: [...phases],
              currentPhase: undefined,
              currentPhaseName: undefined,
            };
            if (displayName === 'Synthesis') {
              phaseCompleteUpdates.streamingContent = undefined; // Clear streaming if Synthesis completes
            }
            if (phaseModels) {
              phaseCompleteUpdates.phaseModels = phaseModels;
            }
            dispatchMessages({ type: 'UPDATE_MESSAGE', payload: { messageId: assistantId, updates: phaseCompleteUpdates } });
            if (Date.now() - lastSaveAt >= RUN_SAVE_INTERVAL_MS) {
              lastSaveAt = Date.now();
              persistRun(false);
            }
          }
          break;
        case 'phase_quality':
          if (typeof ev.phase === 'number' && phases.length > 0) {
            const lastPhase = phases[phases.length - 1];
            if (lastPhase && lastPhase.phase === ev.phase) {
              const updatedPhase = {
                ...lastPhase,
                data: {
                  ...(lastPhase.data as Record<string, unknown>),
                  quality: { score: ev.score, passed: ev.passed },
                },
              };
              phases = [...phases.slice(0, -1), updatedPhase];
              dispatchMessages({
                type: 'UPDATE_MESSAGE',
                payload: {
                  messageId: assistantId,
                  updates: { phases: [...phases] },
                },
              });
            }
          }
          break;
        case 'phase_retry':
          if (typeof ev.phase === 'number') {
            dispatchMessages({
              type: 'UPDATE_MESSAGE',
              payload: {
                messageId: assistantId,
                updates: {
                  currentPhaseName: `${ev.name} (retry ${ev.attempt}/${ev.max_attempts})`,
                },
              },
            });
          }
          break;
        case 'phase_error':
          if (typeof ev.phase === 'number') {
            setErrorPhases((prev) => (prev.includes(ev.phase!) ? prev : [...prev, ev.phase!]));
          }
          break;
        case 'phase_warning':
          if (ev.message && !runNotes.includes(ev.message)) {
            runNotes.push(ev.message);
            dispatchMessages({ type: 'ADD_MESSAGES', payload: [{ id: `note-${assistantId}-${runNotes.length}`, role: 'info', content: ev.message }] });
          }
          break;
        case 'error': {
          // A non-critical phase failed: the run carries on to synthesis, and
          // `done` lists the error. Ending the stream here hid a live run.
          if (ev.fatal === false) break;
          shownErrors.add(ev.message || 'Pipeline error');
          runErrors.push(ev.message || 'Pipeline error');
          // Flush any remaining buffered text before stopping
          if (chunkFlushRafRef.current !== null) {
            cancelAnimationFrame(chunkFlushRafRef.current);
            chunkFlushRafRef.current = null;
          }
          const errorChunk = chunkBufferRef.current;
          chunkBufferRef.current = '';
          if (errorChunk) {
            dispatchMessages({ type: 'ADD_STREAMING_CONTENT', payload: { messageId: assistantId, text: errorChunk } });
          }
          // Add an error message and stop streaming
          dispatchMessages({ type: 'UPDATE_MESSAGE', payload: { messageId: assistantId, updates: { isStreaming: false, currentPhaseName: undefined } } });
          // A fatal step sends its own error and then the run's: one failure, one box.
          if (errorBox) {
            errorBox.content += '\n' + (ev.message || 'Pipeline error');
            dispatchMessages({ type: 'UPDATE_MESSAGE', payload: { messageId: errorBox.id, updates: { content: errorBox.content } } });
            break;
          }
          errorBox = { id: 'err-' + Date.now(), content: ev.message || 'Pipeline error' };
          dispatchMessages({ type: 'ADD_MESSAGES', payload: [{
            id: errorBox.id,
            role: 'error',
            content: errorBox.content,
            errorType: ev.error_type || null,
            errorRetryable: ev.retryable ?? null,
            errorRetryAfter: ev.retry_after ?? null,
          }] });
          break;
        }
        case 'recall_used':
          if (ev.memory_count && ev.memory_count > 0) {
            dispatchMessages({
              type: 'UPDATE_MESSAGE',
              payload: {
                messageId: assistantId,
                updates: {
                  memoryCount: ev.memory_count,
                },
              },
            });
          }
          break;
        case 'widget':
          {
            const widgetData = {
              widget_type: (ev.data?.widget_type as string) || '',
              name: (ev.data?.name as string) || '',
              result: (ev.data?.result as Record<string, unknown>) || {},
              citations: (ev.data?.citations as string[]) || undefined,
            };
            dispatchMessages({
              type: 'APPEND_WIDGET',
              payload: {
                messageId: assistantId,
                widget: widgetData,
              },
            });
          }
          break;
        case 'cancelled': {
          if (chunkFlushRafRef.current !== null) {
            cancelAnimationFrame(chunkFlushRafRef.current);
            chunkFlushRafRef.current = null;
          }
          const cancelledChunk = chunkBufferRef.current;
          chunkBufferRef.current = '';
          if (cancelledChunk) {
            dispatchMessages({ type: 'ADD_STREAMING_CONTENT', payload: { messageId: assistantId, text: cancelledChunk } });
          }
          // Add a cancellation message
          runNotes.push(STOPPED_NOTE);
          dispatchMessages({ type: 'ADD_MESSAGES', payload: [{ id: 'info-' + Date.now(), role: 'info', content: STOPPED_NOTE }] });
          break;
        }
        case 'done': {
          // Flush any remaining buffered text before final update
          if (chunkFlushRafRef.current !== null) {
            cancelAnimationFrame(chunkFlushRafRef.current);
            chunkFlushRafRef.current = null;
          }
          const doneChunk = chunkBufferRef.current;
          chunkBufferRef.current = '';
          if (doneChunk) {
            dispatchMessages({ type: 'ADD_STREAMING_CONTENT', payload: { messageId: assistantId, text: doneChunk } });
          }
          finalErrors = ev.errors || [];
          finalTokens = ev.total_tokens || { input: 0, output: 0, total: 0 };
          const totalDuration = ev.duration;
          runDuration = totalDuration;

          const finalContent = buildMarkdownFromPhases(phases);
          // eslint-disable-next-line @typescript-eslint/no-explicit-any
          const doneUpdates: any = {
            phases: [...phases],
            isStreaming: false,
            currentPhaseName: undefined,
            tokens: finalTokens,
            streamingContent: undefined,
            duration: totalDuration,
            cost: ev.total_cost_usd,
          };
          if (finalContent) {
            doneUpdates.content = finalContent;
          }

          // Final update to assistant message, clear streaming content, set tokens and duration
          dispatchMessages({ type: 'UPDATE_MESSAGE', payload: { messageId: assistantId, updates: doneUpdates }});
          
          if (finalErrors.length > 0) {
            // Add error messages if any
            dispatchMessages({ type: 'ADD_MESSAGES', payload: finalErrors.filter((err) => !shownErrors.has(err) && !runNotes.includes(err)).map((err, i) => ({ id: 'err-' + Date.now() + '-' + i, role: 'error', content: err })) });
          }

          break;
        }
      }
    };

    try {
      await connect(onEvent);
    } catch (err) {
      // Locally the app runs without sign-in, so "upgrade" has nothing to
      // offer; the one-line limit message below says what happened instead.
      if (err instanceof PipelineError && err.status === 429 && !isLocal) {
        try {
          const data = JSON.parse(err.body);
          if (data.detail?.upgrade_url) {
            setShowUpgradeModal(true);
            return;
          }
        } catch {
          // body wasn't JSON, fall through to generic error
        }
      }
      let msg = err instanceof Error ? err.message : 'Connection error';
      // Extract clean server error from PipelineError body
      if (err instanceof PipelineError) {
        try {
          const data = JSON.parse(err.body);
          // For 422 validation errors, show which fields failed
          if (err.status === 422 && data.detail?.validation_errors) {
            const fields = data.detail.validation_errors
              .map((e: { loc: string[]; msg: string }) => `${e.loc.join('.')}: ${e.msg}`)
              .join('; ');
            msg = `Validation failed: ${fields}`;
          } else {
            msg = describeHttpError(err.status, err.body);
          }
        } catch { /* use raw message */ }
      }
      // Update assistant message with connection error
      dispatchMessages({ type: 'UPDATE_MESSAGE', payload: { messageId: assistantId, updates: { isStreaming: false } } });
      dispatchMessages({ type: 'ADD_MESSAGES', payload: [{ id: 'err-' + Date.now(), role: 'error', content: msg }] });
      runErrors.push(msg);
    } finally {
      dispatchMessages({ type: 'UPDATE_MESSAGE', payload: { messageId: assistantId, updates: { isStreaming: false, failed: runFailed() } } });
      // Done, stopped or failed: the run is kept either way.
      persistRun(true);
      // After Stop + a quick resubmit this run is stale: it must not clear the new run's state or WS.
      if (!run.superseded(ticket)) {
        wsDisconnect();
        setRunning(false);
      }
    }
  }, [run, isLocal, wsDisconnect, dispatchMessages, setRunning, refreshHistory, saveFailureReporter]);

  const submitRun = useCallback(async (
    ticket: RunTicket,
    problem: string,
    opts?: { presetOverride?: string; skipGate?: boolean; facts?: Record<string, string> },
  ) => {

    // ── HyperGate confirmation gate ──
    // Ask HyperGate which method it would pick BEFORE running anything. If it's
    // confident, proceed silently (today's UX). If it's not, pause here and let
    // the user confirm or pick a runner-up — skipped for image mode, follow-ups
    // (which don't go through HyperGate at all), and once the user opts out via
    // "always pick automatically", or when the user picked a method in the
    // composer (there is nothing left for the gate to choose).
    if (!opts?.skipGate && !isImageMode && !autoMethodAlways && !pickedMethod && !isFollowup(messages)) {
      setGateChecking(true);
      try {
        const gateResult = await fetchGateDecision(problem, getAutoPreset());
        setGateChecking(false);
        if (gateResult.stakes?.missing_facts?.length || (gateResult.needs_confirmation && gateResult.preset)) {
          setPendingChoice({ problem, decision: gateResult });
          return;
        }
      } catch (err) {
        // Fail open — HyperGate confirmation is a UX nicety, not a gate on
        // being able to submit at all.
        console.error('Gate check failed, proceeding with auto-routing:', err);
        setGateChecking(false);
      }
    }
    // Stopped while the gate check was in flight: start nothing.
    if (ticket.abort.signal.aborted) return;
    setPendingChoice(null);

    setComposerText('');
    resetRunView();

    // Upload attachments before running
    let uploadedAttachments: UploadedAttachment[] = [];
    if (attachments.length > 0 && !isImageMode) {
      try {
        uploadedAttachments = await uploadAttachments(attachments.map((a) => a.file));
      } catch (err) {
        // Fail before the spend: a billed run never starts on a partial input
        // set. The text and the attachments stay in the composer for a retry.
        console.error('Attachment upload failed:', err);
        const names = err instanceof AttachmentUploadError ? err.failedNames.join(', ') : 'attachments';
        dispatchMessages({
          type: 'ADD_MESSAGES',
          payload: [{ id: 'err-upload-' + Date.now(), role: 'error', content: `Could not upload ${names}. Nothing was run; try again.` }],
        });
        setComposerText(problem);
        if (!run.superseded(ticket)) setRunning(false);
        return;
      }
    }

    const userMsg: ChatFeedMessage = {
      id: 'u-' + Date.now(),
      role: 'user',
      content: problem,
      attachments: attachments.length > 0
        ? attachments.map((a) => ({
            id: a.id,
            name: a.name,
            size: a.size,
            type: a.type,
            previewUrl: a.previewUrl,
          }))
        : undefined,
    };
    const assistantId = 'a-' + Date.now();
    const assistantMsg: ChatFeedMessage = {
      id: assistantId,
      role: 'assistant',
      content: '',
      phases: [],
      isStreaming: true,
      startedAt: Date.now(),
      currentPhaseName: undefined,
      loadingKind: undefined,
      loadingPrompt: undefined,
    };
    // Dispatch action to add user message and initial assistant message
    dispatchMessages({ type: 'ADD_MESSAGES', payload: isImageMode ? [userMsg] : [userMsg, assistantMsg] });

    const onSaveFailed = saveFailureReporter();

    // ── Image Generation mode ──
    if (isImageMode) {
      const genStart = performance.now();
      // The reply bubble is added only once prompt enhancement succeeds. A failure
      // before that (a 401 from /api/generate-image when signed out) used to update
      // a bubble that did not exist, so the user saw no answer at all.
      let replyAdded = false;
      const showImageResult = (added: boolean, updates: Partial<ChatFeedMessage>) => {
        if (added) {
          dispatchMessages({ type: 'UPDATE_MESSAGE', payload: { messageId: assistantId, updates } });
        } else {
          dispatchMessages({ type: 'ADD_MESSAGES', payload: [{ ...assistantMsg, ...updates }] });
        }
      };
      try {
        const basePrompt = clampImagePrompt(problem);
        if (basePrompt.truncated) {
          dispatchMessages({
            type: 'ADD_MESSAGES',
            payload: [{
              id: 'info-trim-' + Date.now(),
              role: 'info',
              content: `Prompt truncated to ${IMAGE_PROMPT_MAX_CHARS} characters to fit image limits.`,
            }],
          });
        }
        const referenceImages = await Promise.all(
          attachments
            .filter((attachment) => attachment.type.startsWith('image/'))
            .slice(0, LIMITS.maxReferenceImages)
            .map((attachment) => fileToDataUrl(attachment.file)),
        );
        const enhancement = await generateImageEnhancement(basePrompt.prompt, tier);
        if (!enhancement.success) {
          throw new Error(enhancement.error || 'Image prompt enhancement failed');
        }
        const enhancedBase = clampImagePrompt(enhancement.enhanced_prompt || basePrompt.prompt);
        if (enhancedBase.truncated) {
          dispatchMessages({
            type: 'ADD_MESSAGES',
            payload: [{
              id: 'info-trim-enhanced-' + Date.now(),
              role: 'info',
              content: `Enhanced prompt truncated to ${IMAGE_PROMPT_MAX_CHARS} characters to fit image limits.`,
            }],
          });
        }
        const enhancedPrompt = enhancedBase.prompt;
        const displayPrompt = cleanDisplayPrompt(enhancedPrompt);
        dispatchMessages({
          type: 'ADD_MESSAGES',
          payload: [
            {
              id: 'info-enhanced-img-' + Date.now(),
              role: 'info',
              content:
                enhancedPrompt === basePrompt.prompt
                  ? `Prompt used for generation: “${displayPrompt}”`
                  : `Enhanced prompt: “${displayPrompt}”`,
              meta: enhancedPrompt === basePrompt.prompt ? undefined : { original: basePrompt.prompt, enhanced: displayPrompt },
            },
            {
              ...assistantMsg,
              loadingKind: 'image-generation',
              loadingPrompt:
                referenceImages.length > 0
                  ? `${displayPrompt} [using ${referenceImages.length} reference image${referenceImages.length === 1 ? '' : 's'}]`
                  : displayPrompt,
            },
          ],
        });
        replyAdded = true;

        const result = await generateImage(enhancedPrompt, tier, false, referenceImages, tier === 'budget' ? 4 : undefined);
        const genDuration = (performance.now() - genStart) / 1000;
        if (result.success && result.images && result.images.length > 0) {
          const formattedImages =
            result.images?.map((img) => ({
              data: img.image_data,
              model: img.model_used,
            })) || [];
          // Update assistant message with generated images
          dispatchMessages({ type: 'UPDATE_MESSAGE', payload: { messageId: assistantId, updates: {
            content:
              formattedImages.length >= 2
                ? `Generated ${formattedImages.length} images`
                : `Generated image using **${formattedImages[0]?.model || 'model'}**`,
            images: formattedImages,
            isStreaming: false,
            duration: genDuration,
            loadingKind: undefined,
            loadingPrompt: undefined,
          }}});
          // Not awaited into this try: a failed save must not replace the image
          // the user already has with an error.
          saveConversation({
            id: assistantId,
            conversation_id: assistantId,
            turn_number: 1,
            timestamp: new Date().toISOString(),
            problem,
            phases: [],
            errors: [],
            preset: tier,
            method: 'image',
            total_tokens: null,
            duration: genDuration,
            kind: 'image',
            response_content:
              formattedImages.length >= 2
                ? `Generated ${formattedImages.length} images`
                : `Generated image using **${formattedImages[0]?.model || 'model'}**`,
            images: formattedImages,
            prompt_meta: { original: problem, enhanced: enhancedPrompt },
          }, ticket.historyOwner).then(refreshHistory).catch(onSaveFailed);
        } else {
          showImageResult(replyAdded, {
            failed: true,
            content: `**Image generation failed:** ${result.error || 'Unknown error'}`,
            isStreaming: false,
            loadingKind: undefined,
            loadingPrompt: undefined,
          });
        }
      } catch (err) {
        const msg = err instanceof Error ? err.message : 'Image generation failed';
        showImageResult(replyAdded, {
          failed: true,
          content: `**Error:** ${msg}`,
          isStreaming: false,
          loadingKind: undefined,
          loadingPrompt: undefined,
        });
      } finally {
        if (!run.superseded(ticket)) setRunning(false);
        removeAttachments(attachments.map((a) => a.id));
      }
      return;
    }

    // Generate a client-side run ID so WebSocket can subscribe to the same pipeline
    const clientRunId = 'run-' + (crypto.randomUUID?.() || `${Date.now()}-${Math.random().toString(36).slice(2, 9)}`);
    ticket.clientRunId = clientRunId;
    dispatchMessages({ type: 'UPDATE_MESSAGE', payload: { messageId: assistantId, updates: { runId: clientRunId } } });

    // Resolved once: the request and the saved history record must name the same preset.
    const runPreset = opts?.presetOverride || getAutoPreset();
    setWesternRun(isWesternPreset(runPreset));

    // Once a conversation has an answer, every message in it is a follow-up.
    const answer = lastAnswer(messages);
    const conversation = answer ? conversationIdRef.current || answer.id : assistantId;
    conversationIdRef.current = conversation;
    ticket.conversationId = conversation;
    setConversationId(conversation);

    const shared = {
      preset: runPreset,
      top_k: 2,
      sequential: false,
      enhance_prompt: true,
      expert: useAppStore.getState().isExpert,
      web_search: false,
      smart_search: true,
      attachments: uploadedAttachments.length > 0 ? uploadedAttachments : undefined,
      file_ids: uploadedAttachments.length > 0 ? uploadedAttachments.map((a) => a.file_id) : undefined,
      client_run_id: clientRunId,
    };

    await executeRun(ticket, {
      assistantId,
      problem,
      preset: runPreset,
      method: PIPELINE_DEFAULTS.method,
      runId: clientRunId,
      priorMessages: messages,
    }, async (onEvent) => {
      // Connect WebSocket for control (stop) and status only.
      // Phase events come exclusively via SSE to avoid double-processing.
      // Signed-in only: its ticket needs a user, so an anonymous run got a 401
      // and a red "error" dot. Stop falls back to HTTP (useRunController).
      if (user) wsConnect(clientRunId, () => {});

      if (answer) {
        const followupReq: RunFollowupRequest = {
          ...shared,
          question: problem,
          conversation_id: conversation,
          history: followupHistory(messages),
          previous_synthesis: answer.content,
          agent_model: null,
        };
        await startFollowup(followupReq, onEvent, ticket.abort.signal);
        return;
      }
      await startRun({
        ...shared,
        problem,
        // The user already chose a method, via the gate picker or the
        // composer's method menu: skip re-running HyperGate so the chosen
        // preset is locked in.
        force_pipeline: !!opts?.presetOverride || !!pickedMethod,
        facts: opts?.facts && Object.keys(opts.facts).length > 0 ? opts.facts : undefined,
      }, onEvent, ticket.abort.signal);
    });
    // Only the files this run sent: one added while it ran belongs to the next message.
    removeAttachments(attachments.map((a) => a.id));
  }, [run, attachments, isImageMode, user, tier, messages, executeRun, resetRunView, saveFailureReporter, startRun, startFollowup, wsConnect, dispatchMessages, setRunning, setComposerText, removeAttachments, refreshHistory, getAutoPreset, autoMethodAlways, pickedMethod]);

  const handleSubmit = useCallback(async (
    providedText?: string,
    opts?: { presetOverride?: string; skipGate?: boolean; facts?: Record<string, string> },
  ) => {
    const problem = (providedText ?? composerText).trim();
    if (!problem) return;
    // Null while a run, or its gate check, is in flight: a second Enter during
    // the gate check used to start a second run (UI-2).
    const ticket = run.begin();
    if (!ticket) return;
    try {
      await submitRun(ticket, problem, opts);
    } finally {
      run.finish(ticket);
    }
  }, [composerText, run, submitRun]);

  const handleEditRetry = (question: ChatFeedMessage) => {
    setComposerText(question.content);
    document.querySelector('textarea')?.focus();
    // Sent files are not kept; after a failed upload they are still in the composer.
    if (question.attachments?.length && attachments.length === 0) {
      const names = question.attachments.map((a) => a.name).join(', ');
      dispatchMessages({ type: 'ADD_MESSAGES', payload: [{ id: 'info-' + Date.now(), role: 'info', content: `Attach ${names} again before you send.` }] });
    }
  };

  const handleMethodChoice = useCallback((preset: string) => {
    const choice = pendingChoice;
    setPendingChoice(null);
    if (!choice) return;
    handleSubmit(choice.problem, { presetOverride: preset, skipGate: true });
  }, [pendingChoice, handleSubmit]);

  // Facts come first and run on the gate's own pick: asking again which method
  // to use would be a second prompt in a row for one submit.
  const handleFactsSubmit = useCallback((facts: Record<string, string>) => {
    const choice = pendingChoice;
    setPendingChoice(null);
    if (!choice) return;
    handleSubmit(choice.problem, { presetOverride: choice.decision.preset ?? undefined, skipGate: true, facts });
  }, [pendingChoice, handleSubmit]);

  const handleMethodChoiceCancel = useCallback(() => {
    if (pendingChoice) setComposerText(pendingChoice.problem);
    setPendingChoice(null);
  }, [pendingChoice, setComposerText]);

  function handleNew() {
    if (run.isActive()) handleStop();
    // Dispatch action to clear messages and reset other states managed by parent
    dispatchMessages({ type: 'CLEAR_MESSAGES' });
    setComposerText('');
    setErrorPhases([]);
    setPhaseOpenMode('auto');
    conversationIdRef.current = null;
    setConversationId(null);
    setWesternRun(false);
  }

  async function handleResume(summary: ConversationSummary) {
    const pipelineId = summary.pipeline_id;
    if (!pipelineId || run.isActive()) return;
    // The resumed run is a new turn of its own conversation, so that one is on screen first.
    const conversation = summary.conversation_id || summary.id;
    const priorMessages = conversationIdRef.current === conversation ? messages : await handleLoad(summary);
    if (!priorMessages) return;
    // The resume stream is not in the server's run store, so there is no
    // run_id to stop it by: aborting this ticket's fetch is what ends it (UI-1).
    const ticket = run.begin();
    if (!ticket) return;
    ticket.conversationId = conversation;
    resetRunView();
    setWesternRun(isWesternPreset(summary.preset));

    const [question, answer] = resumedTurn(summary);
    dispatchMessages({ type: 'ADD_MESSAGES', payload: [question, answer] });
    try {
      await executeRun(ticket, {
        assistantId: answer.id,
        problem: summary.problem,
        preset: summary.preset,
        method: summary.method,
        runId: pipelineId,
        priorMessages,
      }, (onEvent) => resumeRun(pipelineId, onEvent, ticket.abort.signal));
    } finally {
      run.finish(ticket);
    }
  }

  // The list holds summaries (WS9-7): the full records are read when a row is opened.
  // A row is a conversation, and each of its turns is a record of its own.
  // A later click wins if two loads overlap.
  const loadSeqRef = useRef(0);
  async function handleLoad(summary: ConversationSummary): Promise<ChatFeedMessage[] | null> {
    const seq = ++loadSeqRef.current;
    const turns = await loadConversationsByThread(summary.conversation_id || summary.id)
      .then(async (found) => (found.length > 0 ? found : [await loadConversation(summary.id)]))
      .catch((err) => { console.error(err); return []; });
    const conv = turns[turns.length - 1];
    if (!conv || seq !== loadSeqRef.current) return null;
    if (run.isActive()) handleStop();
    conversationIdRef.current = conv.conversation_id || conv.id;
    setConversationId(conversationIdRef.current);
    setWesternRun(isWesternPreset(conv.preset));
    const loadedMessages = turns.flatMap(
      (turn) => (turn ? conversationToMessages(turn, buildMarkdownFromPhases) : []),
    ) as ChatFeedMessage[];
    // Dispatch action to set loaded messages
    dispatchMessages({ type: 'SET_MESSAGES', payload: loadedMessages });
    
    setErrorPhases([]);
    return loadedMessages;
  }

  async function handleClearCache() {
    setCommandPaletteOpen(false);
    if (!window.confirm('Clear the server cache? Every cached answer is deleted for all users.')) return;
    try {
      await clearCache();
      dispatchMessages({ type: 'ADD_MESSAGES', payload: [{ id: 'info-' + Date.now(), role: 'info', content: 'Server cache cleared.' }] });
    } catch (err) {
      const reason = err instanceof Error && err.message.includes('403') ? 'the server requires the admin key' : 'the request failed';
      dispatchMessages({ type: 'ADD_MESSAGES', payload: [{ id: 'err-' + Date.now(), role: 'error', content: `Cache not cleared: ${reason}.` }] });
    }
  }

  const hasMessages = messages.length > 0;
  const activeAssistantMsg = messages.find((m) => m.role === 'assistant' && m.isStreaming);
  const lastAssistantMsg = useMemo(() => findLastAssistant(messages), [messages]);
  const followup = isFollowup(messages);
  const followupAgentBadge = followup ? 'Follow-up mode active' : null;

  async function handleFeedback(messageId: string, rating: 'up' | 'down') {
    try {
      await submitFeedback({
        conversation_id: conversationIdRef.current || messageId,
        message_id: messageId,
        rating,
      });
    } catch (err) {
      console.error('Feedback submission failed:', err);
    }
  }

  function handleContinueGenerating() {
    if (lastAssistantMsg) {
      setComposerText('Continue');
      handleSubmit('Continue');
    }
  }

  const learnableTurn = lastFinishedTurn(messages);

  return (
    // `.site`: the app takes the site palette (charcoal in both schemes); its
    // role remap re-skins the sidebar, composer and phase cards without touching them.
    <div className="site flex h-[100dvh] w-full bg-[var(--bg)] text-[var(--text)] overflow-hidden">
      <Sidebar
        conversations={history}
        onLoadMore={historyPage?.hasMore ? loadMoreHistory : undefined}
        loadingMore={loadingMoreHistory}
        onLoad={handleLoad}
        onDelete={removeHistory}
        onNew={handleNew}
        onResume={handleResume}
        conversationId={conversationId}
        western={westernRun}
        lastUserPrompt={learnableTurn?.prompt}
        lastAssistantResponse={learnableTurn?.response}
        lastRunId={learnableTurn?.runId}
      />

      <div className="relative flex flex-1 flex-col sm:ml-0 overflow-hidden">
        {/* Borderless: the sidebar's own ground already separates rail from
            conversation, so a rule here just boxes the column in. */}
        <header className={`flex h-14 shrink-0 items-center justify-between px-4 ${collapsed ? 'ml-14' : ''}`}>
          <div className="flex items-center gap-3">
            {/* --ok/--unknown are reserved for epistemic labels now. A filled
                dot vs. a hollow ring carries "connected" vs. "undetermined"
                by shape (fill state), the same way epistemic marks carry
                their state by border-style — --red stays for a real fault. */}
            <Tooltip side="bottom" text={serverOnline === true ? 'Online' : serverOnline === false ? 'Offline' : 'Checking…'}>
              <div
                className={`h-2 w-2 rounded-full ${
                  serverOnline === true
                    ? 'bg-[var(--text)]'
                    : serverOnline === false
                    ? 'bg-[var(--red)]'
                    : 'border border-[var(--text-subtle)]'
                }`}
              />
            </Tooltip>
            {/* Colour alone said nothing to anyone who did not hover it. */}
            {serverOnline === false && (
              <span role="status" className="text-[length:var(--text-xs)] text-[var(--text-muted)]">
                Server offline
              </span>
            )}
            {wsStatus !== 'idle' && (
              <div className="flex items-center gap-1.5">
                <Tooltip side="bottom" text={wsStatus === 'error' && wsLastError ? wsLastError : `WebSocket: ${wsStatus}`}>
                  <div
                    className={`h-2 w-2 rounded-full ${
                      wsStatus === 'connected'
                        ? 'bg-[var(--text)]'
                        : wsStatus === 'reconnecting'
                        ? 'bg-[var(--accent)] animate-pulse'
                        : wsStatus === 'error'
                        ? 'bg-[var(--red)]'
                        : 'border border-[var(--text-subtle)]'
                    }`}
                    aria-label={`WebSocket ${wsStatus}`}
                  />
                </Tooltip>
                <span className="hidden text-[length:var(--text-2xs)] text-[var(--text-muted)] sm:inline">
                  {wsStatus === 'connected' ? 'Live' : wsStatus}
                </span>
              </div>
            )}
          </div>
          <div className="flex items-center gap-3">
            {!user && (
              <>
                <button
                  onClick={() => router.push('/about')}
                  className="text-[length:var(--text-sm)] font-medium text-[var(--text-muted)] hover:text-[var(--text)] transition-colors"
                >
                  About
                </button>
                <button
                  onClick={() => router.push('/pricing')}
                  className="text-[length:var(--text-sm)] font-medium text-[var(--text-muted)] hover:text-[var(--text)] transition-colors"
                >
                  Pricing
                </button>
                {!isLocal && (
                <button
                  onClick={() => router.push('/login')}
                  className="rounded-lg bg-[var(--accent)] px-3 py-1.5 text-[length:var(--text-sm)] font-medium text-[var(--accent-text)] transition-opacity hover:opacity-90"
                >
                  Sign in
                </button>
                )}
              </>
            )}
            {/* No Secure badge (the site header dropped it; /security makes that case)
                and no theme toggle: the product is charcoal in both schemes. */}
            <UserMenu />
          </div>
        </header>

        {/* No header method label or phase rail: the run card in the feed
            (RunProgress) names the method once it is known and shows the steps. */}
        <EmailVerifyBanner />
        <div
          id="main-content"
          role="main"
          ref={scrollContainerRef}
          className="relative flex-1 overflow-y-auto scroll-smooth scrollbar-gray"
          style={{
            contain: 'layout paint',
            overscrollBehavior: 'contain',
          }}
        >
          {hasMessages ? (
            <>
              <ChatErrorBoundary fallback={<div className="p-4 text-[var(--red)]">Display error. Please refresh.</div>}>
                <>
                  <ChatFeed
                    messages={messages}
                    onScrollToBottom={dismissIndicator}
                    showNewContentIndicator={showNewContentIndicator}
                    phaseOpenMode={phaseOpenMode}
                    errorPhases={errorPhases}
                    onFeedback={handleFeedback}
                    onContinueGenerating={handleContinueGenerating}
                    onRetry={running ? undefined : (question) => handleSubmit(question.content)}
                    onEditRetry={handleEditRetry}
                    currentPhaseName={activeAssistantMsg?.currentPhaseName}
                  />
                </>
              </ChatErrorBoundary>
            </>
          ) : (
            <>
              <Composer running={running} onSubmit={() => handleSubmit()} onStop={handleStop} centered />
              {/* Below the composer, as in the follow-up branch: the scroll
                  anchor pins this container to the bottom whenever content
                  mounts, so a prompt above the composer was scrolled out of
                  view and Enter looked like it did nothing. */}
              {gateChecking && <MethodChoiceLoading />}
              {pendingChoice && pendingChoice.decision.stakes?.missing_facts?.length ? (
                <FactsPrompt
                  questions={pendingChoice.decision.stakes.missing_facts}
                  onSubmit={handleFactsSubmit}
                  onCancel={handleMethodChoiceCancel}
                />
              ) : pendingChoice && (
                <MethodChoicePrompt
                  decision={pendingChoice.decision}
                  alwaysAuto={autoMethodAlways}
                  onChoose={handleMethodChoice}
                  onToggleAlwaysAuto={toggleAutoMethodAlways}
                  onCancel={handleMethodChoiceCancel}
                />
              )}
            </>
          )}
        </div>

        {hasMessages && (
          <div className="w-full">
            {followupAgentBadge && (
              <div className="mx-auto max-w-3xl px-4 pb-2 text-[length:var(--text-xs)] text-muted-foreground">
                {followupAgentBadge}
              </div>
            )}
            {gateChecking && <MethodChoiceLoading />}
            {pendingChoice && pendingChoice.decision.stakes?.missing_facts?.length ? (
              <FactsPrompt
                questions={pendingChoice.decision.stakes.missing_facts}
                onSubmit={handleFactsSubmit}
                onCancel={handleMethodChoiceCancel}
              />
            ) : pendingChoice && (
              <MethodChoicePrompt
                decision={pendingChoice.decision}
                alwaysAuto={autoMethodAlways}
                onChoose={handleMethodChoice}
                onToggleAlwaysAuto={toggleAutoMethodAlways}
                onCancel={handleMethodChoiceCancel}
              />
            )}
            <Composer
              running={running}
              onSubmit={() => handleSubmit()}
              onStop={handleStop}
              isFollowup={followup}
            />
          </div>
        )}
      </div>

      <UpgradeModal open={showUpgradeModal} onClose={() => setShowUpgradeModal(false)} />
      <ShortcutModal isOpen={shortcutsOpen} onClose={() => setShortcutsOpen(false)} />
      <CommandPalette
        isOpen={commandPaletteOpen}
        onClose={() => setCommandPaletteOpen(false)}
        onNew={handleNew}
        onClearComposer={() => setComposerText('')}
        onToggleSidebar={toggleSidebar}
        onToggleNeuro={toggleNeuroPanel}
        onToggleTier={toggleTier}
        tier={tier}
        onCopyLastResponse={copyLastResponse}
        onClearCache={handleClearCache}
        recentCommands={recentCommands}
        onRecordCommand={addRecentCommand}
      />
    </div>
  );
}
