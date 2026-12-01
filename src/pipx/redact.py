from __future__ import annotations

__lazy_modules__ = [
    "urllib.parse",
]

import re
from typing import TYPE_CHECKING, Final
from urllib.parse import unquote_plus

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

_URL_CREDENTIALS: Final[re.Pattern[str]] = re.compile(r"(?<=://)([^/?#\r\n]*)@")
_MALFORMED_URL_CREDENTIALS: Final[re.Pattern[str]] = re.compile(
    r"""
    (?<=://)                         # beginning of the authority
    [^:/?#@\s\[\]<>'"]*:             # username and colon, excluding bracketed IPv6 hosts
    (?![0-9]+[/?#])                  # leave a valid numeric port alone
    [^/?#@\s<>'"]*[/?#]              # password prefix before the first unescaped delimiter
    (?:(?:[^:/?#@\s<>'"]|:(?!//))*[/?#])*  # extra segments, stopping at @ or another URL
    [^/?#\s<>'"]*@                   # last @ in that segment
    (?=[^/?#@\s<>'"])                # start of the host
    """,
    re.VERBOSE,
)
_URL_QUERY: Final[re.Pattern[str]] = re.compile(
    r"""
    (?P<prefix>(?<=://)[^\s<>'"`?#\x1b]*\?)  # preserve everything up to and including the query delimiter
    (?P<query>[^\s<>'"`#\x1b]*)              # stop at a fragment, quote, whitespace or terminal escape
    """,
    re.VERBOSE,
)
_SECRET_QUERY_KEYS: Final[frozenset[str]] = frozenset({
    "access_token",
    "api_key",
    "apikey",
    "auth",
    "auth_token",
    "client_secret",
    "credential",
    "password",
    "private_token",
    "secret",
    "sig",
    "signature",
    "token",
    "x_amz_credential",
    "x_amz_security_token",
    "x_amz_signature",
    "x_goog_credential",
    "x_goog_signature",
})


def redact_command_line(cmd: Sequence[str | Path]) -> str:
    """Redact the credentials in each argument of a command line.

    :param cmd: the command line, as a sequence of arguments.
    :returns: the command line as a single string with the credentials masked.
    """
    return " ".join(redact_url_credentials(str(c)) for c in cmd)


def redact_url_credentials(text: str) -> str:
    """Mask the credentials in the URLs of a text.

    :param text: the text that may hold URLs.
    :returns: the text with URL userinfo and sensitive query values masked.
    """
    # index and package URLs can carry credentials, which must not reach the log file or the verbose output. A bare user
    # such as git@ may be a token, and so may the user before an empty or placeholder password (TOKEN:@), so with a
    # colon both parts are masked.
    #
    # The authority ends at the first /, ? or #, and its userinfo runs to the last @ before that. A password may hold a
    # space, so callers mask each argument before joining a command line; a line break still ends it, as installer
    # output holds a URL per line. Across a space the match can start at a bare token and end at a later word's @, so a
    # user part holding an @ is masked as a bare user.
    text = _URL_CREDENTIALS.sub(
        lambda match: "****:****@" if (userinfo := match[1].partition(":"))[1] and "@" not in userinfo[0] else "****@",
        text,
    )
    text = _MALFORMED_URL_CREDENTIALS.sub("****:****@", text)
    return _URL_QUERY.sub(_redact_query, text)


def _redact_query(match: re.Match[str]) -> str:
    fields = []
    for field in match["query"].split("&"):
        key, _, value = field.partition("=")
        fields.append(
            f"{key}=****" if value and unquote_plus(key).lower().replace("-", "_") in _SECRET_QUERY_KEYS else field
        )
    return match["prefix"] + "&".join(fields)


__all__ = [
    "redact_command_line",
    "redact_url_credentials",
]
