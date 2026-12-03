#!/usr/bin/env python3
"""`utils/markdown_text.py`: text from a record or a model, made safe for the Markdown strata writes."""

from strata.utils.markdown_text import md_code, md_text


def test_a_code_span_outside_a_table_keeps_a_pipe_as_it_is():
    # GitHub and Azure DevOps would show the backslash of `\|` in a code span outside a table.
    assert md_code("exit status 1 | grep failed") == "exit status 1 | grep failed"


def test_a_code_span_in_a_table_cell_escapes_a_pipe():
    assert md_code("assets/a|b", table=True) == "assets/a\\|b"


def test_a_code_span_is_one_line_and_a_backtick_cannot_end_it():
    assert md_code("a `b`\n  c") == "a 'b' c"


def test_text_escapes_markup():
    assert md_text("[x](https://evil.example) | <b>") == "\\[x\\](https://evil.example) \\| \\<b\\>"
