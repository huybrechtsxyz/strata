#!/usr/bin/env python3
"""Tests for `strata deploy run` (docs/design/deploy-command.md).

Every test runs `build run` first (via the real CLI, matching real usage)
to populate `--build-path`, then exercises `deploy run` against it with
`run_command`/`shutil.which` stubbed — no real `terraform` binary needed,
same convention `test_deploy_controller.py` already established.
"""

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from strata.commands.cli import cli
from strata.commands.exit_codes import EXIT_SUCCESS, EXIT_USAGE, EXIT_VALIDATION
from strata.utils.transport import CommandResult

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


@pytest.fixture
def _stub_terraform(monkeypatch):
    """No real `terraform` binary needed — every call succeeds."""
    calls: list[list[str]] = []

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        calls.append(list(args))
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module, "run_command", _fake_run_command)
    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")
    return calls


def _build(runner, solution):
    result = runner.invoke(cli, ["build", "run", "app", "--path", str(solution)])
    assert result.exit_code == EXIT_SUCCESS, result.output


def _deploy(runner, *args):
    return runner.invoke(cli, ["deploy", "run", *[str(a) for a in args]])


# ---------------------------------------------------------------------------
# Exit codes
# ---------------------------------------------------------------------------


@pytest.mark.slow
def test_successful_deploy_exits_zero(runner, solution, _stub_terraform):
    _build(runner, solution)
    result = _deploy(runner, "app", "--path", solution, "--force")
    assert result.exit_code == EXIT_SUCCESS, result.output


def test_unknown_deployment_exits_two(runner, solution, _stub_terraform):
    _build(runner, solution)
    result = _deploy(runner, "ghost-deployment", "--path", solution, "--force")
    assert result.exit_code == EXIT_USAGE


def test_outside_a_solution_exits_two(runner, tmp_path, _stub_terraform):
    result = _deploy(runner, "app", "--path", tmp_path, "--force")
    assert result.exit_code == EXIT_USAGE


def test_invalid_solution_exits_three(runner, solution, _stub_terraform):
    _write(solution, "deployment.yaml", DEPLOYMENT.replace("workspace: main", "workspace: ghost-workspace"))
    result = _deploy(runner, "app", "--path", solution, "--force")
    assert result.exit_code == EXIT_VALIDATION


@pytest.mark.slow
def test_step_failure_exits_three(runner, solution, monkeypatch):
    _build(runner, solution)

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        if args[1] == "plan":
            return CommandResult(returncode=1, stdout="", stderr="plan exploded")
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module, "run_command", _fake_run_command)
    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

    result = _deploy(runner, "app", "--path", solution, "--force")
    assert result.exit_code == EXIT_VALIDATION


# ---------------------------------------------------------------------------
# Options wiring
# ---------------------------------------------------------------------------


@pytest.mark.slow
def test_build_path_option_overrides_the_default(runner, solution, tmp_path, _stub_terraform):
    custom = tmp_path / "out"
    result = runner.invoke(cli, ["build", "run", "app", "--path", str(solution), "--build-path", str(custom)])
    assert result.exit_code == EXIT_SUCCESS, result.output

    result = _deploy(runner, "app", "--path", solution, "--build-path", custom, "--force")
    assert result.exit_code == EXIT_SUCCESS, result.output


def test_dry_run_calls_plan_but_not_apply(runner, solution, _stub_terraform):
    """`--dry-run` now runs a real preview (init/validate/plan) and stops;
    the old "zero tool contact" meaning moved to `--smoke-test`.
    """
    _build(runner, solution)
    result = _deploy(runner, "app", "--path", solution, "--dry-run")
    assert result.exit_code == EXIT_SUCCESS, result.output
    commands = [call[1] for call in _stub_terraform]
    assert commands == ["init", "validate", "plan", "show"]


def test_smoke_test_never_calls_run_command(runner, solution, _stub_terraform):
    """`--smoke-test` keeps the old `--dry-run` meaning permanently: zero
    tool contact at all."""
    _build(runner, solution)
    result = _deploy(runner, "app", "--path", solution, "--smoke-test")
    assert result.exit_code == EXIT_SUCCESS, result.output
    assert _stub_terraform == []


def test_dry_run_and_smoke_test_are_mutually_exclusive(runner, solution, _stub_terraform):
    _build(runner, solution)
    result = _deploy(runner, "app", "--path", solution, "--dry-run", "--smoke-test")
    assert result.exit_code == EXIT_USAGE, result.output
    assert _stub_terraform == []


@pytest.fixture
def _stub_terraform_streaming(monkeypatch):
    """Like `_stub_terraform`, but also invokes `line_callback` with one
    fake line per call."""

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        if line_callback is not None:
            line_callback("stdout", f"fake output for {' '.join(args)}")
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module, "run_command", _fake_run_command)
    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")


@pytest.mark.slow
def test_follow_streams_tool_prefixed_lines_on_console_output(runner, solution, _stub_terraform_streaming):
    _build(runner, solution)
    result = _deploy(runner, "app", "--path", solution, "--force", "--follow")
    assert result.exit_code == EXIT_SUCCESS, result.output
    assert "terraform │" in result.output


@pytest.mark.slow
def test_follow_reroutes_to_stderr_with_json_output(runner, solution, _stub_terraform_streaming):
    """Previously `--follow` was silently inert under `--output json` (no
    warning, lines dropped entirely) — now it reroutes every line to
    stderr instead, matching `--verbose`'s own real precedent, while
    stdout stays exactly one parseable JSON document."""
    _build(runner, solution)
    result = _deploy(runner, "app", "--path", solution, "--force", "--follow", "--output", "json")
    assert result.exit_code == EXIT_SUCCESS, result.output
    assert "terraform │" in result.stderr
    assert "terraform │" not in result.stdout
    json.loads(result.stdout)


def test_follow_ndjson_requires_output_json(runner, solution, _stub_terraform_streaming):
    _build(runner, solution)
    result = _deploy(runner, "app", "--path", solution, "--force", "--follow", "ndjson")
    assert result.exit_code == EXIT_USAGE, result.output


@pytest.mark.slow
def test_follow_ndjson_streams_line_and_progress_events_to_stdout(runner, solution, _stub_terraform_streaming):
    """`--follow ndjson` (requires `--output json`) streams one JSON event
    per subprocess line and per progress message to stdout, ending with
    the normal `build_envelope()` result as the final line — unchanged
    from plain `--output json`, not a bespoke shape (docs/archive/
    ndjson-output.md's "Final event shape" decision)."""
    _build(runner, solution)
    result = _deploy(runner, "app", "--path", solution, "--force", "--follow", "ndjson", "--output", "json")
    assert result.exit_code == EXIT_SUCCESS, result.output

    events = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
    assert len(events) > 1  # at least one live event, plus the final envelope

    live, final = events[:-1], events[-1]
    kinds = {entry["event"] for entry in live}
    assert "line" in kinds
    assert "progress" in kinds
    assert any(entry["event"] == "line" and entry["tool"] == "terraform" for entry in live)

    assert final["ok"] is True
    assert final["command"] == "deploy run"
    assert "event" not in final


@pytest.mark.slow
def test_follow_ndjson_does_not_escape_non_ascii_text(runner, solution, monkeypatch):
    """`json.dumps(..., ensure_ascii=False)` must match `format_json()`'s
    own policy — a non-ASCII subprocess line should appear literally in
    the `line` event, not as a `\\uXXXX` escape sequence."""
    _build(runner, solution)

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        if line_callback is not None:
            line_callback("stdout", "café résumé → done")
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module, "run_command", _fake_run_command)
    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

    result = _deploy(runner, "app", "--path", solution, "--force", "--follow", "ndjson", "--output", "json")
    assert result.exit_code == EXIT_SUCCESS, result.output
    assert "café résumé → done" in result.stdout
    assert "\\u" not in result.stdout


@pytest.mark.slow
def test_stage_option_restricts_execution(runner, solution, _stub_terraform):
    _build(runner, solution)
    result = _deploy(runner, "app", "--path", solution, "--force", "--stage", "apply_infra")
    assert result.exit_code == EXIT_SUCCESS, result.output
    assert any(call[1] == "apply" for call in _stub_terraform)
    # A run narrowed to some steps says so in its record, so it never counts as deploying its pins.
    assert _latest_manifest(solution)["restricted"] == {"stages": ["apply_infra"]}


@pytest.mark.slow
def test_a_run_of_every_step_records_no_restriction(runner, solution, _stub_terraform):
    _build(runner, solution)
    result = _deploy(runner, "app", "--path", solution, "--force")
    assert result.exit_code == EXIT_SUCCESS, result.output
    assert "restricted" not in _latest_manifest(solution)


def _latest_manifest(solution: Path) -> dict:
    """The newest `_manifest.json` under the solution's local audit folder."""
    from strata.utils import layout

    newest = max(layout.audit_dir(solution).rglob("_manifest.json"), key=lambda path: path.parent.name)
    return json.loads(newest.read_text(encoding="utf-8"))


def test_stage_and_scope_options_are_repeatable(runner, solution, monkeypatch):
    import strata.commands.deploy_command as deploy_command_module
    from strata.utils.diagnostics import Diagnostics

    seen: dict[str, object] = {}

    def _fake_deploy_run(*args, **kwargs):
        seen.update(kwargs)
        return Diagnostics()

    monkeypatch.setattr(deploy_command_module, "deploy_run", _fake_deploy_run)
    result = runner.invoke(
        cli,
        ["deploy", "plan", "app", "--path", str(solution), "--stage", "a", "--stage", "b", "--scope", "infra"],
    )
    assert result.exit_code == EXIT_SUCCESS, result.output
    assert seen["stages"] == ("a", "b")
    assert seen["scopes"] == ("infra",)


@pytest.mark.slow
def test_stage_option_rejects_unknown_stage(runner, solution, _stub_terraform):
    _build(runner, solution)
    result = _deploy(runner, "app", "--path", solution, "--force", "--stage", "ghost-stage")
    assert result.exit_code == EXIT_SUCCESS, result.output
    assert _stub_terraform == []


def test_force_flag_is_accepted_and_currently_inert(runner, solution, _stub_terraform):
    _build(runner, solution)
    result = _deploy(runner, "app", "--path", solution)
    assert result.exit_code == EXIT_SUCCESS, result.output
    apply_call = next(call for call in _stub_terraform if call[1] == "apply")
    assert "-auto-approve" not in apply_call


# ---------------------------------------------------------------------------
# --pin (docs/archive/version-lifecycle.md Phase 5)
# ---------------------------------------------------------------------------


@pytest.mark.slow
def test_pin_is_accepted_and_overrides_spec_version(runner, solution, _stub_terraform):
    _write(
        solution,
        "version.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: version\nmeta:\n  name: prd\nspec:\n  pins: {}\n",
    )
    _build(runner, solution)
    before = (solution / "deployment.yaml").read_text(encoding="utf-8")

    result = _deploy(runner, "app", "--path", solution, "--force", "--pin", "prd")

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert (solution / "deployment.yaml").read_text(encoding="utf-8") == before


@pytest.mark.slow
def test_pin_names_an_unknown_version_exits_two(runner, solution, _stub_terraform):
    _build(runner, solution)
    result = _deploy(runner, "app", "--path", solution, "--force", "--pin", "ghost")
    assert result.exit_code == EXIT_USAGE
    assert _stub_terraform == []


# ---------------------------------------------------------------------------
# --output-max-age (docs/archive/cross-run-step-output-delivery.md)
# ---------------------------------------------------------------------------


def test_output_max_age_is_accepted_and_inert_without_a_configured_output_store(runner, solution, _stub_terraform):
    """No `output_store` configured on the workspace at all \u2014 the option
    is parsed and threaded through, but has nothing to act on."""
    _build(runner, solution)
    result = _deploy(runner, "app", "--path", solution, "--force", "--output-max-age", "60")
    assert result.exit_code == EXIT_SUCCESS, result.output


def test_output_max_age_rejects_a_non_integer_value(runner, solution, _stub_terraform):
    _build(runner, solution)
    result = _deploy(runner, "app", "--path", solution, "--force", "--output-max-age", "not-a-number")
    assert result.exit_code == EXIT_USAGE


def test_output_max_age_rejects_a_non_positive_value(runner, solution, _stub_terraform):
    """Matches `WorkspaceSpecModel.output_store_max_age`'s own `ge=1` —
    a CLI override should reject the same invalid range, not just the
    workspace-level config field."""
    _build(runner, solution)
    result = _deploy(runner, "app", "--path", solution, "--force", "--output-max-age", "0")
    assert result.exit_code == EXIT_USAGE


# ---------------------------------------------------------------------------
# --change-* (docs/design/audit-trail.md, "Change reference")
# ---------------------------------------------------------------------------


@pytest.mark.slow
def test_change_reference_flags_populate_the_manifest(runner, solution, _stub_terraform):
    from strata.utils import layout

    _build(runner, solution)
    result = _deploy(
        runner,
        "app",
        "--path",
        solution,
        "--force",
        "--change-system",
        "jira",
        "--change-id",
        "OPS-1234",
        "--change-reason",
        "planned maintenance",
    )
    assert result.exit_code == EXIT_SUCCESS, result.output

    manifest_path = next(layout.audit_dir(solution).rglob("_manifest.json"))
    manifest_text = manifest_path.read_text()
    assert '"system": "jira"' in manifest_text
    assert '"id": "OPS-1234"' in manifest_text
    assert '"reason": "planned maintenance"' in manifest_text


def test_partial_change_reference_flags_exit_two_before_deploy_runs(runner, solution, _stub_terraform):
    _build(runner, solution)
    result = _deploy(runner, "app", "--path", solution, "--force", "--change-system", "jira")
    assert result.exit_code == EXIT_USAGE
    assert _stub_terraform == []  # deploy_run() must never have been called


@pytest.mark.slow
def test_change_approval_flags_populate_the_manifest(runner, solution, _stub_terraform):
    from strata.utils import layout

    _build(runner, solution)
    result = _deploy(
        runner,
        "app",
        "--path",
        solution,
        "--force",
        "--change-system",
        "jira",
        "--change-id",
        "OPS-1234",
        "--change-reason",
        "planned maintenance",
        "--change-approved-by",
        "jsmith",
        "--change-approved-at",
        "2026-10-04T09:00:00+00:00",
    )
    assert result.exit_code == EXIT_SUCCESS, result.output

    manifest_path = next(layout.audit_dir(solution).rglob("_manifest.json"))
    manifest_text = manifest_path.read_text()
    assert '"approved_by": "jsmith"' in manifest_text
    assert '"approved_at": "2026-10-04T09:00:00+00:00"' in manifest_text


def test_partial_change_approval_flags_exit_two_before_deploy_runs(runner, solution, _stub_terraform):
    _build(runner, solution)
    result = _deploy(
        runner,
        "app",
        "--path",
        solution,
        "--force",
        "--change-system",
        "jira",
        "--change-id",
        "OPS-1234",
        "--change-reason",
        "planned maintenance",
        "--change-approved-by",
        "jsmith",
    )
    assert result.exit_code == EXIT_USAGE
    assert _stub_terraform == []  # deploy_run() must never have been called


def test_change_approval_flags_without_the_base_trio_exit_two(runner, solution, _stub_terraform):
    """An approval needs a change reference to approve — --change-approved-by/
    --change-approved-at alone (no --change-system/--change-id/--change-reason)
    must not be silently dropped."""
    _build(runner, solution)
    result = _deploy(
        runner,
        "app",
        "--path",
        solution,
        "--force",
        "--change-approved-by",
        "jsmith",
        "--change-approved-at",
        "2026-10-04T09:00:00+00:00",
    )
    assert result.exit_code == EXIT_USAGE
    assert _stub_terraform == []


# ---------------------------------------------------------------------------
# `deploy setup`/`deploy check` (docs/design/deploy-pipeline-stage-commands.md)
# ---------------------------------------------------------------------------


def test_deploy_setup_calls_only_init(runner, solution, _stub_terraform):
    _build(runner, solution)
    result = runner.invoke(cli, ["deploy", "setup", "app", "--path", str(solution)])
    assert result.exit_code == EXIT_SUCCESS, result.output
    commands = [call[1] for call in _stub_terraform]
    assert commands == ["init"]


def test_deploy_check_calls_init_then_validate(runner, solution, _stub_terraform):
    _build(runner, solution)
    result = runner.invoke(cli, ["deploy", "check", "app", "--path", str(solution)])
    assert result.exit_code == EXIT_SUCCESS, result.output
    commands = [call[1] for call in _stub_terraform]
    assert commands == ["init", "validate"]


def test_deploy_check_unknown_deployment_exits_two(runner, solution, _stub_terraform):
    _build(runner, solution)
    result = runner.invoke(cli, ["deploy", "check", "ghost-deployment", "--path", str(solution)])
    assert result.exit_code == EXIT_USAGE


@pytest.mark.slow
def test_deploy_check_step_failure_exits_three(runner, solution, monkeypatch):
    _build(runner, solution)

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        if args[1] == "validate":
            return CommandResult(returncode=1, stdout="", stderr="validate exploded")
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module, "run_command", _fake_run_command)
    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

    result = runner.invoke(cli, ["deploy", "check", "app", "--path", str(solution)])
    assert result.exit_code == EXIT_VALIDATION


def test_deploy_setup_and_check_forward_stage_and_scope(runner, solution, _stub_terraform):
    _build(runner, solution)
    result = runner.invoke(cli, ["deploy", "setup", "app", "--path", str(solution), "--stage", "apply_infra"])
    assert result.exit_code == EXIT_SUCCESS, result.output
    result = runner.invoke(cli, ["deploy", "check", "app", "--path", str(solution), "--scope", "infra"])
    assert result.exit_code == EXIT_SUCCESS, result.output


def test_deploy_check_help_lists_check_not_validate(runner):
    """`check` is the canonical, documented name; `validate` is a hidden
    alias (docs/design/deploy-pipeline-stage-commands.md's naming-collision
    resolution) — must not clutter `--help`'s command list. (The word
    "validate" legitimately appears in `check`'s own help text, describing
    what it runs — only the command *list* itself must omit a "validate"
    entry.)"""
    result = runner.invoke(cli, ["deploy", "--help"])
    assert result.exit_code == EXIT_SUCCESS, result.output
    assert "check" in result.output
    assert not any(line.strip().startswith("validate") for line in result.output.splitlines())


def test_deploy_validate_hidden_alias_behaves_identically_to_check(runner, solution, _stub_terraform):
    _build(runner, solution)
    result = runner.invoke(cli, ["deploy", "validate", "app", "--path", str(solution)])
    assert result.exit_code == EXIT_SUCCESS, result.output
    commands = [call[1] for call in _stub_terraform]
    assert commands == ["init", "validate"]


@pytest.mark.slow
def test_deploy_setup_gracefully_skips_container_capable_step(runner, tmp_path, _stub_terraform):
    root = tmp_path / "sln"
    _write(root, "strata.yaml", MANIFEST)
    _write(root, "infra/main.tf", "# root module\n")
    _write(root, "charts/authentik/Chart.yaml", "name: authentik\n")
    _write(root, "provider.yaml", PROVIDER)
    _write(root, "resource.yaml", RESOURCE)
    _write(
        root,
        "module.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: module\nmeta:\n  name: authentik\nspec:\n"
        "  source:\n    source_path: charts/authentik\n  type: helm\n"
        "  default_labels:\n    app: authentik\n  services:\n    - name: server\n",
    )
    _write(
        root,
        "namespace.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: namespace\nmeta:\n  name: apps\nspec:\n"
        "  default_labels:\n    app: apps\n  modules:\n    - name: auth\n      module: authentik\n",
    )
    _write(
        root,
        "workspace.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: workspace\nmeta:\n  name: main\nspec:\n"
        "  sbom:\n    render_charts: false\n"
        "  providers:\n    - p1\n  namespaces:\n    - apps\n"
        "  provisioners:\n    - name: tf_main\n      tool: terraform\n      source:\n        source_path: infra\n"
        "    - name: helm_main\n      tool: helm\n      source:\n        source_path: infra\n"
        "  execution:\n    - name: apply_infra\n      provisioner: tf_main\n      resources:\n        - r1\n"
        "      scope: infra\n"
        "    - name: deploy_apps\n      provisioner: helm_main\n      namespaces:\n        - apps\n"
        "      scope: apps\n"
        "  resources:\n    - name: r1\n      resource: r1\n",
    )
    _write(root, "environment.yaml", ENVIRONMENT)
    _write(root, "deployment.yaml", DEPLOYMENT)

    _build(runner, root)
    result = runner.invoke(cli, ["deploy", "setup", "app", "--path", str(root)])
    assert result.exit_code == EXIT_SUCCESS, result.output
    tf_commands = [call[1] for call in _stub_terraform if call[0] == "terraform"]
    assert tf_commands == ["init"]
    # Only the preflight's version probe (ADR-0055); the Helm step itself is skipped.
    assert [call[1:] for call in _stub_terraform if call[0] == "helm"] == [["version"]]


# ---------------------------------------------------------------------------
# `deploy apply` (docs/design/deploy-pipeline-stage-commands.md)
# ---------------------------------------------------------------------------


@pytest.mark.slow
def test_deploy_apply_missing_plan_file_exits_three_not_a_traceback(runner, solution, _stub_terraform):
    _build(runner, solution)
    result = runner.invoke(cli, ["deploy", "apply", "app", "--path", str(solution)])
    assert result.exit_code == EXIT_VALIDATION, result.output
    assert "no saved plan found" in result.output
    commands = [call[1] for call in _stub_terraform]
    assert commands == ["init"]


@pytest.mark.slow
def test_deploy_apply_applies_an_existing_saved_plan(runner, solution, tmp_path, _stub_terraform):
    _build(runner, solution)
    (solution / "build" / "app" / "infra" / "apply_infra.tfplan").write_text("fake plan", encoding="utf-8")

    result = runner.invoke(cli, ["deploy", "apply", "app", "--path", str(solution)])
    assert result.exit_code == EXIT_SUCCESS, result.output
    commands = [call[1] for call in _stub_terraform]
    assert commands == ["init", "apply", "output"]


@pytest.mark.slow
def test_deploy_apply_force_flag_is_accepted_and_currently_inert(runner, solution, _stub_terraform):
    _build(runner, solution)
    (solution / "build" / "app" / "infra" / "apply_infra.tfplan").write_text("fake plan", encoding="utf-8")

    result = runner.invoke(cli, ["deploy", "apply", "app", "--path", str(solution), "--force"])
    assert result.exit_code == EXIT_SUCCESS, result.output
    apply_call = next(call for call in _stub_terraform if call[1] == "apply")
    assert "-auto-approve" not in apply_call


@pytest.mark.slow
def test_deploy_apply_forwards_stage_and_scope(runner, solution, _stub_terraform):
    _build(runner, solution)
    (solution / "build" / "app" / "infra" / "apply_infra.tfplan").write_text("fake plan", encoding="utf-8")

    result = runner.invoke(
        cli, ["deploy", "apply", "app", "--path", str(solution), "--stage", "apply_infra", "--scope", "infra"]
    )
    assert result.exit_code == EXIT_SUCCESS, result.output
    assert _latest_manifest(solution)["restricted"] == {"stages": ["apply_infra"], "scopes": ["infra"]}


@pytest.mark.slow
def test_deploy_apply_change_reference_flags_populate_the_manifest(runner, solution, _stub_terraform):
    from strata.utils import layout

    _build(runner, solution)
    (solution / "build" / "app" / "infra" / "apply_infra.tfplan").write_text("fake plan", encoding="utf-8")

    result = runner.invoke(
        cli,
        [
            "deploy",
            "apply",
            "app",
            "--path",
            str(solution),
            "--change-system",
            "jira",
            "--change-id",
            "OPS-1234",
            "--change-reason",
            "planned maintenance",
        ],
    )
    assert result.exit_code == EXIT_SUCCESS, result.output
    manifest_path = next(layout.audit_dir(solution).rglob("_manifest.json"))
    manifest_text = manifest_path.read_text()
    assert '"system": "jira"' in manifest_text
    assert '"id": "OPS-1234"' in manifest_text


def test_deploy_apply_partial_change_reference_flags_exit_two_before_deploy_runs(runner, solution, _stub_terraform):
    _build(runner, solution)
    result = runner.invoke(
        cli,
        ["deploy", "apply", "app", "--path", str(solution), "--change-system", "jira"],
    )
    assert result.exit_code == EXIT_USAGE
    assert _stub_terraform == []  # deploy_run() must never have been called


# ---------------------------------------------------------------------------
# `deploy plan` (docs/design/deploy-pipeline-stage-commands.md)
# ---------------------------------------------------------------------------


def test_deploy_plan_calls_init_validate_plan_but_not_apply(runner, solution, _stub_terraform):
    _build(runner, solution)
    result = runner.invoke(cli, ["deploy", "plan", "app", "--path", str(solution)])
    assert result.exit_code == EXIT_SUCCESS, result.output
    commands = [call[1] for call in _stub_terraform]
    assert commands == ["init", "validate", "plan", "show"]


@pytest.mark.slow
def test_deploy_plan_saves_a_tfplan_file(runner, solution, _stub_terraform):
    _build(runner, solution)
    result = runner.invoke(cli, ["deploy", "plan", "app", "--path", str(solution)])
    assert result.exit_code == EXIT_SUCCESS, result.output
    plan_call = next(call for call in _stub_terraform if call[1] == "plan")
    assert "-out" in plan_call and "apply_infra.tfplan" in plan_call


@pytest.mark.slow
def test_deploy_plan_streams_console_output_by_default_without_follow(runner, solution, _stub_terraform_streaming):
    """Unlike every other deploy subcommand, `deploy plan` streams the
    diff to the console WITHOUT needing `--follow` — its own `--follow`
    option defaults to `"console"`, mirroring real `terraform plan`'s
    interactive UX (docs/design/deploy-pipeline-stage-commands.md)."""
    _build(runner, solution)
    result = runner.invoke(cli, ["deploy", "plan", "app", "--path", str(solution)])
    assert result.exit_code == EXIT_SUCCESS, result.output
    assert "terraform │" in result.output


@pytest.mark.slow
def test_deploy_plan_explicit_follow_ndjson_still_overrides_the_console_default(
    runner, solution, _stub_terraform_streaming
):
    _build(runner, solution)
    result = runner.invoke(
        cli, ["deploy", "plan", "app", "--path", str(solution), "--follow", "ndjson", "--output", "json"]
    )
    assert result.exit_code == EXIT_SUCCESS, result.output
    assert '"event": "line"' in result.output


@pytest.mark.slow
def test_deploy_plan_output_json_reroutes_the_default_console_stream_to_stderr(
    runner, solution, _stub_terraform_streaming
):
    """No flag fully silences the default stream — `--output json` reroutes
    it to stderr instead, same precedent `deploy run --follow --output json`
    already established, so stdout stays exactly one JSON document."""
    _build(runner, solution)
    result = runner.invoke(cli, ["deploy", "plan", "app", "--path", str(solution), "--output", "json"])
    assert result.exit_code == EXIT_SUCCESS, result.output
    assert "terraform │" in result.stderr
    assert "terraform │" not in result.stdout
    json.loads(result.stdout)


def test_deploy_plan_unknown_deployment_exits_two(runner, solution, _stub_terraform):
    _build(runner, solution)
    result = runner.invoke(cli, ["deploy", "plan", "ghost-deployment", "--path", str(solution)])
    assert result.exit_code == EXIT_USAGE


@pytest.mark.slow
def test_deploy_plan_plan_failure_exits_three(runner, solution, monkeypatch):
    _build(runner, solution)

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        if args[1] == "plan":
            return CommandResult(returncode=1, stdout="", stderr="plan exploded")
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module, "run_command", _fake_run_command)
    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

    result = runner.invoke(cli, ["deploy", "plan", "app", "--path", str(solution)])
    assert result.exit_code == EXIT_VALIDATION


# ---------------------------------------------------------------------------
# `deploy destroy` (docs/design/deploy-destroy.md)
# ---------------------------------------------------------------------------


def _destroy(runner, solution, *args):
    return runner.invoke(cli, ["deploy", "destroy", "app", "--path", str(solution), *[str(a) for a in args]])


def _has_manifest(solution: Path) -> bool:
    from strata.utils import layout

    audit = layout.audit_dir(solution)
    return audit.is_dir() and any(audit.rglob("_manifest.json"))


def test_deploy_destroy_requires_a_mode(runner, solution, _stub_terraform):
    _build(runner, solution)
    result = _destroy(runner, solution)
    assert result.exit_code == EXIT_USAGE, result.output
    assert all(flag in result.output for flag in ("--force", "--dry-run", "--smoke-test"))
    assert _stub_terraform == []


@pytest.mark.parametrize(
    "flags", [["--force", "--dry-run"], ["--force", "--smoke-test"], ["--dry-run", "--smoke-test"]]
)
def test_deploy_destroy_rejects_more_than_one_mode(runner, solution, _stub_terraform, flags):
    _build(runner, solution)
    result = _destroy(runner, solution, *flags)
    assert result.exit_code == EXIT_USAGE, result.output
    assert _stub_terraform == []


@pytest.mark.slow
def test_deploy_destroy_force_runs_init_then_destroy_with_auto_approve(runner, solution, _stub_terraform):
    _build(runner, solution)
    result = _destroy(runner, solution, "--force")
    assert result.exit_code == EXIT_SUCCESS, result.output
    assert [call[1] for call in _stub_terraform] == ["init", "destroy"]
    assert "-auto-approve" in next(call for call in _stub_terraform if call[1] == "destroy")


def test_deploy_destroy_dry_run_previews_without_destroying_or_saving_a_plan(runner, solution, _stub_terraform):
    _build(runner, solution)
    result = _destroy(runner, solution, "--dry-run")
    assert result.exit_code == EXIT_SUCCESS, result.output
    assert [call[1] for call in _stub_terraform] == ["init", "plan"]
    plan_call = next(call for call in _stub_terraform if call[1] == "plan")
    assert "-destroy" in plan_call
    assert "-out" not in plan_call


def test_deploy_destroy_dry_run_leaves_an_existing_apply_plan_untouched(runner, solution, _stub_terraform):
    _build(runner, solution)
    plan_file = solution / "build" / "app" / "infra" / "apply_infra.tfplan"
    plan_file.write_text("reviewed apply plan", encoding="utf-8")

    result = _destroy(runner, solution, "--dry-run")
    assert result.exit_code == EXIT_SUCCESS, result.output
    assert plan_file.read_text(encoding="utf-8") == "reviewed apply plan"


def test_deploy_destroy_dry_run_streams_the_preview_without_follow(runner, solution, _stub_terraform_streaming):
    _build(runner, solution)
    result = _destroy(runner, solution, "--dry-run")
    assert result.exit_code == EXIT_SUCCESS, result.output
    assert "terraform │" in result.output


@pytest.mark.slow
def test_deploy_destroy_force_does_not_stream_without_follow(runner, solution, _stub_terraform_streaming):
    _build(runner, solution)
    result = _destroy(runner, solution, "--force")
    assert result.exit_code == EXIT_SUCCESS, result.output
    assert "terraform │" not in result.output


def test_deploy_destroy_dry_run_json_output_reroutes_the_stream_to_stderr(runner, solution, _stub_terraform_streaming):
    _build(runner, solution)
    result = _destroy(runner, solution, "--dry-run", "--output", "json")
    assert result.exit_code == EXIT_SUCCESS, result.output
    assert "terraform │" in result.stderr
    assert "terraform │" not in result.stdout
    assert json.loads(result.stdout)["command"] == "deploy destroy"


def test_deploy_destroy_follow_ndjson_requires_output_json(runner, solution, _stub_terraform):
    _build(runner, solution)
    result = _destroy(runner, solution, "--force", "--follow", "ndjson")
    assert result.exit_code == EXIT_USAGE, result.output
    assert _stub_terraform == []


def test_deploy_destroy_follow_ndjson_streams_events(runner, solution, _stub_terraform_streaming):
    _build(runner, solution)
    result = _destroy(runner, solution, "--force", "--follow", "ndjson", "--output", "json")
    assert result.exit_code == EXIT_SUCCESS, result.output
    events = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
    assert any(entry.get("event") == "line" and entry["tool"] == "terraform" for entry in events[:-1])
    assert events[-1]["command"] == "deploy destroy"


@pytest.mark.slow
def test_deploy_destroy_failure_exits_three(runner, solution, monkeypatch):
    _build(runner, solution)

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        if args[1] == "destroy":
            return CommandResult(returncode=1, stdout="", stderr="destroy exploded")
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module, "run_command", _fake_run_command)
    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

    result = _destroy(runner, solution, "--force")
    assert result.exit_code == EXIT_VALIDATION, result.output


def test_deploy_destroy_unknown_deployment_exits_two(runner, solution, _stub_terraform):
    _build(runner, solution)
    result = runner.invoke(cli, ["deploy", "destroy", "ghost", "--path", str(solution), "--force"])
    assert result.exit_code == EXIT_USAGE, result.output


def test_deploy_destroy_outside_a_solution_exits_two(runner, tmp_path, _stub_terraform):
    result = runner.invoke(cli, ["deploy", "destroy", "app", "--path", str(tmp_path), "--force"])
    assert result.exit_code == EXIT_USAGE, result.output


def test_deploy_destroy_partial_change_reference_exits_two_before_anything_runs(runner, solution, _stub_terraform):
    _build(runner, solution)
    result = _destroy(runner, solution, "--force", "--change-system", "jira")
    assert result.exit_code == EXIT_USAGE, result.output
    assert _stub_terraform == []


def test_deploy_destroy_forwards_stage(runner, solution, _stub_terraform):
    _build(runner, solution)
    result = _destroy(runner, solution, "--force", "--stage", "apply_infra")
    assert result.exit_code == EXIT_SUCCESS, result.output
    assert [call[1] for call in _stub_terraform] == ["init", "destroy"]
    assert _latest_manifest(solution)["restricted"] == {"stages": ["apply_infra"]}


@pytest.mark.parametrize("filters", [["--stage", "ghost-stage"], ["--scope", "ghost-scope"]])
def test_deploy_destroy_that_selects_no_step_exits_three(runner, solution, _stub_terraform, filters):
    _build(runner, solution)
    result = _destroy(runner, solution, "--force", *filters)
    assert result.exit_code == EXIT_VALIDATION, result.output
    assert _stub_terraform == []


@pytest.mark.slow
def test_deploy_destroy_real_run_writes_a_destroy_audit_manifest_with_the_change_reference(
    runner, solution, _stub_terraform
):
    from strata.utils import layout

    _build(runner, solution)
    result = _destroy(
        runner,
        solution,
        "--force",
        "--change-system",
        "jira",
        "--change-id",
        "OPS-1234",
        "--change-reason",
        "decommission",
    )
    assert result.exit_code == EXIT_SUCCESS, result.output

    manifest = json.loads(next(layout.audit_dir(solution).rglob("_manifest.json")).read_text())
    assert manifest["action"] == "destroy"
    assert manifest["change_reference"]["id"] == "OPS-1234"


def test_deploy_destroy_dry_run_writes_no_audit_manifest(runner, solution, _stub_terraform):
    _build(runner, solution)
    result = _destroy(runner, solution, "--dry-run")
    assert result.exit_code == EXIT_SUCCESS, result.output
    assert not _has_manifest(solution)


def test_deploy_destroy_smoke_test_reports_without_calling_a_tool_or_writing_an_audit_record(
    runner, solution, _stub_terraform
):
    _build(runner, solution)
    result = _destroy(runner, solution, "--smoke-test")
    assert result.exit_code == EXIT_SUCCESS, result.output
    assert "would destroy step 'apply_infra'" in result.output
    assert _stub_terraform == []
    assert not _has_manifest(solution)


def test_deploy_destroy_smoke_test_does_not_stream_by_default(runner, solution, _stub_terraform_streaming):
    _build(runner, solution)
    result = _destroy(runner, solution, "--smoke-test")
    assert result.exit_code == EXIT_SUCCESS, result.output
    assert "terraform │" not in result.output


def test_deploy_destroy_smoke_test_that_selects_no_step_exits_three(runner, solution, _stub_terraform):
    _build(runner, solution)
    result = _destroy(runner, solution, "--smoke-test", "--stage", "ghost-stage")
    assert result.exit_code == EXIT_VALIDATION, result.output


@pytest.mark.slow
def test_deploy_destroy_failed_real_run_is_still_audited(runner, solution, monkeypatch):
    _build(runner, solution)

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        code = 1 if args[1] == "destroy" else 0
        return CommandResult(returncode=code, stdout="", stderr="")

    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module, "run_command", _fake_run_command)
    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

    result = _destroy(runner, solution, "--force")
    assert result.exit_code == EXIT_VALIDATION, result.output
    assert _has_manifest(solution)


def test_deploy_destroy_help_stresses_irreversibility_and_is_listed(runner):
    listing = runner.invoke(cli, ["deploy", "--help"])
    assert any(line.strip().startswith("destroy") for line in listing.output.splitlines())

    result = runner.invoke(cli, ["deploy", "destroy", "--help"])
    assert result.exit_code == EXIT_SUCCESS, result.output
    assert "IRREVERSIBLE" in result.output
    assert "--force" in result.output and "--dry-run" in result.output and "--smoke-test" in result.output


@pytest.mark.parametrize(
    ("command", "flags", "verify"),
    [
        ("run", [], True),
        ("run", ["--no-verify"], False),
        ("apply", ["--no-verify"], False),
        ("destroy", ["--smoke-test"], True),
        ("destroy", ["--smoke-test", "--no-verify"], False),
    ],
)
def test_no_verify_reaches_deploy_run(runner, solution, monkeypatch, command, flags, verify):
    """docs/design/post-deploy-verification.md, D3: `--no-verify` skips the stages' checks for one run."""
    import strata.commands.deploy_command as deploy_command_module
    from strata.utils.diagnostics import Diagnostics

    seen: dict[str, object] = {}

    def _fake_deploy_run(*args, **kwargs):
        seen.update(kwargs)
        return Diagnostics()

    monkeypatch.setattr(deploy_command_module, "deploy_run", _fake_deploy_run)
    result = runner.invoke(cli, ["deploy", command, "app", "--path", str(solution), *flags])
    assert result.exit_code == EXIT_SUCCESS, result.output
    assert seen["verify"] is verify


@pytest.mark.parametrize(("answer", "exit_code"), [("pass", EXIT_SUCCESS), ("fail", EXIT_VALIDATION)])
def test_deploy_verify_exits_by_the_checks_and_reports_them_as_json(runner, solution, monkeypatch, answer, exit_code):
    """docs/design/post-deploy-verification.md, D3: 0 when nothing failed, 3 when a check ended in an error."""
    import strata.commands.deploy_command as deploy_command_module
    from strata.controllers.verification import VerifyReport
    from strata.models.audit_manifest_model import ManifestCheckModel
    from strata.utils.diagnostics import Diagnostics

    seen: dict[str, object] = {}

    def _fake_deploy_verify(context, deployment, **kwargs):
        seen.update(kwargs, deployment=deployment)
        diagnostics = Diagnostics()
        if answer == "fail":
            diagnostics.error("Deployment: verify check 'e2e' failed", code="verify_check_failed")
        return diagnostics, VerifyReport(checks=[ManifestCheckModel(name="e2e", answer=answer, attempts=1)])

    monkeypatch.setattr(deploy_command_module, "deploy_verify", _fake_deploy_verify)
    result = runner.invoke(
        cli, ["deploy", "verify", "app", "--path", str(solution), "--stage", "apply_infra", "--output", "json"]
    )

    assert result.exit_code == exit_code, result.output
    assert (seen["deployment"], seen["stages"]) == ("app", ("apply_infra",))
    data = json.loads(result.stdout)["data"]
    assert data == {
        "verified": answer == "pass",
        "stages": [],
        "checks": [{"name": "e2e", "answer": answer, "attempts": 1}],
    }


def test_deploy_verify_help_names_its_exit_codes(runner):
    result = runner.invoke(cli, ["deploy", "verify", "--help"])
    assert result.exit_code == EXIT_SUCCESS, result.output
    assert "changing nothing" in result.output and "Exit codes" in result.output
