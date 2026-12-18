#!/usr/bin/env python3
"""Tests for `strata graph` (a group since ADR-0069: `graph edges`, `graph unreferenced`)."""

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from strata.commands.cli import cli
from strata.commands.exit_codes import EXIT_SUCCESS, EXIT_USAGE

MANIFEST = """apiVersion: strata.huybrechts.xyz/v2
kind: solution
meta:
  name: test-solution
spec: {}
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
        remote: infra
        source_path: terraform/main
"""


@pytest.fixture
def runner():
    return CliRunner()


@pytest.fixture
def solution(tmp_path):
    root = tmp_path / "sln"
    root.mkdir()
    (root / "strata.yaml").write_text(MANIFEST, encoding="utf-8")
    (root / "provider.yaml").write_text(PROVIDER, encoding="utf-8")
    (root / "workspace.yaml").write_text(WORKSPACE.format(provider="azure-main"), encoding="utf-8")
    return root


def _run(runner, root, *args):
    """`strata graph edges --path ROOT ...`."""
    return runner.invoke(cli, ["graph", "edges", "--path", str(root), *[str(a) for a in args]])


def test_valid_solution_exits_zero(runner, solution):
    assert _run(runner, solution).exit_code == EXIT_SUCCESS


def test_outside_a_solution_exits_two(runner, tmp_path):
    assert _run(runner, tmp_path).exit_code == EXIT_USAGE


def test_unresolved_reference_still_exits_zero(runner, tmp_path):
    """Dangling is informational here — `validate` is where it fails the run."""
    root = tmp_path / "sln"
    root.mkdir()
    (root / "strata.yaml").write_text(MANIFEST, encoding="utf-8")
    (root / "workspace.yaml").write_text(WORKSPACE.format(provider="does-not-exist"), encoding="utf-8")
    assert _run(runner, root).exit_code == EXIT_SUCCESS


def test_console_output_shows_source_and_target(runner, solution):
    result = _run(runner, solution)
    assert "workspace/main" in result.output
    assert "provider/azure-main" in result.output


def test_console_output_leaves_a_reference_edge_unmarked(runner, solution):
    """Only an edge found some other way than an annotated field is tagged (`[store]`, `[pin]`, `[token]`)."""
    output = _run(runner, solution).output
    assert "-> provider/azure-main\n" in output
    assert "[reference]" not in output


def test_console_output_marks_unresolved(runner, tmp_path):
    root = tmp_path / "sln"
    root.mkdir()
    (root / "strata.yaml").write_text(MANIFEST, encoding="utf-8")
    (root / "workspace.yaml").write_text(WORKSPACE.format(provider="does-not-exist"), encoding="utf-8")
    result = _run(runner, root)
    assert "provider/does-not-exist" in result.output


def test_json_output_carries_edges(runner, solution):
    result = _run(runner, solution, "--output", "json")
    assert result.exit_code == EXIT_SUCCESS
    envelope = json.loads(result.output)
    assert envelope["ok"] is True
    edges = envelope["data"]["edges"]
    assert len(edges) == 1
    edge = edges[0]
    assert edge["source_kind"] == "workspace"
    assert edge["source_name"] == "main"
    assert edge["target_kind"] == "provider"
    assert edge["target_name"] == "azure-main"
    assert edge["resolved"] is True
    assert edge["via"] == "reference"
    assert envelope["command"] == "graph edges"


def test_json_edges_carry_a_path_relative_to_the_solution_root(runner, solution):
    """`path` is the one to quote (stable across machines); `source_path` stays absolute (ADR-0069)."""
    edge = json.loads(_run(runner, solution, "--output", "json").output)["data"]["edges"][0]
    assert edge["path"] == "workspace.yaml"
    assert Path(edge["source_path"]).is_absolute()


def test_bare_graph_fails_naming_graph_edges_and_the_subcommands(runner):
    """Bare `strata graph` listed every edge before ADR-0069: a script still running it must not exit 0 on help."""
    result = runner.invoke(cli, ["graph"])
    assert result.exit_code == EXIT_USAGE
    assert "now 'strata graph edges'" in result.output
    assert "edges, nodes, reach, rename, unreferenced" in result.output


def test_graph_help_still_exits_zero(runner):
    result = runner.invoke(cli, ["graph", "--help"])
    assert result.exit_code == EXIT_SUCCESS
    assert "strata graph edges" in result.output


@pytest.mark.parametrize("args", [["-o", "json"], ["--output", "json"], ["-q"]])
def test_the_old_options_without_a_path_name_their_replacement(runner, args):
    """`strata graph -o json` is what a 2.15-era VS Code extension runs: not Click's "No such command '-o'"."""
    result = runner.invoke(cli, ["graph", *args])
    assert result.exit_code == EXIT_USAGE
    assert "was replaced by 'strata graph edges [OPTIONS]'" in result.output
    assert f"strata graph edges {' '.join(args)}" in result.output


@pytest.mark.parametrize(
    "args",
    [["sln"], ["sln", "--output", "json"], ["."]],
)
def test_the_old_path_form_names_its_replacement(runner, args):
    """`strata graph PATH` (before ADR-0069) fails with the command to run instead, not Click's "no such command"."""
    result = runner.invoke(cli, ["graph", *args])
    assert result.exit_code == EXIT_USAGE
    assert "was replaced by 'strata graph edges --path PATH'" in result.output
    assert f"strata graph edges --path {args[0]}" in result.output


@pytest.mark.parametrize(
    "args",
    [["--unreferenced"], ["--unreferenced", "-o", "json"], ["--unreferenced", "--path", "sln"]],
)
def test_the_old_unreferenced_flag_names_its_replacement(runner, args):
    result = runner.invoke(cli, ["graph", *args])
    assert result.exit_code == EXIT_USAGE
    assert "was replaced by 'strata graph unreferenced [--path PATH]'" in result.output


def test_a_subcommand_still_rejects_an_unknown_option(runner, solution):
    """Only the group lets unknown options through, to name an old form's replacement."""
    result = _run(runner, solution, "--bogus")
    assert result.exit_code == EXIT_USAGE
    assert "No such option" in result.output


def test_json_output_on_empty_solution(runner, tmp_path):
    root = tmp_path / "sln"
    root.mkdir()
    (root / "strata.yaml").write_text(MANIFEST, encoding="utf-8")
    result = _run(runner, root, "--output", "json")
    assert result.exit_code == EXIT_SUCCESS
    envelope = json.loads(result.output)
    assert envelope["data"]["edges"] == []


def test_graph_edges_draws_the_conditional_references(runner, tmp_path):
    """`graph edges` includes the edges no annotation carries; a pin to a missing artifact is drawn, unresolved."""
    root = tmp_path / "sln"
    root.mkdir()
    (root / "strata.yaml").write_text(MANIFEST, encoding="utf-8")
    (root / "version.yaml").write_text(
        "apiVersion: strata.huybrechts.xyz/v2\nkind: version\nmeta:\n  name: rel\n"
        "spec:\n  pins:\n    artifacts:\n      ghost: '1.0'\n",
        encoding="utf-8",
    )

    result = _run(runner, root, "--output", "json")
    edges = json.loads(result.output)["data"]["edges"]
    assert [(e["location"], e["target_kind"], e["target_name"], e["via"], e["resolved"]) for e in edges] == [
        ("spec.pins.artifacts.ghost", "artifact", "ghost", "pin", False)
    ]
    assert "-> artifact/ghost  [pin]" in _run(runner, root).output


def test_graph_nodes_json_lists_every_document_with_counts(runner, solution):
    result = runner.invoke(cli, ["graph", "nodes", "--path", str(solution), "-o", "json"])
    assert result.exit_code == EXIT_SUCCESS, result.output
    envelope = json.loads(result.output)
    assert envelope["command"] == "graph nodes"
    nodes = envelope["data"]["nodes"]
    assert [(n["kind"], n["name"], n["in"], n["out"], n["path"]) for n in nodes] == [
        ("provider", "azure-main", 1, 0, "provider.yaml"),
        ("workspace", "main", 0, 1, "workspace.yaml"),
    ]
    assert Path(nodes[0]["source_path"]).is_absolute()
    assert "edges" not in envelope["data"]


def test_graph_nodes_console_shows_counts_and_file(runner, solution):
    result = runner.invoke(cli, ["graph", "nodes", "--path", str(solution)])
    assert result.exit_code == EXIT_SUCCESS, result.output
    assert "provider/azure-main  in   1  out   0  (provider.yaml)" in result.output


def test_bare_graph_lists_nodes(runner):
    assert "nodes" in runner.invoke(cli, ["graph"]).output


def test_graph_edges_to_selects_and_json_rows_carry_depth(runner, solution):
    result = _run(runner, solution, "--to", "provider/azure-main", "--output", "json")
    assert result.exit_code == EXIT_SUCCESS, result.output
    edges = json.loads(result.output)["data"]["edges"]
    assert [(e["source_name"], e["target_name"], e["depth"]) for e in edges] == [("main", "azure-main", 1)]


def test_graph_edges_without_a_query_has_no_depth(runner, solution):
    edge = json.loads(_run(runner, solution, "--output", "json").output)["data"]["edges"][0]
    assert "depth" not in edge


def test_graph_edges_via_filters(runner, solution):
    result = _run(runner, solution, "--via", "pin")
    assert result.exit_code == EXIT_SUCCESS, result.output
    assert "(no edge matches)" in result.output


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--to", "artefact/api"], "unknown kind 'artefact'"),
        (["--depth", "2"], "--depth follows edges from --from or --to"),
        (["--from", "workspace", "--to", "provider", "--depth", "2"], "not both"),
    ],
)
def test_graph_edges_bad_query_exits_two(runner, solution, args, message):
    result = _run(runner, solution, *args)
    assert result.exit_code == EXIT_USAGE
    assert message in result.output


def test_graph_edges_names_a_spec_nothing_matches(runner, solution):
    result = _run(runner, solution, "--to", "module/nope", "--output", "json")
    assert result.exit_code == EXIT_SUCCESS
    envelope = json.loads(result.output)
    assert envelope["data"]["edges"] == []
    assert "graph_query_unmatched" in [d["code"] for d in envelope["diagnostics"]]


def test_graph_edges_to_a_dangling_target_is_not_unmatched(runner, tmp_path):
    root = tmp_path / "sln"
    root.mkdir()
    (root / "strata.yaml").write_text(MANIFEST, encoding="utf-8")
    (root / "workspace.yaml").write_text(WORKSPACE.format(provider="ghost"), encoding="utf-8")
    envelope = json.loads(_run(runner, root, "--to", "provider/ghost", "-o", "json").output)
    assert len(envelope["data"]["edges"]) == 1
    assert "graph_query_unmatched" not in [d["code"] for d in envelope["diagnostics"]]


def _deployment(root: Path, spec: str = "  partial: true\n  workspace: main\n") -> None:
    """A deployment `app`; partial by default, so it loads without an environment (and `reach` allows a base)."""
    (root / "app.yaml").write_text(
        "apiVersion: strata.huybrechts.xyz/v2\nkind: deployment\nmeta:\n  name: app\nspec:\n" + spec,
        encoding="utf-8",
    )


@pytest.mark.parametrize("name", ["app", "deployment/app"])
def test_graph_reach_json(runner, solution, name):
    _deployment(solution)
    result = runner.invoke(cli, ["graph", "reach", name, "--path", str(solution), "-o", "json"])
    assert result.exit_code == EXIT_SUCCESS, result.output
    envelope = json.loads(result.output)
    assert envelope["command"] == "graph reach"
    assert envelope["data"]["deployment"] == "app"
    assert [(r["kind"], r["name"], r["path"], r["resolved"]) for r in envelope["data"]["reached"]] == [
        ("provider", "azure-main", "provider.yaml", True),
        ("workspace", "main", "workspace.yaml", True),
    ]


def test_graph_reach_console(runner, solution):
    _deployment(solution)
    result = runner.invoke(cli, ["graph", "reach", "app", "--path", str(solution)])
    assert result.exit_code == EXIT_SUCCESS, result.output
    assert "  workspace/main  (workspace.yaml)" in result.output


def test_graph_reach_of_a_deployment_that_did_not_load_says_so(runner, solution):
    """Without `environments` or `partial`, `app` does not load: the error must point at why, not only "not indexed"."""
    _deployment(solution, spec="  workspace: main\n")
    result = runner.invoke(cli, ["graph", "reach", "app", "--path", str(solution)])
    assert result.exit_code == EXIT_USAGE
    assert "run 'strata validate' to see why" in result.output


def test_graph_reach_of_an_unknown_deployment_exits_two(runner, solution):
    result = runner.invoke(cli, ["graph", "reach", "nope", "--path", str(solution)])
    assert result.exit_code == EXIT_USAGE
    assert "No deployment named 'nope'" in result.output


def test_bare_graph_lists_reach(runner):
    assert "reach" in runner.invoke(cli, ["graph"]).output


# --- graph nodes: what a view groups a document by (docs/design/graph-command.md, Nodes) ---------------------------

_DOC = "apiVersion: strata.huybrechts.xyz/v2\nkind: {kind}\nmeta:\n  name: {name}\n{meta}spec:\n{spec}"

CONFIGURATION_PATHS = """  paths:
    - name: hub-wide
      scope: "deploy/hubs/**"
      pattern: "deploy/hubs/{hub}"
    - name: ring-path
      scope: "deploy/hubs/**"
      pattern: "deploy/hubs/{hub}/{project}/{ring}"
      resolves: layers
      segments:
        - name: hub
          pattern: "^[a-z-]+$"
          description: The hub a project runs in
        - name: ring
          pattern: "^[a-z]+$"
    - name: tenant-path
      scope: "customers/**"
      pattern: "customers/{code}"
      filename_pattern: "tenant.yaml"
      resolves: tenant
"""


def _write(root: Path, relative: str, kind: str, name: str, spec: str, meta: str = "") -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_DOC.format(kind=kind, name=name, meta=meta, spec=spec), encoding="utf-8")


@pytest.fixture
def layered(solution):
    """Two customers' deployments under deploy/hubs, both extending one template, sharing one environment."""
    _write(solution, "configuration.yaml", "configuration", "config", CONFIGURATION_PATHS)
    for code in ("contoso", "fabrikam"):
        _write(solution, f"customers/{code}/tenant.yaml", "tenant", code, f"  display_name: {code}\n")
    _write(solution, "deploy/hubs/zone-eu/shared.yaml", "environment", "shared", "  {}\n")
    _write(solution, "stacks/api/deployment.yaml", "deployment", "api-template", "  partial: true\n  workspace: main\n")
    for code, ring in (("contoso", "prd"), ("fabrikam", "dev")):
        _write(
            solution,
            f"deploy/hubs/zone-eu/{code}p01/{ring}/api.yaml",
            "deployment",
            f"api-{code}-{ring}",
            f"  extends: api-template\n  tenant: {code}\n  environments: [shared]\n",
            meta=f"  labels:\n    version: '1'\n  tags: [{code}, zone-eu]\n",
        )
    return solution


def _graph(runner, root, subcommand, *args):
    """`strata graph SUBCOMMAND --path ROOT ...`."""
    return runner.invoke(cli, ["graph", subcommand, "--path", str(root), *args])


def _nodes(runner, root, *args) -> dict:
    result = _graph(runner, root, "nodes", "-o", "json", *args)
    assert result.exit_code == EXIT_SUCCESS, result.output
    return json.loads(result.output)["data"]


def _node(data: dict, kind: str, name: str) -> dict:
    [row] = [row for row in data["nodes"] if (row["kind"], row["name"]) == (kind, name)]
    return row


def test_graph_nodes_rows_carry_every_grouping_field(runner, layered):
    data = _nodes(runner, layered)
    for row in data["nodes"]:
        assert {"tenant", "tenants", "partial", "layers", "labels", "tags", "unreferenced"} <= row.keys()

    leaf = _node(data, "deployment", "api-contoso-prd")
    assert leaf["tenant"] == "contoso"
    assert leaf["tenants"] == ["contoso"]
    assert leaf["partial"] is False
    assert leaf["layers"] == {
        "follows": "ring-path",
        "segments": {"hub": "zone-eu", "project": "contosop01", "ring": "prd"},
    }
    assert leaf["labels"] == {"version": "1"}
    assert leaf["tags"] == ["contoso", "zone-eu"]


def test_graph_nodes_a_template_has_no_tenant_and_is_reached_by_every_tenant_using_it(runner, layered):
    template = _node(_nodes(runner, layered), "deployment", "api-template")
    assert template["partial"] is True
    assert template["tenant"] is None
    assert template["tenants"] == ["contoso", "fabrikam"]
    assert template["layers"] is None  # stacks/ is under no convention


def test_graph_nodes_a_document_two_tenants_reach_lists_both(runner, layered):
    shared = _node(_nodes(runner, layered), "environment", "shared")
    assert shared["tenant"] is None
    assert shared["tenants"] == ["contoso", "fabrikam"]
    # The convention whose pattern its folder matches: here only the hub-wide one does.
    assert shared["layers"] == {"follows": "hub-wide", "segments": {"hub": "zone-eu"}}


def test_graph_nodes_a_tenant_is_its_own_tenant_and_layers_are_directory_captures_only(runner, layered):
    tenant = _node(_nodes(runner, layered), "tenant", "contoso")
    assert tenant["tenant"] == "contoso"
    assert tenant["tenants"] == ["contoso"]
    assert tenant["layers"] == {"follows": "tenant-path", "segments": {"code": "contoso"}}


def test_graph_nodes_says_why_a_document_is_unreferenced(runner, layered):
    _write(layered, "spare-provider.yaml", "provider", "spare", "  type: azure\n  region: westeurope\n")
    data = _nodes(runner, layered)
    assert _node(data, "provider", "spare")["unreferenced"] == "unreferenced"
    assert _node(data, "provider", "azure-main")["unreferenced"] is None


def test_graph_nodes_lists_the_conventions_once_with_their_segments(runner, layered):
    conventions = {item["name"]: item["segments"] for item in _nodes(runner, layered)["conventions"]}
    assert conventions["ring-path"] == [
        {"name": "hub", "description": "The hub a project runs in"},
        {"name": "project", "description": None},
        {"name": "ring", "description": None},
    ]
    assert conventions["hub-wide"] == [{"name": "hub", "description": None}]


def test_graph_nodes_without_a_configuration_has_no_layers(runner, solution):
    data = _nodes(runner, solution)
    assert data["conventions"] == []
    assert all(row["layers"] is None for row in data["nodes"])
    assert "edges" not in data


def test_graph_nodes_edges_are_the_rows_graph_edges_gives(runner, layered):
    data = _nodes(runner, layered, "--edges")
    result = _graph(runner, layered, "edges", "-o", "json")
    assert data["edges"] == json.loads(result.output)["data"]["edges"]


def test_graph_nodes_console_is_unchanged_and_edges_follow(runner, layered):
    plain = _graph(runner, layered, "nodes").output
    assert "zone-eu" not in plain.replace("deploy/hubs/zone-eu", "")  # no grouping values on the console
    assert "spec.extends" not in plain
    both = _graph(runner, layered, "nodes", "--edges").output
    node_lines = [line for line in plain.splitlines() if line.startswith("  deployment/")]
    assert node_lines and all(line in both for line in node_lines)
    assert both.index(node_lines[0]) < both.index("spec.extends -> deployment/api-template")


SAME_DEPTH_PATHS = """  paths:
    - name: ring-file
      scope: "deploy/hubs/**"
      pattern: "deploy/hubs/{hub}/{ring}"
      filename_pattern: "deployment.yaml"
    - name: zone-path
      scope: "deploy/hubs/**"
      pattern: "deploy/hubs/{hub}/{zone}"
    - name: stage-path
      scope: "deploy/hubs/**"
      pattern: "deploy/hubs/{hub}/{stage}"
"""


def _same_depth(solution: Path, *, follows: str | None = None) -> Path:
    _write(solution, "configuration.yaml", "configuration", "config", SAME_DEPTH_PATHS)
    layers = f"  layers:\n    follows: {follows}\n" if follows else ""
    _write(solution, "deploy/hubs/eu/x/api.yaml", "deployment", "api", "  partial: true\n  workspace: main\n" + layers)
    return solution


def test_graph_nodes_layers_follow_the_path_checks_first_declared_match(runner, solution):
    """As `validate` judges it: a convention whose filename pattern does not match is passed over, and of those that
    match, the first declared wins."""
    layers = _node(_nodes(runner, _same_depth(solution)), "deployment", "api")["layers"]
    assert layers == {"follows": "zone-path", "segments": {"hub": "eu", "zone": "x"}}


def test_graph_nodes_layers_prefer_the_convention_a_deployment_follows(runner, solution):
    layers = _node(_nodes(runner, _same_depth(solution, follows="stage-path")), "deployment", "api")["layers"]
    assert layers == {"follows": "stage-path", "segments": {"hub": "eu", "stage": "x"}}


def test_graph_nodes_layers_follow_a_convention_whose_filename_pattern_does_not_match(runner, solution):
    """`validate` checks a followed convention's segments when its directory matches, whatever the filename."""
    layers = _node(_nodes(runner, _same_depth(solution, follows="ring-file")), "deployment", "api")["layers"]
    assert layers == {"follows": "ring-file", "segments": {"hub": "eu", "ring": "x"}}


def test_graph_nodes_layers_follow_the_convention_a_deployment_inherits(runner, solution):
    """A `layers.follows` from the template a deployment extends counts, as `validate` reads it resolved."""
    _write(solution, "configuration.yaml", "configuration", "config", SAME_DEPTH_PATHS)
    _write(solution, "deploy/hubs/eu/shared.yaml", "environment", "shared", "  {}\n")
    _write(
        solution,
        "stacks/api/deployment.yaml",
        "deployment",
        "api-template",
        "  partial: true\n  workspace: main\n  layers:\n    follows: stage-path\n",
    )
    _write(
        solution,
        "deploy/hubs/eu/x/api.yaml",
        "deployment",
        "api",
        "  extends: api-template\n  environments: [shared]\n",
    )
    layers = _node(_nodes(runner, solution), "deployment", "api")["layers"]
    assert layers == {"follows": "stage-path", "segments": {"hub": "eu", "stage": "x"}}


# ---------------------------------------------------------------------------
# --spans: where each reference and document name sits, for an editor
# ---------------------------------------------------------------------------


def _graph(runner, root, subcommand, *args):
    """`strata graph SUBCOMMAND --path ROOT ...`."""
    return runner.invoke(cli, ["graph", subcommand, "--path", str(root), *args])


def test_graph_edges_without_spans_has_no_span_key(runner, solution):
    edges = json.loads(_graph(runner, solution, "edges", "--output", "json").output)["data"]["edges"]
    assert edges and all("span" not in edge for edge in edges)


def test_graph_edges_spans_place_each_reference(runner, solution):
    result = _graph(runner, solution, "edges", "--spans", "--output", "json")
    assert result.exit_code == EXIT_SUCCESS, result.output
    [edge] = json.loads(result.output)["data"]["edges"]
    # `    - azure-main` on line 7 of workspace.yaml: the name starts at column 7.
    assert edge["span"] == {"line": 7, "column": 7, "end_line": 7, "end_column": 17}


def test_graph_edges_spans_with_a_query_and_depth(runner, solution):
    result = _graph(runner, solution, "edges", "--to", "provider/azure-main", "--spans", "--output", "json")
    [edge] = json.loads(result.output)["data"]["edges"]
    assert edge["depth"] == 1
    assert edge["span"]["line"] == 7


def test_graph_nodes_spans_give_name_spans_and_edge_spans(runner, solution):
    result = _graph(runner, solution, "nodes", "--edges", "--spans", "--output", "json")
    assert result.exit_code == EXIT_SUCCESS, result.output
    data = json.loads(result.output)["data"]
    spans = {(node["kind"], node["name"]): node["name_span"] for node in data["nodes"]}
    assert spans[("provider", "azure-main")] == {"line": 4, "column": 9, "end_line": 4, "end_column": 19}
    assert spans[("workspace", "main")] == {"line": 4, "column": 9, "end_line": 4, "end_column": 13}
    assert [edge["span"]["line"] for edge in data["edges"]] == [7]


def test_graph_nodes_without_spans_has_no_name_span(runner, solution):
    data = json.loads(_graph(runner, solution, "nodes", "--edges", "--output", "json").output)["data"]
    assert all("name_span" not in node for node in data["nodes"])
    assert all("span" not in edge for edge in data["edges"])
