"""Validate reply identifiers and keep each one intact on the wire."""

from __future__ import annotations

import re
from email.policy import EmailPolicy

from .errors import InvalidInputError


# RFC 5322 section 3.6.4, modern dot-atom and no-fold domain literal forms.
_ATOM = r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+"
_DOT_ATOM = rf"{_ATOM}(?:\.{_ATOM})*"
_LITERAL = r"\[[\x21-\x5a\x5e-\x7e]*\]"
_MESSAGE_ID = re.compile(rf"<{_DOT_ATOM}@(?:{_DOT_ATOM}|{_LITERAL})>")
_MAX_LINE = 998
_REPLY_HEADERS = {"in-reply-to", "references"}


def validate_message_id(value: str, field: str) -> str:
    token = value.strip(" \t")
    # Leave room for the leading space on a continuation line.
    if len(token) >= _MAX_LINE or not _MESSAGE_ID.fullmatch(token):
        raise InvalidInputError(f"{field} must be a single Message-ID such as <id@example.org>")
    return token


class OutboundPolicy(EmailPolicy):
    """The default unstructured header formatter MIME-encodes long reply IDs."""

    def fold(self, name: str, value: str) -> str:
        if name.lower() not in _REPLY_HEADERS:
            return super().fold(name, value)
        limit = min(self.max_line_length or _MAX_LINE, _MAX_LINE)
        lines = [name + ":"]
        for token in value.split():
            if len(lines[-1]) + 1 + len(token) > limit:
                lines.append("")
            lines[-1] += " " + token
        return self.linesep.join(lines) + self.linesep

    def fold_binary(self, name: str, value: str) -> bytes:
        if name.lower() in _REPLY_HEADERS:
            return self.fold(name, value).encode("ascii")
        return super().fold_binary(name, value)
