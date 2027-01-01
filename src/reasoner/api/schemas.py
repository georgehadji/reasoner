"""Pydantic request/response schemas for the Reasoner API."""

from __future__ import annotations

import re
from typing import Annotated, Any

from pydantic import (
    AfterValidator,
    BaseModel,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from reasoner.core.constants import (
    DEFAULT_PRESET,
    DEFAULT_SANITIZER_MAX_LENGTH,
    DEFAULT_SEARCH_RESULTS,
    DEFAULT_SEQUENTIAL,
    DEFAULT_SOURCE_TYPE,
    DEFAULT_TOP_K,
    IMAGE_GEN_ALLOWED_ASPECT_RATIOS,
    IMAGE_GEN_ALLOWED_PRESETS,
    IMAGE_GEN_ALLOWED_RESOLUTIONS,
    IMAGE_GEN_DEFAULT_ASPECT_RATIO,
    IMAGE_GEN_DEFAULT_PRESET,
    IMAGE_GEN_DEFAULT_RESOLUTION,
    IMAGE_GEN_IMAGE_COUNT,
    IMAGE_GEN_MAX_IMAGE_COUNT,
    TRUNCATION,
)
from reasoner.core.constants_limits import (
    FOLLOWUP_HISTORY_TURNS,
    MAX_CONTEXT_CHARS,
    MAX_DATA_URL_CHARS,
)
from reasoner.core.model_policy import WESTERN_BLOCS
from reasoner.core.settings import settings
from reasoner.domain.preset_core import is_western_preset, retired_message, western_variant
from reasoner.domain.stakes import KNOWN_COUNTRIES
from reasoner.presets import is_valid_preset_name, resolve_preset_name

_AUTO_PRESET = re.compile(r"^auto-(western-)?(budget|premium)$")


def _western_preset(preset: str, western_only: bool, named_models: list[str]) -> str:
    """Map a ``western_only`` request to the Western twin of its preset.

    A Western-only run refuses any non-US/EU model the caller names here, as a
    422, rather than failing mid-run when build_provider refuses it.
    """
    if western_only:
        preset = western_variant(preset)
        if not _AUTO_PRESET.match(preset) and not is_valid_preset_name(preset):
            raise ValueError(f"No Western-only variant of preset: {_shown(preset)}")
    if is_western_preset(preset) and named_models:
        from reasoner.core.ports.model_registry_port import get_model_registry_port

        port = get_model_registry_port()
        bad = sorted(m for m in named_models if port.bloc_of(m) not in WESTERN_BLOCS)
        if bad:
            raise ValueError(f"A Western-only run cannot use non-US/EU models: {_shown(bad)}")
    return preset


def _refuse_retired(preset: str) -> str:
    """Refuse a preset of a removed method with the reason and what to use instead."""
    if message := retired_message(preset):
        raise ValueError(f"Invalid preset {message}")
    return preset


def _shown(value: object) -> str:
    """A refused value, safe to quote in an error: pydantic cannot carry a
    message that holds a lone surrogate, and answered 500 (hunt 2026-12-31)."""
    return str(value).encode("utf-8", "backslashreplace").decode("utf-8")


def _clean_preset(preset: str) -> str:
    """Accept an ``auto-*`` preset or a registered one; name the reason otherwise."""
    if _AUTO_PRESET.match(preset):
        return preset
    _refuse_retired(preset)
    if not is_valid_preset_name(preset):
        raise ValueError(f"Invalid preset: {_shown(preset)}")
    return resolve_preset_name(preset)


def _clean_question(text: str) -> str:
    """The one rule for a fresh question, whichever request carries it.

    Three request models each had their own, so a follow-up was cut at 10,000
    characters in silence where a first question was refused, and only a first
    question was refused for naming ``subprocess`` (hunt 2026-12-31 #3, #12).
    There is no word list for code here: the question is never executed or used
    as a template. Code a model writes is checked by core/code_safety.py.
    """
    if not text.strip():
        raise ValueError("Question cannot be empty")
    # Before any pass over the text, so refusing a huge one costs nothing.
    if len(text) > DEFAULT_SANITIZER_MAX_LENGTH:
        raise ValueError(f"Question too long (max {DEFAULT_SANITIZER_MAX_LENGTH} characters)")
    # Control characters, and lone surrogates: no UTF-8 sink can store those.
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff]", "", text)
    text = re.sub(r"<script[^>]*>.*?</script>", "", text, flags=re.IGNORECASE | re.DOTALL)
    from reasoner.sanitization import sanitize_for_prompt

    # sanitize_for_prompt blocks blank text as an injection; say what it is.
    if not text.strip():
        raise ValueError("Question cannot be empty after sanitization")
    text = sanitize_for_prompt(text)[0].strip()
    if not text:
        raise ValueError("Question cannot be empty after sanitization")
    return text


def _registered_text_model(field: str, model_id: str) -> str:
    """Refuse a model id no text role can run, as a 422 rather than mid-stream."""
    from reasoner.core.ports.model_registry_port import get_model_registry_port

    entry = get_model_registry_port().entry(model_id)
    if entry is None:
        raise ValueError(f"Unknown {field}: {_shown(model_id)}")
    # Image generators share _REGISTRY with text models but cannot serve a
    # reasoning role; the registry marks them include_images.
    if (entry.get("extra_body") or {}).get("include_images"):
        raise ValueError(f"{field} must be a text model, not an image generator: {model_id}")
    return model_id


Question = Annotated[str, AfterValidator(_clean_question)]
PresetId = Annotated[str, AfterValidator(_clean_preset)]

# An upload id (uploader.py: uuid4 prefix). The format check keeps a path such
# as "../x" from ever reaching the sidecar lookup.
FileId = Annotated[str, StringConstraints(pattern=r"^[a-f0-9-]{1,36}$")]


class SearchRequest(BaseModel):
    query: str
    source_type: str = DEFAULT_SOURCE_TYPE
    num_results: int = DEFAULT_SEARCH_RESULTS
    smart: bool = False

    @field_validator("query")
    @classmethod
    def validate_query(cls, v: str) -> str:
        if not v or len(v.strip()) == 0:
            raise ValueError("Query cannot be empty")
        if len(v) > TRUNCATION.PROBLEM:
            raise ValueError(f"Query too long (max {TRUNCATION.PROBLEM} characters)")
        # With smart=True the query becomes the *user_prompt* of
        # infrastructure.search.discovery._decompose_query, so it is prompt
        # text and CLAUDE.md §5's gate applies to it exactly as it does to
        # RunRequest.problem. Blocking (not neutralising) is right: this is a
        # fresh caller instruction, not replayed text.
        from reasoner.sanitization import sanitize_for_prompt

        v, _ = sanitize_for_prompt(v.strip())
        return v.strip()

    @field_validator("num_results")
    @classmethod
    def validate_num_results(cls, v: int) -> int:
        return max(1, min(v, 20))

    model_config = {"extra": "forbid"}


# `extracted_text` arrives verbatim in the request body -- the client posts back
# whatever /api/upload extracted, so an API caller controls it outright -- and
# ReasonerPipeline._build_attachment_context renders it into every phase prompt.
# Unbounded, that is a request-body DoS and an unmetered token-cost amplifier;
# unsanitised, it is an ungated prompt channel. 1 MB is far above any real text
# extraction and far below anything the pipeline can consume (build_context
# already cuts each attachment to TRUNCATION.LARGE_CONTENT = 16 000 chars).
MAX_ATTACHMENT_TEXT_CHARS = 1_000_000

# The id is echoed to the client, written to logs and used as an event-store
# aggregate id, so it is constrained to a plain token. Generators: ui-next
# ('run-' + UUID) and the TypeScript SDK (UUID or 'run-<base36>-<base36>').
CLIENT_RUN_ID_PATTERN = r"^[A-Za-z0-9_-]{1,64}$"


class AttachmentRef(BaseModel):
    file_id: FileId
    filename: str
    mime_type: str
    extracted_text: str = Field(..., max_length=MAX_ATTACHMENT_TEXT_CHARS)
    size: int = 0

    model_config = {"extra": "forbid"}

    @field_validator("filename")
    @classmethod
    def validate_filename(cls, v: str) -> str:
        # The name is printed on its own line next to the document body in
        # prompts; a newline in it would let a caller forge a section header.
        from reasoner.sanitization import sanitize_filename_for_prompt

        return sanitize_filename_for_prompt(v)

    @field_validator("extracted_text")
    @classmethod
    def validate_extracted_text(cls, v: str) -> str:
        # neutralize_for_replay, not the blocking sanitize_for_prompt: document
        # content is replayed text, and a log file or a paper about prompt
        # injection legitimately contains "System:". Rejecting it would be a
        # self-inflicted denial of service. See docs/MIND_VIRUS_MITIGATION.md §2.2.
        from reasoner.sanitization import neutralize_for_replay

        # Kept to what the prompts read (_build_attachment_context cuts there
        # too): cleaning the rest of a 1 MB document held the event loop for
        # seconds, before any admission check (hunt 2026-12-31 #2). Semantic
        # search reads the stored file by its id, not this text.
        v, _ = neutralize_for_replay(v, max_length=TRUNCATION.LARGE_CONTENT)
        return v


MAX_FACTS = 3
MAX_FACT_CHARS = 200


def _facts_suffix(facts: dict[str, str]) -> str:
    """User-stated facts as a block appended to the problem. Fresh user input: sanitized."""
    from reasoner.core.sanitization import sanitize_for_prompt

    if len(facts) > MAX_FACTS:
        raise ValueError(f"At most {MAX_FACTS} facts")
    lines = []
    for question, answer in facts.items():
        if len(question) > MAX_FACT_CHARS or len(answer) > MAX_FACT_CHARS:
            raise ValueError(f"A fact is too long (max {MAX_FACT_CHARS} characters)")
        try:
            q, _ = sanitize_for_prompt(question)
            a, _ = sanitize_for_prompt(answer)
        except Exception as exc:
            raise ValueError("A fact contains disallowed content") from exc
        lines.append(f"- {q.strip()} {a.strip()}")
    return "\n\nFacts I am stating (take them as my word):\n" + "\n".join(lines)


class RunRequest(BaseModel):
    problem: Question
    preset: PresetId = DEFAULT_PRESET
    routing: dict[str, str] | None = None
    top_k: int = DEFAULT_TOP_K
    sequential: bool = DEFAULT_SEQUENTIAL
    no_cache: bool = False
    force_pipeline: bool = False
    enhance_prompt: bool = False
    expert: bool = False
    web_search: bool = False
    smart_search: bool = True
    source_type: str = DEFAULT_SOURCE_TYPE
    domain: str | None = None
    # Bounded by the same ceiling /api/upload enforces per request: without it
    # one body could carry an unbounded number of MAX_ATTACHMENT_TEXT_CHARS blobs.
    attachments: list[AttachmentRef] = Field(
        default_factory=list, max_length=settings.UPLOAD_MAX_FILES
    )
    file_ids: list[FileId] = Field(default_factory=list, max_length=settings.UPLOAD_MAX_FILES)
    client_run_id: str | None = Field(default=None, pattern=CLIENT_RUN_ID_PATTERN)
    # Run on the preset's Western-only twin (US/EU models only).
    western_only: bool = False
    # The user's answers to the gate's missing-fact questions (high-stakes runs).
    # Folded into `problem` as user-stated facts, so the premise machinery labels them.
    facts: dict[str, str] | None = None
    # Country the question applies to (ISO code or "EU"); beats a country named in the text.
    jurisdiction: str | None = None

    model_config = {"extra": "forbid"}

    @model_validator(mode="after")
    def _apply_western_only(self) -> RunRequest:
        self.preset = _western_preset(
            self.preset, self.western_only, list((self.routing or {}).values())
        )
        return self

    @model_validator(mode="after")
    def _fold_facts(self) -> RunRequest:
        if self.facts:
            self.problem += _facts_suffix(self.facts)
            self.facts = None  # consumed once, so a re-validation cannot append twice
        if self.jurisdiction:
            code = self.jurisdiction.strip().upper()
            if code not in KNOWN_COUNTRIES:
                raise ValueError(f"Unknown jurisdiction (use one of {sorted(KNOWN_COUNTRIES)})")
            self.problem += f"\n\nJurisdiction: {code}"
            self.jurisdiction = None  # consumed, like facts
        # The stored question is this text. Longer than a question may be, it was
        # accepted here and then refused on resume (hunt 2026-12-31 #13).
        if len(self.problem) > DEFAULT_SANITIZER_MAX_LENGTH:
            raise ValueError(
                "Question and facts together are too long "
                f"(max {DEFAULT_SANITIZER_MAX_LENGTH} characters)"
            )
        return self

    @field_validator("routing")
    @classmethod
    def validate_routing(cls, v: dict[str, str] | None) -> dict[str, str] | None:
        if not v:
            return v
        if "primary" not in v:
            raise ValueError("Custom routing must include a 'primary' key")
        for model_id in v.values():
            _registered_text_model("routing model", model_id)
        return v

    @field_validator("source_type")
    @classmethod
    def validate_source_type(cls, v: str) -> str:
        allowed = {"general", "academic", "social", "news", "code"}
        if v not in allowed:
            raise ValueError(f"Invalid source_type: {_shown(v)}. Allowed: {allowed}")
        return v

    @field_validator("domain")
    @classmethod
    def validate_domain(cls, v: str | None) -> str | None:
        if v is None:
            return None
        if not re.match(r"^[a-zA-Z0-9][a-zA-Z0-9\-.]*[a-zA-Z0-9]$", v):
            raise ValueError(f"Invalid domain format: {_shown(v)}")
        if len(v) > 253:
            raise ValueError("Domain too long")
        return v.lower()


class FollowupRequest(BaseModel):
    question: Question
    preset: PresetId = DEFAULT_PRESET
    top_k: int = DEFAULT_TOP_K
    sequential: bool = DEFAULT_SEQUENTIAL
    enhance_prompt: bool = False
    expert: bool = False
    web_search: bool = False
    smart_search: bool = True
    conversation_id: str
    history: list[dict[str, str]]
    previous_synthesis: str
    agent_model: str | None = None
    attachments: list[AttachmentRef] = Field(
        default_factory=list, max_length=settings.UPLOAD_MAX_FILES
    )
    file_ids: list[FileId] = Field(default_factory=list, max_length=settings.UPLOAD_MAX_FILES)
    client_run_id: str | None = Field(default=None, pattern=CLIENT_RUN_ID_PATTERN)
    # Run on the preset's Western-only twin (US/EU models only).
    western_only: bool = False

    model_config = {"extra": "forbid"}

    @model_validator(mode="after")
    def _apply_western_only(self) -> FollowupRequest:
        named = [self.agent_model] if self.agent_model else []
        self.preset = _western_preset(self.preset, self.western_only, named)
        return self

    @field_validator("agent_model")
    @classmethod
    def validate_agent_model(cls, v: str | None) -> str | None:
        # agent_model is forced onto the synthesis/fusion routing roles. An
        # unknown id would otherwise raise ValueError from build_provider during
        # preflight (a 500-class failure) rather than a 422 at the boundary.
        return _registered_text_model("agent_model", v) if v else v

    # ── Prior-turn text is caller-supplied, not system-authored ──────────────
    # `previous_synthesis` and `history` arrive verbatim in the request body and
    # are rendered into every phase prompt by build_followup_context. Labelling
    # them "assistant turn" is a claim the caller makes, not one we can verify —
    # over MCP the caller is literally another agent.
    #
    # They use neutralize_for_replay, NOT the blocking sanitize_for_prompt used
    # for `question`. Blocking is right for a fresh instruction and wrong here:
    # an empty previous_synthesis is normal on the first follow-up, and this text
    # is usually Reasoner's own prose coming back, which can legitimately contain
    # a phrase like "System:". Rejecting those would be a self-inflicted denial
    # of service on our own output. The controls that actually matter on this
    # channel are the <<<EXTERNAL_CONTENT>>> wrapper and the propagation-
    # resistance rule in the system prompt.
    # See docs/MIND_VIRUS_MITIGATION.md §2.2.

    @field_validator("previous_synthesis")
    @classmethod
    def validate_previous_synthesis(cls, v: str) -> str:
        from reasoner.infrastructure.metrics import count_propagation_pattern
        from reasoner.sanitization import neutralize_for_replay

        v, warnings = neutralize_for_replay(v)
        if warnings:
            count_propagation_pattern("followup_synthesis", len(warnings))
        return v

    @field_validator("history")
    @classmethod
    def validate_history(cls, v: list[dict[str, str]]) -> list[dict[str, str]]:
        from reasoner.infrastructure.metrics import count_propagation_pattern
        from reasoner.sanitization import neutralize_for_replay

        # build_followup_context reads only the newest turns, so only those are
        # cleaned. The older ones keep their place but not their text:
        # turn_number counts them, and 2,000 turns took 8 s to clean.
        older = len(v) - FOLLOWUP_HISTORY_TURNS
        cleaned: list[dict[str, str]] = [
            {"role": str(turn.get("role", "")), "content": ""} for turn in v[: max(older, 0)]
        ]
        for turn in v[max(older, 0) :]:
            content, warnings = neutralize_for_replay(str(turn.get("content", "")))
            if warnings:
                count_propagation_pattern("followup_history", len(warnings))
            cleaned.append({**turn, "content": content})
        return cleaned

    def to_run_request(self) -> RunRequest:
        """The run this follow-up starts.

        Built without validating again: every shared field has RunRequest's own
        type, and this runs inside the response stream, where a refusal reached
        the client as status 200 and no events (hunt 2026-12-31 #4).
        """
        return RunRequest.model_construct(
            problem=self.question,
            preset=self.preset,
            top_k=self.top_k,
            sequential=self.sequential,
            enhance_prompt=self.enhance_prompt,
            expert=self.expert,
            web_search=self.web_search,
            smart_search=self.smart_search,
            attachments=self.attachments,
            file_ids=self.file_ids,
            client_run_id=self.client_run_id,
        )


def sanitize_strings_deep(value: Any) -> Any:
    """sanitize_for_prompt over every string in a JSON-like value (dict keys excluded).

    Raises ValueError on an injection match, which pydantic turns into a 422.
    """
    from reasoner.sanitization import sanitize_for_prompt

    if isinstance(value, str):
        return sanitize_for_prompt(value)[0]
    if isinstance(value, dict):
        return {k: sanitize_strings_deep(v) for k, v in value.items()}
    if isinstance(value, list):
        return [sanitize_strings_deep(v) for v in value]
    return value


def _text_size(value: Any) -> int:
    """Characters over every string in a JSON-like value (dict keys excluded)."""
    if isinstance(value, str):
        return len(value)
    if isinstance(value, dict):
        return sum(_text_size(v) for v in value.values())
    if isinstance(value, list):
        return sum(_text_size(v) for v in value)
    return 0


class GenerateImageRequest(BaseModel):
    """Request model for image generation."""

    prompt: str
    preset: str = IMAGE_GEN_DEFAULT_PRESET
    aspect_ratio: str = IMAGE_GEN_DEFAULT_ASPECT_RATIO
    resolution: str = IMAGE_GEN_DEFAULT_RESOLUTION
    enhance: bool = True
    preview_only: bool = False
    reference_images: list[Annotated[str, StringConstraints(max_length=MAX_DATA_URL_CHARS)]] = []
    # Unbounded here meant one request could fan out across the whole image
    # catalogue in parallel, each model a paid call. Asking for zero (or fewer)
    # images silently "succeeded" with no images, so the floor matters too.
    #
    # The default tracks IMAGE_GEN_IMAGE_COUNT rather than restating a number:
    # both tiers ship exactly that many primaries, one per lab, so a hardcoded
    # smaller default silently handed API callers a narrower cross-lab spread
    # than the UI gets and than the product claims.
    num_images: int = Field(
        default=IMAGE_GEN_IMAGE_COUNT, ge=1, le=IMAGE_GEN_MAX_IMAGE_COUNT
    )

    @field_validator("prompt")
    @classmethod
    def validate_prompt(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("Prompt cannot be empty")
        if len(v) > 4000:
            # Enforce a hard limit to avoid request rejection downstream.
            v = v[:4000]
        # The prompt reaches the enhancer LLM: same channel, same blocking rule.
        from reasoner.sanitization import sanitize_for_prompt

        v, _ = sanitize_for_prompt(v)
        return v.strip()

    @field_validator("preset")
    @classmethod
    def validate_preset(cls, v: str) -> str:
        allowed = set(IMAGE_GEN_ALLOWED_PRESETS)
        if v not in allowed:
            raise ValueError(f"Invalid image generation preset: {_shown(v)}. Allowed: {allowed}")
        return v

    @field_validator("aspect_ratio")
    @classmethod
    def validate_aspect_ratio(cls, v: str) -> str:
        allowed = set(IMAGE_GEN_ALLOWED_ASPECT_RATIOS)
        if v not in allowed:
            raise ValueError(f"Invalid aspect ratio: {_shown(v)}. Allowed: {allowed}")
        return v

    @field_validator("resolution")
    @classmethod
    def validate_resolution(cls, v: str) -> str:
        if v not in IMAGE_GEN_ALLOWED_RESOLUTIONS:
            raise ValueError(
                f"Invalid resolution: {v}. Allowed: {', '.join(IMAGE_GEN_ALLOWED_RESOLUTIONS)}"
            )
        return v

    @field_validator("reference_images")
    @classmethod
    def validate_reference_images(cls, v: list[str]) -> list[str]:
        if len(v) > 4:
            raise ValueError("At most 4 reference images are allowed")
        for image in v:
            if not isinstance(image, str) or not image.startswith("data:image/"):
                raise ValueError("Reference images must be image data URLs")
        return v

    model_config = {"extra": "forbid"}


MAX_CONTEXT_URLS = 20


class ContextAnalysisRequest(BaseModel):
    """Request model for running pipeline with external context."""

    problem: Question
    context: list[dict[str, Any]]
    method: str = "jury"
    preset: PresetId = "jury-premium"
    top_k: int = 2
    domain: str | None = None

    @field_validator("context")
    @classmethod
    def validate_context_length(cls, v: list) -> list:
        if len(v) > 100:
            raise ValueError("Context list cannot exceed 100 items")
        urls = sum(
            1
            for item in v
            if isinstance(item, dict)
            for value in item.values()
            if isinstance(value, str) and value.startswith(("http://", "https://"))
        )
        if urls > MAX_CONTEXT_URLS:
            raise ValueError(f"Context cannot contain more than {MAX_CONTEXT_URLS} URLs")
        if _text_size(v) > MAX_CONTEXT_CHARS:
            raise ValueError(f"Context is too long (max {MAX_CONTEXT_CHARS} characters in total)")
        # state.vetted_context is rendered into the synthesis prompt.
        return sanitize_strings_deep(v)

    @field_validator("method")
    @classmethod
    def validate_method(cls, v: str) -> str:
        if v not in ("jury", "multi-perspective"):
            raise ValueError('Method must be "jury" or "multi-perspective"')
        return v

    model_config = {"extra": "forbid"}


class SuggestionRequestModel(BaseModel):
    query: str = Field(..., max_length=DEFAULT_SANITIZER_MAX_LENGTH)
    chat_history: list[list[str]] | None = Field(default=None, max_length=50)
    max_suggestions: int = Field(default=5, ge=1, le=20)

    model_config = {"extra": "forbid"}


class CalculationRequest(BaseModel):
    # The calculator refuses longer input too, but only after the body is parsed.
    expression: str = Field(..., max_length=DEFAULT_SANITIZER_MAX_LENGTH)

    model_config = {"extra": "forbid"}


class RunResult(BaseModel):
    """Aggregated pipeline result for agent consumption (non-streaming).

    A projection of ``application.services.agent_results.RunSummary``. Field
    names match the TypeScript SDK's ``expected_summary`` in
    ``sdk/contract/events.json`` so both clients read the same run the same way.
    """
    preset: str
    method: str | None = None
    errors: list[str] = []
    total_tokens: dict[str, int] = {"input": 0, "output": 0, "total": 0}
    total_cost_usd: float = 0.0
    duration_seconds: float = 0.0
    synthesis: str = ""
    critical_insights: list[str] = []
    open_questions: list[str] = []
    claim_labels: dict[str, str] = {}
    premises: list[dict] = []
    action_blueprint: list[dict] = []
    citations: list[dict] = []
    models_used: list[str] = []

    model_config = {"extra": "forbid"}


