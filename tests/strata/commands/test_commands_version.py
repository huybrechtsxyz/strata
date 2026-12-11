#!/usr/bin/env python3
"""Tests for `strata version new`/`update`/`set`."""

import json
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from strata.commands.cli import cli
from strata.commands.exit_codes import EXIT_SUCCESS, EXIT_USAGE, EXIT_VALIDATION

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
  providers: [azure-main]
  provisioners:
    - name: tf
      tool: terraform
      source: {source_path: terraform/main}
"""

MODULE = """apiVersion: strata.huybrechts.xyz/v2
kind: module
meta:
  name: web
spec:
  source:
    source_path: modules/web
  services:
    - name: web
      image: nginx:1.27-alpine
"""

VERSION = """apiVersion: strata.huybrechts.xyz/v2
kind: version
meta:
  name: prd
spec:
  pins: {}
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
    (root / "workspace.yaml").write_text(WORKSPACE, encoding="utf-8")
    (root / "module.yaml").write_text(MODULE, encoding="utf-8")
    return root


def _new(runner, *args):
    return runner.invoke(cli, ["version", "new", *[str(a) for a in args]])


def _update(runner, *args):
    return runner.invoke(cli, ["version", "update", *[str(a) for a in args]])


def _set(runner, *args):
    return runner.invoke(cli, ["version", "set", *[str(a) for a in args]])


# ---------------------------------------------------------------------------
# version new
# ---------------------------------------------------------------------------


def test_new_creates_a_minimal_document(runner, solution):
    result = _new(runner, "dev", "--path", solution)
    assert result.exit_code == EXIT_SUCCESS

    destination = solution / "versions" / "dev.yaml"
    assert destination.is_file()
    data = yaml.safe_load(destination.read_text(encoding="utf-8"))
    assert data["meta"]["name"] == "dev"
    assert "workspace" not in data["spec"]


def test_new_rejects_a_colliding_name(runner, solution):
    (solution / "versions").mkdir()
    (solution / "versions" / "prd.yaml").write_text(VERSION, encoding="utf-8")

    result = _new(runner, "prd", "--path", solution)
    assert result.exit_code == EXIT_USAGE
    assert "already exists" in result.output


def test_new_outside_a_solution_exits_usage_failure(runner, tmp_path):
    result = _new(runner, "dev", "--path", tmp_path)
    assert result.exit_code == EXIT_USAGE


def test_new_json_output_reports_the_created_path(runner, solution):
    result = _new(runner, "dev", "--path", solution, "--output", "json")
    assert result.exit_code == EXIT_SUCCESS
    envelope = json.loads(result.output)
    assert envelope["ok"] is True
    assert envelope["data"]["name"] == "dev"
    assert "workspace" not in envelope["data"]
    assert Path(envelope["data"]["path"]) == (solution / "versions" / "dev.yaml").resolve()


def test_new_from_seeds_pins_with_current_values(runner, solution):
    (solution / "versions").mkdir()
    (solution / "versions" / "prd.yaml").write_text(
        "apiVersion: strata.huybrechts.xyz/v2\nkind: version\nmeta:\n  name: prd\nspec:\n"
        "  pins:\n    images:\n      web: some-other-tag\n",
        encoding="utf-8",
    )

    result = _new(runner, "dev", "--from", "prd", "--path", solution)
    assert result.exit_code == EXIT_SUCCESS

    data = yaml.safe_load((solution / "versions" / "dev.yaml").read_text(encoding="utf-8"))
    assert data["spec"]["pins"]["images"]["web"] == "nginx:1.27-alpine"


# ---------------------------------------------------------------------------
# version update
# ---------------------------------------------------------------------------


def test_update_reports_an_add_candidate_and_exits_zero(runner, solution):
    (solution / "versions").mkdir()
    (solution / "versions" / "prd.yaml").write_text(VERSION, encoding="utf-8")

    result = _update(runner, "prd", "--path", solution)
    assert result.exit_code == EXIT_SUCCESS
    assert "images.web" in result.output
    assert "PASSED" in result.output
    assert "no problems found" not in result.output
    assert "1 info" in result.output


def test_update_check_fails_on_an_add_candidate_and_says_why(runner, solution):
    (solution / "versions").mkdir()
    (solution / "versions" / "prd.yaml").write_text(VERSION, encoding="utf-8")

    result = _update(runner, "prd", "--path", solution, "--check")
    assert result.exit_code == EXIT_VALIDATION
    assert "images.web" in result.output
    assert "FAILED" in result.output
    assert "1 error" in result.output
    assert "no problems found" not in result.output


STALE_VERSION = (
    "apiVersion: strata.huybrechts.xyz/v2\nkind: version\nmeta:\n  name: prd\nspec:\n"
    "  pins:\n    images:\n      web: nginx:1.27-alpine\n      ghost: nothing:1\n"
)


def test_update_reports_a_stale_pin_as_a_warning_and_exits_zero(runner, solution):
    (solution / "versions").mkdir()
    (solution / "versions" / "prd.yaml").write_text(STALE_VERSION, encoding="utf-8")

    result = _update(runner, "prd", "--path", solution, "--output", "json")

    assert result.exit_code == EXIT_SUCCESS
    envelope = json.loads(result.output)
    assert envelope["ok"] is True
    assert [(d["severity"], d["code"]) for d in envelope["diagnostics"]] == [("warning", "stale_pin")]
    assert any(c["name"] == "ghost" and c["action"] == "remove" for c in envelope["data"]["candidates"])


def test_update_check_fails_on_a_stale_pin(runner, solution):
    (solution / "versions").mkdir()
    (solution / "versions" / "prd.yaml").write_text(STALE_VERSION, encoding="utf-8")

    result = _update(runner, "prd", "--path", solution, "--check")

    assert result.exit_code == EXIT_VALIDATION
    assert "1 stale pin" in result.output


def test_update_on_a_fully_reconciled_document_exits_zero(runner, solution):
    (solution / "versions").mkdir()
    (solution / "versions" / "prd.yaml").write_text(
        "apiVersion: strata.huybrechts.xyz/v2\nkind: version\nmeta:\n  name: prd\nspec:\n"
        "  pins:\n    images:\n      web: nginx:1.27-alpine\n",
        encoding="utf-8",
    )

    for flags in ((), ("--check",)):
        result = _update(runner, "prd", "--path", solution, *flags)
        assert result.exit_code == EXIT_SUCCESS
        assert "fully reconciled" in result.output
        assert "no problems found" in result.output


def test_update_unknown_name_exits_usage_failure(runner, solution):
    result = _update(runner, "ghost", "--path", solution)
    assert result.exit_code == EXIT_USAGE


def test_update_json_output_carries_every_candidate(runner, solution):
    (solution / "versions").mkdir()
    (solution / "versions" / "prd.yaml").write_text(VERSION, encoding="utf-8")

    result = _update(runner, "prd", "--path", solution, "--output", "json")
    assert result.exit_code == EXIT_SUCCESS
    envelope = json.loads(result.output)
    assert envelope["ok"] is True
    assert [(d["severity"], d["code"]) for d in envelope["diagnostics"]] == [("info", "pin_candidate")]
    candidates = envelope["data"]["candidates"]
    assert any(c["category"] == "images" and c["name"] == "web" and c["action"] == "add" for c in candidates)


def test_update_check_json_output_is_not_ok_and_carries_an_error(runner, solution):
    (solution / "versions").mkdir()
    (solution / "versions" / "prd.yaml").write_text(VERSION, encoding="utf-8")

    result = _update(runner, "prd", "--path", solution, "--output", "json", "--check")
    assert result.exit_code == EXIT_VALIDATION
    envelope = json.loads(result.output)
    assert envelope["ok"] is False
    assert [(d["severity"], d["code"]) for d in envelope["diagnostics"]] == [("error", "pin_candidate")]


# ---------------------------------------------------------------------------
# version digest
# ---------------------------------------------------------------------------

_PINNED = """apiVersion: strata.huybrechts.xyz/v2
kind: version
meta:
  name: rel
spec:
  pins:
    artifacts:
      api: 1.0@sha256:abc
"""
# sha256 of {"name":"rel","pins":{"artifacts":{"api":"1.0@sha256:abc"}}}
_PINNED_DIGEST = "sha256:2fa31fa343695d35ed30e856ce6ac7e8442727fea47eeec48ddd3a302e5e2ca4"


def _digest(runner, *args):
    return runner.invoke(cli, ["version", "digest", *[str(a) for a in args]])


def test_digest_quiet_prints_only_the_digest(runner, solution):
    (solution / "versions").mkdir()
    (solution / "versions" / "rel.yaml").write_text(_PINNED, encoding="utf-8")

    result = _digest(runner, "rel", "--path", solution, "--quiet")

    assert result.exit_code == EXIT_SUCCESS
    assert result.output.strip() == _PINNED_DIGEST


def test_digest_json_output_reports_name_path_and_digest(runner, solution):
    (solution / "versions").mkdir()
    (solution / "versions" / "rel.yaml").write_text(_PINNED, encoding="utf-8")

    result = _digest(runner, "rel", "--path", solution, "--output", "json")

    assert result.exit_code == EXIT_SUCCESS
    data = json.loads(result.output)["data"]
    assert data["name"] == "rel" and data["sha256"] == _PINNED_DIGEST
    assert Path(data["path"]) == (solution / "versions" / "rel.yaml").resolve()


def test_digest_ignores_comments_and_pin_notes(runner, solution):
    (solution / "versions").mkdir()
    (solution / "versions" / "rel.yaml").write_text(
        _PINNED.replace("api: 1.0@sha256:abc", "api: {version: 1.0@sha256:abc, status: held, reason: x}  # note"),
        encoding="utf-8",
    )

    result = _digest(runner, "rel", "--path", solution, "--quiet")

    assert result.output.strip() == _PINNED_DIGEST


def test_digest_of_an_unknown_document_exits_usage(runner, solution):
    result = _digest(runner, "nope", "--path", solution)

    assert result.exit_code == EXIT_USAGE
    assert "No version document named 'nope'" in result.output


# ---------------------------------------------------------------------------
# version set
# ---------------------------------------------------------------------------

SET_VERSION_DOC = """apiVersion: strata.huybrechts.xyz/v2
kind: version
meta:
  name: prd
spec:
  pins:
    images:
      # Shorthand — nothing is being held back.
      caddy: caddy:2-alpine
      db:
        version: docker.io/library/postgres:16-alpine
        status: held
        available: 18.6-alpine
        reason: "postgres majors need pg_upgrade/dump-restore"
        reviewed: 2026-09-08
"""


def _set_solution(solution: Path) -> Path:
    (solution / "versions").mkdir()
    path = solution / "versions" / "prd.yaml"
    path.write_text(SET_VERSION_DOC, encoding="utf-8")
    return path


def test_set_shorthand_pin_and_preserves_comments(runner, solution):
    path = _set_solution(solution)
    before = path.read_text(encoding="utf-8")

    result = _set(runner, "prd", "images", "caddy", "caddy:2.1-alpine", "--path", solution)
    assert result.exit_code == EXIT_SUCCESS

    after = path.read_text(encoding="utf-8")
    assert after == before.replace("caddy:2-alpine", "caddy:2.1-alpine")


def test_set_refuses_held_pin_without_force(runner, solution):
    _set_solution(solution)

    result = _set(runner, "prd", "images", "db", "postgres:17.0-alpine", "--path", solution)
    assert result.exit_code == EXIT_USAGE
    assert "--force" in result.output


def test_set_held_pin_with_force_succeeds(runner, solution):
    path = _set_solution(solution)

    result = _set(runner, "prd", "images", "db", "postgres:17.0-alpine", "--force", "--path", solution)
    assert result.exit_code == EXIT_SUCCESS

    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    db = data["spec"]["pins"]["images"]["db"]
    assert db["version"] == "postgres:17.0-alpine"
    assert db["status"] == "held"
    assert db["reason"] == "postgres majors need pg_upgrade/dump-restore"


def test_set_available_only_is_allowed_without_force(runner, solution):
    path = _set_solution(solution)

    result = _set(runner, "prd", "images", "db", "--available", "19.0-alpine", "--path", solution)
    assert result.exit_code == EXIT_SUCCESS

    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    db = data["spec"]["pins"]["images"]["db"]
    assert db["available"] == "19.0-alpine"
    assert db["version"] == "docker.io/library/postgres:16-alpine"


def test_set_creates_a_new_pin(runner, solution):
    path = _set_solution(solution)

    result = _set(runner, "prd", "images", "redis", "redis:7-alpine", "--path", solution)
    assert result.exit_code == EXIT_SUCCESS

    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert data["spec"]["pins"]["images"]["redis"] == "redis:7-alpine"


_DIGEST = "sha256:" + "9f86d081" * 8


def test_set_writes_an_artifact_pin_with_a_tag_and_a_digest(runner, solution):
    path = _set_solution(solution)

    result = _set(runner, "prd", "artifacts", "api", f"1.4.2@{_DIGEST}", "--path", solution)
    assert result.exit_code == EXIT_SUCCESS, result.output

    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert data["spec"]["pins"]["artifacts"]["api"] == f"1.4.2@{_DIGEST}"


@pytest.mark.parametrize("args", [("1.4.2@sha256:abc",), ("--available", "sha256:abc")])
def test_set_refuses_an_artifact_pin_that_is_not_a_tag_or_a_digest(runner, solution, args):
    path = _set_solution(solution)
    before = path.read_text(encoding="utf-8")

    result = _set(runner, "prd", "artifacts", "api", *args, "--path", solution)
    assert result.exit_code == EXIT_USAGE, result.output
    assert "is not a tag (1.4.2), a digest (sha256:<hex>) or both" in result.output
    assert path.read_text(encoding="utf-8") == before


@pytest.mark.parametrize(
    ("target", "value", "fix"),
    [
        ("caddy", "2.1-alpine", "for example 'caddy:2.1-alpine'"),
        ("db", "17.0-alpine", "for example 'docker.io/library/postgres:17.0-alpine'"),
        ("redis", "7-alpine", "for example 'postgres:16-alpine'"),
    ],
)
def test_set_refuses_an_image_pin_with_no_tag_or_digest(runner, solution, target, value, fix):
    """A tag alone would replace the whole image; the fix names the pin's own image when there is one."""
    path = _set_solution(solution)
    before = path.read_text(encoding="utf-8")

    result = _set(runner, "prd", "images", target, value, "--force", "--path", solution)
    assert result.exit_code == EXIT_USAGE, result.output
    assert f"'{value}' has no tag or digest, so it pins nothing" in result.output
    assert fix in " ".join(result.output.split())
    assert path.read_text(encoding="utf-8") == before


def test_set_refuses_an_image_pin_that_is_not_an_image_reference(runner, solution):
    path = _set_solution(solution)
    before = path.read_text(encoding="utf-8")

    result = _set(runner, "prd", "images", "caddy", "Caddy:2.1", "--path", solution)
    assert result.exit_code == EXIT_USAGE, result.output
    assert "is not an image reference" in result.output
    assert path.read_text(encoding="utf-8") == before


def test_set_leaves_an_image_pin_available_free(runner, solution):
    """`--available` is an upstream hint nothing applies; the shipped example holds a bare tag there."""
    path = _set_solution(solution)

    result = _set(runner, "prd", "images", "db", "--available", "19.0-alpine", "--path", solution)
    assert result.exit_code == EXIT_SUCCESS, result.output
    assert (
        yaml.safe_load(path.read_text(encoding="utf-8"))["spec"]["pins"]["images"]["db"]["available"] == "19.0-alpine"
    )


def test_set_rejects_creating_a_pin_with_only_available(runner, solution):
    _set_solution(solution)

    result = _set(runner, "prd", "images", "redis", "--available", "redis:7-alpine", "--path", solution)
    assert result.exit_code == EXIT_USAGE
    assert "does not exist yet" in result.output


def test_set_unknown_name_exits_usage_failure(runner, solution):
    result = _set(runner, "ghost", "images", "caddy", "1.0.0", "--path", solution)
    assert result.exit_code == EXIT_USAGE


def test_set_unknown_category_exits_usage_failure(runner, solution):
    _set_solution(solution)

    result = _set(runner, "prd", "tools", "caddy", "1.0.0", "--path", solution)
    assert result.exit_code == EXIT_USAGE


def test_set_json_output_reports_the_new_pin(runner, solution):
    _set_solution(solution)

    result = _set(runner, "prd", "images", "caddy", "caddy:2.1-alpine", "--path", solution, "--output", "json")
    assert result.exit_code == EXIT_SUCCESS
    envelope = json.loads(result.output)
    assert envelope["ok"] is True
    assert envelope["data"] == {
        "name": "prd",
        "category": "images",
        "target": "caddy",
        "version": "caddy:2.1-alpine",
        "available": None,
        "status": "current",
    }


# ---------------------------------------------------------------------------
# bare `strata version` still works (naming-collision regression guard)
# ---------------------------------------------------------------------------


def test_bare_version_still_prints_the_cli_version(runner):
    from strata.utils.version import get_version

    result = runner.invoke(cli, ["version"])
    assert result.exit_code == EXIT_SUCCESS
    assert result.output.strip() == get_version()


UNTAGGED_ARTIFACT = (
    "apiVersion: strata.huybrechts.xyz/v2\nkind: artifact\nmeta:\n  name: untagged\nspec:\n"
    "  image_name: example/untagged\n"
)
PINNED_WEB = (
    "apiVersion: strata.huybrechts.xyz/v2\nkind: version\nmeta:\n  name: prd\nspec:\n"
    "  pins:\n    images:\n      web: nginx:1.27-alpine\n"
)


#: Uses `untagged` through a token in its own properties, so the artifact is deployed: `version update` offers a pin
#: only for an artifact some deployment uses (docs/archive/artifact-gap-analysis.md, design 8).
USES_UNTAGGED = (
    "apiVersion: strata.huybrechts.xyz/v2\nkind: deployment\nmeta:\n  name: app\nspec:\n"
    '  workspace: main\n  properties:\n    image: "${artifact:untagged.image_ref}"\n'
)


def _untagged_solution(solution: Path, version: str = PINNED_WEB) -> None:
    (solution / "versions").mkdir()
    (solution / "versions" / "prd.yaml").write_text(version, encoding="utf-8")
    (solution / "untagged.yaml").write_text(UNTAGGED_ARTIFACT, encoding="utf-8")
    (solution / "app.yaml").write_text(USES_UNTAGGED, encoding="utf-8")


def test_update_warns_about_an_artifact_with_no_tag_and_no_pin_and_exits_zero(runner, solution):
    _untagged_solution(solution)

    result = _update(runner, "prd", "--path", solution, "--output", "json")

    assert result.exit_code == EXIT_SUCCESS
    envelope = json.loads(result.output)
    assert [(d["severity"], d["code"]) for d in envelope["diagnostics"]] == [("warning", "pin_needed")]
    assert any(c["name"] == "untagged" and c["action"] == "needs_value" for c in envelope["data"]["candidates"])


def test_update_check_fails_on_an_artifact_with_no_tag_and_no_pin(runner, solution):
    _untagged_solution(solution)

    result = _update(runner, "prd", "--path", solution, "--check")

    assert result.exit_code == EXIT_VALIDATION
    assert "artifacts.untagged" in result.output
    assert "1 artifact with no image_tag and no pin" in result.output


def test_update_is_quiet_once_the_untagged_artifact_is_pinned(runner, solution):
    _untagged_solution(solution, PINNED_WEB + "    artifacts:\n      untagged: 1.0.0\n")

    result = _update(runner, "prd", "--path", solution, "--check")

    assert result.exit_code == EXIT_SUCCESS, result.output
