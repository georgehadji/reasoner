"""
Neuro Configuration
Multi-tenant isolation, provider fallback chains, persona modes.
"""

import copy
import hashlib
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from reasoner.core.constants import OPENROUTER_BASE_URL, PERPLEXITY_BASE_URL
from reasoner.core.constants_models import MODEL_CLAUDE_HAIKU, MODEL_GROK_43
from reasoner.core.settings import settings

DEFAULT_CONFIG_PATHS = [
    Path("neuro.yaml"),
    Path("neuro.yml"),
    Path.home() / ".config" / "neuro" / "neuro.yaml",
    Path("/etc/neuro/neuro.yaml"),
]


@dataclass
class ProviderConfig:
    provider: str = "openrouter"
    model: str = ""
    api_key: str = ""
    api_base: str = ""
    timeout: float = 30.0
    extra: dict = field(default_factory=dict)


@dataclass
class ResilientProviderConfig:
    primary: ProviderConfig = field(default_factory=ProviderConfig)
    fallbacks: list[ProviderConfig] = field(default_factory=list)
    circuit_breaker_threshold: int = 3
    circuit_breaker_cooldown: float = 60.0


@dataclass
class PersonaConfig:
    name: str = "default"
    preflight: str = "balanced"          # aggressive | balanced | permissive
    context_bias: str = "neutral"        # factual | neutral | associative
    max_confidence_for_pass: float = 0.7
    allow_speculative: bool = False
    l1_similarity_override: float | None = None
    l2_similarity_override: float | None = None
    custom_system_prompt: str = ""


DEFAULT_PERSONAS = {
    "default": PersonaConfig(
        name="default", preflight="balanced", context_bias="neutral",
        max_confidence_for_pass=0.7,
    ),
    "strict": PersonaConfig(
        name="strict", preflight="aggressive", context_bias="factual",
        max_confidence_for_pass=0.9, allow_speculative=False,
        l1_similarity_override=0.8, l2_similarity_override=0.6,
        custom_system_prompt=(
            "You are in STRICT mode. Aggressively fact-check all claims. "
            "Flag any unverified numbers, costs, dates, or API references. "
            "Prefer WARN over PASS when uncertain. Enforce concise outputs."
        ),
    ),
    "creative": PersonaConfig(
        name="creative", preflight="permissive", context_bias="associative",
        max_confidence_for_pass=0.5, allow_speculative=True,
        l1_similarity_override=0.6, l2_similarity_override=0.35,
        custom_system_prompt=(
            "You are in CREATIVE mode. The agent is brainstorming or doing creative work. "
            "Do NOT flag speculative ideas as inaccurate. Only WARN on hard contradictions "
            "of known facts. ENRICH with creative associations and related past work."
        ),
    ),
}


@dataclass
class StorageConfig:
    backend: str = "json"
    path: str = ""
    connection_string: str = ""
    extra: dict = field(default_factory=dict)


@dataclass
class CacheConfig:
    l1_max_bundles: int = 50
    l1_ttl_seconds: int = 86400
    l1_similarity_threshold: float = 0.75
    l2_max_entries: int = 500
    l2_similarity_threshold: float = 0.5
    l3_similarity_threshold: float = 0.4


@dataclass
class ServerConfig:
    host: str = "0.0.0.0"
    port: int = 50001
    cors_origins: list = field(default_factory=lambda: ["*"])
    auth_token: str = ""


@dataclass
class AgentConfig:
    data_dir: str = ""
    persona: str = "default"
    read_only: bool = False


@dataclass
class NeuroConfig:
    reasoning: ResilientProviderConfig = field(default_factory=ResilientProviderConfig)
    embedding: ResilientProviderConfig = field(default_factory=ResilientProviderConfig)
    storage: StorageConfig = field(default_factory=StorageConfig)
    cache: CacheConfig = field(default_factory=CacheConfig)
    server: ServerConfig = field(default_factory=ServerConfig)
    data_dir: str = ""
    log_level: str = "info"
    agents: dict[str, AgentConfig] = field(default_factory=dict)
    personas: dict[str, PersonaConfig] = field(default_factory=dict)


def _resolve_env(value) -> str:
    if isinstance(value, str) and value.startswith("${") and value.endswith("}"):
        return os.environ.get(value[2:-1], "")
    return str(value) if value is not None else ""


# Only these need an address here; the other provider classes know their own.
_DEFAULT_API_BASE = {
    "openrouter": OPENROUTER_BASE_URL,
    "perplexity": PERPLEXITY_BASE_URL,
    "ollama": settings.OLLAMA_BASE_URL,
}
_API_KEY_ENV = {
    "openrouter": "OPENROUTER_API_KEY",
    "perplexity": "PERPLEXITY_API_KEY",
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "google": "GOOGLE_API_KEY",
    "huggingface": "HF_TOKEN",
}


def _default_api_key(provider: str) -> str:
    """The provider's own key: another provider's must never be sent to it."""
    return os.environ.get(_API_KEY_ENV.get(provider, ""), "")


def _build_provider(data: dict) -> ProviderConfig:
    provider = data.get("provider", "openrouter")
    return ProviderConfig(
        provider=provider,
        model=data.get("model", ""),
        api_key=_resolve_env(data.get("api_key", _default_api_key(provider))),
        api_base=_resolve_env(data.get("api_base", _DEFAULT_API_BASE.get(provider, ""))),
        timeout=data.get("timeout", 30.0),
        extra=data.get("extra", {}),
    )


def _build_resilient(data: dict) -> ResilientProviderConfig:
    if "primary" in data:
        primary = _build_provider(data["primary"])
    else:
        primary = _build_provider(data)
    fallbacks = [_build_provider(fb) for fb in data.get("fallbacks", [])]
    return ResilientProviderConfig(
        primary=primary,
        fallbacks=fallbacks,
        circuit_breaker_threshold=data.get("circuit_breaker_threshold", 3),
        circuit_breaker_cooldown=data.get("circuit_breaker_cooldown", 60.0),
    )


def _build_persona(name: str, data: dict) -> PersonaConfig:
    l1_override = data.get("l1_similarity_override")
    l2_override = data.get("l2_similarity_override")

    if l1_override is not None and not (0.0 <= l1_override <= 1.0):
        raise ValueError(f"Persona '{name}': l1_similarity_override must be in [0, 1], got {l1_override}")
    if l2_override is not None and not (0.0 <= l2_override <= 1.0):
        raise ValueError(f"Persona '{name}': l2_similarity_override must be in [0, 1], got {l2_override}")

    return PersonaConfig(
        name=name,
        preflight=data.get("preflight", "balanced"),
        context_bias=data.get("context_bias", "neutral"),
        max_confidence_for_pass=data.get("max_confidence_for_pass", 0.7),
        allow_speculative=data.get("allow_speculative", False),
        l1_similarity_override=l1_override,
        l2_similarity_override=l2_override,
        custom_system_prompt=data.get("custom_system_prompt", ""),
    )


def load_config(path: str | None = None) -> NeuroConfig:
    import logging
    logger = logging.getLogger(__name__)

    config_path = None
    try:
        if path:
            config_path = Path(path)
            if not config_path.exists():
                raise FileNotFoundError(f"Config not found: {path}")
        else:
            env_path = os.environ.get("NEURO_CONFIG")
            if env_path:
                config_path = Path(env_path)
            else:
                for candidate in DEFAULT_CONFIG_PATHS:
                    try:
                        if candidate.exists():
                            config_path = candidate
                            break
                    except Exception:
                        continue

        if not config_path or not config_path.exists():
            return _apply_defaults(NeuroConfig())

        logger.info(f"Loading config from {config_path}")
        with open(config_path, encoding='utf-8') as f:
            raw = yaml.safe_load(f) or {}

        config = _parse_config(raw)
        logger.info(f"Configuration loaded successfully from {config_path}")
        return config
    except FileNotFoundError:
        raise
    except yaml.YAMLError as e:
        logger.error(f"Invalid YAML in config file {config_path}: {e}")
        raise ValueError(f"Invalid YAML configuration: {e}") from e
    except Exception as e:
        logger.error(f"Unexpected error loading config from {config_path}: {e}")
        raise ValueError(f"Failed to load configuration: {e}") from e


def _parse_config(raw: dict) -> NeuroConfig:
    cfg = NeuroConfig()
    if "reasoning" in raw:
        cfg.reasoning = _build_resilient(raw["reasoning"])
    if "embedding" in raw:
        cfg.embedding = _build_resilient(raw["embedding"])
    if "storage" in raw:
        s = raw["storage"]
        cfg.storage = StorageConfig(
            backend=s.get("backend", "json"),
            path=_resolve_env(s.get("path", "")),
            connection_string=_resolve_env(s.get("connection_string", "")),
        )
    if "cache" in raw:
        c = raw["cache"]
        cfg.cache = CacheConfig(**{k: c[k] for k in c if hasattr(CacheConfig, k)})
    if "server" in raw:
        s = raw["server"]
        cfg.server = ServerConfig(
            host=s.get("host", "0.0.0.0"),
            port=s.get("port", 50001),
            cors_origins=s.get("cors_origins", ["*"]),
            auth_token=_resolve_env(s.get("auth_token", "")),
        )
    if "data_dir" in raw:
        cfg.data_dir = _resolve_env(raw["data_dir"])
    if "log_level" in raw:
        cfg.log_level = raw["log_level"]
    cfg.personas = dict(DEFAULT_PERSONAS)
    if "personas" in raw:
        for name, pdata in raw["personas"].items():
            cfg.personas[name] = _build_persona(name, pdata)
    if "agents" in raw:
        for name, adata in raw["agents"].items():
            cfg.agents[name] = AgentConfig(
                data_dir=_resolve_env(adata.get("data_dir", "")),
                persona=adata.get("persona", "default"),
                read_only=adata.get("read_only", False),
            )
    return _apply_defaults(cfg)


def _apply_defaults(cfg: NeuroConfig) -> NeuroConfig:
    if not cfg.data_dir:
        cfg.data_dir = settings.NEURO_DATA_DIR or str(Path.home() / ".neuro")
    if not cfg.storage.path:
        cfg.storage.path = cfg.data_dir

    # ── Reasoning defaults ──
    p = cfg.reasoning.primary
    if not p.provider:
        p.provider = "openrouter"
    if not p.model:
        p.model = settings.NEURO_REASONING_MODEL
    p.api_base = p.api_base or _DEFAULT_API_BASE.get(p.provider, "")
    p.api_key = p.api_key or _default_api_key(p.provider)

    # Reasoning fallbacks (value-for-money, cross-provider redundancy)
    if not cfg.reasoning.fallbacks:
        fallbacks = settings.neuro_reasoning_fallbacks
        fallback_key = p.api_key if p.provider == "openrouter" else _default_api_key("openrouter")
        cfg.reasoning.fallbacks = [
            ProviderConfig(
                provider="openrouter",
                model=fallbacks[0] if len(fallbacks) > 0 else MODEL_GROK_43,
                api_key=fallback_key,
                api_base=OPENROUTER_BASE_URL,
            ),
            ProviderConfig(
                provider="openrouter",
                model=fallbacks[1] if len(fallbacks) > 1 else MODEL_CLAUDE_HAIKU,
                api_key=fallback_key,
                api_base=OPENROUTER_BASE_URL,
            ),
        ]

    # ── Embedding defaults ──
    e = cfg.embedding.primary
    if not e.provider:
        e.provider = "openrouter"
    if not e.model:
        e.model = settings.NEURO_EMBEDDING_MODEL
    e.api_base = e.api_base or _DEFAULT_API_BASE.get(e.provider, "")
    e.api_key = e.api_key or _default_api_key(e.provider)

    # Embedding fallbacks (value-for-money, cross-provider redundancy)
    if not cfg.embedding.fallbacks:
        fallbacks = settings.neuro_embedding_fallbacks
        fallback_key = e.api_key if e.provider == "openrouter" else _default_api_key("openrouter")
        cfg.embedding.fallbacks = [
            ProviderConfig(
                provider="openrouter",
                model=fallbacks[0] if len(fallbacks) > 0 else "openai/text-embedding-3-small",
                api_key=fallback_key,
                api_base=OPENROUTER_BASE_URL,
            ),
            ProviderConfig(
                provider="openrouter",
                model=fallbacks[1] if len(fallbacks) > 1 else "baai/bge-m3",
                api_key=fallback_key,
                api_base=OPENROUTER_BASE_URL,
            ),
        ]

    for name, persona in DEFAULT_PERSONAS.items():
        if name not in cfg.personas:
            cfg.personas[name] = copy.deepcopy(persona)
    return cfg


# Western-only runs (core/model_policy.py): the default embedders, Qwen and
# BGE-M3, are Chinese models.
WESTERN_EMBEDDING_MODEL = "openai/text-embedding-3-small"


def western_embedding_config(base: ResilientProviderConfig) -> ResilientProviderConfig:
    """OpenAI embeddings with no fallback, for the Western memory stores."""
    return ResilientProviderConfig(
        primary=ProviderConfig(
            provider="openrouter",
            model=WESTERN_EMBEDDING_MODEL,
            api_key=os.environ.get("OPENROUTER_API_KEY", ""),
            api_base=OPENROUTER_BASE_URL,
        ),
        circuit_breaker_threshold=base.circuit_breaker_threshold,
        circuit_breaker_cooldown=base.circuit_breaker_cooldown,
    )


_AGENT_ID_RE = re.compile(r"[^A-Za-z0-9_-]")


def _safe_agent_id(agent_id: str) -> str:
    """Reduce an untrusted agent_id to a single safe path segment.

    agent_id reaches this module straight from request bodies
    (/api/neuro/{recall,learn,audit}) and from PipelineState.conversation_id,
    and is joined onto the neuro data dir. Without this, an absolute path
    ("/etc/evil") or traversal ("../../x") escapes the agents directory and
    turns tenant storage into an arbitrary file write.
    """
    return _AGENT_ID_RE.sub("", agent_id)[:128] or "default"


def _agent_dir_name(agent_id: str) -> str:
    """One directory per raw agent_id: readable prefix, digest suffix.

    _safe_agent_id alone maps "a.b" and "ab" to the same name, so two tenant
    keys of one owner shared a directory (PER-11). The digest of the raw id
    keeps them apart; the sanitized prefix keeps the owner's "u-<uuid>-"
    prefix at the start, which erase_owner matches on.
    """
    digest = hashlib.sha256(agent_id.encode("utf-8")).hexdigest()[:12]
    return f"{_safe_agent_id(agent_id)[:80]}-{digest}"


def get_agent_data_dir(cfg: NeuroConfig, agent_id: str | None = None) -> Path:
    # Membership is tested against the raw id so operator-configured agent
    # names (trusted, from neuro.yaml) keep resolving to their own data_dir.
    if agent_id and agent_id in cfg.agents and cfg.agents[agent_id].data_dir:
        return Path(cfg.agents[agent_id].data_dir)
    if not agent_id:
        return Path(cfg.data_dir) / "agents" / "default"
    agents = Path(cfg.data_dir) / "agents"
    path = agents / _agent_dir_name(agent_id)
    # Migrate on first access: a directory under the old, collision-prone name
    # is renamed, unless the new one already exists.
    legacy = agents / _safe_agent_id(agent_id)
    if not path.exists() and legacy.is_dir() and not legacy.is_symlink():
        try:
            legacy.rename(path)
        except OSError:
            pass  # another worker renamed it first; path now exists
    return path


def get_persona(cfg: NeuroConfig, persona_name: str | None = None,
                agent_id: str | None = None) -> PersonaConfig:
    if persona_name and persona_name in cfg.personas:
        return cfg.personas[persona_name]
    if agent_id and agent_id in cfg.agents:
        agent_persona = cfg.agents[agent_id].persona
        if agent_persona in cfg.personas:
            return cfg.personas[agent_persona]
    return cfg.personas.get("default", DEFAULT_PERSONAS["default"])
