#!/usr/bin/env python3
"""Renaming a document: its `meta.name` and every reference to it, as text edits (`strata graph rename`).

A rename is the graph read backwards: the edges pointing at a document (`build_reference_graph(conditional=True)`)
are every place the solution names it, and their spans (`graph_spans.edge_spans()`) say where the text is. So the
rename is exactly as complete as the graph, and it refuses when the graph cannot place a reference in a file: a half
done rename leaves the solution broken, where a refusal leaves it as it was.

What it changes, and what it leaves:

- **Changes** the document's `meta.name` and each reference: a field naming it, a `store: artifact` variable, the name
  inside a `${value:}` or `${artifact:}` token, a version pin's key (`charts`, `artifacts`, `assets`).
- **Leaves** an `images` pin: its key names a service, which the module runs, not the module. And files: a document
  is found by its content, not its file name, so a file named after the document is named, not moved.
- **Refuses** when a reference has no place in a file (a name a template or a parameter set fills in), when the file
  does not write `meta.name` itself, or when the new name is taken or not a valid name.
- **Says** where else the old name is written as a word (a parameter set value, a comment, a label): those may or
  may not mean this document, so they are listed, not changed. And a deployment's name is its identity at deploy
  time: renaming one warns.

Nothing here writes a file unless `apply_rename()` is called (`--write`); the editor applies the edits itself.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from strata.controllers.graph_controller import GraphEdge, build_reference_graph
from strata.controllers.graph_spans import edge_spans
from strata.controllers.solution_controller import DocumentIndex, IndexEntry
from strata.models.common_models import PlatformKind
from strata.utils.diagnostics import Diagnostics
from strata.utils.errors import UsageError
from strata.utils.yaml_spans import Span, YamlSpans

#: What every kind's `meta.name` must match (`common_models.PlatformName`).
_NAME = re.compile(r"[a-z][a-z0-9_-]{0,63}")

#: A name as a word: not part of a longer name on either side (`graph_spans._NAME_EDGE`).
_WORD_EDGE = r"A-Za-z0-9_-"

#: How many other mentions the finding lists by place; the data lists them all.
_LISTED_MENTIONS = 10


@dataclass(frozen=True)
class RenameEdit:
    """One place the rename writes the new name: in `path`, over `span`."""

    path: str
    span: Span
    document: str
    """The document the text belongs to, `kind/name`."""
    location: str
    """The field: `meta.name` for the declaration, else the referencing field's dotted path."""
    via: str
    """`name` for the declaration, else how the graph found the reference (`reference`, `store`, `token`, `pin`)."""


@dataclass(frozen=True)
class Mention:
    """A place the old name is written as a word that the rename does not change."""

    path: str
    span: Span
    line: str
    """The line, stripped, for a reader to judge."""


@dataclass
class RenamePlan:
    """What renaming `kind/name` to `new_name` writes, and what it leaves for the engineer to judge."""

    kind: str
    name: str
    new_name: str
    edits: list[RenameEdit] = field(default_factory=list)
    mentions: list[Mention] = field(default_factory=list)
    diagnostics: Diagnostics = field(default_factory=Diagnostics)

    @property
    def files(self) -> list[str]:
        """The files the edits change, sorted."""
        return sorted({edit.path for edit in self.edits})


def plan_rename(index: DocumentIndex, kind: PlatformKind, name: str, new_name: str) -> RenamePlan:
    """The edits that rename `kind/name` to `new_name` everywhere the solution names it.

    Raises:
        UsageError: No such document, or `new_name` is not a valid name, is the same, or is taken by a document of
            the same kind.

    A reference or declaration the file does not write is an error in `diagnostics`, and the plan has no edits.
    """
    entry = index.get(kind, name)
    if entry is None:
        raise UsageError(f"No {kind.value} named '{name}' in the solution.")
    if new_name == name:
        raise UsageError(f"The {kind.value} is already named '{name}'.")
    if not _NAME.fullmatch(new_name):
        raise UsageError(
            f"'{new_name}' is not a valid name: a lowercase letter, then lowercase letters, digits, '-' or '_', "
            "at most 64 characters."
        )
    if index.get(kind, new_name) is not None:
        raise UsageError(f"A {kind.value} named '{new_name}' already exists.")

    plan = RenamePlan(kind=kind.value, name=name, new_name=new_name)
    files: dict[str, YamlSpans | None] = {}
    _declaration(plan, entry, files)
    _references(plan, index, kind, name)
    if plan.diagnostics.errors:
        plan.edits = []
        return plan
    _mentions(plan, index, files)
    _cautions(plan, entry)
    return plan


def _spans(path: str, files: dict[str, YamlSpans | None]) -> YamlSpans | None:
    if path not in files:
        try:
            files[path] = YamlSpans(Path(path).read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            files[path] = None
    return files[path]


def _declaration(plan: RenamePlan, entry: IndexEntry, files: dict[str, YamlSpans | None]) -> None:
    path = str(entry.source)
    spans = _spans(path, files)
    located = spans.locate(plan.kind, plan.name, "meta.name") if spans is not None else None
    if spans is None or located is None:
        plan.diagnostics.error(
            f"{plan.kind} '{plan.name}': its file does not write meta.name, so it cannot be renamed there "
            "(a template or a parameter set gives the name).",
            source=path,
            document=str(entry.ref),
            location="meta.name",
            code="rename_name_not_written",
            hint="Rename it where the name is given.",
        )
        return
    plan.edits.append(
        RenameEdit(
            path=path, span=spans.span_of(located.node), document=str(entry.ref), location="meta.name", via="name"
        )
    )


def _references(plan: RenamePlan, index: DocumentIndex, kind: PlatformKind, name: str) -> None:
    edges = [
        edge
        for edge in build_reference_graph(index, conditional=True)
        if edge.target_kind == kind.value and edge.target_name == name and not _names_a_service(edge)
    ]
    for edge, span in zip(edges, edge_spans(edges, names_only=True), strict=True):
        document = f"{edge.source_kind}/{edge.source_name}"
        if span is None:
            plan.diagnostics.error(
                f"{document} names {plan.kind} '{name}' at {edge.location}, but its file does not write the name "
                "there (inherited through extends, or filled in by a parameter set): the rename would miss it.",
                source=edge.source_path,
                document=document,
                location=edge.location,
                code="rename_reference_not_written",
                hint="Rename it by hand where the name is written, then run 'strata validate'.",
            )
            continue
        plan.edits.append(
            RenameEdit(path=edge.source_path, span=span, document=document, location=edge.location, via=edge.via)
        )


def _names_a_service(edge: GraphEdge) -> bool:
    """An `images` pin: keyed by the service name, drawn to the module that runs it."""
    return edge.via == "pin" and edge.location.startswith("spec.pins.images.")


def _mentions(plan: RenamePlan, index: DocumentIndex, files: dict[str, YamlSpans | None]) -> None:
    """Every other place a solution file writes the old name as a word."""
    word = re.compile(rf"(?<![{_WORD_EDGE}]){re.escape(plan.name)}(?![{_WORD_EDGE}])")
    edited = {(edit.path, edit.span.line, edit.span.column) for edit in plan.edits}
    for path in sorted({str(entry.source) for entry in index.all()}):
        spans = _spans(path, files)
        if spans is None:
            continue
        for match in word.finditer(spans.text):
            span = spans.span_at(match.start(), match.end())
            if (path, span.line, span.column) in edited:
                continue
            plan.mentions.append(Mention(path=path, span=span, line=spans.line_text(span.line).strip()))
    if plan.mentions:
        listed = [f"{Path(m.path).name}:{m.span.line}" for m in plan.mentions[:_LISTED_MENTIONS]]
        more = len(plan.mentions) - len(listed)
        plan.diagnostics.info(
            f"'{plan.name}' is also written in {len(plan.mentions)} place{'s' if len(plan.mentions) != 1 else ''} "
            f"that {'is' if len(plan.mentions) == 1 else 'are'} not a reference to this {plan.kind}: "
            f"{', '.join(listed)}{f' and {more} more' if more else ''}. The rename leaves them.",
            code="rename_other_mentions",
            hint="Check each: a parameter set value or a label naming it needs changing by hand; a comment may.",
        )


def _cautions(plan: RenamePlan, entry: IndexEntry) -> None:
    """What renaming changes beyond the files."""
    if entry.ref.kind is PlatformKind.DEPLOYMENT:
        plan.diagnostics.warning(
            f"A deployment's name is its identity at deploy time: its state, output and audit records are kept under "
            f"'{plan.name}', and pipelines may name it. Renamed, it deploys as a new deployment.",
            source=str(entry.source),
            document=str(entry.ref),
            location="meta.name",
            code="rename_deployment_identity",
            hint=f"Run 'strata deploy plan {plan.new_name}' before applying, and update pipelines that name it.",
        )
    path = Path(entry.source)
    if path.stem == plan.name or plan.name in path.parent.parts:
        plan.diagnostics.info(
            f"The path '{path.name if path.stem == plan.name else path.parent.name}' is named after "
            f"{plan.kind} '{plan.name}'; strata finds documents by content, so the rename does not move it.",
            source=str(entry.source),
            document=str(entry.ref),
            location="meta.name",
            code="rename_path_named_after",
            hint="Move the file if your path conventions expect the new name; 'strata validate' checks them.",
        )


def apply_rename(plan: RenamePlan) -> list[str]:
    """Write the plan's edits to their files, keeping each file's line breaks and byte-order mark. Returns the files
    written."""
    by_file: dict[str, list[RenameEdit]] = {}
    for edit in plan.edits:
        by_file.setdefault(edit.path, []).append(edit)
    for path, edits in by_file.items():
        file = Path(path)
        with file.open(encoding="utf-8", newline="") as handle:
            raw = handle.read()
        bom = "﻿" if raw.startswith("﻿") else ""
        spans = YamlSpans(raw)
        text = spans.text
        for edit in _last_first(edits):
            start = spans.offset(edit.span.line, edit.span.column)
            end = spans.offset(edit.span.end_line, edit.span.end_column)
            text = text[:start] + plan.new_name + text[end:]
        with file.open("w", encoding="utf-8", newline="") as handle:
            handle.write(bom + text)
    return sorted(by_file)


def _last_first(edits: Sequence[RenameEdit]) -> list[RenameEdit]:
    """Edits from the end of the file back, so each one's offsets are still those of the file as read."""
    return sorted(edits, key=lambda edit: (edit.span.line, edit.span.column), reverse=True)
