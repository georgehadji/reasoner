"""Model registry and provider factory."""

from __future__ import annotations

import os
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from reasoner.infrastructure.llm.base import BaseLLMProvider

from reasoner.core import model_policy
from reasoner.core.constants import (
    DEFAULT_OLLAMA_URL,
    MODEL_CLAUDE_SONNET,
    MODEL_GEMINI_31_FLASH_LITE_IMAGE,
    MODEL_GPT4O_MINI,
    NVIDIA_BASE_URL,
)
from reasoner.infrastructure.llm.providers.openai_compat import (
    OpenAICompatibleProvider,
    OpenRouterProvider,
)

# Whitelist of supported models.  Everything except Ollama routes through OpenRouter.
#
# NO :free TIERS.  Deprecated 2026-09-07 by owner decision.  A `:free` OpenRouter
# id is not a cheaper version of the paid one: it is a separate endpoint with its
# own capacity, its own retention terms, and no availability commitment, and it is
# withdrawn without notice.  Six of them have already been deleted here as dead
# (minimax-m2.5-free, nemotron-nano-30b-free, nemotron-nano-9b-v2-free,
# llama-nemotron-rerank-vl-1b-v2:free, laguna-xs.2:free, laguna-m.1:free), each
# after it started failing in production.  Do not add another.  If a model is worth
# routing, route its paid id.
#
# Note that `ling-3.0-flash-free` and `nex-n2-pro-free` are NOT free tiers despite
# their names -- both map to paid ids -- so this rule does not touch them.
_MODEL_WHITELIST: dict[str, dict[str, Any]] = {
    # ═══════════════════════════════════════════════════════════════
    # Anthropic
    # ═══════════════════════════════════════════════════════════════
    "claude-fable-5.1":  {"model": "anthropic/claude-fable-5.1", "price_in": 10.0, "price_out": 50.0, "context": 1000000},    # $10/$50 per M, 1M ctx
    "claude-fable-5":    {"model": "anthropic/claude-fable-5", "price_in": 10.0, "price_out": 50.0, "context": 1000000},      # ultra-premium creative/synthesis — $10/$50 per M, 1M ctx
    "claude-opus":       {"model": "anthropic/claude-opus-5", "price_in": 5.0, "price_out": 25.0, "context": 1000000},       # v3.7: was opus-4.8 -> opus-5, same $5/$25 per M, 1M ctx, strict upgrade
    "claude-opus-4.8":   {"model": "anthropic/claude-opus-4.8", "price_in": 5.0, "price_out": 25.0, "context": 1000000},     # legacy pin, kept for reproducibility — $5/$25 per M, 1M ctx
    MODEL_CLAUDE_SONNET: {"model": "anthropic/claude-sonnet-5", "price_in": 2.0, "price_out": 10.0, "context": 1000000},     # v3.6: current as of Jun 2026 — $2/$10 per M, 1M ctx
    "claude-haiku":      {"model": "anthropic/claude-haiku-4.5", "price_in": 1.0, "price_out": 5.0, "context": 200000},    # $1/$5 per M, 200K ctx
    # ── Auto-updating aliases removed 2026-09-06 ──
    # OpenRouter does not serve "<vendor>/<family>-latest" ids. Every one of
    # them answered `HTTP 400 ... is not a valid model ID` on a live call, and
    # none appears in /api/v1/models. They were invisible to
    # test_model_alias_honesty because that test checks preset-routed models
    # and no preset routed these -- they were reachable only by a caller
    # naming one directly, which got a 400. Pin a concrete id instead.
    # ═══════════════════════════════════════════════════════════════
    # OpenAI — GPT series
    # ═══════════════════════════════════════════════════════════════
    # ── Current (5.5, Apr 2026) ──
    "gpt-5.5":          {"model": "openai/gpt-5.5", "price_in": 5.0, "price_out": 30.0, "context": 1050000},             # frontier — $5/$30 per M, AI^2 Intel 54.8, 1M ctx
    "gpt-5.5-pro":      {"model": "openai/gpt-5.5-pro", "price_in": 30.0, "price_out": 180.0, "context": 1050000},         # max reasoning — $30/$180 per M, 1M ctx
    # ── GPT-5 base (Mar 2026) — DISTINCT from 5.5 ──
    "gpt-6.1-terra": {
        "model": "openai/gpt-6.1-terra", "price_in": 1.0, "price_out": 5.0, "context": 1050000,
    },
    "gpt-5":            {"model": "openai/gpt-5", "price_in": 1.25, "price_out": 10.0, "context": 400000},               # $1.25/$10 per M, 400K ctx
    "gpt-5-pro": {"model": "openai/gpt-5.6-sol-pro", "price_in": 5.0, "price_out": 30.0, "context": 1050000},  # withdrawn 2026-12
    "gpt-5-mini":       {"model": "openai/gpt-5-mini", "price_in": 0.25, "price_out": 2.0, "context": 400000},          # $0.25/$2 per M, 400K ctx
    "gpt-5-nano":       {"model": "openai/gpt-5-nano", "price_in": 0.05, "price_out": 0.4, "context": 400000},          # $0.05/$0.40 per M — cheapest OpenAI, ideal Phase 0
    # ── 5.6 (Jul 2026) — tri-tier Sol/Terra/Luna naming, newest OpenAI gen ──
    "gpt-5.6-sol":      {"model": "openai/gpt-5.6-sol", "price_in": 5.5, "price_out": 33.0, "context": 1050000},         # flagship — $2/$10 per M, 1.05M ctx
    "gpt-5.6-terra":    {"model": "openai/gpt-5.6-terra", "price_in": 2.0, "price_out": 12.0, "context": 1050000},       # balanced mid-tier — $2/$12 per M, 1.05M ctx
    "gpt-5.6-luna":     {"model": "openai/gpt-5.6-luna", "price_in": 0.2, "price_out": 1.2, "context": 1050000},        # fast/cheap — $0.20/$1.20 per M, 1.05M ctx, AA Intel 51.2 — default synthesis voice
    # -pro siblings are priced identically to the base tiers on OpenRouter, so they
    # are a free capability upgrade wherever the base tier is already being used.
    "gpt-5.6-sol-pro":   {"model": "openai/gpt-5.6-sol-pro", "price_in": 5.0, "price_out": 30.0, "context": 1050000},    # $2/$10 per M, 1.05M ctx
    "gpt-5.6-terra-pro": {"model": "openai/gpt-5.6-terra-pro", "price_in": 2.0, "price_out": 12.0, "context": 1050000},  # $2/$12 per M, 1.05M ctx
    "gpt-5.6-luna-pro":  {"model": "openai/gpt-5.6-luna-pro", "price_in": 0.2, "price_out": 1.2, "context": 1050000},   # $0.20/$1.20 per M, 1.05M ctx
    # ── Previous (5.4, Mar 2026) ──
    "gpt-5.4":          {"model": "openai/gpt-5.4", "price_in": 2.5, "price_out": 15.0, "context": 1050000},             # $2.50/$15 per M, AI^2 Intel 51.4
    "gpt-5.4-pro":      {"model": "openai/gpt-5.4-pro", "price_in": 30.0, "price_out": 180.0, "context": 1050000},         # max reasoning — $30/$180 per M, 1.05M ctx
    "gpt-5.4-mini":     {"model": "openai/gpt-5.4-mini", "price_in": 0.75, "price_out": 4.5, "context": 400000},        # $0.75/$4.50 per M
    "gpt-5.4-nano":     {"model": "openai/gpt-5.4-nano", "price_in": 0.2, "price_out": 1.25, "context": 400000},        # $0.20/$1.25 per M
    # ── Open Source (via OpenRouter) ──
    "gpt-oss-120b":     {"model": "openai/gpt-oss-120b", "price_in": 0.09, "price_out": 0.36, "context": 131072},        # $0.039/$0.18 per M, 131K ctx — ultra-cheap open-weight
    "gpt-oss-20b":      {"model": "openai/gpt-oss-20b", "price_in": 0.03, "price_out": 0.13, "context": 131072},         # $0.029/$0.14 per M, 131K ctx — cheapest text on OR
    # ── Codex (coding-optimized) ──
    "gpt-5.3-codex":    {"model": "openai/gpt-5.3-codex", "price_in": 1.75, "price_out": 14.0, "context": 400000},
    "gpt-5.2-codex":    {"model": "openai/gpt-5.2-codex", "price_in": 1.75, "price_out": 14.0, "context": 400000},
    "gpt-5.1-codex":    {"model": "openai/gpt-5.1-codex", "price_in": 1.25, "price_out": 10.0, "context": 400000},
    "gpt-5.1-codex-max": {"model": "openai/gpt-5.1-codex-max", "price_in": 1.25, "price_out": 10.0, "context": 400000},
    "gpt-5.1-codex-mini": {"model": "openai/gpt-5.1-codex-mini", "price_in": 0.25, "price_out": 2.0, "context": 400000},
    # ── Legacy / Budget ──
    MODEL_GPT4O_MINI:   {"model": "openai/gpt-4o-mini", "price_in": 0.15, "price_out": 0.6, "context": 128000},         # budget synthesis — proven, cheap, reliable
    # o-series reasoning — no temperature support; can't use for low-temp phases
    "o3": {
        "model": "openai/gpt-6.1-terra", "price_in": 1.0, "price_out": 5.0, "context": 1050000,
    },  # withdrawn 2026-12
    "o3-pro": {"model": "openai/gpt-5.6-sol-pro", "price_in": 5.0, "price_out": 30.0, "context": 1050000},  # withdrawn 2026-12
    # ═══════════════════════════════════════════════════════════════
    # Google — Gemini series
    # ═══════════════════════════════════════════════════════════════
    # Two Google-named aliases used to live here and served other labs:
    #   "gemini-pro"        -> anthropic/claude-sonnet-5   (v3.4)
    #   "gemini-flash-lite" -> qwen/qwen3.5-flash-02-23    (v3.4)
    # Both were removed in favour of the honestly-named entries that already
    # served the identical model string: "claude-sonnet" (Anthropic block) and
    # "qwen3.5-flash" (Qwen block). No routing changed — only the names.
    #
    # A third, MODEL_GEMINI_FLASH, never had an entry here at all: v3.6 swapped
    # that symbol's *value* to "grok-4.3" without renaming it, so an entry keyed
    # on the constant collided with the literal "grok-4.3" key in the xAI block
    # below. The later key won, this one's google/gemini-3.5-flash value was
    # silently discarded, and the dict quietly had one fewer model than it
    # appeared to. That symbol is now MODEL_GROK_43. This is the concrete cost
    # of naming an alias after a vendor and then repointing it, and the reason
    # the three names above were retired rather than left with a comment.
    #
    # Real Google models live under gemini-3.6-flash / gemini-2.5-flash and the
    # entries immediately below.
    # ── Real Google models ──
    "gemini-pro-real":         {"model": "google/gemini-3.1-pro-preview", "price_in": 2.0, "price_out": 12.0, "context": 1048576},     # true Google Pro — $2/$12 per M, 1M ctx
    "gemini-flash-lite-real":  {"model": "google/gemini-3.1-flash-lite", "price_in": 0.25, "price_out": 1.5, "context": 1048576},      # true Google Flash Lite — $0.25/$1.50, 1M ctx
    "gemini-2.5-flash-lite":   {"model": "google/gemini-2.5-flash-lite", "price_in": 0.1, "price_out": 0.4, "context": 1048576},      # cheapest Google — $0.10/$0.40, 1M ctx
    "gemini-2.5-flash": {  # retired; serves gemini-3.5-flash-lite
        "model": "google/gemini-3.5-flash-lite",
        "price_in": 0.3, "price_out": 2.5, "context": 1048576,
    },
    "gemini-3.8-flash":        {"model": "google/gemini-3.8-flash", "price_in": 1.65, "price_out": 8.25, "context": 1048576},  # $0.375/$1.875 per M, 1M ctx
    "gemini-3.7-flash":        {"model": "google/gemini-3.7-flash", "price_in": 1.5, "price_out": 7.5, "context": 1048576},           # $0.375/$1.875 per M, 1M ctx (half the price of 3.6-flash)
    "gemini-3.6-flash":        {"model": "google/gemini-3.6-flash", "price_in": 1.5, "price_out": 7.5, "context": 1048576},           # $0.75/$3.75 per M, 1M ctx (repriced down from $1.50/$7.50)
    "gemini-3.5-flash-lite":   {"model": "google/gemini-3.5-flash-lite", "price_in": 0.3, "price_out": 2.5, "context": 1048576},      # $0.30/$2.50 per M, 1M ctx
    # ── Legacy ──
    "gemini-3.1-flash-lite":   {"model": "google/gemini-3.1-flash-lite", "price_in": 0.25, "price_out": 1.5, "context": 1048576},      # -> gemini-flash-lite-real
    "gemma-3-12b":             {"model": "google/gemma-3-12b-it", "price_in": 0.05, "price_out": 0.15, "context": 131072},              # was keyed "google/gemma-2-9b-it" — wrong version, and the only key carrying a vendor prefix
    "gemma-4-26b":             {"model": "google/gemma-4-26b-a4b-it", "price_in": 0.0455, "price_out": 0.221, "context": 262144},
    "gemma-4-31b":             {"model": "google/gemma-4-31b-it", "price_in": 0.041, "price_out": 0.069, "context": 262144},
    # ═══════════════════════════════════════════════════════════════
    # xAI — Grok series
    # ═══════════════════════════════════════════════════════════════
    "grok-4.6":               {"model": "x-ai/grok-4.6", "price_in": 2.0, "price_out": 6.0, "context": 500000},               # newest Grok — 500K ctx, $2/$6 per M (same price as 4.5, strict upgrade)
    "grok-4.5":               {"model": "x-ai/grok-4.5", "price_in": 2.0, "price_out": 6.0, "context": 500000},               # 500K ctx, $2/$6 per M, frontier reasoning, structured outputs (updated Jul 2026)
    # grok-4.20 / grok-4.20-multi-agent removed 2026-08-20 (still live upstream,
    # deliberately not routable here). The 18 verifier slots they held now use
    # grok-4.3 — same $1.25/$2.50, 1M ctx instead of 2M. Do not re-add from the
    # catalogue snapshot: openrouter_models.json still lists them because it
    # mirrors upstream, and that is not a signal to reinstate the alias.
    "grok-4.3":               {"model": "x-ai/grok-4.3", "price_in": 1.25, "price_out": 2.5, "context": 1000000},               # 1M ctx, $1.25/$2.50, τ²-Bench 97.7%, configurable reasoning effort
    "grok-build-0.1": {  # retired; serves grok-4.3
        "model": "x-ai/grok-4.3",
        "price_in": 1.25, "price_out": 2.5, "context": 1000000,
    },
    # ═══════════════════════════════════════════════════════════════
    # Perplexity
    # ═══════════════════════════════════════════════════════════════
    "sonar-pro":          {"model": "perplexity/sonar-pro", "price_in": 3.0, "price_out": 15.0, "context": 200000,        "extra_body": {"web_search_options": {"search_context_size": "high"}, "search_domain_filter": ["-reddit.com","-facebook.com","-pinterest.com","-quora.com"], "search_recency_filter": "year", "return_sources": True}},
    "sonar-pro-search":   {"model": "perplexity/sonar-pro-search", "price_in": 3.0, "price_out": 15.0, "context": 200000,  "extra_body": {"web_search_options": {"search_context_size": "high"}, "search_domain_filter": ["-reddit.com","-facebook.com","-pinterest.com","-quora.com"], "search_recency_filter": "year", "return_sources": True}},
    "sonar":              {"model": "perplexity/sonar", "price_in": 1.0, "price_out": 1.0, "context": 127072,              "extra_body": {"web_search_options": {"search_context_size": "low"}, "search_domain_filter": ["-reddit.com","-facebook.com","-pinterest.com","-quora.com"], "search_recency_filter": "year", "return_sources": True}},
    "sonar-reasoning-pro":  {"model": "perplexity/sonar-reasoning-pro", "price_in": 2.0, "price_out": 8.0, "context": 128000,  "extra_body": {"web_search_options": {"search_context_size": "high"}, "search_domain_filter": ["-reddit.com","-facebook.com","-pinterest.com","-quora.com"], "search_recency_filter": "month", "return_sources": True, "return_images": True, "return_related_questions": True}},
    "sonar-deep-research":  {"model": "perplexity/sonar-deep-research", "price_in": 2.0, "price_out": 8.0, "context": 128000,  "extra_body": {"reasoning_effort": "high", "search_domain_filter": ["-reddit.com","-facebook.com","-pinterest.com","-quora.com"], "search_recency_filter": "month", "return_sources": True, "return_images": True, "return_related_questions": True}},
    # ═══════════════════════════════════════════════════════════════
    # Mistral
    # ═══════════════════════════════════════════════════════════════
    "mistral-large-3":    {"model": "mistralai/mistral-large-2512", "price_in": 0.5, "price_out": 1.5, "context": 262144},  # $0.50/$1.50 per M, 262K ctx — cheapest EU-bloc frontier anchor
    "mistral-large-4": {
        "model": "mistralai/mistral-large-4-0",
        "price_in": 0.7, "price_out": 2.1, "context": 1048576,
    },
    "mistral-medium": {  # retired; serves mistral-large-4
        "model": "mistralai/mistral-large-4-0",
        "price_in": 0.7, "price_out": 2.1, "context": 1048576,
    },
    "mistral-medium-3-5": {"model": "mistralai/mistral-medium-3-5", "price_in": 1.5, "price_out": 7.5, "context": 262144},    # $1.50/$7.50 per M, 262K ctx — newer mid tier
    "mistral-small":      {"model": "mistralai/mistral-small-2603", "price_in": 0.15, "price_out": 0.6, "context": 262144},    # v3.3: $0.15/$0.60 per M, 262K ctx
    "mistral-small-2603": {"model": "mistralai/mistral-small-2603", "price_in": 0.15, "price_out": 0.6, "context": 262144},    # explicit alias for preset pinning
    "codestral": {  # ends 2026-12-31; serves mistral-large-4
        "model": "mistralai/mistral-large-4-0",
        "price_in": 0.7, "price_out": 2.1, "context": 1048576,
    },
    "codestral-2508": {  # ends 2026-12-31; serves mistral-large-4
        "model": "mistralai/mistral-large-4-0",
        "price_in": 0.7, "price_out": 2.1, "context": 1048576,
    },
    # Was keyed "ministral-8b", which named neither the right family nor the
    # right size — the real Ministral 3 8B is a different model and is not in
    # this registry.
    "mistral-small-3.2-24b": {"model": "mistralai/mistral-small-3.2-24b-instruct", "price_in": 0.075, "price_out": 0.2, "context": 131072},
    "ministral-3b":       {"model": "mistralai/ministral-3b-2512", "price_in": 0.1, "price_out": 0.1, "context": 131072},   # $0.10/$0.10 flat, 131K ctx — real Ministral tier
    "ministral-14b":      {"model": "mistralai/ministral-14b-2512", "price_in": 0.2, "price_out": 0.2, "context": 262144},  # $0.20/$0.20 flat, 262K ctx — real Ministral tier
    # devstral, devstral-medium, devstral-small removed — no longer on OpenRouter
    # ═══════════════════════════════════════════════════════════════
    # DeepSeek — V3.2 + V4 family
    # ═══════════════════════════════════════════════════════════════
    # V4 family: 1M ctx, MoE.  Prices below are the OpenRouter list prices (the
    # fallback lane when DEEPSEEK_API_KEY is unset); DeepSeek's own API is cheaper.
    #   Pro:   1.6T total / 49B active — $0.66/$1.98 per M per the bundled catalogue
    #          (2026-08-16). Earlier comments said $0.435/$0.87 and the Aug catalogue doc
    #          said $1.168/$2.336 — this model's list price has moved repeatedly, so
    #          re-check the snapshot before costing the 23 preset slots that use it.
    #   Flash: 284B total / 13B active — $0.0615/$0.1229 per M — PRIMARY budget choice
    # No "cls"/"base"/"env" override on any of these four: leaving them plain
    # ("model" [+ "extra_body"] only) lets the _MODEL_WHITELIST -> _REGISTRY
    # build below setdefault them to cls="openrouter" / env="OPENROUTER_API_KEY",
    # exactly like every other non-local entry -- OpenRouter is "the fallback
    # lane when DEEPSEEK_API_KEY is unset" per the price comment above, and
    # build_provider()'s "DeepSeek direct routing" branch already hardcodes its
    # own https://api.deepseek.com/v1 base_url and its own DEEPSEEK_API_KEY
    # lookup, so it needs neither field from here. A prior "cls": "compat" +
    # explicit "base"/"env": "DEEPSEEK_API_KEY" on these entries pinned every
    # one of them to direct-DeepSeek-only, so build_provider() raised whenever
    # only OPENROUTER_API_KEY was configured (the common case in CI/dev) —
    # e.g. PresetService.filter_routing() had to downgrade these roles to
    # primary_id to route around it. Restoring the plain shape restores the
    # documented fallback instead of routing around its absence.
    "deepseek-v4-pro": {
        "model": "deepseek/deepseek-v4-pro", "price_in": 1.3, "price_out": 2.6, "context": 1048576,
        "extra_body": {"reasoning": {"effort": "high"}},
    },
    "deepseek-v4-flash": {
        # The 0731 dated pin was retired upstream: api.deepseek.com now accepts
        # only deepseek-v4-pro / deepseek-v4-flash and 400s on any dated suffix.
        "model": "deepseek/deepseek-v4-flash", "price_in": 0.09, "price_out": 0.18, "context": 1048576,        # $0.0886/$0.1772, 1M ctx
        "extra_body": {"reasoning": {"effort": "high"}},
    },
    "deepseek-v4-flash-0424": {
        # NOT a pin any more, despite the name: it resolves to the same served
        # model as "deepseek-v4-flash", so it reproduces nothing, and the
        # $0.14/$0.28 it used to claim is not what bills (PRICING_DB:
        # $0.0886/$0.1772). DeepSeek's own API 400s on dated suffixes; note
        # OpenRouter does still list deepseek/deepseek-v4-flash-0731, so
        # "retired upstream" is true of the vendor API, not of the catalogue.
        # Deprecated: route "deepseek-v4-flash" instead.
        "model": "deepseek/deepseek-v4-flash", "price_in": 0.09, "price_out": 0.18, "context": 1048576,        # 1M ctx
        "extra_body": {"reasoning": {"effort": "high"}},
    },
    # DEPRECATED — the name lies: this serves v4-flash, not any v3. v3.2 was
    # deprecated upstream and the alias was re-pointed (Jun 2026) rather than
    # removed. Kept only so older saved states / user configs still resolve;
    # no preset routes it any more. Route "deepseek-v4-flash" directly.
    "deepseek-v3": {
        "model": "deepseek/deepseek-v4-flash", "price_in": 0.09, "price_out": 0.18, "context": 1048576,
    },
    # ═══════════════════════════════════════════════════════════════
    # Qwen (Alibaba) — 3.5 -> 3.8 series
    # ═══════════════════════════════════════════════════════════════
    # ── 3.8 (latest) ──
    # Upstream delisted the undated "qwen/qwen3.8-max" and replaced it with the
    # pinned 0902 build; the old id 404s. Reasoning is MANDATORY here and
    # defaults to "xhigh" (~95% of the output budget), so a caller passing a
    # small max_tokens gets empty content back — see reasoning_effort.py.
    "qwen3.8-max":         {"model": "qwen/qwen3.8-max-0902", "price_in": 2.0, "price_out": 6.0, "context": 1000000},   # $2.00/$6.00 per M, 1M ctx
    # ── 3.7 (Jun 2026) ──
    "qwen3.7-max":         {"model": "qwen/qwen3.7-max", "price_in": 1.475, "price_out": 4.425, "context": 1000000},        # flagship agent — $1.475/$4.425 per M, 1M ctx
    "qwen3.7-plus":        {"model": "qwen/qwen3.7-plus", "price_in": 0.32, "price_out": 1.28, "context": 1000000},       # best VFM — $0.32/$1.28 per M, 1M ctx
    "qwen3.7-flash":       {"model": "qwen/qwen3.7-flash", "price_in": 0.03, "price_out": 0.13, "context": 1000000},      # cheapest Qwen — $0.03/$0.13 per M, 1M ctx, vision
    # ── 3.7 value aliases (intentionally route to 3.7-plus for cost) ──
    # FIVE keys below collapse onto qwen/qwen3.7-plus — not obvious from any
    # single line. Deliberate, but every one of them names a version or tier
    # it does not serve, so none is routed by a preset; route "qwen3.7-plus"
    # directly. Note "qwen3-max" is NOT the real max: that is
    # "qwen3-max-real", and "qwen3-max-thinking" is a third, distinct model.
    "qwen3-max":           {"model": "qwen/qwen3.7-plus", "price_in": 0.32, "price_out": 1.28, "context": 1000000},       # "max" alias -> 3.7-plus ($0.32/$1.28)
    "qwen3.6-plus":        {"model": "qwen/qwen3.7-plus", "price_in": 0.32, "price_out": 1.28, "context": 1000000},       # alias -> 3.7-plus (cheaper AND stronger than real 3.6-plus)
    "qwen3-plus":          {"model": "qwen/qwen3.7-plus", "price_in": 0.32, "price_out": 1.28, "context": 1000000},       # generic "plus" -> best plus
    "qwen3.5-plus":        {"model": "qwen/qwen3.7-plus", "price_in": 0.32, "price_out": 1.28, "context": 1000000},       # 3.5-plus legacy -> 3.7-plus
    # ── 3.6 (mid 2026) ──
    "qwen3.6-plus-real":   {"model": "qwen/qwen3.6-plus", "price_in": 0.325, "price_out": 1.95, "context": 1000000},       # real 3.6-plus — $0.325/$1.95 per M, 1M ctx
    "qwen3.6-flash":       {"model": "qwen/qwen3.6-flash", "price_in": 0.1875, "price_out": 1.125, "context": 1000000},      # $0.1875/$1.125 per M, 1M ctx
    "qwen3.6-35b-a3b":     {"model": "qwen/qwen3.6-35b-a3b", "price_in": 0.12, "price_out": 0.9, "context": 262144},    # $0.14/$1.00 per M, 262K ctx, open-weight
    "qwen3.6-27b":         {"model": "qwen/qwen3.6-27b", "price_in": 0.32, "price_out": 3.2, "context": 262144},        # $0.2885/$3.17 per M, 262K ctx, dense
    # ── 3.5 (early-mid 2026) ──
    # extra_body: reasoning.exclude — this alias serves several JSON-contract
    # article roles (article_sot_skeleton, article_critic) whose prompts demand
    # a bare JSON object; observed on 2026-08-28 spending its entire output
    # budget narrating "Thinking Process: 1. Analyze the Request..." as plain
    # content and never reaching JSON. Belt-and-braces alongside response_format
    # (infrastructure.llm.utils._json_response_format) — the OpenRouter
    # catalogue lists "reasoning"/"include_reasoning" as supported for this
    # served model, so this is a legitimate attempt at the control it
    # advertises, not a guess; response_format is the change actually proven to
    # stop free-text preambles at the decoding level; see
    # docs/plans/article-flow-truncation-remediation.md W4.
    # (This rationale previously lived on the "gemini-flash-lite" alias, which
    # named Google and served this same Qwen model. That alias is gone; this is
    # now the single definition.)
    "qwen3.5-flash":       {"model": "qwen/qwen3.5-flash-02-23", "price_in": 0.065, "price_out": 0.26, "context": 1000000, "extra_body": {"reasoning": {"exclude": True}}}, # budget primary — $0.065/$0.26 per M, 1M ctx, fast & reliable
    "qwen3.5-9b":          {"model": "qwen/qwen3.5-9b", "price_in": 0.085, "price_out": 0.125, "context": 262144},          # $0.10/$0.15 per M, 262K ctx
    "qwen3.5-27b":         {"model": "qwen/qwen3.5-27b", "price_in": 0.195, "price_out": 1.56, "context": 262144},         # $0.195/$1.56 per M, 262K ctx, dense
    "qwen3.5-35b-a3b":     {"model": "qwen/qwen3.5-35b-a3b", "price_in": 0.14, "price_out": 1.0, "context": 262144},     # $0.14/$1.00 per M, 262K ctx, MoE
    "qwen3.5-122b-a10b":   {"model": "qwen/qwen3.5-122b-a10b", "price_in": 0.26, "price_out": 2.08, "context": 262144},   # $0.26/$2.08 per M, 262K ctx, MoE
    "qwen3.5-397b-a17b":   {"model": "qwen/qwen3.5-397b-a17b", "price_in": 0.5, "price_out": 3.6, "context": 262144},   # $0.385/$2.45 per M, 256K ctx, MoE
    # ── Qwen3 large open-weight ──
    "qwen3-30b-a3b":       {"model": "qwen/qwen3-30b-a3b", "price_in": 0.12, "price_out": 0.5, "context": 40960},        # $0.12/$0.50 per M, 131K ctx, compact MoE
    # ── Qwen3 Max Thinking — dedicated reasoning (Jan 2026) ──
    # ── Turbo (DEPRECATED — the name lies: serves 3.5-flash, not any turbo) ──
    # extra_body: reasoning.exclude — see the gemini-flash-lite alias above.
    "qwen3-turbo":         {"model": "qwen/qwen3.5-flash-02-23", "price_in": 0.065, "price_out": 0.26, "context": 1000000, "extra_body": {"reasoning": {"exclude": True}}},  # was qwen/qwen-turbo (DEAD) -> qwen3.5-flash
    # ── Coder series ──
    "qwen3-coder-flash":      {"model": "qwen/qwen3-coder-flash", "price_in": 0.195, "price_out": 0.975, "context": 1000000},       # $0.195/$0.975 per M, 1M ctx
    "qwen3-coder-next":       {"model": "qwen/qwen3-coder-next", "price_in": 0.12, "price_out": 0.8, "context": 262144},        # open-weight — $0.11/$0.80 per M, 262K ctx
    "qwen3-coder-30b-a3b":    {"model": "qwen/qwen3-coder-30b-a3b-instruct", "price_in": 0.07, "price_out": 0.28, "context": 262144}, # cheapest coder — $0.07/$0.27 per M, 160K ctx
    # ═══════════════════════════════════════════════════════════════
    # Kimi (Moonshot AI)
    # ═══════════════════════════════════════════════════════════════
    "kimi-k2": {"model": "moonshotai/kimi-k2.5", "price_in": 0.6, "price_out": 3.0, "context": 262144},  # withdrawn 2026-12
    "kimi-k2-5":        {"model": "moonshotai/kimi-k2.5", "price_in": 0.6, "price_out": 3.0, "context": 262144},
    "kimi-k2-6":        {"model": "moonshotai/kimi-k2.6", "price_in": 0.65, "price_out": 3.41, "context": 262144},
    "kimi-k2-7-code":   {"model": "moonshotai/kimi-k2.7-code", "price_in": 0.63, "price_out": 3.5, "context": 262144},
    "kimi-k3":          {"model": "moonshotai/kimi-k3", "price_in": 0.192, "price_out": 15.9, "context": 1048576},           # 1M ctx, advanced agentic reasoning — $3/$15 per M, priciest CN model on OpenRouter
    "kimi-k2-thinking": {"model": "moonshotai/kimi-k2.5", "price_in": 0.6, "price_out": 3.0, "context": 262144},  # withdrawn 2026-12
    # ═══════════════════════════════════════════════════════════════
    # Meta LLaMA
    # ═══════════════════════════════════════════════════════════════
    "llama-4-scout":    {"model": "meta-llama/llama-4-scout", "price_in": 0.1, "price_out": 0.3, "context": 1310720},     # $0.10/$0.30 per M, 10M ctx — best long-context VFM
    "llama-4-maverick": {"model": "meta-llama/llama-4-maverick", "price_in": 0.35, "price_out": 1.0, "context": 524288},  # $0.15/$0.60 per M, 1M ctx
    "muse-spark-1.1":   {"model": "meta/muse-spark-1.1", "price_in": 1.25, "price_out": 4.25, "context": 1048576},          # small multimodal/general model
    "muse-spark-1.2-contributor": {"model": "meta/muse-ember", "price_in": 0.1, "price_out": 0.5, "context": 1048576},  # withdrawn 2026-12
    # Price was $0.13/$0.40 here until 2026-09-03 — ~5x under. Catalogue and
    # PRICING_DB both say $0.71/$0.71; live openrouter.ai is unreachable from
    # CI/dev, so re-verify there before costing anything against this figure.
    "llama-3.3-70b":    {"model": "meta-llama/llama-3.3-70b-instruct", "price_in": 0.59, "price_out": 0.79, "context": 131072},  # $0.71/$0.71 per M, 131K ctx
    # ═══════════════════════════════════════════════════════════════
    # Laguna (Poolside)
    # ═══════════════════════════════════════════════════════════════
    # laguna-xs-free / laguna-m-free removed 2026-09-07 — see the :free policy note
    # at the top of _MODEL_WHITELIST. Paid siblings below cover both tiers.
    # ═══════════════════════════════════════════════════════════════
    # GLM (Zhipu AI / z-ai)
    # ═══════════════════════════════════════════════════════════════
    # Price verified against the live OpenRouter model page 2026-08-17: $0.476/$1.496.
    # The bundled catalogue snapshot says $1.19/$3.74 and docs/openrouter-catalogue-2026-08.md
    # says $0.308/$0.968 — three different figures. Re-run scripts/update_openrouter_catalogue.py
    # before trusting PRICING_DB for this model.
    "glm-5.2":          {"model": "z-ai/glm-5.2", "price_in": 0.065, "price_out": 5.2, "context": 1048576},                # $0.476/$1.496 per M, 1M ctx — AA Intel 52.6, cheapest frontier-class CN model
    # NB: z-ai/glm-5.2:batch is *more* expensive ($0.70/$2.20) and caps at 512K ctx.
    # Do not add it as a "cheaper batch tier" — for this model the batch lane is a trap.
    "glm-5.3":          {"model": "z-ai/glm-5.3", "price_in": 0.0774, "price_out": 1.554, "context": 1048576},                # $1.40/$4.40 per M, 1M ctx — newest Zhipu gen, ~3x the price of 5.2 (verify against the catalogue before moving budget presets onto it)
    "glm-5.3-flash":    {"model": "z-ai/glm-5.3-flash", "price_in": 0.075, "price_out": 0.25, "context": 1048576},          # $0.075/$0.25 per M, 1.31M ctx — took over stress_testing from the dead ring-2.6-1t (same bloc, same input price, cheaper output)
    # ═══════════════════════════════════════════════════════════════
    # OpenRouter native
    # ═══════════════════════════════════════════════════════════════
    # elephant-alpha removed — no longer on OpenRouter
    # owl-alpha removed — openrouter/owl-alpha dead, no replacement on OpenRouter
    "pareto-code":      {"model": "openrouter/pareto-code", "context": 2000000},
    # ═══════════════════════════════════════════════════════════════
    # Arcee AI
    # ═══════════════════════════════════════════════════════════════
    # arcee-maestro-reasoning removed — no longer on OpenRouter
    # arcee-virtuoso-large removed 2026-09-03 - delisted from OpenRouter
    # arcee-coder-large removed — arcee-ai/coder-large dead, no replacement on OpenRouter
    # ═══════════════════════════════════════════════════════════════
    # Xiaomi — MiMo series (v2.5, Apr 2026)
    # ═══════════════════════════════════════════════════════════════
    "mimo-v2.5-pro": {  # retired; serves mimo-v2.6-pro
        "model": "xiaomi/mimo-v2.6-pro",
        "price_in": 0.435, "price_out": 0.87, "context": 1048576,
    },
    "mimo-v2.5": {  # retired; serves mimo-v2.6-flash
        "model": "xiaomi/mimo-v2.6-flash",
        "price_in": 0.14, "price_out": 0.28, "context": 1048576,
    },
    # DEPRECATED legacy aliases — both names lie about the version, and
    # "-flash" names a tier Xiaomi does not ship here. No preset routes them
    # any more (repointed to mimo-v2.5 / mimo-v2.5-pro, identical served
    # models); kept only so older saved states still resolve.
    "mimo-v2-pro": {  # retired; serves mimo-v2.6-pro
        "model": "xiaomi/mimo-v2.6-pro",
        "price_in": 0.435, "price_out": 0.87, "context": 1048576,
    },
    "mimo-v2-flash": {  # retired; serves mimo-v2.6-flash
        "model": "xiaomi/mimo-v2.6-flash",
        "price_in": 0.14, "price_out": 0.28, "context": 1048576,
    },
    # ═══════════════════════════════════════════════════════════════
    # MiniMax — M-series
    # ═══════════════════════════════════════════════════════════════
    "minimax-m3":        {"model": "minimax/minimax-m3", "price_in": 0.3, "price_out": 1.2, "context": 1048576},        # latest, 1M ctx, multimodal, $0.30/$1.20 per M
    "minimax-m2.7":      {"model": "minimax/minimax-m2.7", "price_in": 0.6, "price_out": 1.8, "context": 196608},      # agentic, reasoning mandatory, $0.25/$1.00
    "minimax-m2.5":      {"model": "minimax/minimax-m2.5", "price_in": 0.3, "price_out": 1.2, "context": 65536},      # coding expert, reasoning mandatory, $0.15/$0.90
    # ═══════════════════════════════════════════════════════════════
    # Thinking Machines Lab
    # ═══════════════════════════════════════════════════════════════
    "inkling-2-small":  {"model": "thinkingmachines/inkling-2-small", "price_in": 0.19, "price_out": 1.5, "context": 1048576},  # 594B/17B MoE multimodal, reasoning mandatory
    "inkling-small": {  # retired 2026-12
        "model": "thinkingmachines/inkling-2-small",
        "price_in": 0.19, "price_out": 1.5, "context": 1048576,
    },
    # ═══════════════════════════════════════════════════════════════
    # Tencent
    # ═══════════════════════════════════════════════════════════════
    "hy3": {  # retired; serves hy4-flash
        "model": "tencent/hy4-flash",
        "price_in": 0.05, "price_out": 0.2, "context": 1048576,
    },
    "hy3-preview": {
        "model": "tencent/hy4-flash", "price_in": 0.05, "price_out": 0.2, "context": 1048576,
    },  # withdrawn 2026-12
    # ── Hunyuan-MT v2: translation specialists, NOT general reasoning models ──
    # 8K context (vs 262K for hy3) rules them out of every pipeline phase that
    # carries accumulated state — decomposition, synthesis, stress-testing. The
    # ACR capability registry derives max_context from the catalogue, so its
    # min_context_tokens role requirements exclude these automatically; the
    # constraint is recorded here so nobody hand-pins them into a long-context
    # role and only discovers the truncation at runtime.
    "hy-mt2-30b":       {"model": "tencent/hy-mt2-30b-a3b", "price_in": 0.074, "price_out": 0.295, "context": 8192},     # 30B/3B MoE MT — $0.074/$0.295 per M, 8K ctx
    "hy-mt2-1.8b":      {"model": "tencent/hy-mt2-1.8b", "price_in": 0.044, "price_out": 0.177, "context": 8192},        # 1.8B dense MT — $0.044/$0.177 per M, 8K ctx, cheapest translation lane
    # ═══════════════════════════════════════════════════════════════
    # ByteDance Seed
    # ═══════════════════════════════════════════════════════════════
    "seed-2.0-mini":    {"model": "bytedance-seed/seed-2.0-mini", "price_in": 0.1, "price_out": 0.4, "context": 262144},  # $0.10/$0.40 per M, 262K ctx
    "seed-2.0-lite":    {"model": "bytedance-seed/seed-2.0-lite", "price_in": 0.25, "price_out": 2.0, "context": 262144},  # $0.25/$2.00 per M, 262K ctx — mid tier, same gen
    # ═══════════════════════════════════════════════════════════════
    # inclusionAI (Ant Group)
    # ═══════════════════════════════════════════════════════════════
    "ling-3.0-flash-free": {  # retired; serves ling-3.1-flash
        "model": "inclusionai/ling-3.1-flash",
        "price_in": 0.4, "price_out": 1.2, "context": 1048576,
    },
    "ling-3.0-flash": {  # retired; serves ling-3.1-flash
        "model": "inclusionai/ling-3.1-flash",
        "price_in": 0.4, "price_out": 1.2, "context": 1048576,
    },
    # The whole inclusionAI 2.6 line was delisted by 2026-08-26: ring-2.6-1t and
    # ling-2.6-1t 404 ("no longer available as a free model") and ling-2.6-flash
    # left the OpenRouter catalogue entirely. Not a billing issue — other paid
    # models bill fine on the same key. Reroutes: stress_testing -> glm-5.3-flash
    # (same CN bloc, $0.075/$0.25 vs the dead $0.075/$0.625); ultra-budget
    # destructive -> ling-3.0-flash-free (same vendor, still live, cheaper).
    # ═══════════════════════════════════════════════════════════════
    # StepFun — ultra-cheap multimodal MoE
    # ═══════════════════════════════════════════════════════════════
    "stepfun/step-3.7-flash":   {"model": "stepfun/step-3.7-flash", "price_in": 0.2, "price_out": 1.15, "context": 256000},  # $0.20/$1.15 per M — 196B MoE, 11B active
    "stepfun-3.7-flash":        {"model": "stepfun/step-3.7-flash", "price_in": 0.2, "price_out": 1.15, "context": 256000},  # hyphenated alias (presets use this form)
    # ═══════════════════════════════════════════════════════════════
    # Nex AGI — MoE
    # ═══════════════════════════════════════════════════════════════
    # ═══════════════════════════════════════════════════════════════
    # Nous Research — Hermes series
    # ═══════════════════════════════════════════════════════════════
    # hermes-4-405b removed 2027-01-01 — no longer on OpenRouter, no other Nous model here
    # hermes-4-70b removed 2026-09-06: its only endpoint was Nebius, which
    # reports status -5 and answers `The model NousResearch/Hermes-4-70B does
    # not exist`. Still listed in /api/v1/models, so a catalogue-membership
    # check cannot see it -- listed and unservable are different questions.
    # It was multi-perspective-budget's destructive generator; that role moved
    # to gpt-oss-120b.
    # ═══════════════════════════════════════════════════════════════
    # Thinking Machines
    # ═══════════════════════════════════════════════════════════════
    "inkling":          {"model": "thinkingmachines/inkling", "price_in": 1.2, "price_out": 5.0, "context": 1048576},      # $1/$4.05 per M, 1M ctx, 41B active/975B MoE
    # ═══════════════════════════════════════════════════════════════
    # Morph — coding specialists
    # ═══════════════════════════════════════════════════════════════
    "morph-v3-large":    {"model": "morph/morph-v3-large", "price_in": 0.9, "price_out": 1.9, "context": 262144},         # $0.90/$1.90 per M, 262K ctx
    "morph-v3-fast":     {"model": "morph/morph-v3-fast", "price_in": 0.8, "price_out": 1.2, "context": 262144},          # $0.80/$1.20 per M, 81K ctx
    # ═══════════════════════════════════════════════════════════════
    # NVIDIA Nemotron (via OpenRouter)
    # ═══════════════════════════════════════════════════════════════
    # nvidia-nemotron-nano-8b removed — no longer on OpenRouter
    # nvidia/llama-nemotron-rerank-vl-1b-v2:free removed — dead endpoint
    # nemotron-3-ultra-free / nemotron-3-super-free / nemotron-nano-omni-free removed
    # 2026-09-07 — see the :free policy note at the top of _MODEL_WHITELIST. nemotron-nano-omni-free
    # was the model whose endpoints all read status -2 while real calls returned 200,
    # which made --check-endpoints print a SUSPECT line every day with nothing to decide.
    "nemotron-nano-30b": {"model": "nvidia/nemotron-3.5-super-vl", "price_in": 0.15, "price_out": 0.47, "context": 1048576},  # withdrawn 2026-12
    "nemotron-3-ultra":           {"model": "nvidia/nemotron-3-ultra-550b-a55b", "price_in": 0.3, "price_out": 1.2, "context": 262144},         # $0.625/$3.125 per M, 512K ctx — the paid 550B tier
    # nemotron-nano-30b-free / nemotron-nano-9b-v2-free removed 2026-08-26 — both
    # :free tiers left the OpenRouter catalogue. Neither was routed by a preset.
    # The 30B keeps its paid sibling above; the 9B has no paid tier on OpenRouter.
    # llama-nemotron-super-49b removed — dead pin, redundant with nemotron-3-super pins above
    # NVIDIA NIM (direct, not via OpenRouter)
    "nvidia-nemotron-super": {
        "cls": "compat",
        "model": "nvidia/nemotron-3-super-120b-a12b",
        "base": NVIDIA_BASE_URL,
        "env": "NVIDIA_API_KEY",
    },
    # ═══════════════════════════════════════════════════════════════
    # Sakana AI
    # ═══════════════════════════════════════════════════════════════
    "sakana-fugu-ultra": {"model": "sakana/fugu-ultra", "price_in": 5.0, "price_out": 30.0, "context": 1000000},           # 1M ctx multimodal reasoning
    "sakana-namazu":     {"model": "sakana/sakana-namazu", "price_in": 1.9, "price_out": 6.0, "context": 262144},         # Japanese earthquake/disaster warning & robust analysis
    # ═══════════════════════════════════════════════════════════════
    # KwaiPilot (Kuaishou — coding specialists)
    # ═══════════════════════════════════════════════════════════════
    # kat-coder-air-v2.5 removed 2026-09-03 - delisted; pro-v2 / pro-v2.5 remain
    # ═══════════════════════════════════════════════════════════════
    # Cohere
    # ═══════════════════════════════════════════════════════════════
    "cohere-command-a":            {"model": "cohere/command-a", "price_in": 2.5, "price_out": 10.0, "context": 256000},                # Cohere agentic model
    "cohere-command-r-08-2024":      {"model": "cohere/command-r-08-2024", "price_in": 0.15, "price_out": 0.6, "context": 128000},        # enterprise command-r
    "cohere-command-r-plus-08-2024": {"model": "cohere/command-r-plus-08-2024", "price_in": 2.5, "price_out": 10.0, "context": 128000},   # heavy enterprise command-r-plus
    "cohere-command-r7b":          {"model": "cohere/command-r7b-12-2024", "price_in": 0.0375, "price_out": 0.15, "context": 128000},      # fast compact r7b
    # cohere-north-mini-code-free removed 2026-09-07 — see the :free policy note at the top of _MODEL_WHITELIST.
    # ═══════════════════════════════════════════════════════════════
    # Image generation models (OpenRouter multimodal image output)
    # ═══════════════════════════════════════════════════════════════
    # ⚠ The "Removed: ... provider gone from OpenRouter" comments that used to live
    # here were WRONG. flux.*, riverflow, recraft, seedream, grok-imagine and
    # mai-image-2.5 were never delisted — GET /api/v1/models returns the *text*
    # lane only, and pure image generators are invisible without
    # ?output_modalities=image. All of them are live (45 image models as of
    # 2026-08). Verify against the image lane before deleting anything here;
    # scripts/update_openrouter_catalogue.py now fetches both.
    #
    # ── Hybrid chat+image (token-priced, work through OpenRouterProvider) ──
    "gemini-flash-image":             {"model": "google/gemini-2.5-flash-image", "price_in": 0.3, "price_out": 2.5, "context": 32768,      "extra_body": {"include_images": True}},
    # v3.8: -preview pins promoted to the GA ids, which OpenRouter now serves at the
    # same price with a larger context (65K -> 131K) than the preview endpoints.
    "gemini-pro-image":               {"model": "google/gemini-3-pro-image", "price_in": 2.0, "price_out": 12.0, "context": 131072,          "extra_body": {"include_images": True}},  # $2/$12 per M, 131K ctx
    "gemini-3.1-flash-image-preview": {"model": "google/gemini-3.1-flash-image", "price_in": 0.5, "price_out": 3.0, "context": 131072,      "extra_body": {"include_images": True}},  # $0.50/$3 per M, 131K ctx
    # The alias above points at the GA id; this is the preview BUILD, still served
    # separately. Declared so the registry covers every id GET /api/v1/images/models
    # returns (48 of 48). Same price as GA — reach for it only to reproduce a run
    # that was pinned to the preview.
    "gemini-3.1-flash-image-preview-build": {"model": "google/gemini-3.1-flash-image", "price_in": 0.5, "price_out": 3.0, "context": 131072,      "extra_body": {"include_images": True}},  # withdrawn 2026-12
    MODEL_GEMINI_31_FLASH_LITE_IMAGE: {"model": "google/gemini-3.1-flash-lite-image", "price_in": 0.25, "price_out": 1.5, "context": 65536, "extra_body": {"include_images": True}},
    "gpt-5-image": {"model": "openai/gpt-image-2", "price_in": 8.0, "price_out": 8.0, "context": 400000,              "extra_body": {"include_images": True}},  # withdrawn 2026-12
    "gpt-5-image-mini": {"model": "openai/gpt-image-2", "price_in": 8.0, "price_out": 8.0, "context": 400000,              "extra_body": {"include_images": True}},  # withdrawn 2026-12
    "gpt-5.4-image-2":                {"model": "openai/gpt-5.4-image-2", "price_in": 8.0, "price_out": 15.0, "context": 272000,   "extra_body": {"include_images": True}},
    # ── Pure image generators (priced per image, not per token) ──
    # These have no prompt/completion pricing at all; cost is `image` /
    # `image_output`. Do not reason about their cost from the per-M columns above.
    # 🇺🇸 Meta — $0.0031/image, the cheapest image model in the catalogue.
    "muse-image": {"model": "meta/muse-image", "price_in": 0.0, "price_out": 0.0, "context": 65536, "extra_body": {"include_images": True}},
    "qwen-image-3":                   {"model": "qwen/qwen-image-3", "price_in": 0.0, "price_out": 0.0, "context": 65536,        "extra_body": {"include_images": True}},  # $0.003/image, 65K ctx
    "qwen-image-3-pro":               {"model": "qwen/qwen-image-3-pro", "price_in": 0.0, "price_out": 0.0, "context": 65536,    "extra_body": {"include_images": True}},  # $0.003/image, higher per-token image rate
    "seedream-5-pro":                 {"model": "bytedance-seed/seedream-5-0-pro", "price_in": 0.0, "price_out": 0.0,  "extra_body": {"include_images": True}},  # 🇨🇳 ByteDance — $0.003/image
    "seedream-5-lite":                {"model": "bytedance-seed/seedream-5-0-lite", "price_in": 0.0, "price_out": 0.0, "extra_body": {"include_images": True}},  # 🇨🇳 ByteDance — cheapest Seedream tier
    "seedream-4.5":                   {"model": "bytedance-seed/seedream-4.5", "price_in": 0.0, "price_out": 0.0, "context": 4096,      "extra_body": {"include_images": True}},  # 🇨🇳 ByteDance — IMAGE_GEN_FALLBACKS budget pin
    "grok-imagine-image-2":           {"model": "x-ai/grok-imagine-image-2.0", "price_in": 0.0, "price_out": 0.0, "context": 65536,      "extra_body": {"include_images": True}},  # 🇺🇸 xAI — $0.01/image, priciest per image
    "riverflow-v2-fast-preview":      {"model": "sourceful/riverflow-v2-fast", "price_in": 0.0, "price_out": 0.0, "context": 8192,      "extra_body": {"include_images": True}},  # 🇺🇸 Sourceful — preview pin promoted to GA id
    "flux.2-pro":                     {"model": "black-forest-labs/flux.2-pro", "price_in": 0.0, "price_out": 0.0, "context": 46864,     "extra_body": {"include_images": True}},  # 🇩🇪 Black Forest Labs — IMAGE_GEN_FALLBACKS budget pin
    "recraft-v4.1-utility":           {"model": "recraft/recraft-v4.1-utility", "price_in": 0.0, "price_out": 0.0, "context": 65536,     "extra_body": {"include_images": True}},  # 🇺🇸 Recraft — IMAGE_GEN_FALLBACKS budget pin
    "krea-2-large":                   {"model": "krea/krea-2-large", "price_in": 0.0, "price_out": 0.0, "context": 65536,         "extra_body": {"include_images": True}},  # 🇺🇸 Krea — highest-fidelity Krea tier
    "krea-2-medium":                  {"model": "krea/krea-2-medium", "price_in": 0.0, "price_out": 0.0, "context": 65536,        "extra_body": {"include_images": True}},  # 🇺🇸 Krea — half the image-token rate of large
    "krea-2-medium-turbo":            {"model": "krea/krea-2-medium-turbo", "price_in": 0.0, "price_out": 0.0, "context": 65536,  "extra_body": {"include_images": True}},  # 🇺🇸 Krea — cheapest of the three, latency-optimised
    # ── Remaining 2026-08 catalogue image models (previously undeclared) ──
    "gpt-image-1": {"model": "openai/gpt-image-2", "price_in": 8.0, "price_out": 8.0, "context": 400000,              "extra_body": {"include_images": True}},  # withdrawn 2026-12
    "gpt-image-1-mini": {"model": "openai/gpt-image-2", "price_in": 8.0, "price_out": 8.0, "context": 400000,              "extra_body": {"include_images": True}},  # withdrawn 2026-12
    "gpt-image-2":                    {"model": "openai/gpt-image-2", "price_in": 8.0, "price_out": 8.0, "context": 400000,              "extra_body": {"include_images": True}},
    "mai-image-2.6":                  {"model": "microsoft/mai-image-2.6", "price_in": 5.0, "price_out": 0.0, "context": 4096,         "extra_body": {"include_images": True}},  # 🇺🇸 Microsoft
    "mai-image-2.5": {"model": "microsoft/mai-image-2.6", "price_in": 5.0, "price_out": 0.0, "context": 4096,         "extra_body": {"include_images": True}},  # withdrawn 2026-12
    "mai-image-2.5-pro": {"model": "microsoft/mai-image-2.6", "price_in": 5.0, "price_out": 0.0, "context": 4096,         "extra_body": {"include_images": True}},  # withdrawn 2026-12
    "gemini-3-pro-image-preview": {"model": "google/gemini-3-pro-image", "price_in": 2.0, "price_out": 12.0, "context": 131072,          "extra_body": {"include_images": True}},  # withdrawn 2026-12
    "flux.2-flex":                    {"model": "black-forest-labs/flux.2-flex", "price_in": 0.0, "price_out": 0.0, "context": 67344,   "extra_body": {"include_images": True}},  # 🇩🇪 Black Forest Labs
    "flux.2-max":                     {"model": "black-forest-labs/flux.2-max", "price_in": 0.0, "price_out": 0.0, "context": 46864,    "extra_body": {"include_images": True}},  # 🇩🇪 Black Forest Labs
    "flux.2-klein-4b":                {"model": "black-forest-labs/flux.2-klein-4b", "price_in": 0.0, "price_out": 0.0, "context": 40960, "extra_body": {"include_images": True}},  # 🇩🇪 Black Forest Labs
    "recraft-v3":                     {"model": "recraft/recraft-v3", "price_in": 0.0, "price_out": 0.0, "context": 65536,              "extra_body": {"include_images": True}},  # 🇺🇸 Recraft
    "recraft-v4":                     {"model": "recraft/recraft-v4", "price_in": 0.0, "price_out": 0.0, "context": 65536,              "extra_body": {"include_images": True}},  # 🇺🇸 Recraft
    "recraft-v4-pro":                 {"model": "recraft/recraft-v4-pro", "price_in": 0.0, "price_out": 0.0, "context": 65536,          "extra_body": {"include_images": True}},  # 🇺🇸 Recraft
    "recraft-v4-vector":              {"model": "recraft/recraft-v4-vector", "price_in": 0.0, "price_out": 0.0, "context": 65536,       "extra_body": {"include_images": True}},  # 🇺🇸 Recraft — SVG output
    "recraft-v4-pro-vector":          {"model": "recraft/recraft-v4-pro-vector", "price_in": 0.0, "price_out": 0.0, "context": 65536,   "extra_body": {"include_images": True}},  # 🇺🇸 Recraft — SVG output
    "recraft-v4.1":                   {"model": "recraft/recraft-v4.1", "price_in": 0.0, "price_out": 0.0, "context": 65536,            "extra_body": {"include_images": True}},  # 🇺🇸 Recraft
    "recraft-v4.1-pro":               {"model": "recraft/recraft-v4.1-pro", "price_in": 0.0, "price_out": 0.0, "context": 65536,        "extra_body": {"include_images": True}},  # 🇺🇸 Recraft
    "recraft-v4.1-vector":            {"model": "recraft/recraft-v4.1-vector", "price_in": 0.0, "price_out": 0.0, "context": 65536,     "extra_body": {"include_images": True}},  # 🇺🇸 Recraft — SVG output
    "recraft-v4.1-pro-vector":        {"model": "recraft/recraft-v4.1-pro-vector", "price_in": 0.0, "price_out": 0.0, "context": 65536, "extra_body": {"include_images": True}},  # 🇺🇸 Recraft — SVG output
    "recraft-v4.1-utility-pro":       {"model": "recraft/recraft-v4.1-utility-pro", "price_in": 0.0, "price_out": 0.0, "context": 65536, "extra_body": {"include_images": True}},  # 🇺🇸 Recraft
    "recraft-v4-styles":              {"model": "recraft/recraft-v4-styles", "price_in": 0.0, "price_out": 0.0, "context": 65536,            "extra_body": {"include_images": True}},  # 🇺🇸 Recraft — from $0.035, 65K ctx
    "recraft-v4-styles-pro":          {"model": "recraft/recraft-v4-styles-pro", "price_in": 0.0, "price_out": 0.0, "context": 65536,        "extra_body": {"include_images": True}},  # 🇺🇸 Recraft — from $0.10, 65K ctx
    "recraft-v4-styles-vector":       {"model": "recraft/recraft-v4-styles-vector", "price_in": 0.0, "price_out": 0.0, "context": 65536,     "extra_body": {"include_images": True}},  # 🇺🇸 Recraft — SVG output, from $0.05, 65K ctx
    "recraft-v4-styles-pro-vector":   {"model": "recraft/recraft-v4-styles-pro-vector", "price_in": 0.0, "price_out": 0.0, "context": 65536, "extra_body": {"include_images": True}},  # 🇺🇸 Recraft — SVG output, from $0.12, 65K ctx
    "riverflow-v2-pro":               {"model": "sourceful/riverflow-v2-pro", "price_in": 0.0, "price_out": 0.0, "context": 8192,      "extra_body": {"include_images": True}},  # 🇺🇸 Sourceful
    "riverflow-v2.5-fast":            {"model": "sourceful/riverflow-v2.5-fast", "price_in": 0.0, "price_out": 0.0, "context": 32768,   "extra_body": {"include_images": True}},  # 🇺🇸 Sourceful
    "riverflow-v2.5-pro":             {"model": "sourceful/riverflow-v2.5-pro", "price_in": 0.0, "price_out": 0.0, "context": 32768,    "extra_body": {"include_images": True}},  # 🇺🇸 Sourceful
    # google/gemini-3.1-flash-image-preview NOT declared separately — its alias
    # slot ("gemini-3.1-flash-image-preview") already points at the promoted GA
    # id (google/gemini-3.1-flash-image) above; adding it here would collide.
    # ═══════════════════════════════════════════════════════════════
    # 2026-11 refresh: replacements for models OpenRouter retired
    # (docs/model-capability-per-phase-2026-11.md). Prices from the
    # catalogue fetched 2026-11-09.
    # ═══════════════════════════════════════════════════════════════
    "qwen3.8-27b":       {"model": "qwen/qwen3.8-27b", "price_in": 0.06, "price_out": 1.96, "context": 1024000},         # dense, SWE-bench Pro 61.7
    "qwen3.8-flash":     {"model": "qwen/qwen3.8-flash", "price_in": 0.15, "price_out": 0.47, "context": 1000000},       # SWE-bench Pro ~62.5
    "mimo-v2.6-pro":     {"model": "xiaomi/mimo-v2.6-pro", "price_in": 0.435, "price_out": 0.87, "context": 1048576},   # AA-LCR 86.3; weak closed-book recall
    "mimo-v2.6-flash":   {"model": "xiaomi/mimo-v2.6-flash", "price_in": 0.14, "price_out": 0.28, "context": 1048576},
    "deepseek-v4.1-flash": {"model": "deepseek/deepseek-v4.1-flash", "price_in": 0.13, "price_out": 0.59, "context": 1048576},  # Arena 1475, AA-LCR 84.0; poor recall, keep to grounded roles
    "ling-3.1-flash":    {"model": "inclusionai/ling-3.1-flash", "price_in": 0.4, "price_out": 1.2, "context": 1048576},  # SWE-bench Pro 68.7; token-hungry
    "ling-3.0-tiny": {"model": "inclusionai/ling-3.1-flash", "price_in": 0.4, "price_out": 1.2, "context": 1048576},  # withdrawn 2026-12
    "muse-ember":        {"model": "meta/muse-ember", "price_in": 0.1, "price_out": 0.5, "context": 1048576},             # Meta, AA II 36
    "hy4-flash": {
        "model": "tencent/hy4-flash", "price_in": 0.05, "price_out": 0.2, "context": 1048576,
    },
    "hy4":               {"model": "tencent/hy4", "price_in": 0.417, "price_out": 1.2505, "context": 1048576},             # AA II 35, SWE-bench Pro 65.7 (vendor)
    "claude-haiku-5.5":  {"model": "anthropic/claude-haiku-5.5", "price_in": 0.1, "price_out": 0.5, "context": 1000000},  # AA II 36, AA-LCR 82.7; fixed temperature
    "nemotron-3.5-super": {"model": "nvidia/nemotron-3.5-super-vl", "price_in": 0.15, "price_out": 0.47, "context": 1048576},  # SWE-bench Pro 51.8
    # solar-mini4 removed 2027-01-01 — no longer on OpenRouter, no other Upstage model here
    # ═══════════════════════════════════════════════════════════════
    # 2027-01 line-ups (docs/model-capability-per-phase-2027-01.md).
    # Prices from the catalogue fetched 2027-01-01.
    # ═══════════════════════════════════════════════════════════════
    "gpt-6.2-sol": {
        "model": "openai/gpt-6.2-sol", "price_in": 2.0, "price_out": 10.0, "context": 1050000,
    },
    "gpt-6-luna": {
        "model": "openai/gpt-6-luna", "price_in": 0.1, "price_out": 0.5, "context": 1050000,
    },
    "claude-sonnet-5.6": {
        "model": "anthropic/claude-sonnet-5.6", "price_in": 2.0, "price_out": 10.0, "context": 1000000,
    },
    "gemini-helium": {
        "model": "google/gemini-helium", "price_in": 1.5, "price_out": 7.5, "context": 1048576,
    },
    "gemini-4-hydrogen": {
        "model": "google/gemini-4-hydrogen", "price_in": 1.5, "price_out": 7.5, "context": 1048576,
    },
    "grok-4.7": {
        "model": "x-ai/grok-4.7", "price_in": 2.0, "price_out": 6.0, "context": 500000,
    },
    "mistral-5-flash": {
        "model": "mistralai/mistral-5-flash", "price_in": 0.084, "price_out": 0.24, "context": 1048576,
    },
    "mistral-5-nano": {
        "model": "mistralai/mistral-5-nano", "price_in": 0.042, "price_out": 0.12, "context": 1048576,
    },
    "deepseek-v4.1-flash-1214": {
        "model": "deepseek/deepseek-v4.1-flash-1214", "price_in": 0.15, "price_out": 0.6, "context": 1048576,
    },
    "deepseek-v4.1-flash-1017": {
        "model": "deepseek/deepseek-v4.1-flash-1017", "price_in": 0.04, "price_out": 0.3, "context": 1048576,
    },
    "deepseek-v4-pro-0813": {
        "model": "deepseek/deepseek-v4-pro-0813", "price_in": 1.32, "price_out": 3.96, "context": 1048576,
    },
    "qwen4-max": {
        "model": "qwen/qwen4-max", "price_in": 1.425, "price_out": 4.275, "context": 1000000,
    },
    "qwen4-35b-a3b": {
        "model": "qwen/qwen4-35b-a3b", "price_in": 0.02, "price_out": 0.15, "context": 1048576,
    },
    "kimi-k3.1-pro": {
        "model": "moonshotai/kimi-k3.1-pro", "price_in": 0.3, "price_out": 8.0, "context": 1048576,
    },
    "kimi-k3.2-flash": {
        "model": "moonshotai/kimi-k3.2-flash", "price_in": 0.3, "price_out": 1.2, "context": 1048576,
    },
    "minimax-m4": {
        "model": "minimax/minimax-m4", "price_in": 0.8, "price_out": 3.1, "context": 1048576,
    },
    "minimax-m3.1-flash": {
        "model": "minimax/minimax-m3.1-flash", "price_in": 0.075, "price_out": 0.3, "context": 1048576,
    },
    "muse-ember-1.1": {
        "model": "meta/muse-ember-1.1", "price_in": 0.07, "price_out": 0.35, "context": 1048576,
    },
    "muse-spark-1.3": {
        "model": "meta/muse-spark-1.3", "price_in": 1.25, "price_out": 4.25, "context": 1048576,
    },
    "nemotron-3.5-lightning": {
        "model": "nvidia/nemotron-3.5-lightning", "price_in": 0.05, "price_out": 0.16, "context": 262144,
    },
    "inkling-2-mini": {
        "model": "thinkingmachines/inkling-2-mini", "price_in": 0.02475, "price_out": 0.099, "context": 1048576,
    },
    "step-5": {
        "model": "stepfun/step-5", "price_in": 1.0, "price_out": 2.7, "context": 1048576,
    },

    # ═══════════════════════════════════════════════════════════════
    # Ollama (local)
    # ═══════════════════════════════════════════════════════════════
    "ollama-llama3":    {"cls": "compat", "model": "llama3",    "base": f"{DEFAULT_OLLAMA_URL}/v1", "env": "OLLAMA_API_KEY", "is_local": True},
    "ollama-llama3.1":  {"cls": "compat", "model": "llama3.1",  "base": f"{DEFAULT_OLLAMA_URL}/v1", "env": "OLLAMA_API_KEY", "is_local": True},
    "ollama-llama3.2":  {"cls": "compat", "model": "llama3.2",  "base": f"{DEFAULT_OLLAMA_URL}/v1", "env": "OLLAMA_API_KEY", "is_local": True},
    "ollama-mistral":   {"cls": "compat", "model": "mistral",   "base": f"{DEFAULT_OLLAMA_URL}/v1", "env": "OLLAMA_API_KEY", "is_local": True},
    "ollama-codellama": {"cls": "compat", "model": "codellama", "base": f"{DEFAULT_OLLAMA_URL}/v1", "env": "OLLAMA_API_KEY", "is_local": True},
    "ollama-qwen2":     {"cls": "compat", "model": "qwen2",     "base": f"{DEFAULT_OLLAMA_URL}/v1", "env": "OLLAMA_API_KEY", "is_local": True},
    "ollama-gemma2":    {"cls": "compat", "model": "gemma2",    "base": f"{DEFAULT_OLLAMA_URL}/v1", "env": "OLLAMA_API_KEY", "is_local": True},
    "ollama-phi3":      {"cls": "compat", "model": "phi3",      "base": f"{DEFAULT_OLLAMA_URL}/v1", "env": "OLLAMA_API_KEY", "is_local": True},
}

# Build _REGISTRY from whitelist so every non-local model routes through OpenRouter.
_REGISTRY_MUTABLE: dict[str, dict[str, Any]] = {}
for _mid, _cfg in _MODEL_WHITELIST.items():
    _entry: dict[str, Any] = dict(_cfg)
    if not _entry.get("is_local"):
        _entry.setdefault("cls", "openrouter")
        _entry.setdefault("env", "OPENROUTER_API_KEY")
    _REGISTRY_MUTABLE[_mid] = _entry

# Frozen after init — built once at import time, read from ~15+ call sites
# concurrently (see ARCH-AUDIT-V2 Phase 3 fan-in finding). MappingProxyType
# makes accidental post-init mutation a TypeError instead of a silent data race.
_REGISTRY: MappingProxyType[str, dict[str, Any]] = MappingProxyType(_REGISTRY_MUTABLE)


def build_provider(model_id: str, api_key: str | None = None) -> BaseLLMProvider:
    """Build a provider instance from a model ID string."""

    if model_id not in _REGISTRY:
        available = ", ".join(sorted(_REGISTRY.keys()))
        raise ValueError(
            f"""Unknown model ID: {model_id!r}
Available models:
  {available}"""
        )
    cfg = _REGISTRY[model_id]

    # Western-only runs: the single choke point for every model a run touches.
    if not model_policy.is_allowed(bloc_of(model_id)):
        raise model_policy.ModelNotAllowedError(
            f"Model {model_id!r} (bloc {bloc_of(model_id)}) is not allowed in this run "
            f"(allowed: {sorted(model_policy.allowed_blocs() or ())})"
        )

    # xAI direct routing logic
    is_xai = _prefers_direct_key(model_id) == "XAI_API_KEY"
    using_xai_direct = False

    key = api_key
    if is_xai and not key:
        xai_key = os.environ.get("XAI_API_KEY", "")
        if xai_key:
            key = xai_key
            using_xai_direct = True

    # DeepSeek direct routing logic (try DEEPSEEK_API_KEY first, fall back to OpenRouter)
    is_deepseek = _prefers_direct_key(model_id) == "DEEPSEEK_API_KEY"
    using_deepseek_direct = False

    if is_deepseek and not key and not using_xai_direct:
        ds_key = os.environ.get("DEEPSEEK_API_KEY", "")
        if ds_key:
            key = ds_key
            using_deepseek_direct = True

    if not key:
        key = os.environ.get(cfg["env"], "")

    if not key and not cfg.get("is_local"):
        raise ValueError(
            f"API key for '{model_id}' is not set. "
            f"Set the {cfg['env']} environment variable."
        )

    if using_xai_direct:
        direct_model = cfg["model"].lstrip("~").replace("x-ai/", "")
        return OpenAICompatibleProvider(
            model=direct_model,
            api_key=key,
            base_url="https://api.x.ai/v1",
            extra_body=cfg.get("extra_body"),
        )

    if using_deepseek_direct:
        direct_model = cfg["model"].lstrip("~").replace("deepseek/", "")
        return OpenAICompatibleProvider(
            model=direct_model,
            api_key=key,
            base_url="https://api.deepseek.com/v1",
            extra_body=cfg.get("extra_body"),
        )

    match cfg["cls"]:
        case "openrouter":
            return OpenRouterProvider(
                model=cfg["model"],
                api_key=key,
                extra_body=cfg.get("extra_body"),
            )
        case "compat":
            # Handle Ollama base URL from environment
            base_url = cfg.get("base")
            if cfg.get("is_local") and os.environ.get("OLLAMA_BASE_URL"):
                base_url = os.environ.get("OLLAMA_BASE_URL")
            # For Ollama, api_key is optional (can be any dummy value)
            ollama_key = key if key else "ollama"
            return OpenAICompatibleProvider(
                model=cfg["model"],
                api_key=ollama_key,
                base_url=base_url,
                extra_body=cfg.get("extra_body"),
            )
        case _:
            raise ValueError(f"Unknown cls: {cfg['cls']!r}")


def list_models() -> dict[str, list[str]]:
    """Return all model IDs grouped by ecosystem."""
    groups: dict[str, list[str]] = {"openrouter": [], "ollama": [], "direct": []}
    for mid in sorted(_REGISTRY):
        cfg = _REGISTRY[mid]
        if cfg.get("is_local"):
            groups["ollama"].append(mid)
        elif cfg.get("cls") == "openrouter":
            groups["openrouter"].append(mid)
        else:
            groups["direct"].append(mid)
    return groups


DEPRECATED_ALIASES: dict[str, str | None] = {
    # alias -> an alias naming the model it actually serves AND behaving
    # identically, or None when no such drop-in exists.
    #
    # Every key's NAME misstates the version or tier it resolves to. They keep
    # working: ``routing`` is a public request field (api/schemas.py), an
    # unknown model id raises ValueError in PresetService.build_router, and
    # older saved states may still name them -- so deleting one is a breaking
    # API change.
    #
    # A replacement must match the WHOLE registry entry, not just the served
    # model string. deepseek-v3 is the reason: it serves deepseek/deepseek-v4-flash
    # exactly as "deepseek-v4-flash" does, but that alias also carries
    # extra_body reasoning.effort=high and this one does not. Repointing a
    # preset from one to the other silently bills reasoning tokens at output
    # rate. It is therefore None, not a rename -- and test_model_alias_honesty
    # compares full entries so the distinction cannot rot.
    "deepseek-v3": None,  # serves v4-flash, but WITHOUT reasoning.effort=high
    "deepseek-v4-flash-0424": "deepseek-v4-flash",
    "mimo-v2.5": "mimo-v2.6-flash",
    "mimo-v2.5-pro": "mimo-v2.6-pro",
    "hy3": "hy4-flash",
    "ling-3.0-flash": "ling-3.1-flash",
    "gemini-2.5-flash": "gemini-3.5-flash-lite",
    "grok-build-0.1": "grok-4.3",
    "mistral-medium": "mistral-large-4",
    "codestral": "mistral-large-4",
    "codestral-2508": "mistral-large-4",
    "inkling-small": "inkling-2-small",  # OpenRouter dropped the original in 2026-12
    "qwen3-turbo": "qwen3.5-flash",
    "qwen3-max": "qwen3.7-plus",
    "qwen3-plus": "qwen3.7-plus",
    "qwen3.5-plus": "qwen3.7-plus",
    "qwen3.6-plus": "qwen3.7-plus",
    "mimo-v2-flash": "mimo-v2.6-flash",
    "mimo-v2-pro": "mimo-v2.6-pro",
    "gemini-3.1-flash-lite": "gemini-flash-lite-real",
    # Withdrawn by OpenRouter in 2026-12 (404 on every call); each serves its lab's live model.
    "gpt-5-pro": "gpt-5.6-sol-pro",
    "o3": "gpt-6.1-terra",
    "o3-pro": "gpt-5.6-sol-pro",
    "kimi-k2": "kimi-k2-5",
    "kimi-k2-thinking": "kimi-k2-5",
    "muse-spark-1.2-contributor": "muse-ember",
    "hy3-preview": "hy4-flash",
    "nemotron-nano-30b": "nemotron-3.5-super",
    "ling-3.0-tiny": "ling-3.1-flash",
    "gemini-3.1-flash-image-preview-build": "gemini-3.1-flash-image-preview",
    "gemini-3-pro-image-preview": "gemini-pro-image",
    "gpt-5-image": "gpt-image-2",
    "gpt-5-image-mini": "gpt-image-2",
    "gpt-image-1": "gpt-image-2",
    "gpt-image-1-mini": "gpt-image-2",
    "mai-image-2.5": "mai-image-2.6",
    "mai-image-2.5-pro": "mai-image-2.6",
    # P4 step 4 (docs/plans/root-cause-remediation-2026-09-07.md): both names
    # claim a :free tier they do not serve -- see the NO :free TIERS note atop
    # this file. The honest aliases below are true drop-ins (identical entry).
    "ling-3.0-flash-free": "ling-3.1-flash",
}


def _vendor_of(model_id: str) -> str:
    """Resolve a whitelist model ID to its underlying OpenRouter vendor prefix.

    Resolution goes through the registry's actual ``model`` string, never the
    alias, because several aliases route cross-vendor (e.g. ``gemini-pro`` →
    Anthropic, ``gemini-flash-lite`` → Qwen).
    """
    cfg = _REGISTRY.get(model_id) or _MODEL_WHITELIST.get(model_id) or {}
    model = str(cfg.get("model", model_id)).lstrip("~")
    return model.split("/", 1)[0] if "/" in model else model


def bloc_of(model_id: str) -> str:
    """Return the geopolitical training bloc for a model ID.

    One of ``"US"``, ``"CN"``, ``"EU"``, or ``"OTHER"`` (unknown/stealth vendors).
    """
    return model_policy.bloc_of_vendor(_vendor_of(model_id))


# Vendors whose own API this deployment will use in preference to OpenRouter
# when the corresponding key happens to be set. These are NOT recorded as an
# entry's "env": that field is the key a role is *gated* on, and
# PresetService.filter_routing() downgrades any role whose "env" is unset — so
# declaring DEEPSEEK_API_KEY there would rewrite every DeepSeek role away
# whenever only OPENROUTER_API_KEY is configured, which is the common case and
# was a real outage. The direct key is strictly an optional upgrade.
_DIRECT_KEY_VENDORS: dict[str, str] = {
    "x-ai": "XAI_API_KEY",
    "deepseek": "DEEPSEEK_API_KEY",
}


def _prefers_direct_key(model_id: str) -> str | None:
    """Env var of the vendor-direct key ``build_provider`` prefers, if any."""
    if model_id.startswith("grok-"):
        return "XAI_API_KEY"
    if model_id.startswith("deepseek-"):
        return "DEEPSEEK_API_KEY"
    return _DIRECT_KEY_VENDORS.get(_vendor_of(model_id))


def direct_key_envs() -> dict[str, list[str]]:
    """Optional vendor-direct key env vars, mapped to the models that use them.

    ``build_provider`` silently prefers these over the OpenRouter lane, so they
    are live credentials that can be stale or revoked — but because they are
    deliberately absent from every entry's ``env`` (see ``_DIRECT_KEY_VENDORS``),
    anything enumerating providers by that field alone cannot see them. The key
    status/validation endpoints use this so an operator's preflight actually
    covers the keys their traffic will use, instead of reporting all-green while
    every DeepSeek call 401s.
    """
    out: dict[str, list[str]] = {}
    for model_id in _REGISTRY:
        env = _prefers_direct_key(model_id)
        if env:
            out.setdefault(env, []).append(model_id)
    return out


def resolved_model_of(model_id: str) -> str:
    """Resolve a whitelist model ID to the exact underlying model string.

    Unlike ``_vendor_of`` (vendor prefix only), this returns the full
    ``vendor/model`` string so callers can detect two differently-named
    aliases silently pointing at the identical served model (e.g.
    ``gemini-pro`` and ``claude-sonnet`` both resolving to
    ``anthropic/claude-sonnet-5``).
    """
    cfg = _REGISTRY.get(model_id) or _MODEL_WHITELIST.get(model_id) or {}
    return str(cfg.get("model", model_id)).lstrip("~")


def honours_tuned_temperature(model_id: str) -> bool:
    """True when routing this model to a phase actually applies that phase's temperature.

    A model fails this on either of two independent grounds, and both matter:

      * the provider refuses to send ``temperature`` at all
        (``OpenAICompatibleProvider._FIXED_TEMPERATURE_MARKERS``), or
      * the OpenRouter catalogue reports no ``temperature`` in the model's
        ``supported_parameters``.

    The two disagree today -- the denylist is hand-maintained from Jun 2026
    capability data and has drifted from the catalogue in both directions -- so
    this deliberately fails closed on the union rather than trusting either
    alone. An unknown model (absent from the catalogue, e.g. an ollama or
    ``~*-latest`` alias) is assumed to honour temperature, matching the
    provider's own allowlist-by-default stance.

    Why this matters: a model that ignores temperature does not error, it
    silently samples at its fixed default (1.0). Routed to a phase tuned for
    0.2, it is 5x more random than the phase asked for, and nothing surfaces it.
    """
    from reasoner.domain.pricing import MODEL_CATALOGUE
    from reasoner.infrastructure.llm.providers.openai_compat import (
        OpenAICompatibleProvider,
    )

    served = resolved_model_of(model_id).lower()
    if served.startswith(("gpt-", "o1", "o3", "o4")):
        return False
    if any(m in served for m in OpenAICompatibleProvider._FIXED_TEMPERATURE_MARKERS):
        return False

    entry = MODEL_CATALOGUE.get(resolved_model_of(model_id))
    if not entry:
        return True
    return "temperature" in set(entry.get("supported_parameters") or ())


# Fixed-temperature models allowed in tuned roles anyway. George asked for the latest
# Mistral models on 2027-01-01. Mistral is the only EU lab, so Western presets need
# it to score, and the Mistral models that accept a temperature are far weaker
# (docs/model-capability-per-phase-2027-01.md).
FIXED_TEMPERATURE_ALLOWED: frozenset[str] = frozenset({"mistral-5-flash", "mistral-5-nano"})


def may_fill_tuned_role(model_id: str) -> bool:
    """True when presets may route this model to a role tuned to a low temperature."""
    return model_id in FIXED_TEMPERATURE_ALLOWED or honours_tuned_temperature(model_id)


class RegistryAdapter:
    """Infrastructure adapter implementing :class:`ModelRegistryPort`.

    Pure interface extraction — same behavior as calling ``build_provider`` /
    ``_REGISTRY`` directly, but presented behind the port so application and
    domain layers never import this module.
    """

    def get_provider(self, model_id: str, api_key: str | None = None):
        """Build a provider instance from a model ID (allowlist-enforced)."""
        return build_provider(model_id, api_key=api_key)

    def contains(self, model_id: str) -> bool:
        """Return True if *model_id* is a known registry entry."""
        return model_id in _REGISTRY

    def entry(self, model_id: str) -> dict[str, Any] | None:
        """Return the registry config entry for *model_id*, or None."""
        return _REGISTRY.get(model_id)

    def vendor_of(self, model_id: str) -> str:
        """Delegate to :func:`_vendor_of` — see ``ModelRegistryPort.vendor_of``."""
        return _vendor_of(model_id)

    def bloc_of(self, model_id: str) -> str:
        """Delegate to :func:`bloc_of` — see ``ModelRegistryPort.bloc_of``."""
        return bloc_of(model_id)

    def resolved_model_of(self, model_id: str) -> str:
        """Delegate to :func:`resolved_model_of` — see ``ModelRegistryPort.resolved_model_of``."""
        return resolved_model_of(model_id)

    def deprecated_aliases(self) -> dict[str, str | None]:
        """Delegate to :data:`DEPRECATED_ALIASES` — see the port for semantics."""
        return dict(DEPRECATED_ALIASES)
