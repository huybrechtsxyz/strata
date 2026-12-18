#!/usr/bin/env python3
"""Where each graph edge and document name sits in its file, for an editor to link it (`strata graph ... --spans`).

The location of an edge is a dotted path over the model (`spec.variables.2.value`); an editor needs the exact text.
`utils.yaml_spans` finds the node; this module decides which text of it is the reference, and checks that the file
names the target there (docs/work/editor-language-features.md, "CLI contract"):

- `reference` and `store`: the value, when it is the target's name; the name inside it, when it holds more; in a
  short form the model reads into a longer one (`- azure-main` for `- provider: azure-main`), the short value;
- `token`: the `${value:KIND.NAME...}` or `${artifact:NAME...}` token naming the target; with `names_only`, the name
  inside it (what a rename replaces);
- `pin`: the pin's key.

Anything else is `None`, never a guess: a field inherited through `extends`, a list position a merge shifted, a name
a parameter set fills in, a field whose Python name is not its YAML key. Two references from one place to the same
target (two tokens in one string) take the first, second, ... occurrence in order.
"""

import re
from collections.abc import Sequence
from pathlib import Path

from yaml.nodes import ScalarNode

from strata.controllers.graph_controller import GraphEdge, GraphNode
from strata.utils.yaml_spans import Span, YamlSpans

#: A name inside a longer value: not part of a longer name on either side.
_NAME_EDGE = r"A-Za-z0-9_-"


class _Files:
    """Each file read and composed once; an unreadable file has no spans."""

    def __init__(self) -> None:
        self._spans: dict[str, YamlSpans | None] = {}

    def get(self, path: str) -> YamlSpans | None:
        if path not in self._spans:
            try:
                self._spans[path] = YamlSpans(Path(path).read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError):
                self._spans[path] = None
        return self._spans[path]


def edge_spans(edges: Sequence[GraphEdge], *, names_only: bool = False) -> list[Span | None]:
    """The span of each edge's reference in its source file, in the order of `edges`; `None` where the file does not
    name the target at the edge's location. With `names_only`, a token's span is the target's name inside it."""
    files = _Files()
    seen: dict[tuple[str, ...], int] = {}
    spans: list[Span | None] = []
    for edge in edges:
        place = (
            edge.source_path,
            edge.source_kind,
            edge.source_name,
            edge.location,
            edge.target_kind,
            edge.target_name,
        )
        occurrence = seen.get(place, 0)
        seen[place] = occurrence + 1
        spans.append(_edge_span(files.get(edge.source_path), edge, occurrence, names_only))
    return spans


def name_spans(nodes: Sequence[GraphNode]) -> list[Span | None]:
    """The span of each document's `meta.name` value, in the order of `nodes`; `None` when the file does not write
    it (a name a template gives)."""
    files = _Files()
    spans: list[Span | None] = []
    for node in nodes:
        yaml_spans = files.get(node.source_path)
        located = yaml_spans.locate(node.kind, node.name, "meta.name") if yaml_spans is not None else None
        spans.append(yaml_spans.span_of(located.node) if yaml_spans is not None and located is not None else None)
    return spans


def _edge_span(yaml_spans: YamlSpans | None, edge: GraphEdge, occurrence: int, names_only: bool) -> Span | None:
    if yaml_spans is None:
        return None
    located = yaml_spans.locate(edge.source_kind, edge.source_name, edge.location)
    if located is None:
        return _shorthand_span(yaml_spans, edge) if edge.via in ("reference", "store") and occurrence == 0 else None
    if edge.via == "pin":
        key = located.key
        return yaml_spans.span_of(key) if isinstance(key, ScalarNode) else None
    node = located.node
    if not isinstance(node, ScalarNode):
        return None
    if edge.via == "token":
        pattern = _token_pattern(edge.target_kind, edge.target_name)
    elif node.value == edge.target_name and occurrence == 0:
        return yaml_spans.span_of(node)
    else:
        pattern = re.compile(rf"(?<![{_NAME_EDGE}]){re.escape(edge.target_name)}(?![{_NAME_EDGE}])")
    matches = list(yaml_spans.spans_in(node, pattern))
    if occurrence >= len(matches):
        return None
    span, match = matches[occurrence]
    if names_only and edge.via == "token":
        return yaml_spans.span_at(match.start("name"), match.end("name"))
    return span


def _shorthand_span(yaml_spans: YamlSpans, edge: GraphEdge) -> Span | None:
    """The span of a reference written in a short form the model reads into a longer one (`- azure-main` for
    `- provider: azure-main`): the location is not in the file, but a shorter one is, and it holds the name itself."""
    segments = edge.location.split(".")
    for length in range(len(segments) - 1, 0, -1):
        located = yaml_spans.locate(edge.source_kind, edge.source_name, ".".join(segments[:length]))
        if located is None:
            continue
        node = located.node
        if isinstance(node, ScalarNode) and node.value == edge.target_name:
            return yaml_spans.span_of(node)
        return None
    return None


def _token_pattern(kind: str, name: str) -> re.Pattern[str]:
    """A token naming `kind/name`: `${artifact:NAME[.FIELD]}` for an artifact (an artifact name has no dot), else
    `${value:KIND.NAME[.PATH]}`. An escaped `$${...}` is not a token. The group `name` is the name inside it."""
    tail = r"(?:\.[A-Za-z0-9_.-]*)?\}"
    if kind == "artifact":
        token = rf"\$\{{(?:artifact:|value:artifact\.)(?P<name>{re.escape(name)}){tail}"
        return re.compile(rf"(?<!\$){token}")
    return re.compile(rf"(?<!\$)\$\{{value:{re.escape(kind)}\.(?P<name>{re.escape(name)}){tail}")
