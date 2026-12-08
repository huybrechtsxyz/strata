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

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from strata.controllers.conditional_references import EdgeVia, conditional_references
from strata.controllers.deployment_resolution import deployment_of
from strata.controllers.references import references_in
from strata.controllers.solution_controller import DocumentIndex, IndexEntry
from strata.controllers.version_pins import services_by_name
from strata.models.common_models import PlatformBaseModel, PlatformKind
from strata.models.deployment_model import DeploymentModel
from strata.models.reference_fields import extract_references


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


@dataclass(frozen=True)
class GraphNode:
    """One indexed document, with how many edges leave it and point at it (docs/design/graph-command.md, Nodes).

    Listed whether or not it has an edge, so a document nothing names and that names nothing is visible. A
    dangling target is not a node: it is an edge with `resolved: false`.
    """

    kind: str
    name: str
    source_path: str
    in_count: int
    """Edges pointing at this document, whatever their `via`."""
    out_count: int
    """Edges this document declares, resolved or not, whatever their `via`."""
    tenant: str | None = None
    """A deployment's resolved `spec.tenant`, a tenant document's own name (not a partial base's); else, or while it
    holds `${`, `None`."""
    tenants: tuple[str, ...] = ()
    """The tenants of the deployable deployments that reach this document, sorted."""
    partial: bool = False
    """`partial: true` as written: a base others `extends`."""
    layers: tuple[str, dict[str, str]] | None = None
    """`(convention, {segment: value})` its directory gives under `spec.paths`; `None` outside every convention."""
    labels: dict[str, Any] | None = None
    """`meta.labels` as written."""
    tags: list[Any] | None = None
    """`meta.tags` as written."""
    unreferenced: str | None = None
    """The cleanup reason `strata graph unreferenced` gives it, or `None`."""


__all__ = ["EdgeVia", "GraphEdge", "GraphNode", "build_nodes", "build_reference_graph"]


def build_reference_graph(index: DocumentIndex, *, conditional: bool = False) -> list[GraphEdge]:
    """Return every cross-document reference edge in `index`.

    With `conditional`, also the references no annotation carries
    (`conditional_references`): `store: artifact` variables (`via="store"`),
    `${artifact:}` and `${value:}` tokens (`token`) and version pins (`pin`),
    each read from the document as written; a `store` name a parameter set
    fills in is read from the resolved document. Off by default: reachability
    (`document_reachability`) reads the annotated edges only, since a pin
    does not deploy what it names, and it follows `${value:}` tokens itself.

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
    services = services_by_name(index) if conditional else {}
    for entry in index.all():
        found = _references(entry.model)
        if entry.written is not None:
            # The fields resolution emptied: named as written, nothing in the resolved document.
            filled = {path for path, _kind, _location, _name in found}
            found += [ref for ref in _references(entry.written) if ref[0] not in filled]
        for _path, kind, location, name in found:
            edges.append(_edge(index, entry, location, kind.value, name, "reference"))
        if conditional:
            resolved = entry.model if entry.written is not None else None
            for reference in conditional_references(entry.as_written, services, resolved=resolved):
                edges.append(_edge(index, entry, reference.location, reference.kind, reference.name, reference.via))
    return edges


def build_nodes(
    index: DocumentIndex,
    edges: list[GraphEdge],
    *,
    resolved: Mapping[str, DeploymentModel] | None = None,
    tenants: Mapping[tuple[str, str], list[str]] | None = None,
    layers: Mapping[tuple[str, str], tuple[str, dict[str, str]]] | None = None,
    unreferenced: Mapping[tuple[str, str], str] | None = None,
) -> list[GraphNode]:
    """Every indexed document, sorted by kind and name, with its in/out counts over `edges` and what a view groups
    it by (docs/work/graph-view-grouping.md D7).

    An edge counts once per occurrence: a document naming the same target from two fields counts twice, as
    `graph edges` lists it twice. `resolved` (the deployments' resolved chains) gives a deployment's tenant;
    `tenants`, `layers` and `unreferenced` are looked up by `(kind, name)`, each `None` for none.
    """
    ins: dict[tuple[str, str], int] = {}
    outs: dict[tuple[str, str], int] = {}
    for edge in edges:
        outs[(edge.source_kind, edge.source_name)] = outs.get((edge.source_kind, edge.source_name), 0) + 1
        if edge.resolved:
            ins[(edge.target_kind, edge.target_name)] = ins.get((edge.target_kind, edge.target_name), 0) + 1
    entries = sorted(index.all(), key=lambda entry: (entry.ref.kind.value, entry.ref.name))
    nodes = []
    for entry in entries:
        key = (entry.ref.kind.value, entry.ref.name)
        meta = getattr(entry.as_written, "meta", None)
        nodes.append(
            GraphNode(
                kind=key[0],
                name=key[1],
                source_path=str(entry.source),
                in_count=ins.get(key, 0),
                out_count=outs.get(key, 0),
                tenant=_tenant(entry, resolved or {}),
                tenants=tuple((tenants or {}).get(key, ())),
                partial=bool(getattr(getattr(entry.as_written, "spec", None), "partial", False)),
                layers=(layers or {}).get(key),
                labels=getattr(meta, "labels", None),
                tags=getattr(meta, "tags", None),
                unreferenced=(unreferenced or {}).get(key),
            )
        )
    return nodes


def _tenant(entry: IndexEntry, resolved: Mapping[str, DeploymentModel]) -> str | None:
    """A deployment's tenant once resolved, a tenant document's own name; `None` for a value still templated, and
    for a partial tenant base, which is no tenant until a tenant extends it."""
    if entry.ref.kind is PlatformKind.TENANT:
        return None if getattr(getattr(entry.as_written, "spec", None), "partial", False) else entry.ref.name
    if entry.ref.kind is not PlatformKind.DEPLOYMENT:
        return None
    deployment = deployment_of(entry, resolved)
    tenant = deployment.spec.tenant if deployment is not None else None
    return tenant if tenant and "${" not in tenant else None


def _references(model: PlatformBaseModel) -> list[tuple[str, PlatformKind, str, str]]:
    """`(rule path, target kind, location, name)` of every document reference `model` holds, in field order."""
    return [
        (rule.path, rule.kind, location, name)
        for rule in extract_references(type(model))
        if rule.kind is not None
        for location, name in references_in(model, rule.path)
    ]


_KIND_VALUES = frozenset(kind.value for kind in PlatformKind)


def _edge(index: DocumentIndex, entry: IndexEntry, location: str, kind: str, name: str, via: EdgeVia) -> GraphEdge:
    """An edge from `entry`. A `${value:}` token may name a kind strata does not know: never resolved."""
    return GraphEdge(
        source_kind=entry.ref.kind.value,
        source_name=entry.ref.name,
        source_path=str(entry.source),
        location=location,
        target_kind=kind,
        target_name=name,
        resolved=kind in _KIND_VALUES and name in index.names_of(PlatformKind(kind)),
        via=via,
    )
