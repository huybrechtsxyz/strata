#!/usr/bin/env python3
"""Tests for `strata graph rename`: a document's `meta.name` and every reference to it, listed or written."""

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from strata.commands.cli import cli
from strata.commands.exit_codes import EXIT_SUCCESS, EXIT_USAGE, EXIT_VALIDATION

_HEADER = "apiVersion: strata.huybrechts.xyz/v2\nkind: {kind}\nmeta:\n  name: {name}\nspec:\n"

_WORKSPACE = (
    "  providers:\n    - azure-main\n"
    "  provisioners:\n    - name: tf\n      tool: terraform\n      source:\n        source_path: infra\n"
    "  execution:\n    - name: network\n      provisioner: tf\n      resources: [ra]\n"
    "  resources:\n    - name: ra\n      resource: r1\n"
    "  custom:\n    api_image: ${artifact:api.image_ref}\n"
)

#: An `artifacts` pin keyed by the artifact's name, and a comment naming it.
_VERSION = "  pins:\n    artifacts:\n      # api is pinned for prd\n      api: 2.0.0\n"

_ENVIRONMENT = "  variables:\n    - key: API_TAG\n      store: artifact\n      value: api\n      field: image_tag\n"


def _write(root: Path, relative: str, kind: str, name: str, spec: str) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_HEADER.format(kind=kind, name=name) + spec, encoding="utf-8", newline="\n")
    return path


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


@pytest.fixture
def solution(tmp_path: Path) -> Path:
    root = tmp_path / "sln"
    root.mkdir()
    (root / "strata.yaml").write_text(
        _HEADER.format(kind="solution", name="s") + "  {}\n", encoding="utf-8", newline="\n"
    )
    (root / "infra").mkdir()
    (root / "infra" / "main.tf").write_text("# module\n", encoding="utf-8")
    _write(root, "providers/azure-main.yaml", "provider", "azure-main", "  type: local\n  region: local\n")
    _write(
        root,
        "resource.yaml",
        "resource",
        "r1",
        "  provider_type: local\n  resource_type: server\n  category: compute\n  default_tags:\n    managed-by: strata\n",
    )
    _write(root, "workspace.yaml", "workspace", "main", _WORKSPACE)
    _write(
        root, "artifacts/api.yaml", "artifact", "api", '  image_name: registry.example.com/api\n  image_tag: "1.0.0"\n'
    )
    _write(root, "version.yaml", "version", "v-prd", _VERSION)
    _write(root, "environment.yaml", "environment", "prd", _ENVIRONMENT)
    _write(
        root,
        "deployment.yaml",
        "deployment",
        "app-prd",
        "  workspace: main\n  version: v-prd\n  environments: [prd]\n",
    )
    return root


def _rename(runner: CliRunner, root: Path, *args: str) -> tuple[int, dict]:
    result = runner.invoke(cli, ["graph", "rename", *args, "--path", str(root), "-o", "json"])
    return result.exit_code, json.loads(result.output)


def _snapshot(root: Path) -> dict[str, bytes]:
    return {str(path.relative_to(root)): path.read_bytes() for path in sorted(root.rglob("*.yaml"))}


def test_lists_the_declaration_and_every_reference_without_writing(runner, solution):
    before = _snapshot(solution)
    code, envelope = _rename(runner, solution, "artifact/api", "shop-api")
    assert code == EXIT_SUCCESS, envelope["diagnostics"]
    edits = {(edit["path"], edit["via"], edit["location"]) for edit in envelope["data"]["edits"]}
    assert edits == {
        ("artifacts/api.yaml", "name", "meta.name"),
        ("workspace.yaml", "token", "spec.custom.api_image"),
        ("version.yaml", "pin", "spec.pins.artifacts.api"),
        ("environment.yaml", "store", "spec.variables.0.value"),
    }
    token = next(edit for edit in envelope["data"]["edits"] if edit["via"] == "token")
    # The name inside `${artifact:api.image_ref}`, not the whole token.
    assert token["span"] == {"line": 21, "column": 27, "end_line": 21, "end_column": 30}
    assert all(edit["text"] == "shop-api" for edit in envelope["data"]["edits"])
    assert envelope["data"]["written"] == []
    assert _snapshot(solution) == before


def test_write_renames_and_the_solution_still_validates(runner, solution):
    code, envelope = _rename(runner, solution, "artifact/api", "shop-api", "--write")
    assert code == EXIT_SUCCESS, envelope["diagnostics"]
    assert envelope["data"]["written"] == ["artifacts/api.yaml", "environment.yaml", "version.yaml", "workspace.yaml"]
    assert "${artifact:shop-api.image_ref}" in (solution / "workspace.yaml").read_text(encoding="utf-8")
    assert "      shop-api: 2.0.0\n" in (solution / "version.yaml").read_text(encoding="utf-8")
    result = runner.invoke(cli, ["validate", str(solution), "-o", "json"])
    assert result.exit_code == EXIT_SUCCESS, result.output


def test_write_keeps_crlf_line_breaks(runner, solution):
    path = solution / "workspace.yaml"
    path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
    code, _envelope = _rename(runner, solution, "provider/azure-main", "azure-west", "--write")
    assert code == EXIT_SUCCESS
    raw = path.read_bytes()
    assert b"    - azure-west\r\n" in raw and b"\n" not in raw.replace(b"\r\n", b"")


def test_other_mentions_are_listed_not_changed(runner, solution):
    code, envelope = _rename(runner, solution, "artifact/api", "shop-api", "--write")
    assert code == EXIT_SUCCESS
    assert {(m["path"], m["line"]) for m in envelope["data"]["mentions"]} >= {
        ("version.yaml", "# api is pinned for prd"),
        ("artifacts/api.yaml", "image_name: registry.example.com/api"),
    }
    assert "# api is pinned for prd" in (solution / "version.yaml").read_text(encoding="utf-8")
    codes = {item["code"] for item in envelope["diagnostics"]}
    assert {"rename_other_mentions", "rename_path_named_after"} <= codes


def test_an_images_pin_is_left_it_names_a_service(runner, solution):
    # Module `web` runs service `web`: the pin's key is the service's name, which the rename must not touch.
    (solution / "modules" / "web").mkdir(parents=True)
    _write(
        solution,
        "module.yaml",
        "module",
        "web",
        "  type: docker-compose\n  default_labels:\n    environment: test\n  source:\n    source_path: modules/web\n"
        "  services:\n    - name: web\n      image: nginx:1.26\n",
    )
    _write(
        solution, "version.yaml", "version", "v-prd", "  pins:\n    images:\n      web:\n        version: nginx:1.27\n"
    )
    code, envelope = _rename(runner, solution, "module/web", "site")
    assert code == EXIT_SUCCESS, envelope["diagnostics"]
    assert [edit["location"] for edit in envelope["data"]["edits"]] == ["meta.name"]
    assert ("version.yaml", "web:") in {(m["path"], m["line"]) for m in envelope["data"]["mentions"]}


def test_a_deployment_rename_warns_it_is_its_identity(runner, solution):
    code, envelope = _rename(runner, solution, "deployment/app-prd", "app-prod")
    assert code == EXIT_SUCCESS
    [warning] = [item for item in envelope["diagnostics"] if item["severity"] == "warning"]
    assert warning["code"] == "rename_deployment_identity"


@pytest.mark.parametrize(
    ("document", "new_name", "says"),
    [
        ("artifact/nothing", "x", "No artifact named 'nothing'"),
        ("artifact", "x", "KIND/NAME"),
        ("artifact/api", "Shop API", "not a valid name"),
        ("artifact/api", "api", "already named"),
        ("provider/azure-main", "azure-main", "already named"),
    ],
)
def test_bad_arguments_are_usage_errors(runner, solution, document, new_name, says):
    code, envelope = _rename(runner, solution, document, new_name)
    assert code == EXIT_USAGE
    assert says in json.dumps(envelope["diagnostics"])


def test_a_taken_name_is_a_usage_error(runner, solution):
    _write(
        solution, "artifacts/web.yaml", "artifact", "web", '  image_name: registry.example.com/web\n  image_tag: "1"\n'
    )
    code, envelope = _rename(runner, solution, "artifact/api", "web")
    assert code == EXIT_USAGE
    assert "already exists" in json.dumps(envelope["diagnostics"])


def test_a_reference_the_file_does_not_write_refuses_and_writes_nothing(runner, solution, monkeypatch):
    from strata.controllers import document_rename

    real = document_rename.edge_spans

    def one_unplaced(edges, *, names_only=False):
        spans = real(edges, names_only=names_only)
        return [None if edge.via == "pin" else span for edge, span in zip(edges, spans, strict=True)]

    monkeypatch.setattr(document_rename, "edge_spans", one_unplaced)
    before = _snapshot(solution)
    code, envelope = _rename(runner, solution, "artifact/api", "shop-api", "--write")
    assert code == EXIT_VALIDATION
    [error] = [item for item in envelope["diagnostics"] if item["severity"] == "error"]
    assert error["code"] == "rename_reference_not_written"
    assert envelope["data"]["edits"] == []
    assert _snapshot(solution) == before


def test_a_document_that_did_not_load_refuses(runner, solution):
    (solution / "broken.yaml").write_text(_HEADER.format(kind="workspace", name="other") + "  bogus: 1\n", "utf-8")
    before = _snapshot(solution)
    code, envelope = _rename(runner, solution, "provider/azure-main", "azure-west", "--write")
    assert code == EXIT_VALIDATION
    assert "rename_solution_not_loaded" in {item.get("code") for item in envelope["diagnostics"]}
    assert _snapshot(solution) == before
