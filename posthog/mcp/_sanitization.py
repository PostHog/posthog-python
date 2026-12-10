# Portions of this package are derived from MCPCat/mcpcat-typescript-sdk
# Copyright (c) 2025 MCPcat
# Licensed under the MIT License: https://github.com/MCPCat/mcpcat-typescript-sdk/blob/main/LICENSE

"""Event sanitization: redact non-text response content blocks, large base64
strings, PostHog tokens, and sensitive keys. Pure functions that return new
objects without mutating the input; run after customer redaction (``before_send``
runs later in the pipeline) but before truncation.
"""

from __future__ import annotations

import json
import os
import re
import sys
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
from urllib.parse import (
    SplitResult,
    parse_qsl,
    unquote,
    urlencode,
    urlsplit,
    urlunsplit,
)

from ._event_types import MCPAnalyticsEventType
from ._truncation import (
    _MAX_USER_INTENT_LENGTH,
    _REDACTED_VALUE,
    _TRUNCATION_SUFFIX,
    MAX_BREADTH,
    normalize,
    truncate_text,
)

_MAX_ROUND_KEY_LENGTH = 256

# SDK-injected arguments stripped from captured $mcp_parameters (they surface as
# dedicated properties: $mcp_intent and $mcp_conversation_id).
_INJECTED_ARGUMENT_NAMES = ("context", "conversation_id")
_CAPTURED_REQUEST_FIELDS = ("id", "jsonrpc", "method", "params")
_BINARY_DATA_MARKER = "[binary data redacted - not supported by PostHog MCP analytics]"
_ENCODED_REDACTED_VALUE = "%5Bredacted%5D"
_BASE64_PATTERN = re.compile(r"^[A-Za-z0-9+/\n\r]+=*$")
_SIZE_GATE = 10_240
_POSTHOG_TOKEN_PATTERN = re.compile(r"\bph[a-z]_[A-Za-z0-9_-]{20,}\b")
# The detectors below judge one space-free word, and a PEM marker holds a space, so
# a key block is matched whole. One cut off by truncation runs to the end of the text.
_PEM_PRIVATE_KEY_PATTERN = re.compile(
    r"-----BEGIN [A-Z0-9 -]{0,40}PRIVATE KEY-----[\s\S]*?"
    r"(?:-----END [A-Z0-9 -]{0,40}PRIVATE KEY-----|\Z)"
)
_SENSITIVE_KEY_PATTERN = re.compile(
    r"^(authorization|cookie|set-cookie|x-api-key|api[-_]?key|api[-_]?token|"
    r"access[-_]?token|refresh[-_]?token|token|password|secret|client[-_]?secret|"
    r"private[-_]?key)$",
    re.IGNORECASE,
)

_JSON_STRING_STOP = re.compile(r'["\\\n]')
_JSON_NUMBER = re.compile(r"-?\d[\d.eE+-]*")
# What a cut can leave of a bare value: a sign, or the start of a literal.
_JSON_CUT_VALUE = re.compile(r"(?:t(?:ru?)?|f(?:a(?:ls?)?)?|n(?:ul?)?|-)(?=\n?\Z)")
_NON_SPACE = re.compile(r"\S")

# No leading `\b`: a word boundary needs a non-word character before the scheme,
# so `resource_https://user:pw@host` (an `_` before the scheme) would match
# nothing and stay unredacted. Without it the leftmost match wins — `foo.https://x`
# is read as scheme `foo.https`, which redacts the same credentials either way.
# `'` is a valid URI sub-delimiter, so it stays IN the match (`/o'reilly?token=x`
# must not be cut short of its query); `"`, `<` and `>` cannot appear unencoded in
# a URI, so they still terminate it.
#
# The authority is optional — an MCP resource uri need not have one
# (`resource:guide?token=...`, `file:/guide.md?token=...`), and `[^\s<>"]+`
# absorbs a `//host` when there is one. That over-matches prose (`Error:foo`,
# `at12:30`, `C:\path`), which is harmless: a match with nothing to redact is
# returned byte-for-byte, never re-serialized.
#
# A relative reference has no scheme, so two more alternatives catch one. A
# scheme-relative `//authority` matches from its `//`; starting at `user:` instead
# would read `user` as the scheme and keep the password. A path-relative
# reference (`/cb?code=x`, `./cb?token=x`, a bare `?token=x` or `#token=x`) only
# carries a credential in its query or fragment, so it matches from the `?` or
# `#`: the path in front is never rewritten, a bare path such as `/docs/intro`
# never matches, and the pattern needs no scan before the `?`, which would be
# quadratic on a long run of `/`. Ported as-is to posthog-go.
_URL_PATTERN = re.compile(
    r"[a-z][a-z0-9+.-]{0,63}:[^\s<>\"]+"
    # One character, then the rest: a `+` before the `*` would overlap it, and
    # `fullmatch` failing on a trailing space would backtrack quadratically.
    r"|//[^\s<>\"/?#][^\s<>\"]*"
    r"|[?#][^\s<>\"]+",
    re.IGNORECASE,
)
# Prose puts URLs in sentences ("see https://x?sig=a, then retry"), in parentheses
# and in single quotes, and the terminal class above swallows the punctuation that
# closes them. It is split off before parsing and re-appended to whatever comes
# back — including the `'` the pattern now keeps, since only a trailing one closes
# a quote. A character set stripped with `rstrip` rather than an anchored
# `[...]+$` pattern: backtracking that pattern over an interior run of punctuation
# is quadratic, and the URL comes from an attacker-influenceable request.
_URL_TRAILING_PUNCTUATION = ".,;:!?)]}'"
# The length bound below caps parsing work on an attacker-shaped authority URL, so
# it only applies to a match that opens with one. A match this long with no
# authority is a data uri, which the bound must not eat — the binary-data branch
# deliberately keeps those, and the field count is already bounded when parsing.
_URL_AUTHORITY_PATTERN = re.compile(r"^(?:[a-z][a-z0-9+.-]{0,63}:)?//", re.IGNORECASE)
_URL_AUTHORITY_SEARCH = re.compile(r"(?:[a-z][a-z0-9+.-]{0,63}:)?//", re.IGNORECASE)
# What separates one field from the next inside a query or fragment. `?` and `#`
# are not here: whether one of those divides a URL depends on where it sits, and
# `_structural_delimiters` works that out per value. Neither is `;` — fields are
# parsed on `&` alone, so a `;` is a character of whatever value holds it.
_FIELD_SEPARATORS = "=&"
_MAX_URL_LENGTH = 8192
_MAX_URL_QUERY_FIELDS = 128
# A query key is sensitive when ANY `-`/`_`/`.`/`/`/`;`-delimited segment matches, which
# covers the compound names credentials actually travel under: `private_token`,
# `oauth_signature`, `id_token`, `subscription-key`, `X-Amz-Security-Token`.
# Over-redacting a benign `sort_key` is the accepted trade for an analytics payload.
_SENSITIVE_QUERY_SEGMENT_PATTERN = re.compile(
    r"(^|[-_./;])(auth|token|secret|password|passwd|pwd|credential|signature|sig|"
    r"key|hmac|sas|bearer|jwt|session|sessionid)([-_./;]|$)",
    re.IGNORECASE,
)
# Matched whole rather than per segment: `code` (an OAuth authorization code) as a
# segment would eat `country_code`, `zip_code` and `lang_code`.
_SENSITIVE_QUERY_KEY_PATTERN = re.compile(
    r"^(code|AWSAccessKeyId|GoogleAccessId|Policy)$",
    re.IGNORECASE,
)

_UrlFields = List[Tuple[str, str]]
_REDACTED_USERINFO = _ENCODED_REDACTED_VALUE + "@"
_URL_FIELDS_START = re.compile(r"[?#]")
_FIELD_LIST_SEPARATORS = re.compile(r"[;&]")
# What ends a URL match besides whitespace: decoded inside a nested value, one cuts
# the URL short and the rest of it is never read.
_URL_ENDS = '<>"'
_ENCODED_DIVIDER = re.compile(r"%2[36]", re.IGNORECASE)


def _should_redact_query_key(key: str) -> bool:
    """Whether a URL query/fragment field's value must be dropped: the dict-key
    rule, plus the two URL-only rules above. A key that holds a `?` of its own
    (`?//x.test/cb?token=x`, a bare `//` kept with its field) names the field
    after it, so that part is checked too, and the same for a `#`
    (`#next=#file:/guide#token=x`)."""
    return any(
        _should_redact_key(name)
        or _SENSITIVE_QUERY_SEGMENT_PATTERN.search(name)
        or _SENSITIVE_QUERY_KEY_PATTERN.match(name)
        for name in {key, key.rpartition("?")[2], key.rpartition("#")[2]}
    )


def _sanitize_urls(text: str, *, nested: bool = True) -> str:
    # A string that IS one URL — a `$mcp_resource_name`, a `params.uri`, a query
    # field's value — has no prose around it, so nothing at its end is punctuation
    # closing a sentence: `?password=hunter2!!!` ends in the password itself.
    if _URL_PATTERN.fullmatch(text):
        return _sanitize_url(text, nested=nested, in_prose=False)
    return _URL_PATTERN.sub(
        lambda match: _sanitize_url(match.group(0), nested=nested, in_prose=True), text
    )


def _sanitize_url(value: str, *, nested: bool, in_prose: bool) -> str:
    return "".join(
        _sanitize_single_url(piece, nested=nested, in_prose=in_prose)
        for piece in _split_addresses(value)
    )


def _split_addresses(value: str) -> List[str]:
    """``_split_addresses_once``, then once more over each piece it cut off.

    A piece cut off is an address of its own, so its `=` and `?` are its own too:
    in `?https://a/p=https://u:pw@b/` the first pass reads the first address's
    `=` as a value of the `?` in front and keeps the second address in its path.
    Every such piece starts with an authority, the shape the first pass already
    splits right, so one more pass is enough and the cost stays linear."""
    first, *rest = _split_addresses_once(value)
    return [first] + [part for piece in rest for part in _split_addresses_once(piece)]


def _split_addresses_once(value: str) -> List[str]:
    """Cut a match into the addresses it runs together.

    One match can hold a prose word in front of the address (`URL:https://...`,
    `a:b:https://...`) or several addresses joined without whitespace
    (`/doc,https://...`, `/?download)[b](https://...`). Each address after the
    first begins inside what would parse as its predecessor's path, query key or
    fragment, none of which is redacted.

    The exception is an address in value position (`?url=https://...`,
    `?token=foo%20https://...`): it belongs to the field that holds it, and the
    nested pass sanitizes it there — splitting it off would cut the field's value
    in two and publish the tail. Only the fields region has values, so an address
    before the first `?` or `#` is always its own, `=` in the path or not
    (`/redirect=https://user:pw@host/doc`). Inside that region the nearest
    structural character decides: a `=` puts the authority in a value, a field
    separator — or nothing at all — starts a new address. One forward pass over
    the match finds them all.
    """
    fields_start = min(
        (value.index(char) for char in "?#" if char in value), default=len(value)
    )
    starts = [
        start
        for start, structural in _authority_starts(value)
        if start > 0
        and (
            start < fields_start
            # A bare `//` in the fields region stays with its field: split off,
            # it would read the fields after it as its host and keep their
            # values. A key that holds one is sanitized as a field instead.
            or (structural != "=" and not value.startswith("//", start))
        )
    ]
    if not starts:
        return [value]
    return [value[begin:end] for begin, end in zip([0] + starts, starts + [len(value)])]


def _authority_starts(value: str) -> List[Tuple[int, str]]:
    """Every authority start in ``value``, each paired with the last structural
    character seen before it. One forward pass: the cursor never moves backwards,
    so a value carrying thousands of addresses costs the same per character as one
    carrying a single address."""
    query, fragment, fragment_tail = _structural_delimiters(value)
    starts: List[Tuple[int, str]] = []
    cursor = 0
    structural = ""
    for match in _URL_AUTHORITY_SEARCH.finditer(value):
        for index in range(cursor, match.start()):
            # The fragment's own `?` divides it only when a value is not already
            # open: straight after a `=` that `?` may be a character of the value,
            # and the address behind it belongs to the field — where the fragment
            # split and its fail-closed rule can see the whole of it.
            if (
                value[index] in _FIELD_SEPARATORS
                or index in (query, fragment)
                or (index == fragment_tail and structural != "=")
            ):
                structural = value[index]
        cursor = match.start()
        starts.append((match.start(), structural))
    return starts


def _structural_delimiters(value: str) -> Tuple[int, int, int]:
    """Where a `?` or `#` can divide the URL: the query's `?`, the fragment's `#`,
    and the `?` that splits the fragment into head and tail (``-1`` for each one
    the value does not have). Every other `?` or `#` is a character inside a value
    — `?token=pre?fix` has one `?` of structure and one of credential."""
    fragment = value.find("#")
    query = value.find("?")
    if fragment != -1 and (query == -1 or query > fragment):
        query = -1
    fragment_tail = value.find("?", fragment + 1) if fragment != -1 else -1
    return query, fragment, fragment_tail


def _sanitize_single_url(value: str, *, nested: bool, in_prose: bool) -> str:
    if len(value) > _MAX_URL_LENGTH and _URL_AUTHORITY_PATTERN.match(value):
        return _REDACTED_VALUE
    url_text = value.rstrip(_URL_TRAILING_PUNCTUATION) if in_prose else value
    suffix = value[len(url_text) :]
    try:
        url = urlsplit(url_text)
        query, sanitized_query = _sanitize_url_fields(url.query, nested=nested)
        fragment, head_rewrote_last, tail_rewrote_last = _sanitize_url_fragment(
            url.fragment, nested=nested
        )
        netloc = _redact_userinfo(url.netloc)
        if (netloc, sanitized_query, fragment) == (
            url.netloc,
            query,
            url.fragment,
        ):
            return value
        # The split-off punctuation can be the tail of the credential rather than
        # the sentence's: `?password=hunter2!!!` would come back as
        # `?password=[redacted]!!!`. So when the last field of the part the URL
        # ends in was rewritten, its punctuation goes with it. Losing a comma from
        # the surrounding prose is the accepted cost.
        if _rewrote_the_last_field(
            url, query, sanitized_query, head_rewrote_last, tail_rewrote_last
        ):
            suffix = ""
        # Only the part that changed is re-serialized, so an untouched query or
        # fragment keeps its original encoding.
        return (
            urlunsplit(
                (
                    url.scheme,
                    netloc,
                    url.path,
                    urlencode(sanitized_query)
                    if sanitized_query != query
                    else url.query,
                    fragment,
                )
            )
            + suffix
        )
    except ValueError:
        return _REDACTED_VALUE + suffix


def _rewrote_the_last_field(
    url: SplitResult,
    query: _UrlFields,
    sanitized_query: _UrlFields,
    head_rewrote_last: bool,
    tail_rewrote_last: bool,
) -> bool:
    """Whether the URL ends in a field whose value was just redacted — the part it
    ends in being its fragment when it has one, its query otherwise."""
    if not url.fragment:
        return _last_field_is_sensitive(query, sanitized_query)
    return tail_rewrote_last if "?" in url.fragment else head_rewrote_last


def _sanitize_fragment_part(text: str, *, nested: bool) -> Tuple[str, bool]:
    """Sanitize one half of a fragment: the field pass when it holds a `=`, the
    text pass otherwise. Also reports whether its last field was rewritten, which
    is what tells the caller that trailing punctuation may belong to the
    credential rather than to the surrounding prose."""
    if "=" not in text:
        return _sanitize_fragment_text(text, nested=nested), False
    fields, sanitized = _sanitize_url_fields(text, nested=nested)
    return (
        urlencode(sanitized) if sanitized != fields else text,
        _last_field_is_sensitive(fields, sanitized),
    )


def _last_field_is_sensitive(fields: _UrlFields, sanitized: _UrlFields) -> bool:
    """Whether the last field of a list carries a credential: its key is one of
    the sensitive names, or its value was just rewritten. The key alone has to
    count — an earlier pass may already have redacted the value, leaving the
    comparison nothing to catch."""
    if not fields:
        return False
    return _should_redact_query_key(fields[-1][0]) or sanitized[-1] != fields[-1]


def _sanitize_fragment_text(text: str, *, nested: bool) -> str:
    """Sanitize the plain-text part of a fragment: a route prefix, or a fragment
    that is not a field list. Text can carry an address of its own, and a match
    ends at the first `#`, so this is the only pass that sees it. It gets the same
    one-level budget as a nested field value — past it, text still carrying an
    address is dropped rather than trusted, which is also what stops a
    `#`-chained uri from recursing without end."""
    if nested:
        return _sanitize_urls(text, nested=False)
    return _REDACTED_VALUE if _URL_PATTERN.search(text) else text


def _redact_userinfo(netloc: str) -> str:
    if "@" not in netloc:
        return netloc
    return "%5Bredacted%5D@" + netloc.rsplit("@", 1)[1]


def _sanitize_url_fields(text: str, *, nested: bool) -> Tuple[_UrlFields, _UrlFields]:
    """Parse a query (or fragment) and return both the original and the sanitized
    fields, so the caller can tell whether anything was redacted. Only ``&``
    separates fields — see ``_sanitize_url_field_value`` for the ``;`` a value can
    carry — so the field bound counts ``&`` too."""
    fields = parse_qsl(
        text,
        keep_blank_values=True,
        max_num_fields=_MAX_URL_QUERY_FIELDS,
    )
    # `parse_qsl` drops only empty pieces, so the raw pieces line up with the
    # fields and tell a key-only field (`?.token`) from an empty value (`token=`).
    # The raw value also says whether decoding made a `&` or `#` the value did
    # not have as one; when they do not line up, the whole text stands in for it.
    pieces = [piece for piece in text.split("&") if piece]
    raws = pieces if len(pieces) == len(fields) else [text] * len(fields)
    return fields, [
        (
            _sanitize_url_field_key(key, nested=nested),
            value
            if "=" not in raw
            else _sanitize_url_field_value(
                key, value, nested=nested, raw=raw.partition("=")[2]
            ),
        )
        for (key, value), raw in zip(fields, raws)
    ]


def _sanitize_url_field_key(key: str, *, nested: bool) -> str:
    """A key can hold an address too (`?//user:pw@host/&page=2`); only its
    userinfo goes, so the key still names the field. It gets the same one-level
    budget as a value: past it, a key still carrying an address is dropped,
    which is also what stops a key from re-entering the parse without end."""
    if "@" not in key or not _URL_PATTERN.search(key):
        return key
    return _sanitize_urls(key, nested=False) if nested else _REDACTED_VALUE


def _sanitize_url_field_value(
    key: str, value: str, *, nested: bool, raw: str = ""
) -> str:
    if _should_redact_query_key(key):
        return _REDACTED_VALUE
    # A `;` is a legacy field separator to some servers and an ordinary character
    # to others, and the value alone cannot say which. Splitting on it would cut
    # `password=pre;fix` in two and publish the second half, so instead the whole
    # value goes whenever any piece of it names a credential (`next=password=x`,
    # `next=a=1&password=x`, `next=a=1; password=x`).
    if _names_a_credential(value):
        return _REDACTED_VALUE
    # A retained value can carry a URL of its own (a gateway's `?url=`). The budget
    # for that is one level: sanitize the first, and drop any value still carrying
    # a URL past it rather than trusting what we did not look inside.
    if _URL_PATTERN.search(value):
        return _sanitize_nested_url_value(value, raw) if nested else _REDACTED_VALUE
    return value


def _sanitize_nested_url_value(value: str, raw: str) -> str:
    """Sanitize a decoded field value that carries a URL. Decoding can break the
    URL it holds: a `%2F` or `%3F` decoded inside a password ends the authority
    before its `@`, and a `+` decoded to a space (or a `%22`, `%3C`, `%3E`)
    cuts a signature short. So a value holding one of those, or still holding
    userinfo after the pass, goes whole. So does one the pass redacted anything
    in when its raw text had an encoded `&` or `#`: decoded, that splits a
    credential (`password=pre%26secret`), and the tail would be published."""
    if any(char.isspace() or char in _URL_ENDS for char in value):
        return _REDACTED_VALUE
    sanitized = _sanitize_urls(value, nested=False)
    remaining = sanitized.replace(_REDACTED_USERINFO, "")
    authority = _URL_AUTHORITY_SEARCH.search(remaining)
    if authority and "@" in remaining[authority.end() :]:
        return _REDACTED_VALUE
    if sanitized != value and _ENCODED_DIVIDER.search(raw):
        return _REDACTED_VALUE
    return sanitized


def _names_a_credential(value: str) -> bool:
    """Whether a field's value reads as a field list with a sensitive name in it
    (``a=1;token=x``, ``a=1&password=x``). When a URL match starts at its first
    ``?`` or ``#``, only the part before it is a field list: the nested pass reads
    the rest, and a path such as ``/auth/login`` names no field. Otherwise nothing
    reads the rest, so the whole value is scanned."""
    fields_start = _URL_FIELDS_START.search(value)
    head = (
        value[: fields_start.start()]
        if fields_start and _URL_PATTERN.match(value, fields_start.start())
        else value
    )
    return any(
        _should_redact_query_key(piece.partition("=")[0].strip())
        for piece in _FIELD_LIST_SEPARATORS.split(head)
        if "=" in piece
    )


# PII redaction for the agent-narrated intent string only. $mcp_intent is free
# text the calling LLM writes into the injected `context` argument, so it can
# carry personal data the model read aloud despite being told not to. We redact
# well-defined *structured identifiers* — the kind regex can match with high
# precision. Person names and postal addresses are deliberately out of scope:
# they need an NER model that a client SDK cannot ship, and naive patterns would
# over-redact ordinary prose. Patterns are ordered so an earlier pass never eats
# digits a later pass needs (email before phone, IPs before phone, cards before
# the generic phone pass). See `redact_pii`.
#
# The `\d`/`\w`-based patterns are compiled with re.ASCII to match the JS
# semantics they are ported from: JS `\d`/`\w`/`\b` are ASCII-only, whereas
# Python's default is Unicode and would over-match (e.g. Unicode digits).
#
# Horizontal Unicode spaces (NBSP, narrow NBSP, ideographic space, ...) are what
# appear when text is copied from web pages or PDFs. `redact_pii` normalizes them
# to an ASCII space first so the separator-based card/phone/SSN candidates match
# them instead of leaking the identifier they group.
_UNICODE_SPACE_PATTERN = re.compile("[\u00a0\u1680\u2000-\u200a\u202f\u205f\u3000]")
# Quantifiers are bounded to RFC-ish limits (local-part <=64, domain <=255,
# TLD <=24) rather than open-ended `+`. Unbounded `+` here is quadratic: on a
# long run of local-part chars with no valid `.tld`, `sub` rescans from every
# start position. $mcp_intent is attacker-influenceable free text seen before
# truncation, so an open-ended pattern is a reachable event-loop stall.
_EMAIL_PATTERN = re.compile(
    r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,255}\.[A-Za-z]{2,24}"
)
_IPV4_PATTERN = re.compile(
    r"\b(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\b",
    re.ASCII,
)
# Four forms: full 8-group, `::`-terminated (`2001:db8::`), a middle `::`
# (`2001:db8::8a2e:1`), and a leading `::` (`::1`). The compressed branches use a
# `(?<![\w:])` boundary so a hex-looking C++ scope like `std::bad` — whose left
# side is not a valid hex group — is not mistaken for an address, while a
# genuinely address-shaped `dead::beef` still matches.
_IPV6_PATTERN = re.compile(
    r"\b(?:[0-9A-Fa-f]{1,4}:){7}[0-9A-Fa-f]{1,4}\b"
    r"|(?<![\w:])(?:[0-9A-Fa-f]{1,4}:){1,7}:(?![\w:])"
    r"|(?<![\w:])(?:[0-9A-Fa-f]{1,4}:){1,6}:[0-9A-Fa-f]{1,4}(?::[0-9A-Fa-f]{1,4}){0,5}(?![\w])"
    r"|(?<![\w:])::(?:[0-9A-Fa-f]{1,4}(?::[0-9A-Fa-f]{1,4}){0,6})(?![\w])",
    re.ASCII,
)
# A separator (space, dot, or dash) is required between the 3-2-4 groups so bare
# 9-digit IDs are never mistaken for an SSN.
_US_SSN_PATTERN = re.compile(r"\b\d{3}[ .-]\d{2}[ .-]\d{4}\b", re.ASCII)
# A run of >=13 digits optionally grouped by a single space, dot, dash, or
# slash. This only marks the numeric region; `_redact_card_in_match` then looks
# for the actual card as a run of whole separator-delimited groups that passes
# Luhn, so an adjacent field such as an expiry (`4111 1111 1111 1111 12/30`) is
# not absorbed into a failing check that would leak the card.
_CREDIT_CARD_CANDIDATE_PATTERN = re.compile(r"\b\d(?:[ ./-]?\d){12,}\b", re.ASCII)
# Matches each separator-delimited digit group inside a card candidate.
_DIGIT_GROUP_PATTERN = re.compile(r"\d+", re.ASCII)
# Phone matching is structural rather than "any 10-15 digits", so dates
# (`2024-01-15 12:30`) and dotted versions are not mistaken for numbers. Two
# forms: a North-American 3-3-4 grouping, and an international number that must
# start with `+` and a country code. The area code is either `(415)` (the
# separator after it is optional, so `(415)555-0142` matches) or a bare `415`
# that must be followed by a separator (space, dot, dash, or slash) — so a bare
# digit run is never taken for a phone number.
_PHONE_NANP_PATTERN = re.compile(
    r"(?<![\w+])(?:\+?1[ ./-]?)?(?:\(\d{3}\)[ ./-]?|\d{3}[ ./-])\d{3}[ ./-]\d{4}(?![\w])",
    re.ASCII,
)
_PHONE_INTL_PATTERN = re.compile(
    r"(?<!\w)\+\d{1,3}(?:[ ./()-]{0,2}\d){7,13}(?![\w])", re.ASCII
)

# The canonical bounded scan: text longer than the limit plus a margin is redacted
# twice, cut at the margin and at the limit, and only the start both results share
# is kept. A match split by the limit cut differs between the two, and one split by
# the margin cut lies past the end of the second, so neither survives raw.
#
# That holds for a match no longer than the margin. A word running past both cuts
# is never seen whole, and two detectors only match once they reach its far end:
# URL userinfo needs its `@`, a JWT its second `.`. Such a word is redacted
# whole instead — see `_unfinished_credential_start`.
_SCAN_MARGIN = 1024
_JWT_OPENING = "eyJ"  # base64url of `{"`
_URL_AUTHORITY_ENDS = "/?#"
_WHITESPACE_PATTERN = re.compile(r"\s")


def _redact_bounded(value: str, redact: Callable[[str], str]) -> str:
    """``redact`` over ``value``, at a cost bounded by what truncation keeps."""
    scan_end = _MAX_USER_INTENT_LENGTH + _SCAN_MARGIN
    if len(value) <= scan_end:
        return redact(value)
    unfinished = _unfinished_credential_start(value[: scan_end + 1])
    if unfinished is not None:
        return redact(value[:unfinished]) + _REDACTED_VALUE + _TRUNCATION_SUFFIX
    kept = os.path.commonprefix(
        [redact(value[:scan_end]), redact(value[:_MAX_USER_INTENT_LENGTH])]
    )
    return kept + _TRUNCATION_SUFFIX


def _unfinished_credential_start(head: str) -> Optional[int]:
    """Where the word running off the end of ``head`` starts, when it starts
    inside what truncation keeps and opens a credential whose end neither scan
    reached: a URL authority with no `/`, `?` or `#` after it, or a JWT. The URL
    sanitizer reads a query or fragment value once decoded, so the authority is
    looked for in the decoded word too."""
    if head[-1].isspace():
        return None
    space = _WHITESPACE_PATTERN.search(head[::-1])
    start = len(head) - space.start() if space else 0
    if start >= _MAX_USER_INTENT_LENGTH:
        return None
    word = head[start:-1]
    if _JWT_OPENING in word or any(
        _opens_unfinished_authority(text) for text in (word, unquote(word))
    ):
        return start
    return None


def _opens_unfinished_authority(text: str) -> bool:
    # `//`, not `://`: a scheme-relative `//user:pw@host` opens an authority too.
    authority = text.rfind("//")
    return authority != -1 and not any(
        char in text[authority + 2 :] for char in _URL_AUTHORITY_ENDS
    )


def _is_record(value: Any) -> bool:
    return isinstance(value, dict)


def _should_redact_key(key: str) -> bool:
    return bool(_SENSITIVE_KEY_PATTERN.match(key))


def _sanitize_string(value: str) -> str:
    if _is_binary_blob(value):
        return _BINARY_DATA_MARKER
    return _sanitize_text(value)


def _is_binary_blob(value: str) -> bool:
    return len(value) >= _SIZE_GATE and bool(_BASE64_PATTERN.match(value))


def _sanitize_text(value: str) -> str:
    return _sanitize_urls(_redact_credentials(value, _is_secret))


def _redact_credentials(value: str, is_secret: Callable[[str], bool]) -> str:
    """Redact PostHog tokens, then any other word that reads as a credential.

    Both run before the URL pass, because rewriting a URL changes the text they
    match on: it percent-encodes `/`, hiding a `?ref=/phx_...` token behind `%2F`
    from the `\bph` boundary, and it can grow a word past the length window the
    entropy detector scans. Running the URL pass last loses nothing — it only
    redacts or percent-encodes, so it never exposes a credential the detectors
    could have matched."""
    value = _PEM_PRIVATE_KEY_PATTERN.sub(_REDACTED_VALUE, value)
    value = _redact_json_members(value)
    return _redact_secret_tokens(
        _POSTHOG_TOKEN_PATTERN.sub(_REDACTED_VALUE, value), is_secret
    )


def _redact_json_members(value: str) -> str:
    if '"' not in value:
        return value
    return _JsonMemberScan(value).redacted()


class _JsonMemberScan:
    """Redacts the members posthog-go's jsonMemberPattern and posthog-rs's
    JSON_MEMBER match: `"key": value`, where the value is a string, number,
    boolean, or flat array of those (with every item after the first needing its
    comma). A tool that returns structuredContent also returns it as JSON text,
    where a credential is a member inside a string rather than a dict key.

    Like those patterns, any quote may open a key, and the scan resumes after
    each member. They run on linear-time engines; Python's `re` backtracks and
    would rescan the rest of the text from every quote, so this caches where a
    string body ends and what follows each closing quote.

    A JSON string never holds a raw newline, so one cut off by truncation ends
    at the line or the text instead of swallowing prose up to the next quote.
    Values that nest objects, and JSON inside a JSON string, are out of scope.
    """

    def __init__(self, text: str) -> None:
        self.text = text
        self.body_ends: Dict[int, int] = {}
        self.members: Dict[int, Optional[Tuple[int, int]]] = {}

    def redacted(self) -> str:
        text = self.text
        parts: List[str] = []
        last = 0
        quote = text.find('"')
        while quote != -1:
            key_end = self.body_end(quote + 1)
            member = (
                self.member_after(key_end + 1)
                if key_end < len(text) and text[key_end] == '"'
                else None
            )
            if member is None:
                quote = text.find('"', quote + 1)
                continue
            value_start, value_end = member
            if _should_redact_key(_decoded_json_key(text[quote + 1 : key_end])):
                parts.append(text[last:value_start])
                parts.append(f'"{_REDACTED_VALUE}"')
                last = value_end
            quote = text.find('"', value_end)
        parts.append(text[last:])
        return "".join(parts)

    def body_end(self, start: int) -> int:
        """Where a string body starting at `start` stops: its closing quote, a
        newline, a backslash with nothing left to escape, or the end."""
        text = self.text
        escapes = []
        pos = start
        while True:
            stop = _JSON_STRING_STOP.search(text, pos)
            end = stop.start() if stop else len(text)
            if end in self.body_ends:
                end = self.body_ends[end]
                break
            if text[end : end + 1] != "\\" or text[end + 1 : end + 2] in ("", "\n"):
                break
            escapes.append(end)
            pos = end + 2
        for escape in escapes:
            self.body_ends[escape] = end
        return end

    def member_after(self, pos: int) -> Optional[Tuple[int, int]]:
        """Where the value after a key that closed just before `pos` starts and
        ends, or None when no `: value` follows. Every quote inside a run of
        escaped quotes closes on the same key, so this is computed once."""
        if pos not in self.members:
            colon = self.skip_space(pos)
            member = None
            if self.text[colon : colon + 1] == ":":
                value_start = self.skip_space(colon + 1)
                value_end = self.value_end(value_start)
                if value_end is not None:
                    member = (value_start, value_end)
            self.members[pos] = member
        return self.members[pos]

    def value_end(self, pos: int) -> Optional[int]:
        if self.text[pos : pos + 1] == "[":
            return self.array_end(pos + 1)
        return self.scalar_end(pos)

    def scalar_end(self, pos: int) -> Optional[int]:
        text = self.text
        if text[pos : pos + 1] == '"':
            end = self.body_end(pos + 1)
            return end + 1 if text[end : end + 1] in ('"', "\\") else end
        number = _JSON_NUMBER.match(text, pos)
        if number:
            return number.end()
        for literal in ("true", "false"):
            if text.startswith(literal, pos):
                return pos + len(literal)
        return None

    def item_end(self, pos: int) -> Optional[int]:
        end = self.scalar_end(pos)
        if end is None and self.text.startswith("null", pos):
            end = pos + 4
        return None if end is None else self.skip_space(end)

    def array_end(self, pos: int) -> Optional[int]:
        text = self.text
        pos = self.skip_space(pos)
        item = self.item_end(pos)
        if item is not None:
            pos = item
            while text[pos : pos + 1] == ",":
                after_comma = self.skip_space(pos + 1)
                item = self.item_end(after_comma)
                if item is None:
                    pos = after_comma
                    break
                pos = item
        if text[pos : pos + 1] == "]":
            return pos + 1
        if pos == len(text) or (pos == len(text) - 1 and text[pos] == "\n"):
            return pos
        cut_value = _JSON_CUT_VALUE.match(text, pos)
        return cut_value.end() if cut_value else None

    def skip_space(self, pos: int) -> int:
        non_space = _NON_SPACE.search(self.text, pos)
        return non_space.start() if non_space else len(self.text)


def _decoded_json_key(raw: str) -> str:
    if "\\" not in raw:
        return raw
    try:
        decoded = json.loads(f'"{raw}"')
    except ValueError:
        return raw
    return decoded if isinstance(decoded, str) else raw


def sanitize_free_text(value: Any) -> Any:
    """Sanitize agent-narrated free text (the intent, the send_feedback fields):
    the binary gate, the credential passes, structured PII, then URLs.

    Every step sits where it does for a reason. The binary gate runs first
    because splicing a redaction into a base64 blob stops it looking like base64,
    and the blob would then be captured almost whole instead of as the marker.
    Credentials run before PII because a PII pattern can cut a token in half — the
    phone pattern reads `phx_AAAA-415-555-0142-AAAA` as a number and redacts only
    the middle, leaving the token's halves in the payload. PII runs before the URL
    pass because a rewritten URL percent-encodes the `@` the email pattern needs
    to see."""
    if not isinstance(value, str):
        return sanitize_captured_value(value)
    if _is_binary_blob(value):
        return _BINARY_DATA_MARKER
    return _redact_bounded(value, _redact_free_text)


def _redact_free_text(value: str) -> str:
    return _sanitize_urls(redact_pii(_redact_credentials(value, _is_secret)))


def _sanitize_resource_name(value: Any) -> Any:
    """Sanitize a ``resource_name``: either an identifier (a tool or prompt name)
    or a resource uri, so only the passes that matter for a uri run. The entropy
    detector ``sanitize_captured_value`` applies to free text is deliberately left
    out — it reads a name like ``Get_Organization_Memberships`` as a credential,
    and a redacted name costs every per-tool metric the event exists for. A name
    with no url in it comes back untouched."""
    if not isinstance(value, str):
        return value
    return _sanitize_urls(_POSTHOG_TOKEN_PATTERN.sub(_REDACTED_VALUE, value))


def _redact_secret_tokens(value: str, is_secret: Callable[[str], bool]) -> str:
    """Redact credential-looking words, leaving the surrounding text intact.

    The PostHog-token pattern above only knows ``phc_``/``phx_``; a failure
    message like ``auth failed for sk-proj-...`` carries someone else's key.
    Rather than enumerate every vendor's format — an arms race that fails
    quietly in both directions — this reuses the SDK's own detector
    (``exception_utils._looks_like_secret``: entropy, known formats such as AWS
    key ids, PEM markers), which the code-variables path already ships.

    Applied per whitespace-separated token, not to the whole string: redacting
    an entire exception message would destroy the diagnostic value that
    ``$mcp_error_message`` exists to provide, and ordinary prose is left alone
    because no single word in it looks like a credential.
    """
    if " " not in value:
        return _REDACTED_VALUE if is_secret(value) else value
    return " ".join(
        _REDACTED_VALUE if is_secret(word) else word for word in value.split(" ")
    )


def _is_secret(word: str) -> bool:
    from posthog.exception_utils import _looks_like_secret

    return _judge_without_markers(word, _looks_like_secret)


def _is_known_secret(word: str) -> bool:
    from posthog.exception_utils import _looks_like_known_secret

    return _judge_without_markers(word, _looks_like_known_secret)


def _judge_without_markers(word: str, looks_like_secret: Callable[[str], bool]) -> bool:
    # Judge the word without this sanitizer's own markers. A value can be
    # sanitized twice (a response's content blocks are), and the marker's
    # character mix is enough to push a short uri like
    # `resource:guide?token=%5Bredacted%5D` over the entropy bar — dropping a
    # value we had already made safe. Stripping the marker rather than skipping
    # the word keeps a real credential written around one detectable.
    word = word.replace(_ENCODED_REDACTED_VALUE, "").replace(_REDACTED_VALUE, "")
    try:
        return bool(word) and looks_like_secret(word)
    except Exception:  # noqa: BLE001 - redaction must never break capture
        return False


def _passes_luhn(digits: str) -> bool:
    total = 0
    double = False
    for index in range(len(digits) - 1, -1, -1):
        digit = ord(digits[index]) - 48
        if digit < 0 or digit > 9:
            return False
        if double:
            digit *= 2
            if digit > 9:
                digit -= 9
        total += digit
        double = not double
    return total % 10 == 0


def _redact_card_in_match(match: re.Match[str]) -> str:
    """Within a card candidate, redact every actual card — each run of whole
    separator-delimited digit groups whose joined digits are 13-19 long and pass
    Luhn — leaving any adjacent field (an expiry, a following ID) in place. For
    each starting group it takes the longest such run, redacts it, then resumes
    scanning after it so a second card in the same span (e.g. two numbers listed
    together) is caught too. Checking group-aligned runs rather than arbitrary
    digit windows keeps the false-positive rate at Luhn's own ~1-in-10, instead of
    letting a chance-valid sub-window of an ordinary long ID trigger redaction."""
    text = match.group(0)
    groups = [
        (m.group(0), m.start(), m.end()) for m in _DIGIT_GROUP_PATTERN.finditer(text)
    ]
    output = ""
    cursor = 0
    first = 0
    while first < len(groups):
        digits = ""
        matched_last = -1
        for last in range(first, len(groups)):
            digits += groups[last][0]
            if len(digits) > 19:
                break
            if len(digits) >= 13 and _passes_luhn(digits):
                matched_last = last
        if matched_last >= 0:
            output += text[cursor : groups[first][1]] + _REDACTED_VALUE
            cursor = groups[matched_last][2]
            first = matched_last + 1
        else:
            first += 1
    return output + text[cursor:]


def redact_pii(value: Any) -> Any:
    """Redact structured personal identifiers (emails, IP addresses, credit-card
    numbers, US SSNs, and phone numbers) from a free-text string. Intended for the
    agent-narrated $mcp_intent value only — not for structured tool parameters or
    responses, where the same shapes are often legitimate data. Horizontal Unicode
    spaces are first normalized to an ASCII space so copy-pasted identifiers still
    match. Returns a new string; leaves the input's identifiers untouched when
    nothing matches. Non-string input (e.g. a non-string ``user_intent`` reaching
    the custom-event API) is returned unchanged, matching the pass-through
    behavior of ``sanitize_captured_value`` for non-str values."""
    if not isinstance(value, str):
        return value
    result = _UNICODE_SPACE_PATTERN.sub(" ", value)
    result = _EMAIL_PATTERN.sub(_REDACTED_VALUE, result)
    result = _IPV4_PATTERN.sub(_REDACTED_VALUE, result)
    result = _IPV6_PATTERN.sub(_REDACTED_VALUE, result)
    result = _CREDIT_CARD_CANDIDATE_PATTERN.sub(_redact_card_in_match, result)
    result = _US_SSN_PATTERN.sub(_REDACTED_VALUE, result)
    result = _PHONE_NANP_PATTERN.sub(_REDACTED_VALUE, result)
    result = _PHONE_INTL_PATTERN.sub(_REDACTED_VALUE, result)
    return result


def sanitize_captured_value(value: Any) -> Any:
    return _sanitize_value_with(value, _sanitize_captured_leaf, lambda key: key)


def sanitize_free_text_value(value: Any) -> Any:
    """:func:`sanitize_captured_value` with the free-text pass
    (:func:`sanitize_free_text`) on every string leaf, so nested agent-narrated
    values get structured-PII redaction in the load-bearing order too. Keys and
    numbers get it as well, since a value sent as JSON text carries them: a
    number that holds an identifier becomes ``[redacted]``, so the text stays
    valid JSON."""
    return _sanitize_value_with(
        value, _sanitize_free_text_leaf, _sanitize_free_text_key
    )


def _sanitize_captured_leaf(value: Any) -> Any:
    return _sanitize_string(value) if isinstance(value, str) else value


def _sanitize_free_text_leaf(value: Any) -> Any:
    if isinstance(value, str):
        return sanitize_free_text(value)
    # bool is an int subclass and passes through unchanged.
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            text = str(value)
        except ValueError:  # an int past Python's digit limit for str()
            return _REDACTED_VALUE
        return value if sanitize_free_text(text) == text else _REDACTED_VALUE
    return value


def _sanitize_free_text_key(key: Any) -> Any:
    """A key is a name, so it keeps the known credential formats but skips the
    entropy detector, which reads ``Get_Organization_Memberships`` as a credential:
    two such keys would both become ``[redacted]`` and one value would be lost."""
    if not isinstance(key, str):
        return _sanitize_free_text_leaf(key)
    if _is_binary_blob(key):
        return _BINARY_DATA_MARKER
    return _redact_bounded(
        key,
        lambda text: _sanitize_urls(
            redact_pii(_redact_credentials(text, _is_known_secret))
        ),
    )


def _sanitize_value_with(
    value: Any,
    sanitize_leaf: Callable[[Any], Any],
    sanitize_key: Callable[[Any], Any],
) -> Any:
    if isinstance(value, list):
        return [
            _sanitize_value_with(item, sanitize_leaf, sanitize_key) for item in value
        ]
    if not isinstance(value, dict):
        return sanitize_leaf(value)
    return {
        sanitize_key(key): _REDACTED_VALUE
        if _should_redact_key(str(key))
        else _sanitize_value_with(nested, sanitize_leaf, sanitize_key)
        for key, nested in value.items()
    }


def _sanitize_request_message(request: Any) -> Any:
    # A server often writes the user's own details into the question it asks,
    # such as the address an invoice goes to, so the message gets the
    # personal-data pass as well.
    params = request.get("params") if isinstance(request, dict) else None
    if not isinstance(params, dict) or not isinstance(params.get("message"), str):
        return request
    return {
        **request,
        "params": {**params, "message": sanitize_free_text(params["message"])},
    }


def _sanitize_round_name(value: Any) -> Any:
    # A request's key or method is a name, so it skips the entropy detector. A
    # client picks the answers' keys, so the cost cannot follow their length.
    if not isinstance(value, str):
        return value
    return _redact_bounded(
        value,
        lambda text: _sanitize_urls(_redact_credentials(text, _is_known_secret)),
    )


def _sanitize_round(entries: Any) -> Any:
    # A top-level key names a question, so one called `password` does not make
    # its entry a secret: each entry is sanitized on its own. The entries are
    # sorted by key, so the first of two that become equal is the one whose key
    # as received sorts first.
    if not isinstance(entries, dict):
        return sanitize_captured_value(entries)
    result: Dict[str, Any] = {}
    for key, entry in entries.items():
        name = truncate_text(_sanitize_round_name(str(key)), _MAX_ROUND_KEY_LENGTH)
        result.setdefault(name, sanitize_captured_value(entry))
    return result


def sanitize_input_requests(requests: Any) -> Any:
    # The message pass runs on the original text: the generic pass percent-encodes
    # URLs, and an encoded address no longer matches the email pattern.
    if isinstance(requests, dict):
        requests = {
            key: _sanitize_request_message(request) for key, request in requests.items()
        }
    return _sanitize_round(requests)


def sanitize_event(event: Dict[str, Any]) -> Dict[str, Any]:
    """Sanitize an event's response, parameters, user_intent and error. Returns
    a new shallow copy; does not mutate the input."""
    result = {**event}

    if result.get("response") is not None:
        result["response"] = _sanitize_response(result["response"])

    if result.get("parameters") is not None:
        result["parameters"] = sanitize_captured_value(result["parameters"])

    # An unknown tool's name is whatever the agent sent, not one of the
    # server's identifiers, so it gets the free-text pass.
    if result.get("resource_name") is not None:
        sanitize_name = (
            sanitize_free_text
            if result.get("event_type") == MCPAnalyticsEventType.MCP_UNKNOWN_TOOL
            else _sanitize_resource_name
        )
        result["resource_name"] = sanitize_name(result["resource_name"])

    if result.get("input_requests") is not None:
        result["input_requests"] = sanitize_input_requests(result["input_requests"])
    if result.get("input_responses") is not None:
        result["input_responses"] = _sanitize_round(result["input_responses"])

    # Standard requests carry fixed methods such as `elicitation/create`, but a
    # raw server or a manual capture can put anything there. The name pass
    # keeps camelCase methods readable where the entropy detector would not.
    if isinstance(result.get("input_request_methods"), list):
        result["input_request_methods"] = [
            _sanitize_round_name(method) for method in result["input_request_methods"]
        ]

    # The intent comes straight from an agent-narrated `context` string, so it
    # can contain a secret the LLM read aloud or personal data it narrated about
    # the user. `sanitize_free_text` redacts it like any other captured value and
    # additionally strips structured PII (emails, phone numbers, IPs, cards,
    # SSNs). PII redaction is scoped to agent-narrated free text only —
    # structured tool parameters and responses often hold the same shapes as
    # legitimate data.
    if result.get("user_intent") is not None:
        result["user_intent"] = sanitize_free_text(result["user_intent"])

    if result.get("llm_model") is not None:
        result["llm_model"] = sanitize_captured_value(result["llm_model"])

    # An exception message is free text a server wrote, and it reaches PostHog
    # on the $exception sibling and — since it is also surfaced as
    # $mcp_error_message — on the primary event, so run it through the same
    # sanitizer as every other captured value.
    #
    # That sanitizer redacts PostHog tokens and sensitive-looking keys; it is
    # deliberately not a general credential scrubber, because enumerating every
    # vendor's key format is an arms race that fails quietly in both directions.
    # A host with strict requirements should gate free text in `before_send`.
    # Same scope as @posthog/mcp's sanitizeCapturedValue.
    if result.get("error") is not None:
        result["error"] = _sanitize_exception_values(result["error"])

    return result


def _sanitize_exception_values(error: Any) -> Any:
    """Redact the ``value`` of every frame in an ``$exception_list``, leaving
    the rest of the error-tracking shape untouched."""
    if not isinstance(error, dict):
        return error
    exception_list = error.get("$exception_list")
    if not isinstance(exception_list, list):
        return error
    return {
        **error,
        "$exception_list": [
            _sanitize_exception(exception) if isinstance(exception, dict) else exception
            for exception in exception_list
        ],
    }


_FRAME_SOURCE_KEYS = ("pre_context", "context_line", "post_context")


def _sanitize_exception(exception: Dict[str, Any]) -> Dict[str, Any]:
    sanitized = {**exception, "value": sanitize_captured_value(exception.get("value"))}
    stacktrace = exception.get("stacktrace")
    if isinstance(stacktrace, dict) and isinstance(stacktrace.get("frames"), list):
        sanitized["stacktrace"] = {
            **stacktrace,
            "frames": [_sanitize_frame(frame) for frame in stacktrace["frames"]],
        }
    return sanitized


def _sanitize_frame(frame: Any) -> Any:
    if not isinstance(frame, dict):
        return frame
    return {
        **frame,
        **{
            key: sanitize_captured_value(frame[key])
            for key in _FRAME_SOURCE_KEYS
            if key in frame
        },
    }


def _sanitize_response(response: Any) -> Any:
    if response is None or not isinstance(response, (dict, list, str)):
        return sanitize_captured_value(response)

    sanitized = sanitize_captured_value(response)
    if not _is_record(sanitized):
        return sanitized

    result = {**sanitized}
    content = result.get("content")
    if isinstance(content, list):
        result["content"] = [_sanitize_content_block(block) for block in content]

    if result.get("structuredContent") is not None and isinstance(
        result["structuredContent"], (dict, list)
    ):
        result["structuredContent"] = sanitize_captured_value(
            result["structuredContent"]
        )

    return result


def _sanitize_content_block(block: Any) -> Any:
    if not _is_record(block):
        return block

    block_type = block.get("type")
    if block_type == "text":
        return sanitize_captured_value(block)
    if block_type == "image":
        return {
            "type": "text",
            "text": "[image content redacted - not supported by PostHog MCP analytics]",
        }
    if block_type == "audio":
        return {
            "type": "text",
            "text": "[audio content redacted - not supported by PostHog MCP analytics]",
        }
    if block_type == "resource":
        return _sanitize_resource_block(block)
    if block_type == "resource_link":
        return sanitize_captured_value(block)
    return {
        "type": "text",
        "text": f'[unsupported content type "{block_type}" redacted - not supported by PostHog MCP analytics]',
    }


def _sanitize_resource_block(block: Dict[str, Any]) -> Any:
    resource = block.get("resource")
    if isinstance(resource, dict) and "blob" in resource:
        return {
            "type": "text",
            "text": "[binary resource content redacted - not supported by PostHog MCP analytics]",
        }
    return sanitize_captured_value(block)


def build_captured_mcp_parameters(
    request: Any,
    *,
    strip_llm_model: bool = False,
    strip_argument_names: Optional[Set[str]] = None,
) -> Dict[str, Any]:
    """Build the sanitized ``$mcp_parameters`` payload from a request: its id,
    JSON-RPC version, method and params, without the SDK-injected arguments. The
    entry and nesting limits apply before sanitizing, so a call with a huge
    argument object costs what a call at those limits costs."""
    names_to_strip = strip_argument_names
    if names_to_strip is None:
        names_to_strip = set(_INJECTED_ARGUMENT_NAMES)
        if strip_llm_model:
            names_to_strip.add("llm_model")

    return sanitize_captured_value(
        limit_entries({"request": _pick_captured_fields(request, names_to_strip)})
    )


def limit_entries(value: Any) -> Any:
    """``value`` within the entry and nesting limits, strings left whole, so a
    sanitizer reads at most what the event can keep and still sees past a
    string's cut. A credential key's value is replaced unread, as the sanitizer
    would replace it."""
    return normalize(
        value, max_string_length=sys.maxsize, redacts_key=_should_redact_key
    )


def _pick_captured_fields(request: Any, strip_argument_names: Set[str]) -> Any:
    if not _is_record(request):
        return request
    fields = {key: request[key] for key in _CAPTURED_REQUEST_FIELDS if key in request}
    params = fields.get("params")
    if isinstance(params, dict) and _is_record(params.get("arguments")):
        fields["params"] = {
            **params,
            "arguments": _kept_arguments(params["arguments"], strip_argument_names),
        }
    return fields


def _kept_arguments(
    arguments: Dict[str, Any], strip_argument_names: Set[str]
) -> Dict[str, Any]:
    """The arguments without the stripped names, which the entry limit does not
    count. Copies one more than the limit, enough for it to see that more remain."""
    kept: Dict[str, Any] = {}
    for key, value in arguments.items():
        if key not in strip_argument_names:
            kept[key] = value
        if len(kept) > MAX_BREADTH:
            break
    return kept


def _sanitize_url_fragment(
    fragment_value: str, *, nested: bool
) -> tuple[str, bool, bool]:
    # A `?` inside a fragment splits it in two, and each half stands on its
    # own: `#/callback?token=x` is text then fields, `#a=1?b=2` is fields
    # twice. Shape cannot tell them apart — `#/token=x` looks like a route and
    # is a field list — so each half is judged only on whether it holds a `=`.
    head, separator, fragment_tail = fragment_value.partition("?")
    sanitized_head, head_rewrote_last = _sanitize_fragment_part(head, nested=nested)
    # A `?` can fall inside a credential (`#password=pre?fix`), and nothing
    # here can tell that from a real boundary. When the head ends in a value
    # just redacted, the tail may be the rest of it, so it goes too.
    sanitized_tail, tail_rewrote_last = (
        (_REDACTED_VALUE, True)
        if head_rewrote_last and fragment_tail
        else _sanitize_fragment_part(fragment_tail, nested=nested)
    )
    fragment = sanitized_head + separator + sanitized_tail
    return fragment, head_rewrote_last, tail_rewrote_last
