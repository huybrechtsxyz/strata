#!/usr/bin/env python3
"""Tests for the cross-document reference graph."""

from pathlib import Path

from strata.controllers.deployment_resolution import resolve_deployment_chains
from strata.controllers.document_reachability import tenants_reaching
from strata.controllers.graph_controller import build_nodes, build_reference_graph
from strata.controllers.semantic_checks import document_layers, path_convention_levels
from strata.controllers.solution_context import open_solution

MANIFEST = """apiVersion: strata.huybrechts.xyz/v2
kind: solution
meta:
  name: test-solution
spec:
  remotes:
    - name: infra
      type: git
      url: https://example.com/infra.git
      reference: v1.0.0
"""

PROVIDER = """apiVersion: strata.huybrechts.xyz/v2
kind: provider
meta:
  name: azure-main
spec:
  type: azure
  region: westeurope
"""

WORKSPACE = """apiVersion: strata.huybrechts.xyz/v2
kind: workspace
meta:
  name: main
spec:
  providers:
    - {provider}
  provisioners:
    - name: tf
      tool: terraform
      source:
        remote: {remote}
        source_path: terraform/main
"""


def _solution(tmp_path: Path, *, provider: str = "azure-main", remote: str = "infra") -> Path:
    root = tmp_path / "sln"
    root.mkdir()
    (root / "strata.yaml").write_text(MANIFEST, encoding="utf-8")
    (root / "provider.yaml").write_text(PROVIDER, encoding="utf-8")
    (root / "workspace.yaml").write_text(WORKSPACE.format(provider=provider, remote=remote), encoding="utf-8")
    return root


def test_resolved_reference_is_an_edge(tmp_path):
    """A provider the workspace names and that exists produces a resolved edge."""
    context = open_solution(_solution(tmp_path))
    assert context.diagnostics.ok, context.diagnostics.messages()

    edges = build_reference_graph(context.controller.index)

    provider_edges = [e for e in edges if e.target_kind == "provider"]
    assert len(provider_edges) == 1
    edge = provider_edges[0]
    assert edge.source_kind == "workspace"
    assert edge.source_name == "main"
    assert edge.target_name == "azure-main"
    assert edge.location == "spec.providers.0.provider"
    assert edge.resolved is True


def test_unresolved_reference_is_still_an_edge(tmp_path):
    """A dangling reference is shown, not dropped — that is the point of a graph."""
    context = open_solution(_solution(tmp_path, provider="does-not-exist"))
    assert context.diagnostics.ok, context.diagnostics.messages()  # Phase 1 only; names aren't checked yet

    edges = build_reference_graph(context.controller.index)

    provider_edges = [e for e in edges if e.target_kind == "provider"]
    assert len(provider_edges) == 1
    assert provider_edges[0].target_name == "does-not-exist"
    assert provider_edges[0].resolved is False


def test_remote_references_are_excluded(tmp_path):
    """`RemoteReference` fields name a manifest remote, not a document — not part of this graph."""
    context = open_solution(_solution(tmp_path))
    assert context.diagnostics.ok, context.diagnostics.messages()

    edges = build_reference_graph(context.controller.index)

    assert not any(e.location.endswith("remote") for e in edges)


def test_edges_carry_the_source_file_path(tmp_path):
    """A consumer needs to jump to the declaring file, not just its identity."""
    root = _solution(tmp_path)
    context = open_solution(root)

    edges = build_reference_graph(context.controller.index)

    workspace_edges = [e for e in edges if e.source_kind == "workspace"]
    assert workspace_edges
    assert all(Path(e.source_path) == root / "workspace.yaml" for e in workspace_edges)


def test_no_references_is_an_empty_list(tmp_path):
    """A solution with nothing but a provider has no edges at all."""
    root = tmp_path / "sln"
    root.mkdir()
    (root / "strata.yaml").write_text(MANIFEST, encoding="utf-8")
    (root / "provider.yaml").write_text(PROVIDER, encoding="utf-8")
    context = open_solution(root)

    assert build_reference_graph(context.controller.index) == []


def test_deployment_provider_binding_is_an_edge(tmp_path):
    """A deployment's provider binding is a reference like any other — shown, resolved or not."""
    root = _solution(tmp_path)
    (root / "provider-other.yaml").write_text(PROVIDER.replace("azure-main", "azure-other"), encoding="utf-8")
    (root / "workspace.yaml").write_text(
        WORKSPACE.format(provider="azure-main", remote="infra").replace(
            "    - azure-main\n", "    - {slot: azure, provider: azure-main}\n"
        ),
        encoding="utf-8",
    )
    (root / "deployment.yaml").write_text(
        "apiVersion: strata.huybrechts.xyz/v2\nkind: deployment\nmeta:\n  name: north\nspec:\n"
        "  workspace: main\n  environments: [prd]\n"
        "  providers:\n    - {slot: azure, provider: azure-other}\n    - {slot: dns, provider: ghost}\n",
        encoding="utf-8",
    )

    edges = build_reference_graph(open_solution(root).controller.index)

    bindings = [e for e in edges if e.source_kind == "deployment" and e.target_kind == "provider"]
    assert {(e.location, e.target_name, e.resolved) for e in bindings} == {
        ("spec.providers.0.provider", "azure-other", True),
        ("spec.providers.1.provider", "ghost", False),
    }


def test_deployment_asset_binding_is_an_edge(tmp_path):
    """An asset binding is a reference like any other — shown, resolved or not."""
    root = _solution(tmp_path)
    (root / "asset.yaml").write_text(
        "apiVersion: strata.huybrechts.xyz/v2\nkind: asset\nmeta:\n  name: contoso-api\nspec:\n  source_path: api\n",
        encoding="utf-8",
    )
    (root / "deployment.yaml").write_text(
        "apiVersion: strata.huybrechts.xyz/v2\nkind: deployment\nmeta:\n  name: north\nspec:\n"
        "  workspace: main\n  environments: [prd]\n"
        "  assets:\n    - {slot: api, asset: contoso-api}\n    - {slot: certs, asset: ghost}\n",
        encoding="utf-8",
    )

    edges = build_reference_graph(open_solution(root).controller.index)

    bindings = [e for e in edges if e.source_kind == "deployment" and e.target_kind == "asset"]
    assert {(e.location, e.target_name, e.resolved) for e in bindings} == {
        ("spec.assets.0.asset", "contoso-api", True),
        ("spec.assets.1.asset", "ghost", False),
    }


# ---------------------------------------------------------------------------
# Resolved environments and tenants: the edges resolution drops (docs/design/graph-command.md, Edges)
# ---------------------------------------------------------------------------

_HEADER = "apiVersion: strata.huybrechts.xyz/v2\nkind: {kind}\nmeta:\n  name: {name}\n{meta}spec:\n{spec}"


def _documents(tmp_path: Path, documents: list[tuple[str, str, str, str]]):
    """Open a solution of `(kind, name, spec, meta)` documents, each in its own file."""
    root = tmp_path / "sln"
    root.mkdir()
    (root / "strata.yaml").write_text(MANIFEST, encoding="utf-8")
    for kind, name, spec, meta in documents:
        text = _HEADER.format(kind=kind, name=name, meta=meta, spec=spec)
        (root / f"{kind}-{name}.yaml").write_text(text, encoding="utf-8")
    context = open_solution(root)
    assert context.diagnostics.ok, context.diagnostics.messages()
    return context


def _edges_from(context, kind: str, name: str) -> list[tuple[str, str, str]]:
    return [
        (edge.location, edge.target_kind, edge.target_name)
        for edge in build_reference_graph(context.controller.index)
        if (edge.source_kind, edge.source_name) == (kind, name)
    ]


def test_a_resolved_environment_keeps_its_extends_edge(tmp_path):
    """Resolution indexes `prd` without `extends`; the edge to its base is read from the file."""
    context = _documents(
        tmp_path,
        [
            ("environment", "base", "  partial: true\n", ""),
            ("environment", "prd", "  extends: base\n", ""),
        ],
    )

    assert _edges_from(context, "environment", "prd") == [("spec.extends", "environment", "base")]


def test_a_resolved_environment_keeps_its_parameter_set_edges(tmp_path):
    context = _documents(
        tmp_path,
        [
            ("parameterset", "c1", "  values: { code: c1 }\n", ""),
            ("environment", "prd", "  {}\n", "  params: { customer: c1 }\n"),
        ],
    )

    assert _edges_from(context, "environment", "prd") == [("meta.params.customer", "parameterset", "c1")]


def test_a_resolved_tenant_keeps_extends_and_reads_its_environments_once(tmp_path):
    """`extends` comes from the file; `environments` from the resolved tenant, so no target is drawn twice."""
    context = _documents(
        tmp_path,
        [
            ("environment", "prd", "  {}\n", ""),
            ("tenant", "base", "  partial: true\n  display_name: Base\n  geographies: [europe]\n", ""),
            ("tenant", "acme", "  extends: base\n  environments: [prd]\n", ""),
        ],
    )

    edges = _edges_from(context, "tenant", "acme")
    assert ("spec.extends", "tenant", "base") in edges
    assert [edge for edge in edges if edge[1] == "environment"] == [("spec.environments.0", "environment", "prd")]


def test_a_template_tenant_names_its_environments_as_resolved_never_as_a_token(tmp_path):
    """A template keeps `environments` untyped as written: the substituted name is the edge, not `${param:}`."""
    context = _documents(
        tmp_path,
        [
            ("parameterset", "c1", "  values: { env: prd }\n", ""),
            ("environment", "prd", "  {}\n", ""),
            (
                "tenant",
                "acme",
                "  display_name: Acme\n  geographies: [europe]\n  environments: ['${param:customer.env}']\n",
                "  params: { customer: c1 }\n",
            ),
        ],
    )

    edges = _edges_from(context, "tenant", "acme")
    assert ("meta.params.customer", "parameterset", "c1") in edges
    assert ("spec.environments.0", "environment", "prd") in edges
    assert not [edge for edge in edges if "${" in edge[2]]


def test_every_edge_today_is_found_through_an_annotated_field(tmp_path):
    """`via` is `reference` for every edge until the conditional edges (store, pin, token) are built."""
    context = open_solution(_solution(tmp_path))

    edges = build_reference_graph(context.controller.index)

    assert edges
    assert {edge.via for edge in edges} == {"reference"}


# ---------------------------------------------------------------------------
# Conditional edges: store, token, pin (docs/design/graph-command.md, Edges)
# ---------------------------------------------------------------------------


def _conditional_solution(tmp_path: Path):
    return _documents(
        tmp_path,
        [
            ("artifact", "api", "  image_name: acme/api\n  image_tag: '1.0'\n", ""),
            ("tenant", "acme", "  display_name: Acme\n  geographies: [europe]\n", ""),
            (
                "environment",
                "prd",
                "  variables:\n"
                "    - key: API_TAG\n      store: artifact\n      value: api\n      field: image_tag\n"
                "    - key: CODE\n      store: constant\n      value: '${value:tenant.acme.meta.name}'\n",
                "",
            ),
            ("version", "rel", "  pins:\n    artifacts:\n      api: '2.0'\n      ghost: '1.0'\n", ""),
        ],
    )


def test_conditional_edges_say_how_they_were_found(tmp_path):
    context = _conditional_solution(tmp_path)

    edges = {
        (edge.source_name, edge.location, edge.target_kind, edge.target_name, edge.via, edge.resolved)
        for edge in build_reference_graph(context.controller.index, conditional=True)
    }

    assert ("prd", "spec.variables.0.value", "artifact", "api", "store", True) in edges
    assert ("prd", "spec.variables.1.value", "tenant", "acme", "token", True) in edges
    assert ("rel", "spec.pins.artifacts.api", "artifact", "api", "pin", True) in edges
    assert ("rel", "spec.pins.artifacts.ghost", "artifact", "ghost", "pin", False) in edges  # dangling, still drawn


def test_conditional_edges_are_left_out_by_default(tmp_path):
    """Reachability reads `build_reference_graph()` without them: a pin does not deploy what it names."""
    context = _conditional_solution(tmp_path)

    assert {edge.via for edge in build_reference_graph(context.controller.index)} <= {"reference"}


def test_nodes_list_every_document_with_its_counts(tmp_path):
    """A node with no edge is listed; a dangling target is not a node but its edge still counts as going out."""
    root = _solution(tmp_path, provider="does-not-exist")
    (root / "spare.yaml").write_text(PROVIDER.replace("azure-main", "spare"), encoding="utf-8")
    context = open_solution(root)

    index = context.controller.index
    nodes = build_nodes(index, build_reference_graph(index))

    assert [(n.kind, n.name, n.in_count, n.out_count) for n in nodes] == [
        ("provider", "azure-main", 0, 0),
        ("provider", "spare", 0, 0),
        ("workspace", "main", 0, 1),
    ]


def test_node_counts_include_every_via_and_count_each_edge(tmp_path):
    """Two pins naming the same artifact count twice; a pin counts like an annotated field."""
    root = _solution(tmp_path)
    (root / "artifact.yaml").write_text(
        "apiVersion: strata.huybrechts.xyz/v2\nkind: artifact\nmeta:\n  name: api\nspec:\n  image_name: acme/api\n",
        encoding="utf-8",
    )
    for name in ("a", "b"):
        (root / f"version-{name}.yaml").write_text(
            f"apiVersion: strata.huybrechts.xyz/v2\nkind: version\nmeta:\n  name: {name}\n"
            "spec:\n  pins:\n    artifacts:\n      api: '1.0'\n",
            encoding="utf-8",
        )
    index = open_solution(root).controller.index

    counts = {
        (n.kind, n.name): (n.in_count, n.out_count)
        for n in build_nodes(index, build_reference_graph(index, conditional=True))
    }

    assert counts[("artifact", "api")] == (2, 0)
    assert counts[("version", "a")] == (0, 1)
    assert counts[("provider", "azure-main")] == (1, 0)


def test_a_template_environment_draws_the_store_name_its_parameter_set_fills_in(tmp_path):
    """As written the name is `${param:}`; the resolved environment holds it filled in. The edge carries the name a
    deployment would use and the location as written, and the base's variable is not drawn from `prd`."""
    context = _documents(
        tmp_path,
        [
            ("parameterset", "c1", "  values: { artifact: api }\n", ""),
            ("artifact", "api", "  image_name: acme/api\n", ""),
            ("artifact", "base-img", "  image_name: acme/base\n", ""),
            (
                "environment",
                "base",
                "  partial: true\n  variables:\n"
                "    - { key: BASE_IMG, store: artifact, value: base-img, field: image_tag }\n",
                "",
            ),
            (
                "environment",
                "prd",
                "  extends: base\n  variables:\n"
                "    - { key: IMG, store: artifact, value: '${param:customer.artifact}', field: image_tag }\n",
                "  params: { customer: c1 }\n",
            ),
        ],
    )

    edges = [
        (edge.location, edge.target_kind, edge.target_name, edge.via, edge.resolved)
        for edge in build_reference_graph(context.controller.index, conditional=True)
        if (edge.source_kind, edge.source_name) == ("environment", "prd") and edge.via != "reference"
    ]

    assert edges == [
        ("spec.variables.0.value", "artifact", "api", "store", True),
    ]


# --- What a view groups a node by (docs/design/graph-command.md, Nodes) ---------------------------------------------

WORKSPACE_SPEC = WORKSPACE.format(provider="azure-main", remote="infra").split("spec:\n", 1)[1]
PROVIDER_DOC = ("provider", "azure-main", "  type: azure\n  region: westeurope\n", "")
PATHS = '  paths:\n    - name: hub\n      scope: "deploy/**"\n      pattern: "deploy/{hub}"\n'


def test_a_templated_tenant_is_no_tenant(tmp_path):
    """A partial deployment whose tenant is still a parameter names no tenant: its leaves do."""
    context = _documents(
        tmp_path,
        [
            PROVIDER_DOC,
            ("workspace", "main", WORKSPACE_SPEC, ""),
            ("deployment", "base", "  partial: true\n  workspace: main\n  tenant: ${param:tenant}\n", ""),
        ],
    )
    index = context.controller.index
    resolved, _ = resolve_deployment_chains(index)
    [base] = [node for node in build_nodes(index, [], resolved=resolved) if node.name == "base"]
    assert base.tenant is None
    assert base.partial is True


def test_a_deployment_without_a_tenant_reaches_documents_for_no_tenant(tmp_path):
    context = _documents(
        tmp_path,
        [
            PROVIDER_DOC,
            ("workspace", "main", WORKSPACE_SPEC, ""),
            ("environment", "prd", "  {}\n", ""),
            ("deployment", "leaf", "  workspace: main\n  environments: [prd]\n", ""),
        ],
    )
    index = context.controller.index
    resolved, _ = resolve_deployment_chains(index)
    assert tenants_reaching(index, resolved) == {}


def test_no_configuration_gives_no_layers(tmp_path):
    context = _documents(tmp_path, [PROVIDER_DOC, ("workspace", "main", WORKSPACE_SPEC, "")])
    index = context.controller.index
    assert document_layers(index, context.root, None) == {}
    assert path_convention_levels(index) == []


def test_two_configurations_give_no_layers(tmp_path):
    """Ambiguous: the path checks skip a solution with two configurations, and so do layers."""
    context = _documents(
        tmp_path,
        [
            PROVIDER_DOC,
            ("workspace", "main", WORKSPACE_SPEC, ""),
            ("configuration", "one", PATHS, ""),
            ("configuration", "two", PATHS, ""),
        ],
    )
    index = context.controller.index
    assert document_layers(index, context.root, None) == {}
    assert path_convention_levels(index) == []


def test_a_partial_tenant_base_is_no_tenant(tmp_path):
    """A base exists to be extended: it is no customer of its own, so a view does not group by it."""
    context = _documents(
        tmp_path,
        [
            ("tenant", "defaults", "  partial: true\n  display_name: Defaults\n", ""),
            ("tenant", "contoso", "  extends: defaults\n  display_name: Contoso\n", ""),
        ],
    )
    nodes = {node.name: node for node in build_nodes(context.controller.index, [])}
    assert nodes["defaults"].tenant is None
    assert nodes["defaults"].partial is True
    assert nodes["contoso"].tenant == "contoso"
