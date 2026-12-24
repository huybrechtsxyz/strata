#!/usr/bin/env python3
"""Tests for `strata.controllers.graph_spans`: which text of a file each graph edge and document name covers."""

from pathlib import Path

import pytest

from strata.controllers.graph_controller import GraphEdge, GraphNode
from strata.controllers.graph_spans import edge_spans, name_spans
from strata.utils.yaml_spans import Span

DEPLOYMENT = """kind: deployment
meta:
  name: prd
spec:
  workspace: core
  environment: "env-prd"
  description: runs core-api and core
  variables:
    - key: image
      store: artifact
      value: api
    - key: both
      value: ${value:module.api.image} and ${value:module.api.port} $${value:module.api.x}
    - key: art
      value: ${artifact:web.image_ref} ${value:artifact.web.image_tag}
"""

VERSION = """kind: version
meta:
  name: prd
spec:
  pins:
    charts:
      authentik: 2024.1.0
"""


@pytest.fixture
def files(tmp_path: Path) -> dict[str, str]:
    (tmp_path / "deployment.yaml").write_text(DEPLOYMENT, encoding="utf-8")
    (tmp_path / "version.yaml").write_text(VERSION, encoding="utf-8")
    return {"deployment": str(tmp_path / "deployment.yaml"), "version": str(tmp_path / "version.yaml")}


def _edge(path: str, location: str, kind: str, name: str, via: str = "reference", source=("deployment", "prd")):
    return GraphEdge(
        source_kind=source[0],
        source_name=source[1],
        source_path=path,
        location=location,
        target_kind=kind,
        target_name=name,
        resolved=True,
        via=via,  # type: ignore[arg-type]
    )


def _covered(span: Span | None, text: str) -> str | None:
    if span is None:
        return None
    assert span.line == span.end_line
    return text.splitlines()[span.line - 1][span.column - 1 : span.end_column - 1]


def test_a_reference_covers_the_value_naming_the_target(files):
    [workspace, environment] = edge_spans(
        [
            _edge(files["deployment"], "spec.workspace", "workspace", "core"),
            _edge(files["deployment"], "spec.environment", "environment", "env-prd"),
        ]
    )
    assert _covered(workspace, DEPLOYMENT) == "core"
    assert workspace == Span(5, 14, 5, 18)
    assert _covered(environment, DEPLOYMENT) == "env-prd"


def test_a_name_inside_a_longer_value_covers_the_name_alone(files):
    [span] = edge_spans([_edge(files["deployment"], "spec.description", "workspace", "core")])
    # `core-api` holds `core` but is another name: the standalone `core` is the one.
    assert span == Span(7, 34, 7, 38)


def test_a_value_that_does_not_name_the_target_has_no_span(files):
    # As after an `extends` merge shifted a list, or a field inherited from a base.
    spans = edge_spans(
        [
            _edge(files["deployment"], "spec.workspace", "workspace", "edge"),
            _edge(files["deployment"], "spec.tenant", "tenant", "acme"),
            _edge(files["deployment"], "spec.workspace", "workspace", "core", source=("deployment", "tst")),
        ]
    )
    assert spans == [None, None, None]


def test_a_store_reference_covers_the_artifact_name(files):
    [span] = edge_spans([_edge(files["deployment"], "spec.variables.0.value", "artifact", "api", via="store")])
    assert _covered(span, DEPLOYMENT) == "api"


def test_tokens_cover_the_whole_token_in_order_and_skip_an_escaped_one(files):
    location = "spec.variables.1.value"
    first, second, third = edge_spans(
        [
            _edge(files["deployment"], location, "module", "api", via="token"),
            _edge(files["deployment"], location, "module", "api", via="token"),
            _edge(files["deployment"], location, "module", "api", via="token"),
        ]
    )
    assert _covered(first, DEPLOYMENT) == "${value:module.api.image}"
    assert _covered(second, DEPLOYMENT) == "${value:module.api.port}"
    assert third is None  # `$${...}` is escaped: no token, no third span


def test_artifact_tokens_of_both_forms(files):
    location = "spec.variables.2.value"
    first, second = edge_spans(
        [
            _edge(files["deployment"], location, "artifact", "web", via="token"),
            _edge(files["deployment"], location, "artifact", "web", via="token"),
        ]
    )
    assert _covered(first, DEPLOYMENT) == "${artifact:web.image_ref}"
    assert _covered(second, DEPLOYMENT) == "${value:artifact.web.image_tag}"


def test_a_pin_covers_its_key(files):
    [span] = edge_spans(
        [
            _edge(
                files["version"],
                "spec.pins.charts.authentik",
                "module",
                "authentik",
                via="pin",
                source=("version", "prd"),
            )
        ]
    )
    assert _covered(span, VERSION) == "authentik"


def test_an_unreadable_file_has_no_spans(tmp_path):
    assert edge_spans([_edge(str(tmp_path / "missing.yaml"), "spec.workspace", "workspace", "core")]) == [None]


def test_name_spans_cover_each_documents_meta_name(files, tmp_path):
    def node(kind: str, name: str, path: str) -> GraphNode:
        return GraphNode(kind=kind, name=name, source_path=path, in_count=0, out_count=0)

    spans = name_spans(
        [
            node("deployment", "prd", files["deployment"]),
            node("version", "prd", files["version"]),
            node("deployment", "tst", files["deployment"]),
            node("deployment", "prd", str(tmp_path / "missing.yaml")),
        ]
    )
    assert spans == [Span(3, 9, 3, 12), Span(3, 9, 3, 12), None, None]


def test_a_short_form_covers_the_short_value(tmp_path):
    text = "kind: workspace\nmeta:\n  name: main\nspec:\n  providers:\n    - azure-main\n    - other\n"
    path = tmp_path / "workspace.yaml"
    path.write_text(text, encoding="utf-8")
    source = ("workspace", "main")
    hit, miss = edge_spans(
        [
            _edge(str(path), "spec.providers.0.provider", "provider", "azure-main", source=source),
            _edge(str(path), "spec.providers.1.provider", "provider", "azure-main", source=source),
        ]
    )
    assert _covered(hit, text) == "azure-main"
    assert miss is None  # the short value there names another provider
