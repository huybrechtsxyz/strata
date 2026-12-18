#!/usr/bin/env python3
"""Tests for `strata values tokens`: what each value token can name, per deployment."""

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from strata.commands.cli import cli
from strata.commands.exit_codes import EXIT_SUCCESS, EXIT_USAGE, EXIT_VALIDATION
from strata.controllers.token_catalog import MASKED

_HEADER = "apiVersion: strata.huybrechts.xyz/v2\nkind: {kind}\nmeta:\n  name: {name}\nspec:\n"

_WORKSPACE = (
    "  providers:\n    - p1\n"
    "  provisioners:\n    - name: tf\n      tool: terraform\n      source:\n        source_path: infra\n"
    "  execution:\n    - name: network\n      provisioner: tf\n      resources: [ra]\n"
    "  resources:\n    - name: ra\n      resource: r1\n"
)

_PRD = """  variables:
    - key: REGION
      store: constant
      value: westeurope
      description: "Where it runs"
    - key: API_TAG
      store: artifact
      value: api
      field: image_tag
  secrets:
    - key: DB_PASSWORD
      store: constant
      value: hunter2
    - key: TOKEN
      store: environment
      value: CI_TOKEN
  features:
    - key: BETA
      store: constant
      value: "true"
"""

_DEV = """  variables:
    - key: REGION
      store: constant
      value: northeurope
"""


def _write(root: Path, relative: str, kind: str, name: str, spec: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_HEADER.format(kind=kind, name=name) + spec, encoding="utf-8")


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


@pytest.fixture
def solution(tmp_path: Path) -> Path:
    root = tmp_path / "sln"
    root.mkdir()
    (root / "strata.yaml").write_text(_HEADER.format(kind="solution", name="s") + "  {}\n", encoding="utf-8")
    (root / "infra").mkdir()
    (root / "infra" / "main.tf").write_text("# module\n", encoding="utf-8")
    _write(root, "provider.yaml", "provider", "p1", "  type: local\n  region: local\n")
    _write(
        root,
        "resource.yaml",
        "resource",
        "r1",
        "  provider_type: local\n  resource_type: server\n  category: compute\n  default_tags:\n    managed-by: strata\n",
    )
    _write(root, "workspace.yaml", "workspace", "main", _WORKSPACE)
    _write(root, "artifact.yaml", "artifact", "api", '  image_name: registry.example.com/api\n  image_tag: "1.0.0"\n')
    _write(root, "version.yaml", "version", "v-prd", "  pins:\n    artifacts:\n      api: 2.0.0\n")
    _write(root, "environments/prd.yaml", "environment", "prd", _PRD)
    _write(root, "environments/dev.yaml", "environment", "dev", _DEV)
    _write(
        root,
        "deployments/prd.yaml",
        "deployment",
        "app-prd",
        "  workspace: main\n  tenant: acme\n  version: v-prd\n  environments: [prd]\n",
    )
    _write(root, "deployments/dev.yaml", "deployment", "app-dev", "  workspace: main\n  environments: [dev]\n")
    _write(root, "tenant.yaml", "tenant", "acme", "  display_name: Acme\n")
    _write(root, "deployments/base.yaml", "deployment", "base", "  partial: true\n")
    return root


def _tokens(runner: CliRunner, root: Path, *args: str) -> tuple[int, dict]:
    result = runner.invoke(cli, ["values", "tokens", "--path", str(root), "-o", "json", *args])
    return result.exit_code, json.loads(result.output)


def _row(rows: list[dict], token: str, deployment: str) -> dict:
    return next(row for row in rows if row["token"] == token and row["deployment"] == deployment)


def test_every_deployment_that_is_not_partial_by_default(runner, solution):
    code, envelope = _tokens(runner, solution)
    assert code == EXIT_SUCCESS, envelope["diagnostics"]
    assert envelope["data"]["deployments"] == ["app-dev", "app-prd"]
    assert {row["deployment"] for row in envelope["data"]["tokens"]} == {"app-dev", "app-prd"}


def test_named_deployments_only(runner, solution):
    code, envelope = _tokens(runner, solution, "app-dev")
    assert code == EXIT_SUCCESS
    assert envelope["data"]["deployments"] == ["app-dev"]
    assert {row["deployment"] for row in envelope["data"]["tokens"]} == {"app-dev"}


def test_a_variable_has_a_value_per_deployment_and_its_declaring_environment(runner, solution):
    rows = _tokens(runner, solution)[1]["data"]["tokens"]
    prd = _row(rows, "var:REGION", "app-prd")
    assert prd["kind"] == "var"
    assert prd["key"] == "REGION"
    assert prd["store"] == "constant"
    assert prd["value"] == "westeurope"
    assert prd["ref"] is None
    assert prd["description"] == "Where it runs"
    assert prd["source"] == {"kind": "environment", "name": "prd", "path": "environments/prd.yaml"}
    assert _row(rows, "var:REGION", "app-dev")["value"] == "northeurope"


def test_a_constant_secret_is_masked_and_never_a_value(runner, solution):
    result = runner.invoke(cli, ["values", "tokens", "--path", str(solution), "-o", "json"])
    assert "hunter2" not in result.output
    rows = json.loads(result.output)["data"]["tokens"]
    secret = _row(rows, "secret:DB_PASSWORD", "app-prd")
    assert secret["value"] is None
    assert secret["ref"] == MASKED


def test_a_store_secret_gives_what_the_store_is_asked_for(runner, solution):
    rows = _tokens(runner, solution)[1]["data"]["tokens"]
    secret = _row(rows, "secret:TOKEN", "app-prd")
    assert (secret["store"], secret["value"], secret["ref"]) == ("environment", None, "CI_TOKEN")


def test_a_feature_and_an_artifact_variable(runner, solution):
    rows = _tokens(runner, solution)[1]["data"]["tokens"]
    assert _row(rows, "feature:BETA", "app-prd")["value"] == "true"
    tag = _row(rows, "var:API_TAG", "app-prd")
    assert (tag["store"], tag["value"], tag["ref"]) == ("artifact", "2.0.0", "api.image_tag")


def test_deployment_built_ins(runner, solution):
    rows = _tokens(runner, solution)[1]["data"]["tokens"]
    assert _row(rows, "deployment:name", "app-prd")["value"] == "app-prd"
    assert _row(rows, "deployment:tenant", "app-prd")["value"] == "acme"
    assert not [row for row in rows if row["token"] == "deployment:tenant" and row["deployment"] == "app-dev"]


def test_an_artifact_tag_comes_from_the_pin_that_won(runner, solution):
    rows = _tokens(runner, solution)[1]["data"]["tokens"]
    pinned = _row(rows, "artifact:api.image_tag", "app-prd")
    assert pinned["value"] == "2.0.0"
    assert pinned["source"]["name"] == "v-prd"
    declared = _row(rows, "artifact:api.image_tag", "app-dev")
    assert declared["value"] == "1.0.0"
    assert declared["source"]["name"] == "api"
    assert _row(rows, "artifact:api.image_ref", "app-prd")["value"] == "registry.example.com/api:2.0.0"


def test_steps_are_output_rows(runner, solution):
    rows = _tokens(runner, solution)[1]["data"]["tokens"]
    step = _row(rows, "output:network", "app-prd")
    assert (step["kind"], step["key"], step["ref"], step["value"]) == ("output", "network", "tf", None)
    assert step["source"]["path"] == "workspace.yaml"


def test_no_span_without_the_flag(runner, solution):
    rows = _tokens(runner, solution)[1]["data"]["tokens"]
    assert all(row["span"] is None for row in rows)


def test_spans_place_each_declaration(runner, solution):
    rows = _tokens(runner, solution, "--spans")[1]["data"]["tokens"]
    # `- key: REGION` in environments/prd.yaml, line 7 (5 header lines, `variables:`, the item).
    assert _row(rows, "var:REGION", "app-prd")["span"] == {"line": 7, "column": 12, "end_line": 7, "end_column": 18}
    assert _row(rows, "secret:DB_PASSWORD", "app-prd")["span"]["line"] == 16
    # `api: 2.0.0` in version.yaml: the pin's value.
    assert _row(rows, "artifact:api.image_tag", "app-prd")["span"] == {
        "line": 8,
        "column": 12,
        "end_line": 8,
        "end_column": 17,
    }
    assert _row(rows, "deployment:tenant", "app-prd")["span"]["line"] == 7
    assert _row(rows, "output:network", "app-prd")["span"]["line"] == 14
    # The name of the deployment's file is in no field.
    assert _row(rows, "deployment:file", "app-prd")["span"] is None


def test_console_lists_tokens_and_never_a_secret(runner, solution):
    result = runner.invoke(cli, ["values", "tokens", "--path", str(solution)])
    assert result.exit_code == EXIT_SUCCESS
    assert "var:REGION" in result.output
    assert "westeurope" in result.output
    assert "hunter2" not in result.output


def test_unknown_deployment_exits_two(runner, solution):
    code, _envelope = _tokens(runner, solution, "nope")
    assert code == EXIT_USAGE


def test_invalid_solution_exits_three(runner, solution):
    _write(solution, "deployments/broken.yaml", "deployment", "broken", "  workspace: missing\n")
    code, envelope = _tokens(runner, solution)
    assert code == EXIT_VALIDATION
    assert envelope["diagnostics"]
