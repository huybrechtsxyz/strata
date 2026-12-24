#!/usr/bin/env python3
"""Tests for the fixes `strata validate` gives with a finding: in JSON always, with their text edits under `--spans`
(the editor's quick fixes, docs/design/validate-command.md "Fixes")."""

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from strata.commands.cli import cli

_HEADER = "apiVersion: strata.huybrechts.xyz/v2\nkind: {kind}\nmeta:\n  name: {name}\nspec:\n"

_WORKSPACE = (
    "  providers:\n    - azure-mian\n"
    "  provisioners:\n    - name: tf\n      tool: terraform\n      source:\n        source_path: infra\n"
    "  execution:\n    - name: network\n      provisioner: tf\n      resources: [ra]\n"
    "  resources:\n    - name: ra\n      resource: r1\n"
)

#: `ghost` names no artifact: a stale pin, written over lines 8-9.
_VERSION = "  pins:\n    artifacts:\n      api: 2.0.0\n      ghost:\n        version: 1.0.0\n"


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
    _write(root, "provider.yaml", "provider", "azure-main", "  type: local\n  region: local\n")
    _write(
        root,
        "resource.yaml",
        "resource",
        "r1",
        "  provider_type: local\n  resource_type: server\n  category: compute\n  default_tags:\n    managed-by: strata\n",
    )
    _write(root, "workspace.yaml", "workspace", "main", _WORKSPACE)
    _write(root, "artifact.yaml", "artifact", "api", '  image_name: registry.example.com/api\n  image_tag: "1.0.0"\n')
    _write(root, "version.yaml", "version", "v-prd", _VERSION)
    _write(root, "environment.yaml", "environment", "prd", "  {}\n")
    _write(
        root,
        "deployment.yaml",
        "deployment",
        "app-prd",
        "  workspace: main\n  version:\n    - v-prd\n    - v-prd\n  environments: [prd]\n",
    )
    return root


def _validate(runner: CliRunner, root: Path, *args: str) -> dict:
    result = runner.invoke(cli, ["validate", str(root), "-o", "json", *args])
    return json.loads(result.output)


def _finding(envelope: dict, code: str) -> dict:
    return next(item for item in envelope["diagnostics"] if item.get("code") == code)


def _apply(text: str, edit: dict) -> str:
    """The text with one edit made (the tests' files are ASCII: columns are code points)."""
    lines = text.splitlines(keepends=True)
    span = edit["span"]
    start = sum(len(line) for line in lines[: span["line"] - 1]) + span["column"] - 1
    end = sum(len(line) for line in lines[: span["end_line"] - 1]) + span["end_column"] - 1
    return text[:start] + edit["text"] + text[end:]


def test_an_unknown_name_offers_the_name_it_suggests(runner, solution):
    finding = _finding(_validate(runner, solution, "--spans"), "unknown_reference")
    [fix] = finding["fixes"]
    assert fix["title"] == "Replace with 'azure-main'"
    assert (fix["action"], fix["value"], fix["expected"]) == ("replace", "azure-main", "azure-mian")
    text = (solution / "workspace.yaml").read_text(encoding="utf-8")
    [edit] = fix["edits"]
    assert _apply(text, edit) == text.replace("- azure-mian", "- azure-main")


def test_a_stale_pin_offers_its_removal_whole_lines(runner, solution):
    finding = _finding(_validate(runner, solution, "--spans"), "stale_pin")
    [fix] = finding["fixes"]
    assert (fix["title"], fix["action"], fix["location"]) == ("Remove the pin", "remove", "spec.pins.artifacts.ghost")
    text = (solution / "version.yaml").read_text(encoding="utf-8")
    [edit] = fix["edits"]
    assert _apply(text, edit) == text.replace("      ghost:\n        version: 1.0.0\n", "")


def test_a_version_listed_twice_offers_removing_the_repeat(runner, solution):
    finding = _finding(_validate(runner, solution, "--spans"), "version_listed_twice")
    [fix] = finding["fixes"]
    assert fix["location"] == "spec.version.1"
    text = (solution / "deployment.yaml").read_text(encoding="utf-8")
    [edit] = fix["edits"]
    assert _apply(text, edit) == text.replace("    - v-prd\n    - v-prd\n", "    - v-prd\n")


def test_without_spans_a_fix_says_what_it_does_but_carries_no_edits(runner, solution):
    finding = _finding(_validate(runner, solution), "stale_pin")
    assert finding["fixes"] == [
        {"title": "Remove the pin", "action": "remove", "location": "spec.pins.artifacts.ghost"}
    ]


def test_a_fix_the_file_cannot_take_tidily_has_null_edits(runner, solution):
    # The repeated name in a flow list: removing an item would have to rewrite the line.
    _write(
        solution,
        "deployment.yaml",
        "deployment",
        "app-prd",
        "  workspace: main\n  version: [v-prd, v-prd]\n  environments: [prd]\n",
    )
    finding = _finding(_validate(runner, solution, "--spans"), "version_listed_twice")
    assert finding["fixes"][0]["edits"] is None


def test_a_file_changed_from_what_the_finding_names_gets_no_edit(runner, solution, monkeypatch):
    # The check sees `azure-mian`; by the time spans are placed the file says something else.
    from strata.commands import json_output

    real = json_output.YamlSpans

    def changed(text: str):
        return real(text.replace("- azure-mian", "- azure-other"))

    monkeypatch.setattr(json_output, "YamlSpans", changed)
    finding = _finding(_validate(runner, solution, "--spans"), "unknown_reference")
    assert finding["fixes"][0]["edits"] is None


def test_findings_without_a_fix_have_no_fixes_key(runner, solution):
    envelope = _validate(runner, solution, "--spans")
    assert any("fixes" not in item for item in envelope["diagnostics"])
