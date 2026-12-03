#!/usr/bin/env python3
"""Text from a record or a model, written into Markdown strata renders (the deployment README, the failure
explanation): on one line, and unable to add a heading, a link, a table cell or HTML."""

_ESCAPED = set("\\`*_[]<>|#")


def md_text(value: str) -> str:
    """`value` as literal Markdown on one line: punctuation that Markdown or a table reads is escaped."""
    flat = " ".join(value.split())
    return "".join(f"\\{character}" if character in _ESCAPED else character for character in flat)


def md_code(value: str) -> str:
    """`value` for a code span on one line: a backtick or a table's `|` cannot end it."""
    return " ".join(value.split()).replace("`", "'").replace("|", "\\|")
