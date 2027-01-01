import { Conversation, ConversationTurn, TokenCount } from './types';

export interface LoadedConversationMessage {
  id: string;
  runId?: string;
  role: 'user' | 'assistant' | 'error' | 'info';
  content: string;
  failed?: boolean;
  phases?: Array<{ index: number; phase: number; name: string; data: unknown }>;
  tokens?: Conversation['total_tokens'] | undefined;
  duration?: number;
  animated?: boolean;
  images?: Array<{ data: string; model?: string }>;
  meta?: { original?: string; enhanced?: string };
}

export function conversationToMessages(
  conversation: Conversation,
  buildMarkdownFromPhases: (phases: Conversation['phases']) => string,
): LoadedConversationMessage[] {
  const renderedPhases = conversation.phases.map((phase, index) => ({
    index,
    phase: phase.phase,
    name: phase.name,
    data: phase.data,
  }));
  const messages: LoadedConversationMessage[] = [
    { id: `u-${conversation.id}`, role: 'user', content: conversation.problem },
  ];

  if (conversation.kind === 'image' && conversation.prompt_meta?.enhanced) {
    messages.push({
      id: `info-${conversation.id}`,
      role: 'info',
      content:
        conversation.prompt_meta.original &&
        conversation.prompt_meta.original !== conversation.prompt_meta.enhanced
          ? `Enhanced prompt: "${conversation.prompt_meta.enhanced}"`
          : `Prompt used for generation: "${conversation.prompt_meta.enhanced}"`,
      meta:
        conversation.prompt_meta.original &&
        conversation.prompt_meta.original !== conversation.prompt_meta.enhanced
          ? conversation.prompt_meta
          : undefined,
    });
  }

  messages.push({
    id: `a-${conversation.id}`,
    runId: conversation.pipeline_id,
    role: 'assistant',
    content: conversation.response_content || buildMarkdownFromPhases(conversation.phases),
    // Older records have no flag; only a run that reached its end has a duration.
    failed: conversation.failed ?? conversation.duration === undefined,
    phases: renderedPhases.length > 0 ? renderedPhases : undefined,
    tokens: conversation.total_tokens ?? undefined,
    duration: conversation.duration,
    animated: false,
    images: conversation.images,
  });

  (conversation.notes ?? []).forEach((note, i) => {
    messages.push({ id: `note-${conversation.id}-${i}`, role: 'info', content: note });
  });

  if (conversation.errors.length > 0) {
    messages.push({ id: `err-${conversation.id}`, role: 'error', content: conversation.errors.join('\n') });
  }

  return messages;
}

type FeedMessage = { role: string; content: string; isStreaming?: boolean; failed?: boolean };

/** The newest finished answer in the conversation. A failed, empty or streaming one does not count. */
export function lastAnswer<M extends FeedMessage>(messages: M[]): M | undefined {
  return messages.findLast((m) => m.role === 'assistant' && !m.isStreaming && !m.failed && !!m.content.trim());
}

/**
 * Whether the next message continues this conversation. The badge, the method
 * check and the request all read this one answer. The request used to look for
 * words like "more" in the message instead, so "Why?" started over under a
 * "Follow-up mode active" badge (hunt 2026-12-31 #1).
 */
export function isFollowup(messages: FeedMessage[]): boolean {
  return lastAnswer(messages) !== undefined;
}

/** How many turns the server reads (`build_followup_context` in phases/_shared.py). */
const FOLLOWUP_HISTORY_TURNS = 6;

/** The recent questions and answers a follow-up sends. */
export function followupHistory(messages: FeedMessage[]): ConversationTurn[] {
  return messages
    .flatMap((m): ConversationTurn[] => (
      (m.role === 'user' || m.role === 'assistant') && m.content ? [{ role: m.role, content: m.content }] : []
    ))
    .slice(-FOLLOWUP_HISTORY_TURNS);
}

/** One run as it is saved on this device: a turn of its conversation. */
export function buildConversationRecord(
  run: {
    id: string;
    conversationId: string;
    /** The conversation before this turn. */
    priorMessages: Array<{ role: string }>;
    problem: string;
    phases: Conversation['phases'];
    errors: string[];
    notes: string[];
    failed: boolean;
    preset: string;
    method: string;
    tokens: TokenCount;
    duration?: number;
    runId: string;
  },
  buildMarkdownFromPhases: (phases: Conversation['phases']) => string,
): Conversation {
  return {
    id: run.id,
    conversation_id: run.conversationId,
    turn_number: run.priorMessages.filter((m) => m.role === 'user').length + 1,
    timestamp: new Date().toISOString(),
    problem: run.problem,
    phases: run.phases.map((p) => ({ phase: p.phase, name: p.name, data: p.data })),
    errors: run.errors,
    notes: run.notes,
    failed: run.failed,
    preset: run.preset,
    method: run.method,
    total_tokens: run.tokens,
    duration: run.duration,
    kind: 'pipeline',
    response_content: buildMarkdownFromPhases(run.phases),
    pipeline_id: run.runId,
  };
}

/**
 * The latest question with its own finished answer, for the memory panel's Learn.
 * Undefined while that answer is missing or still streaming: pairing the newest
 * question with an earlier answer saved a wrong memory.
 */
export function lastFinishedTurn(
  messages: Array<{ role: string; content: string; isStreaming?: boolean; runId?: string }>,
): { prompt: string; response: string; runId?: string } | undefined {
  const asked = messages.map((m) => m.role).lastIndexOf('user');
  if (asked < 0) return undefined;
  const answers = messages.slice(asked + 1).filter((m) => m.role === 'assistant');
  const answer = answers.at(-1);
  if (!answer?.content || answers.some((m) => m.isStreaming)) return undefined;
  return { prompt: messages[asked].content, response: answer.content, runId: answer.runId };
}

/**
 * What to tell the user when saving a conversation to this device fails
 * (audit 8 WS9-6). A full IndexedDB raises `QuotaExceededError`; offering to
 * clear history is the only fix the user has, so `offerClear` says when to ask.
 */
export function saveFailureNotice(err: unknown): { content: string; offerClear: boolean } {
  const quota = (err as { name?: string } | null)?.name === 'QuotaExceededError';
  return {
    content: quota
      ? 'This conversation could not be saved on this device: its storage is full.'
      : 'This conversation could not be saved on this device.',
    offerClear: quota,
  };
}
