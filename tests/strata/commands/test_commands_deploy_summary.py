#!/usr/bin/env python3
"""`deploy plan --summary` and `deploy run --dry-run --summary` (docs/design/ai-output-review.md, P2)."""

import json

import pytest
from click.testing import CliRunner
from test_commands_deploy import DEPLOYMENT, ENVIRONMENT, MANIFEST, PROVIDER, RESOURCE, WORKSPACE, _build, _write

from strata.commands.cli import cli
from strata.commands.exit_codes import EXIT_SUCCESS, EXIT_USAGE, EXIT_VALIDATION
from strata.utils.transport import CommandResult

SECRET = "hunter2-in-the-plan"
PLAN = {
    "format_version": "1.2",
    "variables": {"password": {"value": SECRET}},
    "resource_changes": [
        {
            "address": "azurerm_key_vault.old",
            "mode": "managed",
            "type": "azurerm_key_vault",
            "action_reason": "delete_because_no_resource_config",
            "change": {"actions": ["delete"], "before": {"secret": SECRET}, "after": None},
        },
        {
            "address": "azurerm_resource_group.rg",
            "mode": "managed",
            "type": "azurerm_resource_group",
            "change": {"actions": ["create"], "before": None, "after": {"name": "rg"}},
        },
    ],
}


@pytest.fixture(autouse=True)
def _outside_ci(monkeypatch):
    """This suite may itself run in a pipeline: never write to its real outputs."""
    for name in ("TF_BUILD", "GITHUB_ACTIONS"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def runner():
    return CliRunner()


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


@pytest.fixture
def terraform(monkeypatch):
    """Every call succeeds; `show -json` prints `state["show"]`, `plan` returns `state["plan"]`."""
    state = {"show": json.dumps(PLAN), "plan": CommandResult(returncode=0, stdout="ok", stderr="")}

    def _run(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        if args[1] == "show":
            return CommandResult(returncode=0, stdout=state["show"], stderr="")
        if args[1] == "plan":
            return state["plan"]
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module, "run_command", _run)
    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")
    return state


def _plan(runner, solution, *extra):
    return runner.invoke(cli, ["deploy", "plan", "app", "--path", str(solution), *extra])


def test_deploy_plan_summary_prints_the_review_and_writes_both_files(runner, solution, terraform):
    _build(runner, solution)

    result = _plan(runner, solution, "--summary")

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert "## Plan review: app" in result.stdout
    assert "destroy: apply_infra: azurerm_key_vault.old (removed from the configuration)" in result.stdout
    build = solution / "build" / "app"
    review = json.loads((build / "_review.json").read_text(encoding="utf-8"))
    assert review["required"] is True
    assert (build / "_review.md").read_text(encoding="utf-8").startswith("## Plan review: app")
    assert SECRET not in result.output
    assert SECRET not in (build / "_review.json").read_text(encoding="utf-8")


def test_required_never_changes_the_exit_code(runner, solution, terraform):
    _build(runner, solution)

    result = _plan(runner, solution, "--summary", "--output", "json")

    assert result.exit_code == EXIT_SUCCESS, result.output
    document = json.loads(result.stdout)
    assert document["ok"] is True
    assert document["data"]["review"]["required"] is True
    assert document["data"]["review"]["steps"][0]["counts"]["destroy"] == 1


def test_without_summary_nothing_is_reviewed_and_an_old_review_is_removed(runner, solution, terraform):
    _build(runner, solution)
    build = solution / "build" / "app"
    (build / "_review.json").write_text("{}", encoding="utf-8")

    result = _plan(runner, solution)

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert "Plan review" not in result.stdout
    assert not (build / "_review.json").exists()


def test_a_failed_plan_writes_no_review(runner, solution, terraform):
    _build(runner, solution)
    terraform["plan"] = CommandResult(returncode=1, stdout="", stderr="plan exploded")

    result = _plan(runner, solution, "--summary")

    assert result.exit_code == EXIT_VALIDATION
    assert not (solution / "build" / "app" / "_review.json").exists()


def test_an_unreadable_plan_asks_for_a_person(runner, solution, terraform):
    _build(runner, solution)
    terraform["show"] = "not json"

    result = _plan(runner, solution, "--summary", "--output", "json")

    assert result.exit_code == EXIT_SUCCESS, result.output
    review = json.loads(result.stdout)["data"]["review"]
    assert review["required"] is True
    assert review["reasons"] == ["not reviewed: apply_infra: no plan document — the tool's output is not a JSON plan"]


def test_azure_pipelines_gets_its_logging_commands_on_stdout(runner, solution, terraform, monkeypatch):
    _build(runner, solution)
    monkeypatch.setenv("TF_BUILD", "True")
    monkeypatch.setenv("BUILD_BUILDID", "42")

    result = _plan(runner, solution, "--summary")

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert "##vso[task.setvariable variable=required;isOutput=true]true" in result.stdout
    summary = solution / "build" / "app" / "_review.md"
    assert f"##vso[task.uploadsummary]{summary.absolute()}" in result.stdout


def test_under_output_json_the_logging_commands_go_to_stderr(runner, solution, terraform, monkeypatch):
    _build(runner, solution)
    monkeypatch.setenv("TF_BUILD", "True")
    monkeypatch.setenv("BUILD_BUILDID", "42")

    result = _plan(runner, solution, "--summary", "--output", "json")

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert "##vso[task.setvariable variable=required;isOutput=true]true" in result.stderr
    json.loads(result.stdout)


def test_github_actions_gets_its_output_and_summary_files(runner, solution, terraform, monkeypatch, tmp_path):
    _build(runner, solution)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_RUN_ID", "7")
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "gh_output"))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "gh_summary"))

    result = _plan(runner, solution, "--summary")

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert "required<<ghadelimiter_" in (tmp_path / "gh_output").read_text(encoding="utf-8")
    assert (tmp_path / "gh_summary").read_text(encoding="utf-8").startswith("## Plan review: app")


def test_a_pipeline_file_that_cannot_be_written_is_a_warning(runner, solution, terraform, monkeypatch, tmp_path):
    _build(runner, solution)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_RUN_ID", "7")
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "missing" / "gh_output"))

    result = _plan(runner, solution, "--summary", "--output", "json")

    assert result.exit_code == EXIT_SUCCESS, result.output
    codes = [item["code"] for item in json.loads(result.stdout)["diagnostics"]]
    assert codes == ["plan_review_not_published"]


def test_deploy_run_dry_run_summary_reviews_too(runner, solution, terraform):
    _build(runner, solution)

    result = runner.invoke(cli, ["deploy", "run", "app", "--path", str(solution), "--dry-run", "--summary"])

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert "## Plan review: app" in result.stdout
    assert (solution / "build" / "app" / "_review.json").exists()


def test_deploy_run_summary_needs_dry_run(runner, solution, terraform):
    _build(runner, solution)

    result = runner.invoke(cli, ["deploy", "run", "app", "--path", str(solution), "--summary"])

    assert result.exit_code == EXIT_USAGE
    assert "--summary needs --dry-run" in result.output
