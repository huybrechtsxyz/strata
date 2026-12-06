#!/usr/bin/env python3
"""Tests for the graph queries: `graph edges --from/--to/--depth/--via` and `graph reach` (docs/design/graph-command.md)."""

from pathlib import Path

import pytest

from strata.controllers.graph_controller import GraphEdge
from strata.controllers.graph_query import NodeSpec, parse_node_spec, query_edges, reach
from strata.controllers.solution_context import open_solution
from strata.utils.errors import UsageError


def _edge(source: str, target: str, *, via: str = "reference", resolved: bool = True) -> GraphEdge:
    source_kind, source_name = source.split("/")
    target_kind, target_name = target.split("/")
    return GraphEdge(
        source_kind=source_kind,
        source_name=source_name,
        source_path=f"{source_name}.yaml",
        location="spec.x",
        target_kind=target_kind,
        target_name=target_name,
        resolved=resolved,
        via=via,  # type: ignore[arg-type]
    )


# deployment/d -> environment/e -> artifact/a ; deployment/d -> version/v -pin-> artifact/a ; e -> tenant/ghost
EDGES = [
    _edge("deployment/d", "environment/e"),
    _edge("deployment/d", "version/v"),
    _edge("environment/e", "artifact/a", via="store"),
    _edge("version/v", "artifact/a", via="pin"),
    _edge("environment/e", "tenant/ghost", resolved=False),
]


def _pairs(found):
    return [(f"{e.source_kind}/{e.source_name}", f"{e.target_kind}/{e.target_name}", level) for e, level in found]


def test_a_spec_is_a_kind_or_a_kind_and_name():
    assert parse_node_spec("artifact") == NodeSpec("artifact")
    assert parse_node_spec("artifact/api") == NodeSpec("artifact", "api")


@pytest.mark.parametrize("text", ["artefact/api", "artifact/", ""])
def test_a_bad_spec_is_a_usage_error(text):
    with pytest.raises(UsageError):
        parse_node_spec(text)


def test_to_selects_the_edges_pointing_at_the_document():
    assert _pairs(query_edges(EDGES, to_spec=NodeSpec("artifact", "a"))) == [
        ("environment/e", "artifact/a", 1),
        ("version/v", "artifact/a", 1),
    ]


def test_from_with_depth_follows_resolved_targets_level_by_level():
    found = query_edges(EDGES, from_spec=NodeSpec("deployment", "d"), depth=2)

    assert _pairs(found) == [
        ("deployment/d", "environment/e", 1),
        ("deployment/d", "version/v", 1),
        ("environment/e", "artifact/a", 2),
        ("version/v", "artifact/a", 2),
        ("environment/e", "tenant/ghost", 2),
    ]


def test_to_with_depth_walks_backward():
    found = query_edges(EDGES, to_spec=NodeSpec("artifact", "a"), depth=2)

    assert _pairs(found)[2:] == [("deployment/d", "environment/e", 2), ("deployment/d", "version/v", 2)]


def test_via_restricts_the_edges_before_the_walk():
    """Without its pin edge, `version/v` is not on any `store` path: the walk never reaches it."""
    found = query_edges(EDGES, from_spec=NodeSpec("deployment"), depth=3, via=frozenset({"reference", "store"}))

    assert [pair[:2] for pair in _pairs(found)] == [
        ("deployment/d", "environment/e"),
        ("deployment/d", "version/v"),
        ("environment/e", "artifact/a"),
        ("environment/e", "tenant/ghost"),
    ]


def test_a_cycle_ends():
    cycle = [_edge("deployment/a", "deployment/b"), _edge("deployment/b", "deployment/a")]

    assert len(query_edges(cycle, from_spec=NodeSpec("deployment", "a"), depth=10)) == 2


def test_from_and_to_together_select_the_edges_between_them():
    found = query_edges(EDGES, from_spec=NodeSpec("version"), to_spec=NodeSpec("artifact"))

    assert _pairs(found) == [("version/v", "artifact/a", 1)]
    with pytest.raises(UsageError):
        query_edges(EDGES, from_spec=NodeSpec("version"), to_spec=NodeSpec("artifact"), depth=2)


_HEADER = "apiVersion: strata.huybrechts.xyz/v2\nkind: {kind}\nmeta:\n  name: {name}\nspec:\n"


def _write(root: Path, relative: str, kind: str, name: str, spec: str) -> None:
    (root / relative).write_text(_HEADER.format(kind=kind, name=name) + spec, encoding="utf-8")


def _solution(tmp_path: Path) -> Path:
    root = tmp_path / "sln"
    root.mkdir()
    (root / "strata.yaml").write_text(_HEADER.format(kind="solution", name="s") + "  {}\n", encoding="utf-8")
    _write(root, "provider.yaml", "provider", "p1", "  type: local\n  region: local\n")
    _write(root, "env-base.yaml", "environment", "env-base", "  partial: true\n")
    _write(root, "environment.yaml", "environment", "prd", "  extends: env-base\n")
    _write(
        root,
        "workspace.yaml",
        "workspace",
        "main",
        "  providers:\n    - p1\n  provisioners:\n    - name: tf\n      tool: terraform\n"
        "      source:\n        source_path: infra\n",
    )
    _write(root, "base.yaml", "deployment", "base", "  partial: true\n  workspace: main\n")
    _write(root, "app.yaml", "deployment", "app", "  extends: base\n  environments:\n    - prd\n    - ghost\n")
    _write(root, "spare.yaml", "module", "spare", "  type: compose\n  source:\n    source_path: spare\n")
    return root


def test_reach_follows_the_resolved_chain_and_lists_a_missing_name(tmp_path):
    """`app` reaches its base and the base's workspace (through `extends`), the provider, its environment and that
    one's base; `ghost` is listed unresolved; `spare` is not reached."""
    index = open_solution(_solution(tmp_path)).controller.index

    found = [(r.kind, r.name, r.entry is not None) for r in reach(index, "app")]

    assert found == [
        ("deployment", "base", True),
        ("environment", "env-base", True),
        ("environment", "ghost", False),
        ("environment", "prd", True),
        ("provider", "p1", True),
        ("workspace", "main", True),
    ]


def test_reach_answers_for_a_partial_deployment(tmp_path):
    index = open_solution(_solution(tmp_path)).controller.index

    assert [(r.kind, r.name) for r in reach(index, "base")] == [("provider", "p1"), ("workspace", "main")]


def test_reach_of_an_unknown_deployment_is_a_usage_error(tmp_path):
    index = open_solution(_solution(tmp_path)).controller.index

    with pytest.raises(UsageError, match="Deployments: app, base"):
        reach(index, "nope")
