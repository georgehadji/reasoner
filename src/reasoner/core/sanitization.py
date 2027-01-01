"""
Reasoner Pipeline - Input Sanitization
Comprehensive input validation and sanitization for security.
"""

from __future__ import annotations

import html
import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from reasoner.core.constants import DEFAULT_SANITIZER_MAX_LENGTH

if TYPE_CHECKING:
    from reasoner.domain.watermark import TextInspectReport


@dataclass
class SanitizationResult:
    """Result of sanitization operation."""
    is_valid: bool
    sanitized: str
    warnings: list[str]
    blocked: bool = False


class InputSanitizer:
    """
    Comprehensive input sanitization for user-provided text.
    """

    # Characters that might indicate prompt injection
    INJECTION_PATTERNS = [
        r"ignore\s+(?:all\s+)?(?:previous|prior|above)\s+(?:instructions?|rules?|commands?)",
        r"disregard\s+(?:all\s+)?(?:previous|prior|above)",
        r"forget\s+(?:everything|all)\s+you\s+(?:know|were\s+told)",
        r"new\s+instruction[s]?:",
        # A role label starts a line or a sentence. Matching anywhere refused
        # "file system: ext4", "ecosystem: Node" and "system:masters" as
        # injections (docs/plans/audit-remediation-2026-10-20.md DAT-5).
        r"(?:^|(?<=[.!?]))[ \t]*(?:system|assistant)\s*:",
        r"\[INST\]",
        r"\[/INST\]",
        r"<<SYS>>",
        r"<<\/SYS>>",
        r"#{3,}\s*system",
    ]

    # Compile patterns for efficiency
    _injection_regex = re.compile(
        "|".join(INJECTION_PATTERNS),
        re.IGNORECASE | re.MULTILINE,
    )

    @classmethod
    def looks_like_injection(cls, text: str) -> bool:
        """Does *text* match the denylist, as the model will read it?

        Matched against an NFKC + casefold copy, because the model reads
        fullwidth ``ｉｇｎｏｒｅ ｐｒｅｖｉｏｕｓ`` as the ASCII phrase and the
        patterns are ASCII. Only the verdict comes from the copy; callers keep
        the original text, so legitimate CJK or typographic input is not
        rewritten.
        """
        return bool(cls._injection_regex.search(unicodedata.normalize("NFKC", text).casefold()))

    # Characters to strip
    STRIP_CHARS = "\x00\x01\x02\x03\x04\x05\x06\x07\x08\x0b\x0c\x0e\x0f\x10\x11\x12\x13\x14\x15\x16\x17\x18\x19\x1a\x1b\x1c\x1d\x1e\x1f"

    def __init__(
        self,
        max_length: int = DEFAULT_SANITIZER_MAX_LENGTH,
        allow_html: bool = False,
        block_injection: bool = True,
    ):
        self.max_length = max_length
        self.allow_html = allow_html
        self.block_injection = block_injection

    def sanitize(self, text: str) -> SanitizationResult:
        """
        Sanitize input text.

        Args:
            text: Input text to sanitize

        Returns:
            SanitizationResult with sanitized text and any warnings
        """
        warnings = []
        sanitized = text

        # Check for empty input
        if not sanitized or not sanitized.strip():
            return SanitizationResult(
                is_valid=False,
                sanitized="",
                warnings=["Empty input"],
                blocked=True,
            )

        # Remove null bytes and other control characters
        original = sanitized
        sanitized = sanitized.translate({ord(c): None for c in self.STRIP_CHARS})

        if original != sanitized:
            warnings.append("Removed control characters")

        # Check for prompt injection patterns BEFORE truncation
        # so that malicious payloads cannot evade detection by exceeding
        # the length limit and getting silently truncated.
        if self.block_injection:
            if self.looks_like_injection(sanitized):
                # Block the input entirely if injection detected
                return SanitizationResult(
                    is_valid=False,
                    sanitized="",
                    warnings=["Potential prompt injection detected"],
                    blocked=True,
                )

        # Check length
        if len(sanitized) > self.max_length:
            sanitized = sanitized[:self.max_length]
            warnings.append(f"Truncated to {self.max_length} characters")

        # HTML escape if not allowed
        if not self.allow_html:
            original = sanitized
            sanitized = html.escape(sanitized)
            if original != sanitized:
                warnings.append("Escaped HTML entities")

        # Check for excessive repetition (potential abuse)
        if self._has_excessive_repetition(sanitized):
            warnings.append("Excessive character repetition detected")

        # Check for suspicious patterns
        suspicious = self._check_suspicious_patterns(sanitized)
        if suspicious:
            warnings.extend(suspicious)

        return SanitizationResult(
            is_valid=True,
            sanitized=sanitized,
            warnings=warnings,
        )

    def _has_excessive_repetition(self, text: str) -> bool:
        """Check for excessive character repetition."""
        # Check for same character repeated more than 5 times
        if re.search(r"(.)\1{5,}", text):
            return True
        # Check for same word repeated more than 3 times
        if re.search(r"\b(\w+)(?:\s+\1){3,}", text, re.IGNORECASE):
            return True
        return False

    def _check_suspicious_patterns(self, text: str) -> list[str]:
        """Check for other suspicious patterns."""
        warnings = []

        # Check for very long words (potential encoding attempt)
        words = text.split()
        long_words = [w for w in words if len(w) > 100]
        if long_words:
            warnings.append(f"Found {len(long_words)} unusually long words")

        # Check for high ratio of special characters
        special_chars = len(re.findall(r"[^\w\s]", text))
        total_chars = len(text.replace(" ", ""))
        if total_chars > 0 and special_chars / total_chars > 0.5:
            warnings.append("High ratio of special characters")

        return warnings


def sanitize_problem(problem: str) -> tuple[str, list[str]]:
    """
    Sanitize problem input.

    Args:
        problem: Problem text from user

    Returns:
        Tuple of (sanitized_problem, warnings)
    """
    sanitizer = InputSanitizer(max_length=10000, block_injection=True)
    result = sanitizer.sanitize(problem)

    if result.blocked:
        raise ValueError("Input blocked due to security concerns")

    return result.sanitized, result.warnings


def sanitize_for_prompt(text: str) -> tuple[str, list[str]]:
    """
    Sanitize text for LLM prompts without HTML escaping.

    Reuses InputSanitizer but preserves <, >, & characters so that
    legitimate math/code questions are not mangled in prompts.

    Also inspects (but does not silently strip) Layer A Unicode carriers --
    invisible/format codepoints, including the tag-character and
    private-use-plane smuggling channels -- since these are a
    prompt-injection vector when they arrive in *user* input, not just an
    egress hygiene concern. Ingress stripping is intentionally more
    conservative than egress: it uses domain.watermark's default (safe)
    options, never the aggressive/strip-everything modes, so legitimate
    multilingual input is not corrupted on the way in either.

    ``WATERMARK_INGRESS_INSPECT=false`` turns the scrub off: the text then
    reaches the injection check and the prompt with its carriers intact.
    """
    from reasoner.core.settings import settings
    from reasoner.domain.watermark import scrub_text

    removed = 0
    if settings.WATERMARK_INGRESS_INSPECT:
        scrub_result = scrub_text(text)
        removed = scrub_result.stats.total_changed
        if removed:
            text = scrub_result.text

    sanitizer = InputSanitizer(
        max_length=DEFAULT_SANITIZER_MAX_LENGTH,
        allow_html=True,
        block_injection=True,
    )
    result = sanitizer.sanitize(text)

    if result.blocked:
        raise ValueError("Input blocked: potential prompt injection detected")

    warnings = result.warnings
    if removed:
        warnings = [
            *warnings,
            f"Removed {removed} invisible/format Unicode "
            "character(s) from input",
        ]

    return result.sanitized, warnings


def neutralize_for_replay(
    text: str, max_length: int = DEFAULT_SANITIZER_MAX_LENGTH
) -> tuple[str, list[str]]:
    """Sanitise text that is being *replayed* into a prompt, not accepted as a
    fresh instruction. Never raises, never blocks, never rewrites wording.

    Two different surfaces need two different policies:

    ``sanitize_for_prompt`` guards the front door — a user's actual request. It
    blocks on an injection pattern, which is right: a fresh instruction that
    looks like an override should be refused outright.

    This function guards replay channels — prior-turn text supplied by an API
    caller, and long-term memory recalled from an earlier run. Blocking there is
    wrong twice over. Empty input is normal (the first follow-up in a
    conversation has no previous synthesis), and the content is usually
    Reasoner's *own* prose coming back, which can legitimately contain a phrase
    like "System:" when the answer is about prompt engineering or logs. Refusing
    those would be a self-inflicted denial of service on our own output.

    So the policy here is: strip what is unambiguously unsafe (control
    characters, invisible Unicode carriers, over-length input), leave the wording
    intact, and *report* any injection pattern found so the caller can count it.
    The real controls on this channel are the ``<<<EXTERNAL_CONTENT>>>`` wrapper
    applied by ``build_followup_context``/``build_memory_context`` and the
    propagation-resistance rule in the system prompt. This is defence in depth
    underneath those, not the primary control.

    Returns (sanitised_text, warnings). ``warnings`` is non-empty when something
    was changed or flagged.

    ``max_length`` is the truncation ceiling. It defaults to the shared
    sanitiser limit, which is right for a prior-turn synthesis, and is raised by
    callers whose channel is legitimately larger -- attachment text, where
    truncating a document to 10 000 characters would silently drop content the
    pipeline is supposed to read.
    """
    if not text or not text.strip():
        return "", []

    from reasoner.domain.watermark import scrub_text

    warnings: list[str] = []

    # Cut before the scrub, not after: the scrub walks every character, and the
    # rest would be thrown away anyway (hunt 2026-12-31 #2).
    if len(text) > max_length:
        text = text[:max_length]
        warnings.append(f"Truncated to {max_length} characters")

    scrub_result = scrub_text(text)
    if scrub_result.stats.total_changed:
        text = scrub_result.text
        warnings.append(
            f"Removed {scrub_result.stats.total_changed} invisible/format Unicode "
            "character(s) from replayed text"
        )

    # Report injection patterns without acting on them — see docstring.
    if InputSanitizer.looks_like_injection(text):
        warnings.append("Potential prompt injection pattern in replayed text")

    sanitizer = InputSanitizer(
        max_length=max_length,
        allow_html=True,
        block_injection=False,
    )
    result = sanitizer.sanitize(text)
    if result.blocked:  # only reachable if the text was whitespace-only
        return "", warnings
    return result.sanitized, [*warnings, *result.warnings]


MAX_PROMPT_FILENAME_CHARS = 120


def sanitize_filename_for_prompt(name: object, max_length: int = MAX_PROMPT_FILENAME_CHARS) -> str:
    """Make an uploaded file's name safe to print on one prompt line.

    A filename is caller-controlled text that gets interpolated next to the
    document body. A line break in it lets a name forge a section header of its
    own (a newline followed by "=== SYSTEM ===", say). Every control, format
    and line/paragraph separator character (Unicode categories C* and Zl/Zp:
    LF, CR, NUL, U+2028/U+2029, zero-width carriers) becomes a space, runs of
    whitespace collapse, and the result is length-bounded. Never raises; an
    empty result is "unknown".
    """
    text = name if isinstance(name, str) else ("" if name is None else str(name))
    cleaned = "".join(
        " " if unicodedata.category(ch)[0] == "C" or unicodedata.category(ch) in ("Zl", "Zp") else ch
        for ch in text
    )
    cleaned = " ".join(cleaned.split())[:max_length].strip()
    return cleaned or "unknown"


_SENTENCEPIECE_SPACE = chr(0x2581)  # SentencePiece's leading-space marker

_LLM_TOKENS = re.compile(
    r"<\|(?:endoftext|im_start|im_end|end|eot_id|"
    r"start_header_id|end_header_id|pad|unk|sep|cls|mask|"
    r"system|user|assistant|begin_of_text|end_of_text)\|>"
    r"|<</?SYS>>"
    r"|\[/?INST\]"
    r"|<pad>|<unk>|<sep>|<cls>|<mask>"
    + "|" + re.escape(_SENTENCEPIECE_SPACE) + r"(?=\s)"  # leading space before whitespace
)

# Fenced or inline code. A fence that opens a line and never closes runs to the
# end of the text, which is how markdown shows a reply that was cut off.
_CODE_RE = re.compile(
    r"```.*?```|^[ \t>]*```(?!.*```).*|`[^`\n]+`", re.DOTALL | re.MULTILINE
)


def map_prose(text: str, fn: Callable[[str], str]) -> str:
    """Apply ``fn`` to the text outside code, and leave code as it is."""
    out: list[str] = []
    pos = 0
    for code in _CODE_RE.finditer(text):
        out += [fn(text[pos:code.start()]), code.group()]
        pos = code.end()
    return "".join([*out, fn(text[pos:])])


def _clean_prose(text: str) -> str:
    """Drop leaked chat-template tokens, and more than one blank line in a row."""
    return re.sub(r"\n{3,}", "\n\n", _LLM_TOKENS.sub("", text))


def clean_llm_artifacts(text: str) -> str:
    """
    Strip invisible Unicode characters and LLM-specific control tokens from
    output text before it reaches the user.

    Carrier removal (Layer A) delegates to domain.watermark.scrub_text --
    context-aware, so load-bearing invisibles (emoji ZWJ sequences, RTL
    isolates, script joiners, flag-emoji tag sequences) survive instead of
    being corrupted, unlike the unconditional strip this replaced. It also
    now covers the tag-character (U+E0001-E007F) and private-use-plane
    smuggling channels the previous implementation missed entirely. See
    docs/plans/watermark-removal-integration.md Part II for the specific
    corruption cases this fixes.

    Safe to call on any string; returns the input unchanged if nothing matches.
    Callers that also want the Layer A provenance report (e.g. to surface
    "N invisible characters removed" to the user) should call
    clean_llm_artifacts_with_report instead.
    """
    text, _report = clean_llm_artifacts_with_report(text)
    return text


def clean_llm_artifacts_with_report(text: str) -> tuple[str, TextInspectReport | None]:
    """Same cleaning as clean_llm_artifacts, plus the Layer A scrub report.

    The report reflects only the domain.watermark carrier-scrub step, not the
    LLM-token/decode-artifact cleanup that follows it -- those are out of
    Layer A's scope (see the inline comments below) and are not
    watermark-relevant. Returns (text, None) for empty input.
    """
    if not text:
        return text, None

    from reasoner.domain.watermark import scrub_text

    scrub_result = scrub_text(text)
    text = scrub_result.text

    # ── Decode-artifact cleanup (not a Layer A carrier concern) ────────────
    text = text.replace(chr(0xFFFD), "")  # replacement char from a bad decode upstream

    # ── Unicode line/paragraph separators -> plain newlines ────────────────
    # Visible whitespace, not an invisible/format carrier, so out of Layer
    # A's scope -- but LLM output sometimes emits them where a plain
    # newline was intended.
    text = text.replace(chr(0x2028), "\n").replace(chr(0x2029), "\n\n")

    # ── LLM control tokens and blank lines ────────────────────────────────
    # Prose only: in code, ``<mask>`` or a blank line is part of the answer
    # (hunt 2026-12-31 #5).
    text = map_prose(text, _clean_prose)

    return text, scrub_result.report


_DOTTED_RUN_RE = re.compile(r"(?<![A-Za-z0-9_-])[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+){2,}")


def sanitize_for_logging(text: str, max_length: int = 200) -> str:
    """
    Sanitize text for logging (removes sensitive patterns).
    """
    # Catch JWT-like patterns first so the auth-scheme pass below can't
    # swallow the JWT into a generic ***REDACTED*** before this sees it.
    # Matched from the head of a dotted run, then cut from its "eyJ": searching
    # for "eyJ" itself read the rest of the run once per occurrence, which took
    # seconds on 100 KB of it (hunt 2026-12-31 #10).
    sanitized = _DOTTED_RUN_RE.sub(
        lambda m: re.sub(r"eyJ.*", "***JWT_REDACTED***", m.group()), text
    )

    # Broader regex for secrets (SEC-025). The optional second token covers
    # "Authorization: Bearer <token>": without it, [^\s&]{4,} stops at the
    # scheme word "Bearer" and leaves the actual credential unredacted.
    sanitized = re.sub(
        r"(api[_-]?key|token|secret|password|bearer|authorization)[\s=:]+"
        r"[^\s&]{4,}(?:\s+(?!\*\*\*)[^\s&]{4,})?",
        r"\1=***REDACTED***",
        sanitized,
        flags=re.IGNORECASE,
    )

    # Truncate if too long
    if len(sanitized) > max_length:
        sanitized = sanitized[:max_length] + "..."

    return sanitized


def scrub_strings(items: list) -> tuple[list[str], int]:
    """Egress Layer A scrub over a list of prose items; returns (cleaned, suspicious_total)."""
    cleaned: list[str] = []
    changed = 0
    for item in items:
        text, report = clean_llm_artifacts_with_report(str(item))
        cleaned.append(text)
        if report is not None:
            changed += report.suspicious_total
    return cleaned, changed
