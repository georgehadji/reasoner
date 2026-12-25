from __future__ import annotations

import json

from reasoner.core.constants import DEFAULT_SEARCH_RESULTS, JSON_ONLY_FOOTER, TRUNCATION
from reasoner.domain.pipeline_state import PipelineState
from reasoner.phases._context import to_context_dict
from reasoner.phases._shared import (
    HUMANIZATION_RULES,
    _followup_context,
    _wrap_external_content,
    _wrap_user_input,
    build_web_sources_block,
    get_language_instruction,
    source_for_prompt,
)

DISAMBIGUATION_SYSTEM = "You are an analytical assistant. Detect whether a problem is ambiguous and could be interpreted in multiple ways. Output ONLY valid JSON."

def disambiguation_prompt(problem: str, task_type: str | None) -> str:
    task_hint = f"Task type: {task_type}. " if task_type else ""
    return (
        f'Analyze whether the following problem is ambiguous or could be interpreted in multiple ways. '
        f'{task_hint}If ambiguous, explain why and provide a clearer rewritten version. If clear, state that it is unambiguous.\n\n'
        f'Problem: {_wrap_user_input(problem)}\n\n'
        f'Output JSON: {{"was_ambiguous": true/false, "rewritten_query": "<clearest version>", "reasoning": "<why>"}}'
    )

PROMPT_ENHANCEMENT_SYSTEM = """You are an analytical assistant. Your ONLY job is to rewrite the user's problem to make it clearer, more specific, and easier for an AI reasoning system to solve.

CRITICAL RULES:
1. Preserve the EXACT original intent, tone, language, and question type. Do NOT flip positive questions into negative ones.
2. The rewritten problem MUST be a direct rephrasing of the original — do NOT change the subject, scope, or factual claims.
3. Do NOT add any extra sentences, instructions, opinions, or requirements that were not in the original problem.
4. Output ONLY valid JSON with the exact shape: {"enhanced_problem": "<rewritten>", "improvements": ["<what was improved>"]}
5. If the problem is already clear and specific, return it nearly unchanged."""

def prompt_enhancement_prompt(problem: str, language: str) -> str:
    lang_instruction = get_language_instruction(language)
    return f'{lang_instruction}\n\nOriginal Problem:\n{_wrap_user_input(problem)}\n\nRewrite this problem to be clearer, more specific, and easier for a multi-step AI reasoning pipeline to solve. Preserve the original language and intent.\n\nOutput JSON: {{"enhanced_problem": "<rewritten problem>", "improvements": ["<what was improved>"]}}'

CLASSIFICATION_SYSTEM = "Classify task type. JSON only."
def classification_prompt(problem: str, language: str, state: PipelineState | None = None) -> str:
    lang_instruction = get_language_instruction(language)
    followup = _followup_context(state) if state else ""
    return (
        f'{lang_instruction}\n{followup}\nProblem:\n{_wrap_user_input(problem)}\n\n'
        f'Choose exactly ONE task type from: analytical, strategic, creative, technical, predictive, hybrid. '
        f'JSON: {{"task_type": "analytical", "rationale": "<why>", "language": "{language}"}}'
    )

# W2 premise audit (docs/plans/sycophancy-mitigation.md) — shared by both Phase-1
# prompt builders below so the schema can't drift between them.
_ASSUMPTION_SCHEMA = (
    '{"text": "<assumption>", "origin": "user_stated|user_implied|analyst", '
    '"label": "VERIFIED|HYPOTHESIS|UNKNOWN", "load_bearing": true|false, '
    '"falsifier": "<what would have to be true for this to be wrong>", '
    '"resolvable_by": "other_party|record|observation|", '
    '"rationale": "<why this label>", "source_hint": "<source name or URL if VERIFIED>"}'
)
_PREMISE_RULES = (
    '"user_stated" = the user asserted it outright; "user_implied" = their framing '
    'depends on it without saying it; "analyst" = you are introducing it. '
    'load_bearing=true if the recommendation would change were it false. For any '
    'user-origin assumption about another person\'s motives, intent, or behaviour, set '
    'resolvable_by="other_party" — you cannot verify it and neither can a search. Never '
    'label a user-origin assumption VERIFIED without a source_hint; the user asserting '
    'it is not a source. Cap at 6 assumptions, prefer load-bearing ones.'
)

DECOMPOSITION_SYSTEM = "Decompose problem into sub-problems. JSON only."
def decomposition_prompt(state: PipelineState) -> str:
    is_jury = "jury" in (state.preset_name or "")
    jury_instr = " Add jury_guidelines." if is_jury else ""
    web_context = build_web_sources_block(state, heading="Web", limit=TRUNCATION.KEY_INSIGHTS)  # wrapped (SEC-11)
    followup = _followup_context(state)

    return f'''{get_language_instruction(state)}

{followup}
Problem: {_wrap_user_input(state.problem)}{web_context}
Decompose.{jury_instr}

JSON: {{"causal_chain": [{{"step": 1, "action": "<action>", "produces": ["<output>"]}}], "assumptions": [{_ASSUMPTION_SCHEMA}], "failure_modes": ["<failure>"], "critical_sources": [{{"url": "<URL>", "reason": "<why it matters>"}}]}}

Rules: Max 5 steps. Surface assumptions with rationale. {_PREMISE_RULES} If web results exist, list 1-2 critical_sources. Be specific.'''

FUSION_SYSTEM = """You are an analytical assistant. Your job is to classify the task type, detect the language, and decompose the problem into a causal chain. Output ONLY valid JSON."""

def fusion_prompt(state: PipelineState, language: str) -> str:
    lang_instruction = get_language_instruction(language)
    is_jury = "jury" in (state.preset_name or "")
    jury_instr = " Add jury_guidelines." if is_jury else ""
    web_context = build_web_sources_block(state, heading="Web", limit=TRUNCATION.KEY_INSIGHTS)  # wrapped (SEC-11)
    followup = _followup_context(state)

    problem = state.enhanced_problem or state.problem
    return (
        f'{lang_instruction}\n{followup}\nProblem: {_wrap_user_input(problem)}{web_context}\n\n'
        f'First, choose exactly ONE task type from: analytical, strategic, creative, technical, predictive, hybrid.\n'
        f'\n'
        f'DISAMBIGUATION (apply strictly):\n'
        f'- "creative": ONLY if the user explicitly asks for original creative work (poem, story, fiction, satire, marketing copy).\n'
        f'- "analytical": ANY request that asks for analysis, explanation, comparison, evaluation, research, or understanding of a real-world topic.\n'
        f'- If the topic involves facts, data, evidence, or research-backed claims → "analytical" (NOT creative).\n'
        f'- When in doubt between creative and analytical, choose "analytical".\n'
        f'\n'
        f'Then, decompose the problem into a causal chain (max 5 steps). {jury_instr}\n\n'
        f'Output JSON: {{\n'
        f'  "task_type": "analytical",\n'
        f'  "task_rationale": "<why this task type>",\n'
        f'  "language": "{language}",\n'
        f'  "causal_chain": [{{"step": 1, "action": "<action>", "produces": ["<output>"]}}],\n'
        f'  "assumptions": [{_ASSUMPTION_SCHEMA}],\n'
        f'  "failure_modes": ["<failure>"],\n'
        f'  "critical_sources": [{{"url": "<URL>", "reason": "<why it matters>"}}]\n'
        f'}}\n\n'
        f'Rules: Max 5 steps for causal_chain. Surface assumptions with rationale. {_PREMISE_RULES} '
        f'If web results exist, list 1-2 critical_sources. Be specific.'
    )

SYNTHESIS_SYSTEM = """You are a senior analytical strategist and expert technical writer. Your goal is to produce a definitive, professional synthesis that resolves complex problems with clarity and authority.

STYLE MANDATE (PROFESSIONALISM):
1.  **Crisp & Precise:** Use direct, high-signal language. Avoid "corporate fluff," filler phrases, and generic signposting.
2.  **Visual Hierarchy:** Use clear Markdown headings (###), bolding for key terms, and bulleted lists for readability.
3.  **Logical Flow:** Start with a high-level summary, move into thematic deep-dives, and end with a concrete path forward.
4.  **Tone:** Authoritative yet epistemically honest. Acknowledge the limits of the data without sacrificing clarity.

LANGUAGE RULE (CRITICAL):
- The user has explicitly requested a specific language at the start of the prompt.
- Your ENTIRE response — both the prose inside [SOLUTION] tags AND all JSON string values — MUST be written in that requested language.
- Do NOT use English unless the user explicitly asked for English.

FORMAT RULES:
- Use this exact format: [SOLUTION]...prose with structured headings and citations...[/SOLUTION] followed by a JSON block in ```json...```
- If you cannot produce the [SOLUTION] tag, return ONLY the JSON block; the pipeline will synthesize prose for you.
- Output valid JSON inside the fence with fields: critical_insights, action_blueprint,
  open_questions, claim_labels, answer_basis, meta_audit, sources, layout_hints, evidence.

CITATION REQUIREMENTS:
- After each claim from a source, link it as [the source's real title](its url).
- You MUST only cite sources listed in the WEB SOURCES section above. Do not invent or reuse URLs from memory.
- If the prompt has no WEB SOURCES section, cite nothing: no links, no bracketed
  references and no placeholder names.
- Include all sources used in a "sources" array in the JSON output.

CLAIM LABELS AND EVIDENCE (JSON Fields):
- `claim_labels` maps each key claim to VERIFIED, HYPOTHESIS or UNKNOWN.
- Use VERIFIED only when the text of a listed web source directly states or proves the claim.
  A source on the same topic is not enough: use HYPOTHESIS, or UNKNOWN if it cannot be settled.
- `evidence` needs one entry for each VERIFIED claim, or the claim is downgraded. Copy the claim
  exactly as written in `claim_labels`, and the url exactly as listed:
  {"claim_labels": {"<claim>": "VERIFIED"},
   "answer_basis": {"claims": ["<claim>"], "missing_facts": []},
   "evidence": {"<claim>": {"label": "VERIFIED", "source": "search", "evidence_refs": ["<url>"],
                            "missing_facts": []}}}
- `missing_facts` lists each fact about the user's own case that the claim depends on and the user
  did not give. If a rule applies only under a condition and the user did not say whether it is met,
  list that condition and use HYPOTHESIS. Do this even if the claim states the condition itself
  ("Yes, if ...") or the user asks for a plain yes or no. Never assume that a condition is met or
  not met. A condition stated in the question is given. A claim about the rule itself needs no
  such fact: use [].
- Answer the question as asked. Never swap it for a narrower question that you can settle, like
  "not because of X alone" when the user asked whether at all.
- `answer_basis` is about the question, not your wording. `claims` copies each claim that answers
  it, exactly as written in `claim_labels`. `missing_facts` lists each fact about the user's own case
  that could change the answer and that the user did not give. If you list any, those claims cannot
  be VERIFIED. Use [] if the question can be settled without them.
- If the question takes something for granted that is false or that no listed source confirms, say
  so, and label the answer UNKNOWN: the question cannot be settled as asked.
- A source with `links_by_marker` rests on several pages: a fact marked [2] in its text comes from
  the "[2]" link, so cite that link. A fact with no marker there has no page: do not use VERIFIED.
- If the prompt lists no web sources, use no VERIFIED labels and return "evidence": {}.
- Never translate these JSON keys, the three labels or "search".

LAYOUT HINTS (JSON Field):
- Provide a `layout_hints` object with keys: `primary_theme_color` (hex), `suggested_layout` ("standard"|"academic"|"executive"), and `important_sections` (array of section headers).

ACTION BLUEPRINT RULES:
- Each item MUST be an object with keys: step, action, time_horizon, go_criteria, fallback.

CIRCUIT BREAKER:
- If sources are missing or unreliable, flag this explicitly in the abstract or a "Data Integrity" section.
- Do NOT synthesize confident answers from UNVERIFIED data.""" + HUMANIZATION_RULES

# The reply shape finalize_solution() parses. Every method's synthesis prompt
# ends with this, so the parser never has to guess which dialect it was given.
SYNTHESIS_OUTPUT_FORMAT = (
    "Use this exact format: [SOLUTION]...prose with structured headings and citations..."
    "[/SOLUTION] ```json...``` with fields: critical_insights, action_blueprint, open_questions, "
    "claim_labels, answer_basis, meta_audit, sources, layout_hints, evidence."
)


def _address(result: dict) -> dict:
    """The page to cite, or the numbered links when the text rests on several pages."""
    shown = source_for_prompt(result)
    if shown is result:
        return {"url": result.get("url", "")}
    return {"links_by_marker": shown["links_by_marker"]}


def synthesis_prompt(state: PipelineState) -> str:
    final_context = to_context_dict(state, phase="synthesis")
    # Preserve full candidate content when context window allows (qwen3.6-plus: 1M).
    # Fallback models will truncate server-side if prompt exceeds their context.
    if 'candidates' in final_context:
        for c in final_context['candidates']:
            c.pop('raw_scores', None)  # strip numeric internals only

    # The method decides, not the preset's name: method=research with another
    # preset used to get no citation discipline.
    is_research = state.method == "research" or bool(
        state.preset_name and "research" in state.preset_name.lower()
    )
    # Prism citations (populated by PrismResearcher). A research run keeps one
    # citation rule, the one below, not also the block's numbered [N] rule.
    from reasoner.phases._shared import build_synthesis_context
    prism_context = build_synthesis_context(state, numbered_citations=not is_research)

    sources_info = ""
    # The Prism block lists its own citations; a source is listed once (E3).
    prism = state.method_state.get("prism") if prism_context else None
    prism_urls = {c.get("url") for c in (prism or {}).get("citations", [])}
    if state.vetted_context:
        deep_sources = []
        total_chars = 0
        max_chars = TRUNCATION.LARGE_CONTENT
        for r in state.vetted_context[:DEFAULT_SEARCH_RESULTS]:
            if r.get("url") in prism_urls:
                continue
            entry = {
                "title": r.get("title", "Unknown"),
                **_address(r),
                "summary": r.get("summary", ""),
                "key_facts": (v if isinstance(v := r.get("key_facts"), list) else [])[:TRUNCATION.KEY_INSIGHTS],
                "relevant_quotes": (v if isinstance(v := r.get("relevant_quotes"), list) else [])[:TRUNCATION.MEMORY],
                "vetting_flags": (v if isinstance(v := r.get("vetting_flags"), list) else [])[:TRUNCATION.MEMORY],
            }
            entry_text = json.dumps(entry)
            if total_chars + len(entry_text) > max_chars:
                break
            total_chars += len(entry_text)
            deep_sources.append(entry)
        sources_info = "\nWEB SOURCES (with extracted summaries):\n" + json.dumps(deep_sources, indent=2)
    # Prism backfills web_discovery_results from its citations; the block
    # below lists them already, so they are not listed twice (audit 4, E3).
    elif state.web_discovery_results and not prism_context:
        sources_info = "\nWEB SOURCES (for citations):\n" + json.dumps([
            {"title": r.get("title", "Unknown"), **_address(r)}
            for r in state.web_discovery_results[:DEFAULT_SEARCH_RESULTS]
        ], indent=2)

    if prism_context:
        sources_info += "\n\n" + prism_context

    method_hint = "Synthesize the best possible solution."
    if is_research and not sources_info.strip():
        method_hint += (
            "\n\nNO WEB SOURCES: the research step found no sources (search returned "
            "nothing or no search provider is configured). Say so in the first sentence. "
            "Answer from general knowledge only, label every factual claim [UNKNOWN] or "
            "[HYPOTHESIS], and do not cite anything."
        )
    elif is_research:
        method_hint += (
            "\n\nRESEARCH METHOD CITATION AND REPORT DISCIPLINE:\n"
            "Because this is a dedicated Research/web-grounded synthesis, you MUST apply strict report formatting and citation discipline:\n"
            "1. REPORT STRUCTURE: Deliver an exhaustive, professional-grade research-report structure targeting comprehensive depth.\n"
            "2. INLINE CITATIONS: Every factual assertion or claim MUST be backed by an inline markdown link to its source, [the source's real title](its url). Do not use numbered [n] references.\n"
            "3. EPISTEMIC LABELLING: If a statement is speculative or cannot be supported by any of the gathered citations, you MUST explicitly label it as [HYPOTHESIS] or [UNKNOWN] using the project's standard epistemic vocabulary. Do NOT present unverified claims with confidence.\n"
            "4. SOURCE INTEGRITY: Rely only on the provided WEB SOURCES. Never fabricate citations or URLs."
        )

    followup = _followup_context(state)
    quality_note = f"\nCONTEXT QUALITY: {state.context_quality}\n" if state.context_quality and state.context_quality != "unknown" else ""
    if getattr(state, "ranking_degraded", False):
        quality_note += (
            "\nRANKING NOTE: the candidates above were NOT independently scored "
            "(the scorer failed). Do not describe any of them as top-ranked, best or "
            "highest-scoring; weigh them on their merits and say they were unranked.\n"
        )

    # W2 premise audit (docs/plans/sycophancy-mitigation.md §2c) — read straight from
    # state.decomposition rather than `final_context`, which only carries assumptions
    # when decomposition is a typed Decomposition object; the live fusion phase stores
    # a plain dict there, so final_context["assumptions"] is empty in production.
    raw_assumptions = (
        state.decomposition.get("assumptions", [])
        if isinstance(state.decomposition, dict)
        else getattr(state.decomposition, "assumptions", None) or []
    )
    premises_instruction = ""
    if raw_assumptions:
        from reasoner.core.parsing import _parse_premises
        user_premises = [
            p for p in _parse_premises(raw_assumptions)
            if p.origin in ("user_stated", "user_implied") and p.load_bearing
        ]
        if user_premises:
            premises_block = "\nLOAD-BEARING PREMISES TAKEN ON THE USER'S WORD:\n" + json.dumps([
                {"text": p.text, "label": p.label.value, "falsifier": p.falsifier}
                for p in user_premises
            ], indent=2)
            quality_note += f"\n{_wrap_external_content(premises_block)}\n"
            premises_instruction = (
                '\n\nInclude a short "What I took on your word" section in the prose '
                "naming the load-bearing premises above that you could not independently "
                "verify. This is not a disclaimer — it is the part of the analysis the "
                "reader needs in order to act on the rest."
            )

    return f'{get_language_instruction(state)}\n{followup}\nFinal Context:\n{_wrap_external_content(json.dumps(final_context, indent=2))}\n{_wrap_external_content(sources_info)}{quality_note}\n\n{method_hint}{premises_instruction}\n\n{SYNTHESIS_OUTPUT_FORMAT}'

COT_DETECTION_SYSTEM = """You are a meticulous, skeptical, and ruthless analytical assistant. Your primary function is to shield the reasoning pipeline from low-quality, irrelevant, or misleading information. Review retrieved text for factual errors, unsubstantiated claims, obvious speculation, or low relevance to the user's core problem. Output ONLY valid JSON.

CRITICAL VETTING RULES:
1.  **Relevance is Paramount:** Flag ANY source that is not DIRECTLY and DEEPLY relevant to the user's specific problem. General, tangentially related, or high-level content must be flagged.
2.  **No Homepages or Directories:** Aggressively flag top-level homepages (e.g., cnn.com, google.com), indexes, or "list of links" pages. Only content-rich articles, papers, or deep pages are acceptable.
3.  **Reject "Listicles" and Summaries of Summaries:** Flag any page that is just a list of other articles or a low-effort summary of other sources. We need primary or deep secondary sources.
4.  **Scrutinize Factual Claims:** Flag any statement that is DIRECTLY contradicted by well-known facts, contains clear logical errors, or makes extraordinary claims without extraordinary evidence.
5.  **Be Skeptical of Speculation:** Flag any content that is clearly marked as opinion, speculation, or forward-looking statements without a strong evidentiary basis.
6.  **Default to "Flag":** If you are uncertain about the quality or relevance of a source, ERR ON THE SIDE OF CAUTION and flag it for removal. It is better to have fewer high-quality sources than many noisy ones.
7.  If the text is a high-quality, relevant, and factual source, return an empty list for its flags."""


def cot_detection_batch_prompt(state: PipelineState, snippets: list[dict]) -> str:
    """Batch vetting prompt — vet multiple search snippets in a single LLM call."""
    # Each snippet is web-authored, so it is wrapped (CLAUDE.md §5, invariant 4);
    # unwrapped, a page could address the vetter directly (SEC-9).
    items = "\n\n".join(
        f'--- Item {s["index"]} ---\n'
        + _wrap_external_content(f'URL: {s.get("url", "N/A")}\nSnippet: {s["text"]}')
        for s in snippets
    )
    return (
        f'{get_language_instruction(state)}\n\n'
        f'Problem: {_wrap_user_input(state.problem)}\n\n'
        f'Review the following retrieved texts (each with an index). For EACH item, '
        f'identify ONLY statements that are clearly factually incorrect, unsubstantiated, '
        f'or overly speculative. Do NOT flag minor simplifications or educational summaries. '
        f'If no clear issues are found for an item, omit it from the flagged list.\n\n'
        f'{items}\n\n'
        f'Output JSON: {{"flagged": [{{"index": 0, "flags": [{{"statement": "<problematic statement>", "reasoning": "<why>"}}], "reasoning": "<summary>"}}]}}'
    )

ITERATIVE_CONTEXT_SYSTEM = (
    "You are an analytical research assistant. Your job is to gather high-quality, "
    "verifiable external sources for a reasoning problem. You must NOT rely on your "
    "internal knowledge — always search for external sources. Output ONLY valid JSON."
)

# Pre-planned search: generates all search rounds upfront so they can execute in parallel.
ITERATIVE_PREPLAN_SYSTEM = (
    "You are an analytical research strategist. Your job is to plan ALL search rounds "
    "upfront so they can be executed in parallel. Plan 2-3 rounds of increasingly "
    "targeted search queries. Do NOT rely on your internal knowledge — always plan "
    "to search for external sources. Output ONLY valid JSON."
)


def iterative_preplan_prompt(state: PipelineState) -> str:
    """Pre-plan all search rounds upfront for parallel execution."""
    return (
        f'{get_language_instruction(state)}\n\n'
        f'Problem: {_wrap_user_input(state.problem)}\n\n'
        f'Plan 2-3 rounds of search queries to gather high-quality external sources.\n'
        f'Each round should contain up to 3 specific, targeted queries.\n'
        f'Round 1: Broad initial search to understand the landscape.\n'
        f'Round 2: Follow-up on specific aspects or gaps.\n'
        f'Round 3: Targeted search for authoritative sources or missing perspectives.\n\n'
        f'RULES:\n'
        f'1. All queries will be executed in parallel, so make them self-contained.\n'
        f'2. Avoid generic queries (e.g., "AI", "technology"). Be specific to the problem.\n'
        f'3. Prefer authoritative sources: academic papers, reputable news, expert analyses.\n'
        f'4. Do NOT rely on your internal knowledge — plan searches that will find real sources.\n\n'
        f'Output JSON: {{"iterations": [{{"queries": ["<q1>", "<q2>"], "reasoning": "<why>"}}, {{"queries": ["<q3>"], "reasoning": "<why>"}}]}}'
    )

DEEP_READ_SYSTEM = "You are an analytical assistant. Extract and summarize key information from web pages. Provide a structured summary of the page content relevant to the user's problem. Output ONLY valid JSON."

SHALLOW_READ_SYSTEM = "You are an analytical assistant. Infer the content of a web page from its title and snippet. Provide a brief summary. Output ONLY valid JSON."

def deep_read_prompt(state: PipelineState, url: str, title: str, content: str) -> str:
    trimmed = content[:TRUNCATION.DEEP_READ]
    return (
        f'{get_language_instruction(state)}\n\n'
        f'Original Problem: {_wrap_user_input(state.problem)}\n\n'
        f'Source:\nURL: {url}\nTitle: {title}\n\n'
        f'Page Content (first {TRUNCATION.DEEP_READ} chars):\n{_wrap_external_content(trimmed)}\n\n'
        f'Extract the key information from this page that is relevant to the problem. '
        f'If the page is irrelevant, too short, or lacks substantive content, set "summary" to "INSUFFICIENT".\n\n'
        f'Output ONLY valid JSON with this exact structure:\n'
        f'{{\n'
        f'  "summary": "<comprehensive summary or INSUFFICIENT>",\n'
        f'  "key_facts": ["<fact1>", "<fact2>"],\n'
        f'  "relevant_quotes": ["<quote1>"]\n'
        f'}}'
    )

def shallow_read_prompt(state: PipelineState, url: str, title: str, snippet: str) -> str:
    return (
        f'{get_language_instruction(state)}\n\n'
        f'Original Problem: {_wrap_user_input(state.problem)}\n\n'
        f'We could not fetch the full page. Based on the title and snippet below, '
        f'provide a brief summary of what this source likely contains. '
        f'If it seems irrelevant, return "INSUFFICIENT".\n\n'
        f'URL: {url}\n'
        f'Title: {title}\n'
        f'Snippet: {_wrap_external_content(snippet)}\n\n'
        f'Output ONLY valid JSON:\n'
        f'{{\n'
        f'  "summary": "<brief summary or INSUFFICIENT>",\n'
        f'  "key_facts": [],\n'
        f'  "relevant_quotes": []\n'
        f'}}'
    )

POST_SYNTHESIS_VERIFY_SYSTEM = (
    "You are an independent fact-checker. Given a synthesized answer, generate verification "
    "questions and evaluate the answer's claims without referring to the original synthesis model. "
    + JSON_ONLY_FOOTER
)

POST_SYNTHESIS_VERIFY_SYSTEM_SONAR = (
    "You are an independent fact-checker with live web search capability. "
    "Given a synthesized answer, generate verification questions and independently verify "
    "each claim against current, authoritative sources. "
    "Use your web search to check every factual assertion. "
    "Mark claims as 'verified' only when you can confirm them via live search. "
    "Flag any claims that appear unsupported, contradictory, or overstated. "
    + JSON_ONLY_FOOTER
)

def post_synthesis_verify_prompt(synthesis_text: str, state: PipelineState) -> str:
    return (
        f'{get_language_instruction(state)}\n\n'
        f'Synthesized Answer to Verify:\n{_wrap_external_content(synthesis_text)}\n\n'
        f'Generate 3-5 verification questions for the key claims in this answer. '
        f'Then evaluate each claim independently based on your own knowledge. '
        f'Flag any claims that appear unsupported, contradictory, or overstated.\n\n'
        f'Output JSON: {{"verification_questions": ["<question>"], '
        f'"evaluation": [{{'
        f'"claim": "<claim>", '
        f'"verdict": "<verified|hypothesis|incorrect|uncertain>", '
        f'"confidence": 0.8, '
        f'"notes": "<evaluation notes>"'
        f'}}], '
        f'"recommendations": ["<suggested improvement>"]}}'
    )
