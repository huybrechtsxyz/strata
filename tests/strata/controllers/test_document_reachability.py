#!/usr/bin/env python3
"""Tests for `document_unreferenced` (docs/design/unreferenced-documents.md)."""

import json
from pathlib import Path

from click.testing import CliRunner

from strata.commands.cli import cli
from strata.commands.exit_codes import EXIT_SUCCESS
from strata.controllers.solution_context import SolutionContext, open_solution

_HEADER = "apiVersion: strata.huybrechts.xyz/v2\nkind: {kind}\nmeta:\n  name: {name}\nspec:\n"


def _write(root: Path, relative: str, kind: str, name: str, spec: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_HEADER.format(kind=kind, name=name) + spec, encoding="utf-8")


def _solution(tmp_path: Path, *, deployment: bool = True) -> Path:
    """A workspace with one namespace and module, reached from deployment `app`."""
    root = tmp_path / "sln"
    root.mkdir()
    (root / "strata.yaml").write_text(_HEADER.format(kind="solution", name="s") + "  {}\n", encoding="utf-8")
    _write(root, "provider.yaml", "provider", "p1", "  type: local\n  region: local\n")
    _write(root, "environment.yaml", "environment", "prd", "  {}\n")
    _write(
        root,
        "workspace.yaml",
        "workspace",
        "main",
        "  providers:\n    - p1\n  namespaces:\n    - apps\n"
        "  provisioners:\n    - name: tf\n      tool: terraform\n      source:\n        source_path: infra\n",
    )
    _write(root, "namespace.yaml", "namespace", "apps", "  modules:\n    - name: web\n      module: web\n")
    _write(
        root,
        "module.yaml",
        "module",
        "web",
        "  type: compose\n  source:\n    source_path: web\n  services:\n    - name: web\n      image: nginx:1.27\n",
    )
    if deployment:
        _write(root, "app.yaml", "deployment", "app", "  workspace: main\n  environments:\n    - prd\n")
    return root


def _unreferenced(root: Path) -> list[str]:
    context: SolutionContext = open_solution(root)
    assert context.ok, context.diagnostics.messages()
    context.resolve()
    found = [d for d in context.diagnostics.items if d.code == "document_unreferenced"]
    assert all(d.severity.value == "info" and d.hint for d in found)
    return sorted(d.message for d in found)


def test_everything_a_deployment_reaches_is_not_reported(tmp_path: Path):
    assert _unreferenced(_solution(tmp_path)) == []


def test_a_module_no_namespace_lists_is_reported(tmp_path: Path):
    root = _solution(tmp_path)
    _write(root, "spare.yaml", "module", "spare", "  type: compose\n  source:\n    source_path: spare\n")

    assert _unreferenced(root) == ["Module 'spare' is reached by no deployment."]


def test_a_chain_nothing_reaches_is_reported_whole(tmp_path: Path):
    """A namespace no workspace lists, and the module only that namespace lists: both."""
    root = _solution(tmp_path)
    _write(root, "ns2.yaml", "namespace", "lab", "  modules:\n    - name: tool\n      module: tool\n")
    _write(root, "tool.yaml", "module", "tool", "  type: compose\n  source:\n    source_path: tool\n")

    assert _unreferenced(root) == [
        "Module 'tool' is reached by no deployment.",
        "Namespace 'lab' is reached by no deployment.",
    ]


def test_a_value_token_reaches_the_document_it_reads(tmp_path: Path):
    root = _solution(tmp_path)
    _write(
        root,
        "resource.yaml",
        "resource",
        "db",
        "  provider_type: local\n  resource_type: server\n  category: compute\n",
    )
    _write(
        root,
        "environment.yaml",
        "environment",
        "prd",
        '  variables:\n    - key: CATEGORY\n      store: constant\n      value: "${value:resource.db.spec.category}"\n',
    )

    assert _unreferenced(root) == []


def test_the_same_resource_without_the_token_is_reported(tmp_path: Path):
    root = _solution(tmp_path)
    _write(
        root,
        "resource.yaml",
        "resource",
        "db",
        "  provider_type: local\n  resource_type: server\n  category: compute\n",
    )

    assert _unreferenced(root) == ["Resource 'db' is reached by no deployment."]


def test_a_partial_base_is_not_reported(tmp_path: Path):
    root = _solution(tmp_path)
    _write(root, "env-base.yaml", "environment", "env-base", "  partial: true\n")

    assert _unreferenced(root) == []


def test_kinds_with_their_own_check_or_bound_by_type_are_not_reported(tmp_path: Path):
    root = _solution(tmp_path)
    _write(root, "artifact.yaml", "artifact", "img", "  image_name: acme/img\n")
    _write(root, "version.yaml", "version", "v1", "  pins: {}\n")

    assert _unreferenced(root) == []


def _unused_bases(root: Path) -> list[str]:
    context = open_solution(root)
    assert context.ok, context.diagnostics.messages()
    context.resolve()
    found = [d for d in context.diagnostics.items if d.code == "base_unused"]
    assert all(d.severity.value == "info" and d.hint for d in found)
    return sorted(d.message for d in found)


def test_a_partial_base_nothing_extends_is_reported_per_kind(tmp_path: Path):
    root = _solution(tmp_path)
    _write(root, "env-base.yaml", "environment", "env-base", "  partial: true\n")
    _write(root, "dep-base.yaml", "deployment", "dep-base", "  partial: true\n  workspace: main\n")

    assert _unused_bases(root) == [
        "Deployment 'dep-base' is a partial base that no deployment extends.",
        "Environment 'env-base' is a partial base that no environment extends.",
    ]


def test_an_extended_base_is_not_reported_and_a_chain_reports_its_unused_end(tmp_path: Path):
    """`app` extends `mid`, `mid` extends `root-base`: nothing to report. Another base extending `root-base` that no
    leaf extends is the one reported, not `root-base`."""
    root = _solution(tmp_path)
    _write(root, "root-base.yaml", "deployment", "root-base", "  partial: true\n  workspace: main\n")
    _write(root, "mid.yaml", "deployment", "mid", "  partial: true\n  extends: root-base\n")
    _write(root, "app.yaml", "deployment", "app", "  extends: mid\n  environments:\n    - prd\n")
    _write(root, "lonely.yaml", "deployment", "lonely", "  partial: true\n  extends: root-base\n")

    assert _unused_bases(root) == ["Deployment 'lonely' is a partial base that no deployment extends."]


def test_an_extended_environment_base_is_not_reported(tmp_path: Path):
    """The index holds the resolved environment, without `extends`; the check reads the documents as written."""
    root = _solution(tmp_path)
    _write(root, "env-base.yaml", "environment", "env-base", "  partial: true\n")
    _write(root, "environment.yaml", "environment", "prd", "  extends: env-base\n")

    assert _unused_bases(root) == []


def test_a_full_environment_a_reached_environment_extends_is_reached(tmp_path: Path):
    """`shared` is not partial and no deployment names it, but `prd` (which `app` names) extends it, so its file
    goes into what `app` deploys: the `extends` edge reaches it, though the index holds `prd` resolved."""
    root = _solution(tmp_path)
    _write(root, "env-shared.yaml", "environment", "shared", "  {}\n")
    _write(root, "environment.yaml", "environment", "prd", "  extends: shared\n")

    assert _unreferenced(root) == []


def test_a_module_only_a_version_pin_names_is_still_reported(tmp_path: Path):
    """The graph draws a pin as an edge (`via: pin`), but a pin does not deploy the module: reachability ignores it."""
    root = _solution(tmp_path)
    _write(root, "spare.yaml", "module", "spare", "  type: compose\n  source:\n    source_path: spare\n")
    _write(root, "version.yaml", "version", "rel", "  pins:\n    charts:\n      spare: '1.0'\n")
    _write(root, "app.yaml", "deployment", "app", "  workspace: main\n  version: rel\n  environments:\n    - prd\n")

    assert _unreferenced(root) == ["Module 'spare' is reached by no deployment."]


def _graph_unreferenced(root: Path, *args: str):
    return CliRunner().invoke(cli, ["graph", "unreferenced", "--path", str(root), *args])


def test_graph_unreferenced_lists_every_kind_of_cleanup_candidate_in_json(tmp_path: Path):
    root = _solution(tmp_path)
    _write(root, "spare.yaml", "module", "spare", "  type: compose\n  source:\n    source_path: spare\n")
    _write(root, "env-base.yaml", "environment", "env-base", "  partial: true\n")
    _write(root, "version.yaml", "version", "old-prd", "  promotion:\n    ring: prd\n    order: 3\n  pins: {}\n")
    _write(root, "artifact.yaml", "artifact", "leftover", "  image_name: acme/leftover\n  image_tag: '1.0'\n")

    result = _graph_unreferenced(root, "-o", "json")

    assert result.exit_code == EXIT_SUCCESS, result.output
    rows = json.loads(result.output)["data"]["unreferenced"]
    assert [(row["kind"], row["name"], row["reason"]) for row in rows] == [
        ("artifact", "leftover", "artifact_unreferenced"),
        ("environment", "env-base", "base_unused"),
        ("module", "spare", "unreferenced"),
        ("version", "old-prd", "version_unlisted"),
    ]
    assert rows[2]["path"] == "spare.yaml"  # relative to the solution root (ADR-0069)
    assert Path(rows[2]["source_path"]).is_absolute()
    assert json.loads(result.output)["command"] == "graph unreferenced"


def test_graph_unreferenced_leaves_out_a_staged_artifact_and_a_listed_version(tmp_path: Path):
    """An artifact a document names but no deployment uses yet is staged, not a leftover; a version document a
    deployment lists is in use."""
    root = _solution(tmp_path)
    _write(root, "artifact.yaml", "artifact", "next-api", "  image_name: acme/next\n  image_tag: '1.0'\n")
    _write(root, "version.yaml", "version", "prd", "  pins:\n    artifacts:\n      next-api: '2.0'\n")
    _write(root, "app.yaml", "deployment", "app", "  workspace: main\n  version: prd\n  environments:\n    - prd\n")

    result = _graph_unreferenced(root, "-o", "json")

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert json.loads(result.output)["data"]["unreferenced"] == []


def test_graph_unreferenced_console_says_why_and_where(tmp_path: Path):
    root = _solution(tmp_path)
    _write(root, "spare.yaml", "module", "spare", "  type: compose\n  source:\n    source_path: spare\n")

    result = _graph_unreferenced(root)

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert "module/spare  reached by no deployment  (spare.yaml)" in result.output


def test_graph_unreferenced_says_when_it_could_not_judge_artifacts(tmp_path: Path):
    """With a load error, artifacts cannot be judged: an empty artifact part must not read as "none unused"."""
    root = _solution(tmp_path)
    _write(root, "artifact.yaml", "artifact", "leftover", "  image_name: acme/leftover\n")
    _write(root, "broken.yaml", "module", "broken", "  type: not-a-type\n")

    result = _graph_unreferenced(root, "-o", "json")

    assert result.exit_code == EXIT_SUCCESS, result.output
    envelope = json.loads(result.output)
    assert "graph_artifacts_skipped" in [d["code"] for d in envelope["diagnostics"]]
    assert all(row["kind"] != "artifact" for row in envelope["data"]["unreferenced"])
    [skipped] = [d for d in envelope["diagnostics"] if d["code"] == "graph_artifacts_skipped"]
    assert skipped["message"].startswith("Artifacts are not listed")


def test_graph_nodes_says_unused_artifacts_are_not_marked_when_it_could_not_judge_them(tmp_path: Path):
    """`graph nodes` still lists every artifact; only whether one is unused is missing."""
    root = _solution(tmp_path)
    _write(root, "artifact.yaml", "artifact", "leftover", "  image_name: acme/leftover\n")
    _write(root, "broken.yaml", "module", "broken", "  type: not-a-type\n")

    result = CliRunner().invoke(cli, ["graph", "nodes", "--path", str(root), "-o", "json"])

    assert result.exit_code == EXIT_SUCCESS, result.output
    envelope = json.loads(result.output)
    [skipped] = [d for d in envelope["diagnostics"] if d["code"] == "graph_artifacts_skipped"]
    assert skipped["message"].startswith("Unused artifacts are not marked")
    [artifact] = [row for row in envelope["data"]["nodes"] if row["kind"] == "artifact"]
    assert artifact["unreferenced"] is None


def test_graph_unreferenced_with_nothing_to_clean_up(tmp_path: Path):
    result = _graph_unreferenced(_solution(tmp_path))

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert "(every document is used)" in result.output


def test_a_solution_without_a_deployable_deployment_is_not_judged(tmp_path: Path):
    root = _solution(tmp_path, deployment=False)
    _write(root, "spare.yaml", "module", "spare", "  type: compose\n  source:\n    source_path: spare\n")

    assert _unreferenced(root) == []
