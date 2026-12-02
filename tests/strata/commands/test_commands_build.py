#!/usr/bin/env python3
"""Tests for `strata build run`."""

import json
from pathlib import Path

import pytest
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
  name: p1
spec:
  type: local
  region: local
"""

RESOURCE = """apiVersion: strata.huybrechts.xyz/v2
kind: resource
meta:
  name: r1
spec:
  provider_type: local
  resource_type: server
  category: compute
  default_tags:
    managed-by: strata
"""

WORKSPACE = """apiVersion: strata.huybrechts.xyz/v2
kind: workspace
meta:
  name: main
spec:
  providers:
    - p1
  provisioners:
    - name: tf_main
      tool: terraform
      source:
        source_path: infra
  execution:
    - name: apply_infra
      provisioner: tf_main
      resources:
        - r1
  resources:
    - name: r1
      resource: r1
"""

ENVIRONMENT = """apiVersion: strata.huybrechts.xyz/v2
kind: environment
meta:
  name: prd
spec: {}
"""

DEPLOYMENT = """apiVersion: strata.huybrechts.xyz/v2
kind: deployment
meta:
  name: app
spec:
  workspace: main
  environments:
    - prd
"""


@pytest.fixture
def runner():
    return CliRunner()


def _write(root: Path, relative: str, content: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


@pytest.fixture
def solution(tmp_path):
    root = tmp_path / "sln"
    _write(root, "strata.yaml", MANIFEST)
    _write(root, "infra/main.tf", "# root module\n")
    _write(root, "provider.yaml", PROVIDER)
    _write(root, "resource.yaml", RESOURCE)
    _write(root, "workspace.yaml", WORKSPACE)
    _write(root, "environment.yaml", ENVIRONMENT)
    _write(root, "deployment.yaml", DEPLOYMENT)
    return root


def _run(runner, *args):
    return runner.invoke(cli, ["build", "run", *[str(a) for a in args]])


# ---------------------------------------------------------------------------
# Exit codes
# ---------------------------------------------------------------------------


@pytest.mark.slow
def test_successful_build_exits_zero(runner, solution):
    result = _run(runner, "app", "--path", solution)
    assert result.exit_code == EXIT_SUCCESS, result.output


def test_unknown_deployment_exits_two(runner, solution):
    result = _run(runner, "ghost-deployment", "--path", solution)
    assert result.exit_code == EXIT_USAGE


def test_outside_a_solution_exits_two(runner, tmp_path):
    result = _run(runner, "app", "--path", tmp_path)
    assert result.exit_code == EXIT_USAGE


def test_invalid_solution_exits_three(runner, solution):
    # A deployment naming a workspace that does not exist fails cross-document
    # reference checks, so `require_valid()` raises before build_run() runs.
    _write(solution, "deployment.yaml", DEPLOYMENT.replace("workspace: main", "workspace: ghost-workspace"))
    result = _run(runner, "app", "--path", solution)
    assert result.exit_code == EXIT_VALIDATION


# ---------------------------------------------------------------------------
# Rendered output
# ---------------------------------------------------------------------------


def test_build_writes_rendered_artifacts_under_the_default_build_path(runner, solution):
    result = _run(runner, "app", "--path", solution)
    assert result.exit_code == EXIT_SUCCESS, result.output
    materialised = solution / "build" / "app" / "infra"
    assert (materialised / "main.tf").exists()
    assert (materialised / "strata.auto.tfvars.json").exists()


def test_build_path_option_overrides_the_default(runner, solution, tmp_path):
    custom = tmp_path / "out"
    result = _run(runner, "app", "--path", solution, "--build-path", custom)
    assert result.exit_code == EXIT_SUCCESS, result.output
    assert (custom / "infra" / "main.tf").exists()
    assert not (solution / "build").exists()


# ---------------------------------------------------------------------------
# --clean / --no-clean
# ---------------------------------------------------------------------------


def test_default_build_path_is_always_cleaned(runner, solution):
    """The default path is exclusively this build's own directory - always
    safe to wipe, no flag needed."""
    stale = solution / "build" / "app" / "stale.txt"
    stale.parent.mkdir(parents=True)
    stale.write_text("stale")

    result = _run(runner, "app", "--path", solution)

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert not stale.exists()


@pytest.mark.slow
def test_custom_build_path_is_not_cleaned_unless_requested(runner, solution, tmp_path):
    custom = tmp_path / "out"
    custom.mkdir()
    (custom / "leftover.txt").write_text("still here")

    result = _run(runner, "app", "--path", solution, "--build-path", custom)

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert (custom / "leftover.txt").read_text() == "still here"


@pytest.mark.slow
def test_custom_build_path_is_cleaned_when_clean_flag_given(runner, solution, tmp_path):
    custom = tmp_path / "out"
    custom.mkdir()
    (custom / "leftover.txt").write_text("still here")

    result = _run(runner, "app", "--path", solution, "--build-path", custom, "--clean")

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert not (custom / "leftover.txt").exists()


@pytest.mark.slow
def test_no_clean_flag_disables_cleaning_even_for_the_default_path(runner, solution):
    stale = solution / "build" / "app" / "stale.txt"
    stale.parent.mkdir(parents=True)
    stale.write_text("stale")

    result = _run(runner, "app", "--path", solution, "--no-clean")

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert stale.exists()


# ---------------------------------------------------------------------------
# --dry-run
# ---------------------------------------------------------------------------


def test_dry_run_writes_nothing(runner, solution):
    result = _run(runner, "app", "--path", solution, "--dry-run")

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert not (solution / "build").exists()


def test_dry_run_reports_planned_steps_in_console_output(runner, solution):
    result = _run(runner, "app", "--path", solution, "--dry-run")

    assert "would materialise provisioner" in result.output
    assert "would render provisioner" in result.output


def test_real_run_reports_steps_in_console_output_too(runner, solution):
    result = _run(runner, "app", "--path", solution)

    assert "materialised provisioner" in result.output
    assert "rendered provisioner" in result.output


def test_dry_run_still_exits_two_for_an_unknown_deployment(runner, solution):
    result = _run(runner, "ghost-deployment", "--path", solution, "--dry-run")
    assert result.exit_code == EXIT_USAGE


# ---------------------------------------------------------------------------
# --pin (docs/archive/version-lifecycle.md Phase 5)
# ---------------------------------------------------------------------------


def test_pin_overrides_spec_version_for_this_invocation_only(runner, solution):
    _write(
        solution,
        "version.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: version\nmeta:\n  name: prd\nspec:\n"
        "  pins:\n    remotes:\n      infra-remote: v2.0.0\n",
    )
    before = (solution / "deployment.yaml").read_text(encoding="utf-8")
    assert "version" not in before

    result = _run(runner, "app", "--path", solution, "--pin", "prd")

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert (solution / "deployment.yaml").read_text(encoding="utf-8") == before


def test_pin_names_an_unknown_version_exits_two(runner, solution):
    result = _run(runner, "app", "--path", solution, "--pin", "ghost")
    assert result.exit_code == EXIT_USAGE
    assert "ghost" in result.output


# ---------------------------------------------------------------------------
# JSON
# ---------------------------------------------------------------------------


@pytest.mark.slow
def test_json_reports_success(runner, solution):
    payload = json.loads(_run(runner, "app", "--path", solution, "--output", "json").output)
    assert payload["ok"] is True


# ---------------------------------------------------------------------------
# --resolve
# ---------------------------------------------------------------------------


@pytest.mark.slow
def test_without_resolve_an_integration_backed_secret_is_never_touched(runner, solution):
    _write(
        solution,
        "environment.yaml",
        ENVIRONMENT.replace(
            "spec: {}", "spec:\n  secrets:\n    - key: VAULT_SECRET\n      store: vault\n      value: kv/x\n"
        ),
    )
    result = _run(runner, "app", "--path", solution)
    assert result.exit_code == EXIT_SUCCESS, result.output


@pytest.mark.slow
def test_resolve_flag_reports_a_failed_integration_backed_secret(runner, solution):
    _write(
        solution,
        "environment.yaml",
        ENVIRONMENT.replace(
            "spec: {}", "spec:\n  secrets:\n    - key: VAULT_SECRET\n      store: vault\n      value: kv/x\n"
        ),
    )
    result = _run(runner, "app", "--path", solution, "--resolve")
    assert result.exit_code == EXIT_VALIDATION
    assert "no resolver implemented yet" in result.output


# ---------------------------------------------------------------------------
# --env-file
# ---------------------------------------------------------------------------


@pytest.mark.slow
def test_env_file_supplies_an_environment_store_variable(runner, solution, monkeypatch):
    monkeypatch.delenv("BUILD_CLI_PROBE_VAR", raising=False)
    _write(
        solution,
        "environment.yaml",
        ENVIRONMENT.replace(
            "spec: {}",
            "spec:\n  variables:\n    - key: GREETING\n      store: environment\n      value: BUILD_CLI_PROBE_VAR\n",
        ),
    )
    env_file = solution / ".env"
    env_file.write_text("BUILD_CLI_PROBE_VAR=hello-from-cli-test\n")

    result = _run(runner, "app", "--path", solution, "--env-file", env_file)

    assert result.exit_code == EXIT_SUCCESS, result.output
    # Terraform gets the value; resolved.yaml, which a git audit sink keeps, never does.
    tfvars = next((solution / "build" / "app").rglob("strata.auto.tfvars.json")).read_text()
    assert "hello-from-cli-test" in tfvars
    assert "hello-from-cli-test" not in (solution / "build" / "app" / "resolved.yaml").read_text()


# ---------------------------------------------------------------------------
# --offline (docs/design/helm-chart-deployment.md)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("args", "offline"), [((), False), (("--offline",), True)])
def test_offline_flag_reaches_the_build(runner, solution, monkeypatch, args, offline):
    from strata.utils.diagnostics import Diagnostics

    seen: dict = {}

    def _build_run(*positional, **kwargs):
        seen.update(kwargs)
        return Diagnostics()

    monkeypatch.setattr("strata.commands.build_command.build_run", _build_run)

    result = _run(runner, "app", "--path", solution, *args)

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert seen["offline"] is offline
