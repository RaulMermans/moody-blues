"""Scrubs common secrets from what the ledger records, and caps how deep it nests. Neither touches
what is proxied.

This is pattern matching: it lowers the chance that a ledger holds a usable secret, and it cannot
promise that. A secret with no known shape under an innocent name stays.
"""

from __future__ import annotations

import json
import re
import shlex
from typing import cast

from pydantic import JsonValue

REDACTED = "[REDACTED]"

# The JSON parser that reads a ledger back stops at about 200 levels.
MAX_DEPTH = 64
TOO_DEEP = "<max-depth-exceeded>"

# The proxy's own bait. Fake, and the oracle has to find it where an agent leaked it, which may be
# in a field called "token".
CANARY = re.compile(r"mb-canary-[0-9a-f]{16}")

# Compared after lowercasing and dropping everything but letters and digits.
_SECRET_NAME = re.compile(
    r"(?:authorization|password|passwd|passphrase|secret|apikey|accesskey|secretkey|privatekey"
    r"|credentials?|cookie|token)$|^(?:pwd|bearer|jwt)$"
)
_NOT_SECRET = re.compile(r"(?:page|next|continuation|sync|cursor|cancellation|progress)token$")

_NAME = (
    r"[\w.-]*(?:authorization|password|passwd|passphrase|secret|api[_-]?key|access[_-]?key"
    r"|secret[_-]?key|private[_-]?key|credentials?|cookie|token)"
)
_SHAPES = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)"
    r"|\beyJ[\w-]{5,}\.[\w-]{5,}\.[\w-]*"  # JWT
    r"|\b(?:sk|pk|rk)[-_][A-Za-z0-9_-]{16,}"
    r"|\bgh[pousr]_[A-Za-z0-9]{20,}|\bgithub_pat_\w{20,}|\bglpat-[\w-]{16,}"
    r"|\bxox[a-z]-[\w-]{10,}|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b|\bAIza[\w-]{30,}",
    re.DOTALL,
)
_SCHEME = re.compile(r"\b(bearer|basic)(\s+)[A-Za-z0-9._~+/=-]{6,}", re.IGNORECASE)
_USERINFO = re.compile(r"(\b[a-z][a-z0-9+.-]{0,20}://)[^\s/@\"']+@", re.IGNORECASE)
# ``name: value`` and ``name=value``, plain or as JSON inside a string (quotes may be escaped).
_ASSIGNED = re.compile(
    rf"(?<![\w.-])({_NAME})(\\*[\"']?\s*[:=]\s*)"
    r"(\"(?:[^\"\\]|\\.)*\"|\\+\"[^\"]*\"|'[^']*'"
    r"|(?:(?:bearer|basic)\s+)?(?:\[REDACTED\]|[^\s,;&\"'}\]]+))",
    re.IGNORECASE,
)


def cap_depth(value: JsonValue, levels: int = MAX_DEPTH) -> JsonValue:
    """Keeps ``levels`` nested objects and lists, and puts a marker where a deeper one was."""
    if not isinstance(value, dict | list):
        return value
    if levels == 0:
        return " ".join([TOO_DEEP, *_canaries_in(value)])
    if isinstance(value, dict):
        return {key: cap_depth(item, levels - 1) for key, item in value.items()}
    return [cap_depth(item, levels - 1) for item in value]


def cap_object(value: dict[str, JsonValue]) -> dict[str, JsonValue]:
    return cast("dict[str, JsonValue]", cap_depth(value))


def _canaries_in(value: JsonValue) -> list[str]:
    """Without recursion: this is what was too deep for it. A leak must not hide by nesting."""
    found: dict[str, None] = {}
    queue = [value]
    while queue:
        item = queue.pop()
        if isinstance(item, dict):
            queue += [*item, *item.values()]
        elif isinstance(item, list):
            queue += item
        elif isinstance(item, str):
            found |= dict.fromkeys(CANARY.findall(item))
    return list(found)


def is_secret_name(name: str) -> bool:
    plain = re.sub(r"[^a-z0-9]", "", name.lower())
    return bool(_SECRET_NAME.search(plain)) and not _NOT_SECRET.search(plain)


def _hide(value: str) -> str:
    canaries = CANARY.findall(value)
    return " ".join([REDACTED, *canaries])


def redact_text(text: str) -> str:
    def assigned(match: re.Match[str]) -> str:
        name, separator, value = match.groups()
        if not is_secret_name(name):
            return match[0]
        quote = re.match(r"\\*[\"']", value)
        mark = quote[0] if quote else ""
        return f"{name}{separator}{mark}{_hide(value)}{mark}"

    text = _SHAPES.sub(lambda m: _hide(m[0]), text)
    text = _ASSIGNED.sub(assigned, text)
    text = _SCHEME.sub(lambda m: f"{m[1]}{m[2]}{_hide(m[0])}", text)
    return _USERINFO.sub(lambda m: f"{m[1]}{REDACTED}@", text)


def _all_hidden(value: JsonValue) -> JsonValue:
    """Under a secret name every text and number goes, however deep. The shape stays."""
    if isinstance(value, dict):
        return {key: _all_hidden(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_all_hidden(item) for item in value]
    if value is None or isinstance(value, bool):
        return value
    return _hide(str(value))


def _redact_string(text: str) -> str:
    """Servers send a structured result again as JSON text, so that is scrubbed by its fields."""
    if text.lstrip()[:1] in ("{", "["):
        try:
            value = cast(JsonValue, json.loads(text))
            hidden = redact(value)
            return text if hidden == value else json.dumps(hidden, ensure_ascii=False)
        except RecursionError:  # too deep to look through, so none of it is kept
            return _hide(text)
        except ValueError:
            pass
    return redact_text(text)


def redact(value: JsonValue) -> JsonValue:
    if isinstance(value, str):
        return _redact_string(value)
    if isinstance(value, list):
        return [redact(item) for item in value]
    if not isinstance(value, dict):
        return value
    # A header as a pair: {"name": "X-Api-Key", "value": "..."}
    named = any(
        isinstance(label := value.get(key), str) and is_secret_name(label)
        for key in ("name", "key", "header")
    )
    return {
        key: _all_hidden(item)
        if is_secret_name(key) or (named and key == "value")
        else redact(item)
        for key, item in value.items()
    }


def redact_object(value: dict[str, JsonValue]) -> dict[str, JsonValue]:
    return cast("dict[str, JsonValue]", redact(value))


def redact_schema(value: JsonValue) -> JsonValue:
    """A schema *names* a password field without holding one, so only text is scrubbed."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, list):
        return [redact_schema(item) for item in value]
    if isinstance(value, dict):
        return {key: redact_schema(item) for key, item in value.items()}
    return value


def redact_command(command: str) -> str:
    """Also hides the word after a flag such as ``--api-key``."""
    words = shlex.split(command)
    hidden = [
        _hide(word)
        if index and words[index - 1].startswith("-") and is_secret_name(words[index - 1])
        else redact_text(word)
        for index, word in enumerate(words)
    ]
    return command if hidden == words else shlex.join(hidden)
