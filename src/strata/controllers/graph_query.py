#!/usr/bin/env python3
"""Questions asked of the reference graph (docs/design/graph-command.md, Queries and Reach).

- `query_edges()`: the edges of `strata graph edges --from/--to/--depth/--via`, a walk over the edges as
  `build_reference_graph()` draws them, `extends` and pins included as edges of their own.
- `reach()`: `strata graph reach DEPLOYMENT`, what one deployment reaches the way `reached_documents()` judges
  every deployable deployment: through its resolved chain (`extends` and tenant defaults folded), annotated
  references and `${value:}` tokens, without pins (a pin does not deploy what it names).
"""

from dataclasses import dataclass

from strata.controllers.conditional_references import EdgeVia
from strata.controllers.deployment_resolution import resolve_deployment_chains
from strata.controllers.document_reachability import Node, entry_of, reference_edges, walk_references
from strata.controllers.graph_controller import GraphEdge
from strata.controllers.solution_controller import DocumentIndex, IndexEntry
from strata.models.common_models import PlatformKind
from strata.utils.errors import UsageError

_KINDS = sorted(kind.value for kind in PlatformKind)


@dataclass(frozen=True)
class NodeSpec:
    """`kind` or `kind/name`, as `--from` and `--to` take it: every document of a kind, or one."""

    kind: str
    name: str | None = None

    def matches(self, kind: str, name: str) -> bool:
        return kind == self.kind and (self.name is None or name == self.name)

    def __str__(self) -> str:
        return self.kind if self.name is None else f"{self.kind}/{self.name}"


def parse_node_spec(text: str) -> NodeSpec:
    """`kind` or `kind/name`. An unknown kind is a usage error: a typo must not read as "nothing points at it"."""
    kind, separator, name = text.partition("/")
    if kind not in _KINDS:
        raise UsageError(f"'{text}': unknown kind '{kind}'. Kinds: {', '.join(_KINDS)}.")
    if separator and not name:
        raise UsageError(f"'{text}': give a name after the '/', or the kind alone.")
    return NodeSpec(kind=kind, name=name or None)


def spec_is_known(index: DocumentIndex, edges: list[GraphEdge], spec: NodeSpec) -> bool:
    """Whether `spec` names an indexed document or an edge's target (a dangling one included)."""
    names = index.names_of(PlatformKind(spec.kind))
    if names if spec.name is None else spec.name in names:
        return True
    return any(spec.matches(edge.target_kind, edge.target_name) for edge in edges)


def query_edges(
    edges: list[GraphEdge],
    *,
    from_spec: NodeSpec | None = None,
    to_spec: NodeSpec | None = None,
    depth: int = 1,
    via: frozenset[EdgeVia] | None = None,
) -> list[tuple[GraphEdge, int]]:
    """The edges a query selects, each with the level it was found at (1: touching the spec itself).

    `via` restricts the edges first, so a walk follows only those. `--from` walks forward: level 2 is the edges
    leaving what level 1 points at (resolved targets only; a dangling one has no edges). `--to` walks backward:
    level 2 is the edges pointing at what points at the spec. A document is expanded once, so a cycle ends.
    `--from` and `--to` together select the edges between the two, at level 1 only. Neither: every edge, at 1.

    Raises:
        UsageError: `depth` below 1, or above 1 with both specs given.
    """
    if depth < 1:
        raise UsageError("--depth must be 1 or more.")
    if from_spec is not None and to_spec is not None and depth != 1:
        raise UsageError("--depth walks from --from or from --to, not both: give one of them.")
    chosen = [edge for edge in edges if via is None or edge.via in via]
    if from_spec is not None and to_spec is not None:
        return [
            (edge, 1)
            for edge in chosen
            if from_spec.matches(edge.source_kind, edge.source_name)
            and to_spec.matches(edge.target_kind, edge.target_name)
        ]
    if from_spec is None and to_spec is None:
        return [(edge, 1) for edge in chosen]

    forward = from_spec is not None
    spec = from_spec if forward else to_spec
    assert spec is not None

    def near(edge: GraphEdge) -> tuple[str, str]:
        return (edge.source_kind, edge.source_name) if forward else (edge.target_kind, edge.target_name)

    def far(edge: GraphEdge) -> tuple[str, str]:
        return (edge.target_kind, edge.target_name) if forward else (edge.source_kind, edge.source_name)

    found: list[tuple[GraphEdge, int]] = []
    expanded: set[tuple[str, str]] = set()
    frontier = {near(edge) for edge in chosen if spec.matches(*near(edge))}
    for level in range(1, depth + 1):
        if not frontier:
            break
        expanded |= frontier
        selected = [edge for edge in chosen if near(edge) in frontier]
        found.extend((edge, level) for edge in selected)
        frontier = {far(edge) for edge in selected if edge.resolved} - expanded
    return found


@dataclass(frozen=True)
class Reached:
    """One document a deployment reaches. `entry` is `None` for a name nothing indexes."""

    kind: str
    name: str
    entry: IndexEntry | None


def reach(index: DocumentIndex, deployment: str) -> list[Reached]:
    """What deployment `deployment` reaches (itself left out), sorted by kind and name.

    Any deployment, partial or without a workspace: asking what a base reaches is a fair question. A
    deployment that did not resolve is walked as written.

    Raises:
        UsageError: No deployment by that name is indexed.
    """
    if index.get(PlatformKind.DEPLOYMENT, deployment) is None:
        names = ", ".join(sorted(index.names_of(PlatformKind.DEPLOYMENT))) or "none"
        raise UsageError(f"No deployment named '{deployment}' is indexed. Deployments: {names}.")
    resolved, _ = resolve_deployment_chains(index)
    root: Node = (PlatformKind.DEPLOYMENT.value, deployment)
    reached = walk_references(index, reference_edges(index, resolved), [root]) - {root}
    return [Reached(kind=kind, name=name, entry=entry_of(index, (kind, name))) for kind, name in sorted(reached)]
