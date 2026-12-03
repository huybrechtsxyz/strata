#!/usr/bin/env python3
"""Text from a record or a model, written into Markdown strata renders (the deployment README, the failure
explanation): on one line, and unable to add a heading, a link, a table cell or HTML."""

from datetime import datetime, timezone

_ESCAPED = set("\\`*_[]<>|#")


def md_when(value: str) -> str:
    """`2026-12-02 09:12 UTC` for an ISO-8601 timestamp with an offset, without one as written; the text itself,
    escaped, when it does not parse."""
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return md_text(value)
    if moment.tzinfo is None:
        return moment.strftime("%Y-%m-%d %H:%M")
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def md_text(value: str) -> str:
    """`value` as literal Markdown on one line: punctuation that Markdown or a table reads is escaped."""
    flat = " ".join(value.split())
    return "".join(f"\\{character}" if character in _ESCAPED else character for character in flat)


def md_code(value: str, *, table: bool = False) -> str:
    """`value` for a code span on one line: a backtick cannot end it. In a table cell (`table`), a `|` is escaped
    too, or it would end the cell; anywhere else GitHub and Azure DevOps would show that backslash."""
    flat = " ".join(value.split()).replace("`", "'")
    return flat.replace("|", "\\|") if table else flat
