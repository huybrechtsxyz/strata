#!/usr/bin/env python3
"""Where a value sits in a strata YAML file: the span an editor needs to link it (docs/work/editor-language-features.md).

A document is found by its `kind` and `meta.name`, a value by the dotted location strata's walks give
(`spec.variables.2.value`). PyYAML's composer keeps a start and end mark for every node; this module turns them into
editor coordinates:

- 1-based lines and columns, the end exclusive;
- columns in UTF-16 code units, as VS Code and the Language Server Protocol count them;
- lines broken at `\\n`, `\\r\\n` and `\\r`, as VS Code breaks them;
- a byte-order mark is not counted.

Lives in `strata.utils`: YAML and string logic only, nothing about what a reference is. The graph decides which text
a span must cover (`controllers/graph_spans.py`).
"""

import bisect
import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import yaml
from yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode

_FAST_LOADER: Any = getattr(yaml, "CSafeLoader", yaml.SafeLoader)

_LINE_BREAK = re.compile(r"\r\n|\r|\n")


@dataclass(frozen=True)
class Span:
    """A range in a file: 1-based lines and columns, the end exclusive, columns in UTF-16 code units."""

    line: int
    column: int
    end_line: int
    end_column: int

    def as_dict(self) -> dict[str, int]:
        """The JSON form: `{"line", "column", "end_line", "end_column"}`."""
        return {"line": self.line, "column": self.column, "end_line": self.end_line, "end_column": self.end_column}


@dataclass(frozen=True)
class Located:
    """The node a location names, with the mapping key that holds it (`None` for a list item or the document)."""

    key: Node | None
    node: Node


class YamlSpans:
    """One file's text, composed once, answering where its documents' values are.

    A file that does not parse has no documents: every lookup answers `None`. Validation reports the parse error;
    a span is only ever a convenience.
    """

    def __init__(self, text: str) -> None:
        self._text = text.removeprefix("﻿")
        self._line_starts = [0] + [match.end() for match in _LINE_BREAK.finditer(self._text)]
        self._documents = _compose(self._text)

    # ------------------------------------------------------------------
    # finding
    # ------------------------------------------------------------------

    def document(self, kind: str, name: str) -> MappingNode | None:
        """The document whose `kind` (case ignored) and `meta.name` are these, or `None`."""
        for document in self._documents:
            if not isinstance(document, MappingNode):
                continue
            found_kind = _scalar(_child(document, "kind"))
            meta = _child(document, "meta")
            found_name = _scalar(_child(meta, "name")) if isinstance(meta, MappingNode) else None
            if found_kind is not None and found_kind.lower() == kind.lower() and found_name == name:
                return document
        return None

    def locate(self, kind: str, name: str, location: str) -> Located | None:
        """The node at `location` (dotted, list positions as numbers) in document `kind/name`, or `None`.

        A mapping key holding a dot (`app.kubernetes.io/name`) is matched as one segment: at each mapping the longest
        run of segments that is a key wins.
        """
        document = self.document(kind, name)
        if document is None:
            return None
        segments = location.split(".") if location else []
        return _walk(document, None, segments)

    # ------------------------------------------------------------------
    # spans
    # ------------------------------------------------------------------

    def span_of(self, node: Node) -> Span:
        """The node's whole extent; for a one-line quoted scalar, its text without the quotes."""
        start, end = node.start_mark.index, node.end_mark.index
        if (
            isinstance(node, ScalarNode)
            and node.style in ("'", '"')
            and end - start >= 2
            and "\n" not in self._text[start:end]
            and "\r" not in self._text[start:end]
        ):
            start, end = start + 1, end - 1
        return self._span(start, end)

    def spans_in(self, node: Node, pattern: re.Pattern[str]) -> Iterator[tuple[Span, re.Match[str]]]:
        """Each match of `pattern` in the node's source text, in order, with its span. The source text is the file's,
        quotes, escapes and block indicators included, so a pattern matches what the file shows."""
        start, end = node.start_mark.index, node.end_mark.index
        for match in pattern.finditer(self._text, start, end):
            yield self._span(match.start(), match.end()), match

    def _span(self, start: int, end: int) -> Span:
        line, column = self._position(start)
        end_line, end_column = self._position(end)
        return Span(line, column, end_line, end_column)

    def _position(self, index: int) -> tuple[int, int]:
        """1-based line and UTF-16 column of a character index."""
        line = bisect.bisect_right(self._line_starts, index) - 1
        prefix = self._text[self._line_starts[line] : index]
        return line + 1, len(prefix.encode("utf-16-le")) // 2 + 1


def _compose(text: str) -> list[Node]:
    """Every document's node tree, or none when the text does not parse."""
    try:
        return [node for node in yaml.compose_all(text, Loader=_FAST_LOADER) if node is not None]
    except yaml.YAMLError:
        return []


def _child(node: Node | None, key: str) -> Node | None:
    """The value under `key` in a mapping node, or `None`."""
    if not isinstance(node, MappingNode):
        return None
    for key_node, value_node in node.value:
        if isinstance(key_node, ScalarNode) and key_node.value == key:
            child: Node = value_node
            return child
    return None


def _scalar(node: Node | None) -> str | None:
    """A scalar node's text, or `None`."""
    return node.value if isinstance(node, ScalarNode) else None


def _walk(node: Node, key: Node | None, segments: list[str]) -> Located | None:
    """Follow `segments` from `node`; the longest key first at each mapping."""
    if not segments:
        return Located(key=key, node=node)
    if isinstance(node, SequenceNode):
        head = segments[0]
        if not head.isdigit() or int(head) >= len(node.value):
            return None
        return _walk(node.value[int(head)], None, segments[1:])
    if isinstance(node, MappingNode):
        for length in range(len(segments), 0, -1):
            wanted = ".".join(segments[:length])
            for key_node, value_node in node.value:
                if isinstance(key_node, ScalarNode) and key_node.value == wanted:
                    found = _walk(value_node, key_node, segments[length:])
                    if found is not None:
                        return found
    return None
