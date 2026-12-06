#!/usr/bin/env python3
"""Building the cross-document reference graph — every edge, not just the broken ones.

`strata.controllers.references.validate_references` walks the same data and
stops at the interesting subset for validation: references that do *not*
resolve. A graph needs the opposite bias — every edge, resolved or not — so a
consumer (the `graph` command, an eventual VS Code tree view) can render the
whole shape of a solution rather than only its defects.

Reuses `extract_references()`/`references_in()` unchanged (the same field
metadata and value-walk `validate_references` uses) rather than re-deriving
reference locations a second way — two independently-maintained walks over
the same models is exactly the drift `reference_fields.py`'s own docstring
describes replacing.

An environment or tenant resolved through `extends` or `${param:}` is indexed
as what resolution made of it, which no longer names its base or its parameter
sets. Those edges are read from the document as written (`IndexEntry.written`);
every other field from the resolved document, since a template keeps fields
such as a tenant's `environments` untyped as written and names their targets
only once its values are substituted.
"""

from dataclasses import dataclass
from typing import Literal

from strata.controllers.references import references_in
from strata.controllers.solution_controller import DocumentIndex, IndexEntry
from strata.models.common_models import PlatformBaseModel, PlatformKind
from strata.models.reference_fields import extract_references

#: How an edge was found (docs/work/graph-queries.md, G1): `reference`, a field annotated `References(kind)`;
#: `store`, a `store: artifact` variable; `pin`, a version document's pin; `token`, a `${value:}` or `${artifact:}`
#: token in a string. Only `reference` edges are built so far; the others come with the conditional edges (G2).
EdgeVia = Literal["reference", "store", "pin", "token"]


@dataclass(frozen=True)
class GraphEdge:
    """One reference, from the document that declared it to what it names.

    `resolved` is computed against the index at build time rather than left
    for a consumer to re-derive — a tree view wants to colour a dangling
    reference immediately, not reimplement the lookup.

    `via` says how the edge was found (`EdgeVia`), so a consumer can tell a
    field that is always a reference from one that is a reference only by
    what a sibling says, or a name inside a string.
    """

    source_kind: str
    source_name: str
    source_path: str
    location: str
    target_kind: str
    target_name: str
    resolved: bool
    via: EdgeVia = "reference"


def build_reference_graph(index: DocumentIndex) -> list[GraphEdge]:
    """Return every cross-document reference edge in `index`.

    For a resolved environment or tenant, the fields resolution empties
    (`extends`, `meta.params`) are read from the document as written, so the
    edge to its base and to its parameter sets is drawn; every other field is
    read from the resolved document, as for any other document.

    Remote references (`RemoteReference`, `rule.kind is None`) are omitted —
    a remote names an entry in the solution manifest, not a document in this
    graph, and `resolved` would need a second, unrelated lookup to mean
    anything.

    Args:
        index: The loaded `DocumentIndex` (Phase 1 schema validation only —
            a document that failed to load was never added, so it simply
            contributes no edges, the same degradation `validate_references`
            relies on).

    Returns:
        Edges in discovery order, matching `index.all()` — stable for a
        consumer that diffs two runs, and not sorted for the same reason
        `Diagnostics` is not: findings about one document stay adjacent to
        where they were found.
    """
    edges: list[GraphEdge] = []
    for entry in index.all():
        found = _references(entry.model)
        if entry.written is not None:
            # The fields resolution emptied: named as written, nothing in the resolved document.
            filled = {path for path, _kind, _location, _name in found}
            found += [ref for ref in _references(entry.written) if ref[0] not in filled]
        for _path, kind, location, name in found:
            edges.append(_edge(index, entry, location, kind, name))
    return edges


def _references(model: PlatformBaseModel) -> list[tuple[str, PlatformKind, str, str]]:
    """`(rule path, target kind, location, name)` of every document reference `model` holds, in field order."""
    return [
        (rule.path, rule.kind, location, name)
        for rule in extract_references(type(model))
        if rule.kind is not None
        for location, name in references_in(model, rule.path)
    ]


def _edge(index: DocumentIndex, entry: IndexEntry, location: str, kind: PlatformKind, name: str) -> GraphEdge:
    return GraphEdge(
        source_kind=entry.ref.kind.value,
        source_name=entry.ref.name,
        source_path=str(entry.source),
        location=location,
        target_kind=kind.value,
        target_name=name,
        resolved=name in index.names_of(kind),
        via="reference",
    )
