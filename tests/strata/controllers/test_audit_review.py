#!/usr/bin/env python3
"""P4b of docs/design/ai-output-review.md: the plan review in the record of the deploy that applies the reviewed plan.

`deploy plan --summary`, then `deploy apply`, through the CLI. The fake terraform writes the saved plan `-out` names,
so the review can hash it and the apply can compare it.
"""

import hashlib
import json
from pathlib import Path

import pytest
from click.testing import CliRunner
from test_deploy_controller import _terraform_solution, _write

import strata.controllers.audit_run as audit_run_module
from strata.commands.cli import cli
from strata.commands.exit_codes import EXIT_SUCCESS
from strata.controllers.audit_run import _review_plan_matches
from strata.models.audit_manifest_model import ManifestStageModel
from strata.utils import layout
from strata.utils.diagnostics import Diagnostics
from strata.utils.transport import CommandResult

PLAN = {
    "format_version": "1.2",
    "resource_changes": [
        {
            "address": "azurerm_postgresql_flexible_server.main",
            "mode": "managed",
            "type": "azurerm_postgresql_flexible_server",
            "action_reason": "replace_because_cannot_update",
            "change": {"actions": ["delete", "create"], "replace_paths": [["sku_name"]]},
        }
    ],
}


@pytest.fixture(autouse=True)
def _outside_ci(monkeypatch):
    for name in ("TF_BUILD", "GITHUB_ACTIONS"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def terraform(monkeypatch):
    """Every call succeeds; `plan` writes the file `-out` names, `show -json` prints PLAN, `apply` fails on demand."""
    state = {"plan_bytes": b"saved plan 1", "apply": CommandResult(returncode=0, stdout="ok", stderr="")}

    def _run(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        if args[1] == "plan":
            out = next((a.split("=", 1)[1] for a in args if a.startswith("-out=")), None)
            if out is None and "-out" in args:
                out = args[args.index("-out") + 1]
            if out is not None:
                (Path(cwd) / out).write_bytes(state["plan_bytes"])
        if args[1] == "show":
            return CommandResult(returncode=0, stdout=json.dumps(PLAN), stderr="")
        if args[1] == "apply":
            return state["apply"]
        return CommandResult(returncode=0, stdout="ok" if args[1] != "output" else "{}", stderr="")

    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module, "run_command", _run)
    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")
    return state


@pytest.fixture
def root(tmp_path):
    root = _terraform_solution(tmp_path)
    assert CliRunner().invoke(cli, ["build", "run", "app", "--path", str(root)]).exit_code == EXIT_SUCCESS
    return root


def _cli(root: Path, *args: str):
    return CliRunner().invoke(cli, [*args[:2], "app", "--path", str(root), *args[2:]])


def _record(root: Path) -> Path:
    (manifest,) = layout.audit_dir(root).rglob("_manifest.json")
    return manifest.parent


def _manifest(root: Path) -> dict:
    return json.loads((_record(root) / "_manifest.json").read_text(encoding="utf-8"))


def test_deploy_apply_keeps_the_review_the_plan_was_approved_on(root, terraform):
    assert _cli(root, "deploy", "plan", "--summary").exit_code == EXIT_SUCCESS

    result = _cli(root, "deploy", "apply")

    assert result.exit_code == EXIT_SUCCESS, result.output
    review = _manifest(root)["review"]
    assert review["required"] is True
    assert review["reasons"] == [
        "replace: apply_infra: azurerm_postgresql_flexible_server.main (cannot update in place: sku_name)"
    ]
    assert review["plan_matches"] is True
    assert review["withheld"] is False
    assert "ai" not in review
    kept = _record(root)
    markdown = (kept / "_review.md").read_bytes()
    assert review["path"] == "_review.md"
    assert review["sha256"] == "sha256:" + hashlib.sha256(markdown).hexdigest()
    assert markdown == (root / "build" / "app" / "_review.md").read_bytes()
    saved = json.loads((kept / "_review.json").read_text(encoding="utf-8"))
    assert saved["steps"][0]["plan_file"] == "infra/apply_infra.tfplan"
    assert saved["steps"][0]["plan_sha256"] == "sha256:" + hashlib.sha256(b"saved plan 1").hexdigest()


def test_a_failed_apply_still_keeps_what_was_approved(root, terraform):
    _cli(root, "deploy", "plan", "--summary")
    terraform["apply"] = CommandResult(returncode=1, stdout="", stderr="Error: boom")

    result = _cli(root, "deploy", "apply")

    assert result.exit_code != EXIT_SUCCESS
    manifest = _manifest(root)
    assert manifest["status"] != "success"
    assert manifest["review"]["required"] is True
    assert (_record(root) / "_review.md").exists()


def test_another_saved_plan_than_the_reviewed_one_is_recorded_and_warned_about(root, terraform):
    _cli(root, "deploy", "plan", "--summary")
    (root / "build" / "app" / "infra" / "apply_infra.tfplan").write_bytes(b"a different plan")

    result = _cli(root, "deploy", "apply", "--output", "json")

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert _manifest(root)["review"]["plan_matches"] is False
    codes = [item["code"] for item in json.loads(result.stdout)["diagnostics"]]
    assert "audit_review_stale" in codes


def test_without_a_review_the_record_has_none(root, terraform):
    _cli(root, "deploy", "plan")

    assert _cli(root, "deploy", "apply").exit_code == EXIT_SUCCESS

    assert "review" not in _manifest(root)
    assert not (_record(root) / "_review.md").exists()
    assert not (_record(root) / "_review.json").exists()


def test_deploy_run_plans_again_and_so_records_no_review(root, terraform):
    _cli(root, "deploy", "plan", "--summary")

    assert _cli(root, "deploy", "run").exit_code == EXIT_SUCCESS

    assert "review" not in _manifest(root)


def test_an_unreadable_review_is_a_warning_and_left_out(root, terraform):
    _cli(root, "deploy", "plan", "--summary")
    (root / "build" / "app" / "_review.json").write_text("{not json", encoding="utf-8")

    result = _cli(root, "deploy", "apply", "--output", "json")

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert "review" not in _manifest(root)
    codes = [item["code"] for item in json.loads(result.stdout)["diagnostics"]]
    assert "audit_review_unreadable" in codes


def test_the_ai_section_s_verdict_is_recorded(root, terraform):
    _cli(root, "deploy", "plan", "--summary")
    path = root / "build" / "app" / "_review.json"
    review = json.loads(path.read_text(encoding="utf-8"))
    review["ai"] = {
        "integration": "claude",
        "provider": "claude",
        "model": "claude-haiku-5-5",
        "risk": "high",
        "summary": "Replaces the database.",
        "notes": [],
        "prompt_version": "plan-review/1",
        "instructions_sha256": None,
        "input_tokens": 1,
        "output_tokens": 1,
        "dropped": 0,
    }
    path.write_text(json.dumps(review), encoding="utf-8")

    _cli(root, "deploy", "apply")

    assert _manifest(root)["review"]["ai"] == {
        "integration": "claude",
        "provider": "claude",
        "model": "claude-haiku-5-5",
        "risk": "high",
        "prompt_version": "plan-review/1",
    }


def test_the_instructions_files_the_ai_read_are_recorded_in_order(root, terraform):
    _cli(root, "deploy", "plan", "--summary")
    path = root / "build" / "app" / "_review.json"
    review = json.loads(path.read_text(encoding="utf-8"))
    files = [{"path": "reviews/_shared.txt", "sha256": "a" * 64}, {"path": "reviews/ring.txt", "sha256": "b" * 64}]
    review["ai"] = {
        "integration": "claude",
        "provider": "claude",
        "model": "claude-haiku-5-5",
        "risk": "low",
        "summary": "Adds a tag.",
        "notes": [],
        "prompt_version": "plan-review/1",
        "instructions_sha256": "c" * 64,
        "instructions": files,
        "input_tokens": 1,
        "output_tokens": 1,
        "dropped": 0,
    }
    path.write_text(json.dumps(review), encoding="utf-8")

    _cli(root, "deploy", "apply")

    ai = _manifest(root)["review"]["ai"]
    assert ai["instructions_sha256"] == "c" * 64
    assert ai["instructions"] == files


def test_a_git_sink_receives_both_review_files(tmp_path, terraform, monkeypatch):
    from strata.controllers.audit_push import PushResult

    root = _terraform_solution(tmp_path)
    _write(
        root,
        "strata.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: solution\nmeta:\n  name: s\nspec:\n"
        "  remotes:\n    - name: audit-repo\n      type: git\n      url: https://example.invalid/audit.git\n"
        "      reference: main\n",
    )
    _write(
        root,
        "configuration.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: configuration\nmeta:\n  name: cfg\nspec:\n"
        "  audit:\n    sinks:\n      - name: audit-repo\n        git:\n          remote: audit-repo\n"
        "          branch: main\n          path: audit\n",
    )
    pushed: dict[str, Path] = {}
    monkeypatch.setattr(audit_run_module, "push_audit_files", lambda *a, **k: pushed.update(a[3]) or PushResult(True))
    assert CliRunner().invoke(cli, ["build", "run", "app", "--path", str(root)]).exit_code == EXIT_SUCCESS
    _cli(root, "deploy", "plan", "--summary")

    result = _cli(root, "deploy", "apply")

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert {"_manifest.json", "_review.md", "_review.json"} <= set(pushed)


# ---------------------------------------------------------------------------
# Which steps are compared
# ---------------------------------------------------------------------------


def _stage(name: str, status: str = "success") -> ManifestStageModel:
    return ManifestStageModel(name=name, status=status)


@pytest.fixture
def two_plans(tmp_path):
    for name in ("a", "b"):
        (tmp_path / f"{name}.tfplan").write_bytes(name.encode())
    review = {
        "steps": [
            {"step": "a", "plan_file": "a.tfplan", "plan_sha256": "sha256:" + hashlib.sha256(b"a").hexdigest()},
            {"step": "b", "plan_file": "b.tfplan", "plan_sha256": "sha256:" + hashlib.sha256(b"stale").hexdigest()},
            {"step": "helm", "plan_file": None, "plan_sha256": None},
        ]
    }
    return tmp_path, review


def test_only_the_applied_steps_are_compared(two_plans):
    build, review = two_plans
    diagnostics = Diagnostics()

    assert _review_plan_matches(build, review, [_stage("a"), _stage("b", "skipped")], diagnostics) is True
    assert not diagnostics.items


def test_every_step_is_compared_without_stages_and_a_difference_is_named(two_plans):
    build, review = two_plans
    diagnostics = Diagnostics()

    assert _review_plan_matches(build, review, [], diagnostics) is False
    (warning,) = diagnostics.warnings
    assert "for step(s) b;" in warning.message


def test_nothing_to_compare_is_none(two_plans):
    build, review = two_plans

    assert _review_plan_matches(build, review, [_stage("helm")], Diagnostics()) is None


def test_a_plan_file_outside_the_build_path_never_matches(two_plans):
    build, review = two_plans
    review["steps"][0]["plan_file"] = "../a.tfplan"

    assert _review_plan_matches(build, review, [_stage("a")], Diagnostics()) is False
