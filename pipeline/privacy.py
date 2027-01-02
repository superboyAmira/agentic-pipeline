"""Redact text and JSON-compatible structures before durable storage."""

import json
import re

REDACTED = "[REDACTED]"
_SECRET = re.compile(
    r"pass(?:word|wd|phrase)|secret|token|api[-_ ]?key|private[-_ ]?key|"
    r"access[-_ ]?key|authorization|cookie|credential|client[-_ ]?key",
    re.I,
)
_TRANSCRIPT = re.compile(r"transcript|chat[-_ ]?(?:history|log)|^(?:messages|conversation)$", re.I)
_CHAT_TEXT = re.compile(
    r"""(?im)^[+\- ]?[ \t]*(?:transcript|chat[-_ ]?(?:history|log)|user|assistant)\s*:"""
    r"""|["'](?:transcript|messages|conversation|chat_history)["']\s*:"""
    r"""|["']role["']\s*:\s*["'](?:user|assistant|system|developer|tool)["']"""
)
_METRICS = {
    "input_tokens", "output_tokens", "total_tokens", "cached_tokens", "max_tokens",
    "inputTokens", "outputTokens", "cachedInputTokens", "uncachedInputTokens", "totalTokens",
    "max_input_tokens", "max_output_tokens", "max_uncached_input_tokens", "max_uncached_tokens",
    "max_total_tokens", "uncached_input_tokens",
}
_PRIVATE = re.compile(
    r"-----BEGIN [^-\n]*PRIVATE KEY-----.*?(?:-----END [^-\n]*PRIVATE KEY-----|\Z)", re.S
)
_HEADER = re.compile(r"(?im)\b(authorization|(?:set-)?cookie)\s*:\s*[^\r\n]+")
_SOURCE_KEY = re.compile(
    r"""(?im)^[+ -]?[ \t]*(?:-[ \t]+)?["']?[\w.-]*(?:""" + _SECRET.pattern + r""")[\w.-]*["']?[ \t]*:"""
)
_ASSIGNMENT_KEY = (r"""(?<![\w.-])[\w.-]*(?:""" + _SECRET.pattern +
                   r""")[\w.-]*["']?[ \t]*[:=][ \t]*""")
_ASSIGNMENT = re.compile(
    r"(?ix)(" + _ASSIGNMENT_KEY + r""")("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,;&}]+)"""
)
# A leading delimiter alone is not evidence of a computed value. Check for
# literals before line masking can separate them from the assignment.
_WRAPPED_LITERAL = re.compile(
    _ASSIGNMENT_KEY + r"""
    (?:
        [rubf]{0,2} (?: "{3} | '{3} )
      | `[^`\n]*\n
      | (?: [(\[{\\] | \r?\n )
        (?: [\s(\[{\\] | \#[^\n]* | //[^\n]* )*+
        [rubf]{0,2} ["'`]
    )""", re.I | re.X,
)
_CODE_RHS = re.compile(
    r"""^(?:[\[\]{}()*&]|"""
    r"""[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*\s*\(|"""
    r"""(?:[\w.:-]*<[^>\s]+>|[\w.:-]*%[a-z])[\]`"')]*$|"""
    r"""`[^`]*(?:\\b|\(\?[:imsU-])[^`]*`?$|"""
    r"""(?:true|false|nil|null|none|undefined)(?:$|[)\],;]))""",
    re.I,
)
_TOKEN = re.compile(
    r"(?i)\b(?:bearer\s+[a-z0-9._~+/=-]+|(?:sk-|gh[pousr]_|github_pat_|xox[baprs]-|"
    r"AKIA|ASIA|AIza)[a-z0-9_-]{8,}|eyJ[\w-]+\.[\w-]+\.[\w-]+)"
)
_URL = re.compile(r"(://)[^/\s@]+@")


def _is_code_rhs(rhs: str) -> bool:
    if not rhs or rhs[0] in ("'", '"'):
        return False
    return bool(_CODE_RHS.search(rhs))


def _sub_assignment(match: re.Match) -> str:
    prefix, rhs = match.group(1), match.group(2)
    if _is_code_rhs(rhs):
        return match.group(0)
    return prefix + REDACTED


def _has_secret_assignment(line: str) -> bool:
    return any(not _is_code_rhs(m.group(2)) for m in _ASSIGNMENT.finditer(line))


def _wrapped_literal(text: str) -> bool:
    if not _SECRET.search(text):
        return False
    if _WRAPPED_LITERAL.search(text):
        return True
    if not text.startswith("diff --git "):
        return False
    # A deleted expression can separate an unchanged key from the new literal.
    lines = text.splitlines(keepends=True)
    return any(_WRAPPED_LITERAL.search("".join(line[1:] for line in lines if line.startswith((" ", side))))
               for side in ("-", "+"))


def unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def redact(value):
    """Return a sanitized copy. Drop transcript fields, including nested ones."""
    if isinstance(value, dict):
        if "role" in value and "content" in value:
            return REDACTED
        result = {}
        for key, item in value.items():
            key = str(key)
            if _TRANSCRIPT.search(key):
                continue
            metric = key in _METRICS and (item is None or (type(item) is int and item >= 0))
            result[redact(key)] = REDACTED if _SECRET.search(key) and not metric else redact(item)
        return result
    if isinstance(value, (list, tuple)):
        return [redact(item) for item in value]
    if isinstance(value, str):
        if value.lstrip().startswith(("{", "[")):
            try:
                decoded = json.loads(value)
            except ValueError:
                pass
            else:
                cleaned = redact(decoded)
                return value if cleaned == decoded else json.dumps(cleaned, ensure_ascii=False)
        if _CHAT_TEXT.search(value) or _wrapped_literal(value):
            return REDACTED
        text = _PRIVATE.sub(REDACTED, value)
        text = _HEADER.sub(r"\1: " + REDACTED, text)
        text = _TOKEN.sub(REDACTED, text)
        text = _URL.sub(r"\1" + REDACTED + "@", text)
        text = _ASSIGNMENT.sub(_sub_assignment, text)
        # The index builder checks each Git patch separately and omits every
        # layer of the path on this sentinel. Never retain scalar continuations.
        if value.startswith("diff --git ") and (REDACTED in text or _SOURCE_KEY.search(value)):
            return REDACTED
        return text
    return value


def sensitive_source(text: str) -> bool:
    """Check the complete source before selecting lines or compacting a diff."""
    return bool(REDACTED in text or _SOURCE_KEY.search(text) or redact_output(text) != text)


def safe_json(value) -> str:
    """Encode sanitized metadata as deterministic JSON."""
    return json.dumps(redact(value), sort_keys=True, ensure_ascii=False, allow_nan=False)


def redact_output(text: str) -> str:
    """Mask complete log lines, including assignment values containing spaces."""
    if _wrapped_literal(text):
        return REDACTED
    return redact("".join(
        REDACTED + ("\n" if line.endswith("\n") else "")
        if _HEADER.search(line) or _has_secret_assignment(line) else line
        for line in text.splitlines(keepends=True)
    ))


def sensitive_name(name: str) -> bool:
    """Reject likely secret or transcript files, including hidden directories."""
    return bool(_TRANSCRIPT.search(name) or re.search(
        r"(?i)(?:^\.env(?:\.|$)|^\.(?:ssh|aws|gnupg|npmrc|netrc|pypirc|git)$|"
        r"^id_(?:rsa|ed25519|ecdsa)|secret|credential|password|token|client[-_ ]?key|"
        r"\.(?:pem|key|p12|pfx|jks|keystore)$|^(?:messages|conversation)\.)",
        name,
    ) or redact(name) != name)
