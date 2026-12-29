from __future__ import annotations

__lazy_modules__ = ["urllib.parse"]

import re
from typing import TYPE_CHECKING, Final
from urllib.parse import unquote_plus

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

_URL_START: Final[re.Pattern[str]] = re.compile(
    r"""
    (?<![a-zA-Z0-9+.-])         # scan each run of scheme characters once
    -?[a-zA-Z][a-zA-Z0-9+.-]*://  # scheme and authority delimiter
    """,
    re.VERBOSE,
)
_URL_CREDENTIALS: Final[re.Pattern[str]] = re.compile(r"^([^/?#\r\n]*)@")
_MALFORMED_URL_CREDENTIALS: Final[re.Pattern[str]] = re.compile(
    r"""
    ^ [^:/?#@\s\[\]<>"']+ :           # user and password separator
    (?![0-9]*(?:[/?#\s<>"'),\]]|$)) # preserve numeric and empty ports
    [^/?#@\r\n<>"']* [/?#]          # a preceding at sign already ends the authority's userinfo
    [^\r\n<>"']* @                 # the rest of the password may contain another delimiter
    (?=                              # require a hostname or bracketed IP address after the userinfo
        (?:\[[^\]\s/]+\]|\w[\w.-]*)
        (?::[0-9]+)?
        (?:[/?#\s<>"'),\]]|$)
    )
    """,
    re.VERBOSE,
)
_URL_WORD: Final[re.Pattern[str]] = re.compile(r"[^\s<>]+")
_QUERY_BOUNDARIES: Final[re.Pattern[str]] = re.compile(r"([;?])")
_SECRET_QUERY_KEYS: Final[frozenset[str]] = frozenset({
    "access_token",
    "api_key",
    "apikey",
    "auth_token",
    "client_secret",
    "id_token",
    "key",
    "oauth_token",
    "password",
    "private_token",
    "refresh_token",
    "sig",
    "signature",
    "token",
    "x_amz_security_token",
    "x_amz_signature",
    "x_goog_signature",
})


def has_url_credentials(text: str) -> bool:
    """Return whether masking authentication data would change an argument.

    Bare usernames in SSH URLs (such as ``git+ssh://git@github.com/...``) are
    login names rather than secrets, so they are allowed here while still being
    masked by :func:`redact_url_credentials`.

    :param text: the argument to inspect.
    :returns: whether the argument contains embedded URL credentials.
    """
    if "://" not in text:
        return False
    # A literal password consisting of the masking characters is still a credential.
    candidate: Final[str] = text.replace("****", "xxxx")
    redacted: Final[str] = redact_url_credentials(candidate)
    if redacted == candidate:
        return False
    if _only_has_ssh_username(candidate):
        return False
    return True


def _only_has_ssh_username(text: str) -> bool:
    """Return whether every redacted credential in ``text`` is a bare SSH username."""
    found_ssh_user = False
    for match in _URL_START.finditer(text):
        scheme: Final[str] = match[0].lstrip("-").removesuffix("://").lower()
        rest: Final[str] = text[match.end() :]
        # Stop at the next URL start if multiple URLs are embedded in one argument.
        next_match = _URL_START.search(rest)
        segment: Final[str] = rest[: next_match.start()] if next_match is not None else rest
        seg_redacted = _redact_userinfo(segment)
        word_redacted = _URL_WORD.sub(_redact_query_urls, seg_redacted)
        if word_redacted == segment:
            continue
        if scheme != "ssh" and not scheme.endswith("+ssh"):
            return False
        # Require that query/fragment redaction made no changes and userinfo has no colon (password).
        if _URL_WORD.sub(_redact_query_urls, f"{match[0]}{segment}") != f"{match[0]}{segment}":
            return False
        userinfo_match = _URL_CREDENTIALS.match(segment)
        if userinfo_match is None or ":" in userinfo_match[1] or "@" in userinfo_match[1]:
            return False
        found_ssh_user = True
    return found_ssh_user


def redact_url_credentials(text: str) -> str:
    """Mask the credentials in the URLs of a text.

    :param text: the text that may hold URLs.
    :returns: the text with URL credentials and sensitive query and fragment values masked.
    """
    fragments: Final[list[str]] = []
    start = 0
    for match in _URL_START.finditer(text):
        prefix: Final[str] = text[start : match.start()]
        fragments.extend((_redact_userinfo(prefix) if start else prefix, match[0]))
        start = match.end()
    if not start:
        return text
    fragments.append(_redact_userinfo(text[start:]))
    return _URL_WORD.sub(_redact_query_urls, "".join(fragments))


def _redact_userinfo(text: str) -> str:
    if (malformed := _MALFORMED_URL_CREDENTIALS.match(text)) is not None:
        return f"****:****@{text[malformed.end() :]}"
    # index and package URLs can carry credentials, which must not reach the log file or the verbose output. A bare user
    # such as git@ may be a token, and so may the user before an empty or placeholder password (TOKEN:@), so with a
    # colon both parts are masked.
    #
    # The authority ends at the first /, ? or #, and its userinfo runs to the last @ before that. A password may hold a
    # space, so callers mask each argument before joining a command line; a line break still ends it, as installer
    # output holds a URL per line. Across a space the match can start at a bare token and end at a later word's @, so a
    # user part holding an @ is masked as a bare user.
    return _URL_CREDENTIALS.sub(
        lambda match: "****:****@" if (userinfo := match[1].partition(":"))[1] and "@" not in userinfo[0] else "****@",
        text,
    )


def _redact_query_urls(match: re.Match[str]) -> str:
    word: Final[str] = match[0]
    if "?" not in word and "#" not in word:
        return word
    fragments: Final[list[str]] = []
    start = 0
    for scheme in _URL_START.finditer(word):
        if (offset := scheme.start()) > start and word[offset - 1] == ",":
            fragments.extend((_redact_query_word(word[start : offset - 1]), ","))
            start = offset
    fragments.append(_redact_query_word(word[start:]))
    return "".join(fragments)


def _redact_query_word(word: str) -> str:
    if (scheme := _URL_START.search(word)) is None:
        return word
    trailing_comma: Final[str] = "," if word.endswith(",") else ""
    opening: Final[str] = word[scheme.start() - 1 : scheme.start()]
    closing_quote: Final[str] = (
        opening if opening in {"'", '"'} and word.removesuffix(trailing_comma).endswith(opening) else ""
    )
    suffix: Final[str] = f"{closing_quote}{trailing_comma}"
    url, fragment_separator, fragment = word[scheme.end() :].removesuffix(suffix).partition("#")
    before_query, query_separator, query = url.partition("?")
    if query_separator:
        query = _redact_fields(query)
    if fragment_separator:
        fragment = _redact_fields(fragment)
    return f"{word[: scheme.end()]}{before_query}{query_separator}{query}{fragment_separator}{fragment}{suffix}"


def _redact_fields(text: str) -> str:
    return "&".join(_redact_query_field(field) for field in text.split("&"))


def _redact_query_field(field: str) -> str:
    parts: Final[list[str]] = _QUERY_BOUNDARIES.split(field)
    for index in range(0, len(parts), 2):
        key, separator, value = parts[index].partition("=")
        if (
            separator
            and (value or index < len(parts) - 1)
            and unquote_plus(key).casefold().replace("-", "_") in _SECRET_QUERY_KEYS
        ):
            # A secondary delimiter can also be part of the secret value.
            return "".join([*parts[:index], f"{key}=****"])
    return field


def redact_command_line(cmd: Sequence[str | Path]) -> str:
    """Redact the credentials in each argument of a command line.

    :param cmd: the command line, as a sequence of arguments.
    :returns: the command line as a single string with the credentials masked.
    """
    return " ".join(redact_url_credentials(str(c)) for c in cmd)


__all__ = [
    "has_url_credentials",
    "redact_command_line",
    "redact_url_credentials",
]
