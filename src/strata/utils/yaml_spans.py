#!/usr/bin/env python3
"""Where a value sits in a strata YAML file: the span an editor needs to link it (docs/design/editor-language-features.md).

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

#: A value written plain that stays the same string, read back: a name, a path, a version.
_PLAIN_SAFE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./-]*")

#: A line holding nothing, or only a comment.
_IDLE_LINE = re.compile(r"[ \t]*(#.*)?")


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

    def finding_span(self, document: str | None, location: str, *, position: int | None = None) -> Span | None:
        """Where a finding about `location` belongs: the value of a scalar, the key of a mapping or list, and for a
        location the file does not write (a missing field), the key of its deepest parent that it does. A value the
        walk cannot enter (a short form, `- azure-main` for `- provider: azure-main`) is the place itself.

        The document is the `position`th of the file (0-based) when given, as the loader counts them; else `document`
        (`kind/name`) when given and found; else the file's only document; else the one document of the file where
        the whole location exists. `None` when none of those settles it, or when not even the location's first key is
        in the document.
        """
        candidate = self._fix_document(document, location, position)
        if candidate is None:
            return None
        node, key, _complete = _nearest(candidate, location.split(".") if location else [])
        if isinstance(node, ScalarNode):
            return self.span_of(node)
        return self.span_of(key) if key is not None else None

    def declaration_span(
        self, kind: str, name: str, location: str, item_field: str | None = None, item_value: str | None = None
    ) -> Span | None:
        """Where document `kind/name` declares something, or `None` when this file does not write it.

        Without `item_field`, the field at `location`: its value when a scalar, else its key. With it, `location` is a
        list, and the place is the value of `item_field` in the item where that value is `item_value` (`key: REGION`
        in `spec.variables`).
        """
        found = self.locate(kind, name, location)
        if found is None:
            return None
        if item_field is None:
            if isinstance(found.node, ScalarNode):
                return self.span_of(found.node)
            return self.span_of(found.key) if found.key is not None else None
        if not isinstance(found.node, SequenceNode):
            return None
        for item in found.node.value:
            value = _child(item, item_field)
            if isinstance(value, ScalarNode) and value.value == item_value:
                return self.span_of(value)
        return None

    # ------------------------------------------------------------------
    # fixes
    # ------------------------------------------------------------------

    def replacement(
        self, document: str | None, location: str, expected: str, value: str, *, position: int | None = None
    ) -> Span | None:
        """Where writing `value` in place of the scalar at `location` goes: the scalar's text, inside its quotes.

        The document is chosen as `finding_span()` chooses it, and a short form (`- azure-main` for `- provider:
        azure-main`) is the scalar itself. `None` unless the scalar reads `expected` on one line, and `value` reads
        back as the same string in the scalar's style.
        """
        candidate = self._fix_document(document, location, position)
        if candidate is None:
            return None
        node, _key, _complete = _nearest(candidate, location.split(".") if location else [])
        if not isinstance(node, ScalarNode) or node.value != expected:
            return None
        text = self._text[node.start_mark.index : node.end_mark.index]
        if "\n" in text or "\r" in text:
            return None
        if not node.style:  # plain: `None` from the Python loader, `""` from the C one
            fits = _PLAIN_SAFE.fullmatch(value) is not None
        elif node.style in ("'", '"'):
            fits = node.style not in value and "\\" not in value and "\n" not in value
        else:
            fits = False
        return self.span_of(node) if fits else None

    def removal(self, document: str | None, location: str, *, position: int | None = None) -> Span | None:
        """The whole lines that hold the mapping entry or list item at `location`, from its first line to the start of
        the line after its last; blank and comment lines after it stay, as they may belong to the next entry.

        `None` when removing it would not leave a tidy file: a flow collection (`[a, b]`), the only entry of its
        collection (its key would be left empty), or an entry sharing its first line with something else (the first
        key of a list item, `- name: x`).
        """
        candidate = self._fix_document(document, location, position)
        if candidate is None:
            return None
        found = _walk_parent(candidate, location.split(".") if location else [])
        if found is None:
            return None
        parent, key, node = found
        if parent.flow_style or len(parent.value) < 2:
            return None
        start = (key if key is not None else node).start_mark.index
        line = bisect.bisect_right(self._line_starts, start) - 1
        prefix = self._text[self._line_starts[line] : start]
        if prefix.strip(" \t") != ("-" if isinstance(parent, SequenceNode) else ""):
            return None
        end = node.end_mark.index
        last = bisect.bisect_right(self._line_starts, end) - 1
        after = last if self._text[self._line_starts[last] : end].strip(" \t") == "" else last + 1
        while after - 1 > line and _IDLE_LINE.fullmatch(self._line(after - 1)):
            after -= 1
        if after >= len(self._line_starts):
            return self._span(self._line_starts[line], len(self._text))
        return Span(line + 1, 1, after + 1, 1)

    def _line(self, index: int) -> str:
        """Line `index` (0-based) without its line break."""
        start = self._line_starts[index]
        end = self._line_starts[index + 1] if index + 1 < len(self._line_starts) else len(self._text)
        return self._text[start:end].rstrip("\r\n")

    def _fix_document(self, document: str | None, location: str, position: int | None) -> MappingNode | None:
        if position is not None:
            at = self._documents[position] if 0 <= position < len(self._documents) else None
            return at if isinstance(at, MappingNode) else None
        return self._finding_document(document, location)

    def _finding_document(self, document: str | None, location: str) -> MappingNode | None:
        if document:
            # `kind/name`, or `@remote/kind/name` for a remote document (never in a file of the solution).
            local = document.partition("/")[2] if document.startswith("@") else document
            kind, _slash, name = local.partition("/")
            found = self.document(kind, name)
            if found is not None:
                return found
        mappings = [node for node in self._documents if isinstance(node, MappingNode)]
        if len(mappings) == 1:
            return mappings[0]
        segments = location.split(".") if location else []
        complete = [node for node in mappings if _nearest(node, segments)[2]]
        return complete[0] if len(complete) == 1 else None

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

    def span_at(self, start: int, end: int) -> Span:
        """The span of the text between two character indices (`re.Match.start()`, `end()` from `spans_in()`)."""
        return self._span(start, end)

    def offset(self, line: int, column: int) -> int:
        """The character index of a 1-based line and UTF-16 column: the inverse of a span's start. A column past the
        line's end is its end."""
        start = self._line_starts[line - 1]
        units = 0
        index = start
        end = start + len(self._line(line - 1))
        while index < end and units < column - 1:
            units += 2 if ord(self._text[index]) > 0xFFFF else 1
            index += 1
        return index

    def line_text(self, line: int) -> str:
        """Line `line` (1-based) without its line break, broken as spans break lines."""
        return self._line(line - 1)

    @property
    def text(self) -> str:
        """The file's text, without a byte-order mark: what spans count in."""
        return self._text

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


def _walk_parent(node: Node, segments: list[str]) -> tuple[MappingNode | SequenceNode, Node | None, Node] | None:
    """`(collection, key, node)` for the entry `segments` name: the collection holding it, its key (`None` in a
    list), and its value. `None` for the document itself or a location the file does not write. Longest key first, as
    `_walk()`."""
    if not segments:
        return None
    if isinstance(node, SequenceNode):
        head = segments[0]
        if not head.isdigit() or int(head) >= len(node.value):
            return None
        item = node.value[int(head)]
        return (node, None, item) if len(segments) == 1 else _walk_parent(item, segments[1:])
    if isinstance(node, MappingNode):
        for length in range(len(segments), 0, -1):
            wanted = ".".join(segments[:length])
            for key_node, value_node in node.value:
                if isinstance(key_node, ScalarNode) and key_node.value == wanted:
                    if length == len(segments):
                        return node, key_node, value_node
                    found = _walk_parent(value_node, segments[length:])
                    if found is not None:
                        return found
    return None


def _nearest(node: Node, segments: list[str]) -> tuple[Node, Node | None, bool]:
    """Follow `segments` as far as the file goes: the node reached, the last mapping key passed on the way (`None`
    before the first), and whether every segment was found. The longest key first at each mapping, as `_walk()`."""
    key: Node | None = None
    position = 0
    while position < len(segments):
        if isinstance(node, SequenceNode):
            head = segments[position]
            if not head.isdigit() or int(head) >= len(node.value):
                break
            node = node.value[int(head)]
            position += 1
            continue
        if not isinstance(node, MappingNode):
            break
        step = _longest_key(node, segments[position:])
        if step is None:
            break
        length, key, node = step
        position += length
    return node, key, position == len(segments)


def _longest_key(node: MappingNode, segments: list[str]) -> tuple[int, Node, Node] | None:
    """`(segments used, key node, value node)` for the longest run of `segments` that is a key of `node`."""
    for length in range(len(segments), 0, -1):
        wanted = ".".join(segments[:length])
        for key_node, value_node in node.value:
            if isinstance(key_node, ScalarNode) and key_node.value == wanted:
                return length, key_node, value_node
    return None
