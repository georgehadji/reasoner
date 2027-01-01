import { openDB, deleteDB, DBSchema } from 'idb';
import { Conversation, ConversationSummary } from './types';

interface ARADB extends DBSchema {
  conversations: {
    key: string;
    value: Conversation;
    indexes: { conversation_id: string; timestamp: string };
  };
}

// One database per signed-in user (UI-5). A single shared database let user B
// see user A's conversations on a shared browser after A signed out.
const LEGACY_DB_NAME = 'ARA_Pipeline_v2';
const DB_VERSION = 3;
const STORE_NAME = 'conversations';
const PAGE_SIZE = 50;
const DELETE_TIMEOUT_MS = 3000;

let historyOwner: string | null = null;

function dbName(userId: string | null): string {
  return `${LEGACY_DB_NAME}_${userId ?? 'anon'}`;
}

/** Point history at this user's database. Call before the user is published to the store. */
export function setHistoryOwner(userId: string | null): void {
  historyOwner = userId;
}

/** The user whose database getDB() opens right now. A run captures it at start (see useRunController). */
export function getHistoryOwner(): string | null {
  return historyOwner;
}

/** Delete one user's local history: on sign-out (anon) and on account deletion. */
export async function deleteHistory(userId: string | null): Promise<void> {
  // Bounded: a delete stays pending while another tab holds a connection that
  // ignores versionchange, and account deletion must not wait on that forever.
  let timer: ReturnType<typeof setTimeout> | undefined;
  const timeout = new Promise<void>((resolve) => { timer = setTimeout(resolve, DELETE_TIMEOUT_MS); });
  try {
    await Promise.race([deleteDB(dbName(userId)), timeout]);
  } finally {
    clearTimeout(timer);
  }
}

/** Decision Q9: the pre-UI-5 shared database has no owner, so it is cleared, not migrated. */
export async function clearLegacyHistory(): Promise<void> {
  await deleteDB(LEGACY_DB_NAME);
}

export async function getDB(owner: string | null = historyOwner) {
  return openDB<ARADB>(dbName(owner), DB_VERSION, {
    // Helpers never close their connection; yield to a pending deleteDB/upgrade.
    blocking(_current, _blocked, event) {
      (event.target as IDBDatabase).close();
    },
    upgrade(db, oldVersion, _newVersion, transaction) {
      if (!db.objectStoreNames.contains(STORE_NAME)) {
        const store = db.createObjectStore(STORE_NAME, { keyPath: 'id' });
        store.createIndex('conversation_id', 'conversation_id', { unique: false });
        store.createIndex('timestamp', 'timestamp', { unique: false });
      } else if (transaction) {
        const store = transaction.objectStore(STORE_NAME);
        if (oldVersion < 2 && !store.indexNames.contains('conversation_id')) {
          store.createIndex('conversation_id', 'conversation_id', { unique: false });
        }
        if (oldVersion < 3 && !store.indexNames.contains('timestamp')) {
          store.createIndex('timestamp', 'timestamp', { unique: false });
        }
      }
    },
  });
}

// `owner` pins the write to a user's database; omitted, it follows the current owner.
export async function saveConversation(data: Conversation, owner?: string | null): Promise<string> {
  const db = await getDB(owner);
  const record: Conversation = {
    id: data.id || Date.now().toString(),
    conversation_id: data.conversation_id || data.id || Date.now().toString(),
    turn_number: data.turn_number || 1,
    timestamp: data.timestamp || new Date().toISOString(),
    problem: data.problem,
    phases: data.phases,
    errors: data.errors || [],
    notes: data.notes,
    failed: data.failed,
    preset: data.preset || 'unknown',
    method: data.method || 'multi-perspective',
    total_tokens: data.total_tokens || null,
    duration: data.duration,
    kind: data.kind || 'pipeline',
    response_content: data.response_content,
    images: data.images,
    // These two are declared on Conversation but were missing from this
    // literal, so they were dropped on every save. pipeline_id is the
    // load-bearing one: chat/page.tsx sets it on a finished run, and
    // Sidebar.tsx gates the Resume button on `conv.pipeline_id`, reading a
    // conversation back out of here -- so the button could never appear for a
    // persisted run and resume-after-reload was dead. `widgets` has no writer
    // today; it is restored because omitting a declared field from an explicit
    // literal is the same latent bug waiting for its first writer.
    widgets: data.widgets,
    pipeline_id: data.pipeline_id,
    prompt_meta: data.prompt_meta,
  };
  await db.put(STORE_NAME, record);
  return record.id;
}

export async function loadAllConversations(): Promise<Conversation[]> {
  const db = await getDB();
  const results = await db.getAll(STORE_NAME);
  return results.sort((a, b) => new Date(b.timestamp).getTime() - new Date(a.timestamp).getTime());
}

export async function loadConversation(id: string): Promise<Conversation | undefined> {
  const db = await getDB();
  return db.get(STORE_NAME, id);
}

export async function loadConversationsByThread(conversationId: string): Promise<Conversation[]> {
  const db = await getDB();
  const index = db.transaction(STORE_NAME).store.index('conversation_id');
  // The index orders equal keys by record id, not by time.
  const turns = await index.getAll(conversationId);
  return turns.sort((a, b) => new Date(a.timestamp).getTime() - new Date(b.timestamp).getTime());
}

/** Delete the whole conversation that record `id` belongs to: each turn is its own record. */
export async function deleteConversation(id: string): Promise<void> {
  const db = await getDB();
  const tx = db.transaction(STORE_NAME, 'readwrite');
  const thread = (await tx.store.get(id))?.conversation_id;
  const ids = thread ? await tx.store.index('conversation_id').getAllKeys(thread) : [id];
  await Promise.all([...ids.map((key) => tx.store.delete(key)), tx.done]);
}

export interface ConversationPage {
  items: ConversationSummary[];
  nextCursor?: IDBValidKey;
  /** Records older than this page exist; `nextCursor` is set on the last page too. */
  hasMore?: boolean;
}

/** List rows only: phases and base64 images stay in IndexedDB until the conversation is opened (WS9-7). */
export function toSummary(c: Conversation): ConversationSummary {
  const { id, conversation_id, timestamp, problem, preset, method, kind, pipeline_id } = c;
  return { id, conversation_id, timestamp, problem, preset, method, kind, pipeline_id };
}

export async function loadConversationsPage(
  cursor?: IDBValidKey,
  direction: IDBCursorDirection = 'prev',
): Promise<ConversationPage> {
  const db = await getDB();
  const tx = db.transaction(STORE_NAME, 'readonly');
  const store = tx.objectStore(STORE_NAME);
  const index = store.index('timestamp');
  const results: ConversationSummary[] = [];
  let lastCursor: IDBValidKey | undefined;

  const range = cursor === undefined
    ? null
    : direction === 'prev'
      ? IDBKeyRange.upperBound(cursor, true)
      : IDBKeyRange.lowerBound(cursor, true);

  let cursorResult = await index.openCursor(range, direction);

  // The index is non-unique and the next page starts strictly after lastCursor, so
  // a page must not end inside a run of equal timestamps: finish the run.
  while (cursorResult && (results.length < PAGE_SIZE || cursorResult.key === lastCursor)) {
    results.push(toSummary(cursorResult.value as Conversation));
    lastCursor = cursorResult.key;
    cursorResult = await cursorResult.continue();
  }

  return { items: results, nextCursor: lastCursor, hasMore: cursorResult !== null };
}

export async function clearAllConversations(): Promise<void> {
  const db = await getDB();
  await db.clear(STORE_NAME);
}
