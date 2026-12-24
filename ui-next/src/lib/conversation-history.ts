import { Conversation } from './types';

export interface LoadedConversationMessage {
  id: string;
  runId?: string;
  role: 'user' | 'assistant' | 'error' | 'info';
  content: string;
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
