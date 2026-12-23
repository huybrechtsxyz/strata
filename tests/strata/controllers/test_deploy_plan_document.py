#!/usr/bin/env python3
"""P1 of docs/design/ai-output-review.md: every saved Terraform plan gets `<step>.plan.json` beside `<step>.tfplan`.

`terraform` is a scripted fake (`run_command`): `show -json` answers per test. `deploy plan` is
`deploy_run(dry_run=True)`, so the dry-run tests cover it.
"""

import json
from pathlib import Path

import pytest
from test_deploy_controller import _context, _terraform_solution

from strata.controllers.build_controller import build_run
from strata.controllers.deploy_controller import PLAN_DOCUMENT_SUFFIX, deploy_run
from strata.integrations.errors import IntegrationError
from strata.integrations.terraform import TerraformIntegration
from strata.utils.transport import CommandResult

PLAN = {"format_version": "1.2", "resource_changes": [{"address": "azurerm_x.a", "change": {"actions": ["create"]}}]}
SECRET = "hunter2-in-the-plan"


@pytest.fixture
def terraform(monkeypatch):
    """Every terraform call succeeds; `show` prints `state["show"]`. Records each call and whether it streamed."""
    state = {"show": CommandResult(returncode=0, stdout=json.dumps(PLAN), stderr=""), "plan": None, "calls": []}

    def _run(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        state["calls"].append((list(args), line_callback is not None))
        if args[1] == "show":
            return state["show"]
        if args[1] == "plan" and state["plan"] is not None:
            return state["plan"]
        if line_callback is not None:
            line_callback("stdout", "ok")
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module, "run_command", _run)
    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")
    return state


@pytest.fixture
def built(tmp_path: Path):
    root = _terraform_solution(tmp_path)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)
    return root, build_path


def _document(build_path: Path) -> Path:
    return build_path / "infra" / f"apply_infra{PLAN_DOCUMENT_SUFFIX}"


def _commands(state) -> list[str]:
    return [args[1] for args, _ in state["calls"]]


def _codes(diagnostics) -> list[str]:
    return [item.code for item in diagnostics.items]


# ---------------------------------------------------------------------------
# Which commands write it
# ---------------------------------------------------------------------------


def test_deploy_run_writes_the_plan_document_between_plan_and_apply(built, terraform):
    root, build_path = built

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert diagnostics.ok, diagnostics.messages()
    assert _commands(terraform) == ["init", "validate", "plan", "show", "apply", "output"]
    assert json.loads(_document(build_path).read_text(encoding="utf-8")) == PLAN


def test_a_dry_run_and_so_deploy_plan_writes_it(built, terraform):
    root, build_path = built
    steps: list[str] = []

    diagnostics = deploy_run(_context(root), "app", build_path, dry_run=True, on_step=steps.append)

    assert diagnostics.ok, diagnostics.messages()
    assert _commands(terraform) == ["init", "validate", "plan", "show"]
    assert _document(build_path).is_file()
    assert "wrote plan document for step 'apply_infra' (apply_infra.plan.json)" in steps


def test_show_reads_the_saved_plan_as_json_and_is_never_streamed(built, terraform):
    root, build_path = built
    terraform["show"] = CommandResult(returncode=0, stdout=json.dumps({**PLAN, "variables": {"pw": SECRET}}), stderr="")
    lines: list[str] = []

    deploy_run(_context(root), "app", build_path, dry_run=True, on_line=lambda step, stream, text: lines.append(text))

    show_args, streamed = next(call for call in terraform["calls"] if call[0][1] == "show")
    assert show_args[1:] == ["show", "-json", "apply_infra.tfplan"]
    assert not streamed
    assert not any(SECRET in line for line in lines)


def test_deploy_apply_applies_the_saved_plan_and_keeps_its_document(built, terraform):
    root, build_path = built
    (build_path / "infra" / "apply_infra.tfplan").write_text("fake plan", encoding="utf-8")
    _document(build_path).write_text(json.dumps(PLAN), encoding="utf-8")

    diagnostics = deploy_run(_context(root), "app", build_path, use_saved_plan=True)

    assert diagnostics.ok, diagnostics.messages()
    assert "show" not in _commands(terraform)
    assert json.loads(_document(build_path).read_text(encoding="utf-8")) == PLAN


def test_a_destroy_preview_never_touches_the_apply_plans_document(built, terraform):
    root, build_path = built
    _document(build_path).write_text(json.dumps(PLAN), encoding="utf-8")

    diagnostics = deploy_run(_context(root), "app", build_path, destroy=True, dry_run=True)

    assert diagnostics.ok, diagnostics.messages()
    assert "show" not in _commands(terraform)
    assert json.loads(_document(build_path).read_text(encoding="utf-8")) == PLAN


# ---------------------------------------------------------------------------
# Never a failed deploy, never a stale document
# ---------------------------------------------------------------------------


def test_a_failing_show_is_a_warning_and_the_apply_still_runs(built, terraform):
    root, build_path = built
    terraform["show"] = CommandResult(returncode=1, stdout="", stderr="\nError: Failed to read the given file\nmore")

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert diagnostics.ok, diagnostics.messages()
    assert "apply" in _commands(terraform)
    assert _codes(diagnostics) == ["plan_document_unavailable"]
    assert "Error: Failed to read the given file" in diagnostics.warnings[0].message
    assert not _document(build_path).exists()


@pytest.mark.parametrize("stdout", ["not json", "[1, 2]", '{"no_format_version": true}'])
def test_output_that_is_not_a_json_plan_is_a_warning_and_writes_nothing(built, terraform, stdout):
    root, build_path = built
    terraform["show"] = CommandResult(returncode=0, stdout=stdout, stderr="")

    diagnostics = deploy_run(_context(root), "app", build_path, dry_run=True)

    assert _codes(diagnostics) == ["plan_document_unavailable"]
    assert not _document(build_path).exists()


def test_a_stale_document_is_removed_when_planning_again(built, terraform):
    root, build_path = built
    _document(build_path).write_text('{"format_version": "1.2", "stale": true}', encoding="utf-8")
    terraform["show"] = CommandResult(returncode=1, stdout="", stderr="Error: boom")

    deploy_run(_context(root), "app", build_path, dry_run=True)

    assert not _document(build_path).exists()


def test_a_failed_plan_leaves_no_document(built, terraform):
    root, build_path = built
    _document(build_path).write_text(json.dumps(PLAN), encoding="utf-8")
    terraform["plan"] = CommandResult(returncode=1, stdout="", stderr="Error: invalid")

    diagnostics = deploy_run(_context(root), "app", build_path, dry_run=True)

    assert not diagnostics.ok
    assert "show" not in _commands(terraform)
    assert not _document(build_path).exists()


def test_a_document_that_cannot_be_written_is_a_warning_and_the_apply_still_runs(built, terraform, monkeypatch):
    import strata.controllers.deploy_controller as controller

    def _locked(source, target):
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(controller.os, "replace", _locked)
    root, build_path = built

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert diagnostics.ok, diagnostics.messages()
    assert "apply" in _commands(terraform)
    assert _codes(diagnostics) == ["plan_document_unavailable"]
    assert "could not be written (Access is denied)" in diagnostics.warnings[0].message
    assert not list((build_path / "infra").glob("apply_infra.plan*"))


def test_no_temporary_file_is_left_behind(built, terraform):
    root, build_path = built

    deploy_run(_context(root), "app", build_path, dry_run=True)

    assert sorted(p.name for p in (build_path / "infra").glob("apply_infra.plan*")) == ["apply_infra.plan.json"]


# ---------------------------------------------------------------------------
# The integration method
# ---------------------------------------------------------------------------


def test_terraform_plan_document_returns_shows_output(terraform):
    document = TerraformIntegration().plan_document(Path("."), "x.tfplan")

    assert json.loads(document) == PLAN
    assert terraform["calls"] == [(["terraform", "show", "-json", "x.tfplan"], False)]


def test_terraform_plan_document_names_the_first_error_line(terraform):
    terraform["show"] = CommandResult(returncode=1, stdout="", stderr="\n  Error: unsupported plan file\n detail")

    with pytest.raises(
        IntegrationError, match=r"'terraform show -json x.tfplan' failed: Error: unsupported plan file$"
    ):
        TerraformIntegration().plan_document(Path("."), "x.tfplan")


def test_a_tool_without_a_json_plan_returns_none():
    from strata.integrations.helm import HelmIntegration

    assert HelmIntegration().plan_document(Path("."), "x.tfplan") is None


# ---------------------------------------------------------------------------
# A plan with no changes is not applied
# ---------------------------------------------------------------------------

EMPTY_PLAN = {"format_version": "1.2", "applyable": False, "resource_changes": []}


def test_deploy_run_skips_the_apply_of_a_plan_with_no_changes_and_still_collects_outputs(built, terraform):
    root, build_path = built
    terraform["show"] = CommandResult(returncode=0, stdout=json.dumps(EMPTY_PLAN), stderr="")
    steps: list[str] = []

    diagnostics = deploy_run(_context(root), "app", build_path, force=True, on_step=steps.append)

    assert diagnostics.ok, diagnostics.messages()
    assert _commands(terraform) == ["init", "validate", "plan", "show", "output"]
    assert "no changes in the plan for step 'apply_infra', apply skipped" in steps


def test_deploy_run_applies_when_the_document_cannot_tell(built, terraform):
    root, build_path = built
    terraform["show"] = CommandResult(
        returncode=0, stdout='{"format_version": "1.2", "resource_changes": 7}', stderr=""
    )

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert diagnostics.ok, diagnostics.messages()
    assert "apply" in _commands(terraform)


def test_deploy_apply_skips_a_saved_plan_whose_document_has_no_changes(built, terraform):
    root, build_path = built
    (build_path / "infra" / "apply_infra.tfplan").write_text("fake plan", encoding="utf-8")
    _document(build_path).write_text(json.dumps(EMPTY_PLAN), encoding="utf-8")
    steps: list[str] = []

    diagnostics = deploy_run(_context(root), "app", build_path, use_saved_plan=True, on_step=steps.append)

    assert diagnostics.ok, diagnostics.messages()
    assert _commands(terraform) == ["init", "output"]
    assert "no changes in the plan for step 'apply_infra', apply skipped" in steps


def test_deploy_apply_without_a_plan_document_applies_the_saved_plan(built, terraform):
    root, build_path = built
    (build_path / "infra" / "apply_infra.tfplan").write_text("fake plan", encoding="utf-8")

    diagnostics = deploy_run(_context(root), "app", build_path, use_saved_plan=True)

    assert diagnostics.ok, diagnostics.messages()
    assert _commands(terraform) == ["init", "apply", "output"]
