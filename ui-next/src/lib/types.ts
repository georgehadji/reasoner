export type MethodId =
  | 'multi-perspective'
  | 'debate'
  | 'scientific'
  | 'socratic'
  | 'research'
  | 'jury'
  | 'pre-mortem'
  | 'bayesian'
  | 'dialectical'
  | 'analogical'
  | 'delphi'
  | 'cove'
  | 'sot'
  | 'tot'
  | 'pot'
  | 'self-discover'
  | 'writing'
  | 'brainstorming';

export interface TokenCount {
  input: number;
  output: number;
  total: number;
}

export interface PhaseEvent {
  type: 'start' | 'prompt_enhanced' | 'phase_start' | 'phase_complete' | 'phase_quality' | 'phase_retry' | 'phase_warning' | 'phase_error' | 'error' | 'cancelled' | 'done' | 'agent_start' | 'agent_complete' | 'text_chunk' | 'widget' | 'recall_used' | 'research_step_emitted' | 'research_citations_ready' | 'method_selected' | 'connecting';
  /** On `connecting`, for an anonymous run only: what /api/stop needs to stop it. */
  stop_token?: string;
  /** phase_quality fields. null: checked but not graded. */
  score?: number | null;
  passed?: boolean;
  reason?: string;
  attempt?: number;
  /** phase_retry fields */
  max_attempts?: number;
  phase?: number;
  name?: string;
  data?: Record<string, unknown>;
  cached?: boolean;
  errors?: string[];
  total_tokens?: TokenCount;
  duration?: number;
  message?: string;
  original?: string;
  enhanced?: string;
  /** Populated on `type === 'start'` when the backend auto-selected a method. */
  auto_selected_method?: string;
  /** Agent activity tracking */
  agent?: string;
  role?: string;
  task?: string;
  model?: string;
  models?: string[];
  error?: string | null;
  /** Streaming text chunk */
  text?: string;
  /** Structured error fields */
  error_type?: string;
  retryable?: boolean;
  retry_after?: number;
  /** On `error`: false when only a non-critical phase failed and the run goes on. */
  fatal?: boolean;
  /** Cost transparency fields on done event */
  total_cost_usd?: number;
  phase_costs?: Record<string, number>;
  /** Memory recall fields */
  memory_count?: number;
  memory_ids?: string[];
  /** Prism research step fields */
  step_type?: string;
  queries?: string[];
  plan?: string;
  urls?: string[];
  citation_count?: number;
  source_types?: string[];
  /** `method_selected` fields — HyperGate's routing decision, emitted once per run. */
  action?: 'direct' | 'pipeline' | 'web_search';
  method?: string;
  confidence?: number;
  reasoning?: string;
  alternatives?: MethodAlternative[] | null;
}

/** A runner-up method HyperGate considered but did not pick. */
export interface MethodAlternative {
  method: string;
  confidence: number;
  rationale: string;
}

export interface Attachment {
  id: string;
  name: string;
  size: number;
  type: string;
  previewUrl?: string;
  extractedText?: string;
}

/** One distinct invisible/AI-provenance character carrier found in text. */
export interface ProvenanceCharHit {
  codepoint: string;
  label: string;
  count: number;
  kind: string;
  confidence: string;
  sample_offsets: number[];
}

/** Layer A text-scrub findings for one field (`domain.watermark.TextInspectReport`). */
export interface ProvenanceTextReport {
  length: number;
  suspicious_total: number;
  hits: ProvenanceCharHit[];
  notes: string[];
}

/** `state.meta.provenance_report`, set by synthesis_phase.py and carried on the
 * synthesis SSE payload's `data.provenance_report` field (see _ser_synthesis). */
export interface SynthesisProvenanceReport {
  core_solution: ProvenanceTextReport | null;
  critical_insights_removed: number;
  action_blueprint_removed: number;
  open_questions_removed: number;
}

/** GET /api/provenance/capabilities — what this deployment actually supports. */
export interface ProvenanceCapabilities {
  image_formats: string[];
  pixel_backend_bound: boolean;
  layer_b_enabled: boolean;
}

export interface ResearchStepEvent {
  step_type: 'searching' | 'reasoning' | 'reading';
  queries: string[];
  plan: string;
  urls: string[];
}

export interface Citation {
  url: string;
  title: string;
  snippet: string;
  source_type: 'web' | 'academic' | 'discussion' | 'file' | 'scraped';
}

export interface ConversationTurn {
  role: 'user' | 'assistant';
  content: string;
  attachments?: Attachment[];
}

export interface WidgetData {
  widget_type: string;
  name: string;
  result: Record<string, unknown>;
  citations?: string[];
}

export interface Conversation {
  id: string;
  conversation_id: string;
  turn_number: number;
  timestamp: string;
  problem: string;
  phases: Array<{ phase: number; name: string; data: unknown }>;
  errors: string[];
  /** Warnings and the stop notice: said to the user, but not failures. */
  notes?: string[];
  /** Stopped, cut off or fatally failed before an answer. Absent on older records. */
  failed?: boolean;
  preset: string;
  method: string;
  total_tokens: TokenCount | null;
  duration?: number;
  kind?: 'pipeline' | 'search' | 'image';
  response_content?: string;
  images?: Array<{ data: string; model?: string }>;
  widgets?: WidgetData[];
  prompt_meta?: { original?: string; enhanced?: string };
  /** Pipeline aggregate ID for resume functionality */
  pipeline_id?: string;
}

/** What the history list reads. The full record (phases, images) loads only when a conversation is opened. */
export type ConversationSummary = Pick<
  Conversation,
  'id' | 'conversation_id' | 'timestamp' | 'problem' | 'preset' | 'method' | 'kind' | 'pipeline_id'
>;

export interface AttachmentRef {
  file_id: string;
  filename: string;
  mime_type: string;
  extracted_text: string;
  size: number;
}

export interface RunRequest {
  problem: string;
  preset: string;
  top_k: number;
  sequential: boolean;
  enhance_prompt: boolean;
  expert?: boolean;
  web_search?: boolean;
  smart_search?: boolean;
  attachments?: AttachmentRef[];
  file_ids?: string[];
  client_run_id?: string;
  /** Skip HyperGate re-classification — used when the client already resolved
   *  a specific preset via /api/gate (user confirmed or accepted a method). */
  force_pipeline?: boolean;
  /** High-stakes only: the user's answers to the gate's missing-facts questions,
   *  keyed by question text (max 3, each side <= 200 chars). */
  facts?: Record<string, string>;
  /** ISO country code such as "GR", or "EU". */
  jurisdiction?: string;
}

export type StakesDomain = 'health' | 'legal' | 'financial';

export interface GateStakes {
  domain: StakesDomain;
  jurisdiction: string | null;
  jurisdiction_needed: boolean;
  missing_facts: string[];
}

export interface SynthesisScope {
  jurisdiction?: string | null;
  as_of?: string;
}

export type ReliabilityLevel = 'answer' | 'answer_with_caveats' | 'refer';

export interface SynthesisReliability {
  level?: ReliabilityLevel;
  reasons?: string[];
}

/** Response shape of POST /api/gate. */
export interface GateResponse {
  action: 'direct' | 'pipeline' | 'web_search';
  method: string | null;
  preset: string | null;
  confidence: number;
  reasoning: string | null;
  complexity: string | null;
  alternatives: (MethodAlternative & { preset: string | null })[];
  needs_confirmation: boolean;
  /** Null unless the problem is high-stakes (health, legal, financial). */
  stakes?: GateStakes | null;
}

export interface RunFollowupRequest {
  question: string;
  preset: string;
  top_k: number;
  sequential: boolean;
  enhance_prompt: boolean;
  expert?: boolean;
  web_search?: boolean;
  smart_search?: boolean;
  client_run_id?: string;
  conversation_id: string;
  history: ConversationTurn[];
  previous_synthesis: string;
  agent_model?: string | null;
  attachments?: AttachmentRef[];
  file_ids?: string[];
}

export interface PresetMeta {
  available: boolean;
  missing_keys?: string[];
}

export interface PresetsResponse {
  presets: Record<string, PresetMeta>;
  models: Record<string, unknown>;
}

export interface MethodPreset {
  id: string;
  label: string;
}

export interface MethodPhase {
  id: number;
  name: string;
}

export interface MethodDef {
  id: MethodId;
  name: string;
  icon: string;
  cost: number;
  description: string;
}
