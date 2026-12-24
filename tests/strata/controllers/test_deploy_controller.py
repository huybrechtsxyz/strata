#!/usr/bin/env python3
"""Tests for `deploy_controller.deploy_run()` (docs/design/deploy-command.md).

Real solution fixtures build a workspace/deployment via `build_run()` first
(so `build_path` is populated exactly the way a real `strata build run`
would leave it), then `deploy_run()` is exercised against that output with
`run_command`/`shutil.which` stubbed — no real `terraform` binary needed,
same pattern `test_integrations_terraform.py` already uses.
"""

import json
import shutil
from pathlib import Path

import pytest
import yaml

from strata.controllers.build_controller import build_run
from strata.controllers.deploy_controller import check_build_version, deploy_run, tf_var_env
from strata.controllers.deploy_stage_log import StageLog
from strata.controllers.solution_context import open_solution
from strata.integrations.base import ReadinessProblem
from strata.integrations.helm import HelmIntegration, _repo_alias
from strata.integrations.resolved_context import ValueResolution
from strata.integrations.terraform import TerraformIntegration
from strata.models.version_model import VersionModel
from strata.utils.errors import UsageError
from strata.utils.transport import CommandResult

MANIFEST = """apiVersion: strata.huybrechts.xyz/v2
kind: solution
meta:
  name: test-solution
spec: {}
"""


def _write(root: Path, relative: str, content: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _solution(tmp_path: Path) -> Path:
    root = tmp_path / "sln"
    _write(root, "strata.yaml", MANIFEST)
    return root


def _context(root: Path):
    context = open_solution(root)
    assert context.ok, context.diagnostics.messages()
    return context


def _terraform_solution(
    tmp_path: Path, *, second_step: bool = False, stage_timeouts: dict[str, int] | None = None
) -> Path:
    """One provider/resource/workspace with 1 (or 2 dependent) Terraform
    provisioner step(s), one environment, one deployment — mirrors
    `test_build_controller.py`'s own fixture, extended with a second,
    dependent step when `second_step=True` (ordering/multi-step tests)."""
    root = _solution(tmp_path)
    _write(root, "infra/main.tf", "# root module\n")
    _write(
        root,
        "provider.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: provider\nmeta:\n  name: p1\nspec:\n"
        "  type: local\n  region: local\n",
    )
    _write(
        root,
        "resource.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: resource\nmeta:\n  name: r1\nspec:\n"
        "  provider_type: local\n  resource_type: server\n  category: compute\n"
        "  default_tags:\n    managed-by: strata\n",
    )
    execution = "  execution:\n    - name: apply_infra\n      provisioner: tf_main\n      resources:\n        - r1\n      scope: infra\n"
    if second_step:
        execution += (
            "    - name: apply_apps\n      provisioner: tf_main\n      resources:\n        - r1\n"
            "      depends_on:\n        - apply_infra\n      scope: apps\n"
        )
    _write(
        root,
        "workspace.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: workspace\nmeta:\n  name: main\nspec:\n"
        "  providers:\n    - p1\n"
        "  provisioners:\n    - name: tf_main\n      tool: terraform\n      source:\n        source_path: infra\n"
        f"{execution}"
        "  resources:\n    - name: r1\n      resource: r1\n",
    )
    _write(
        root,
        "environment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: environment\nmeta:\n  name: prd\nspec: {}\n",
    )
    stages = ""
    if stage_timeouts:
        stages = "  stages:\n    - step: apply_infra\n      timeouts:\n" + "".join(
            f"        {key}: {value}\n" for key, value in stage_timeouts.items()
        )
    _write(
        root,
        "deployment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: deployment\nmeta:\n  name: app\nspec:\n"
        "  workspace: main\n  environments:\n    - prd\n"
        f"{stages}",
    )
    return root


@pytest.fixture(autouse=True)
def _no_helm_version_probe(monkeypatch):
    """These tests assert the calls a step makes; the preflight's `helm version` probe (ADR-0055) would precede them
    in every recorded call list. The probe has its own tests below (`_helm_versioned`), which turn it back on."""
    monkeypatch.setattr(HelmIntegration, "READ_VERSION", False)


@pytest.fixture(autouse=True)
def _show_answers_a_plan(monkeypatch):
    """These tests' fake tools print `ok` for every command; a real `terraform show -json` prints the saved plan as
    JSON (docs/design/ai-output-review.md, P1). The call still runs and is recorded; only its `ok` becomes a minimal
    plan document, so no test here sees the "not a JSON plan" warning. test_deploy_plan_document.py covers P1.
    The plan creates one resource: a plan with no changes is not applied."""
    real_show = TerraformIntegration.show
    document = json.dumps(
        {
            "format_version": "1.2",
            "resource_changes": [{"address": "null_resource.a", "change": {"actions": ["create"]}}],
        }
    )

    def _show(self, path, **kwargs):
        result = real_show(self, path, **kwargs)
        if kwargs.get("json_format", True) and result.is_successful and not result.stdout.lstrip().startswith("{"):
            return CommandResult(returncode=0, stdout=document, stderr=result.stderr)
        return result

    monkeypatch.setattr(TerraformIntegration, "show", _show)


@pytest.fixture
def _capture(monkeypatch):
    """Stub `run_command`/`shutil.which` so every `terraform` invocation
    succeeds without a real binary — records every call's argv, in order."""
    calls: list[list[str]] = []

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        calls.append(list(args))
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module, "run_command", _fake_run_command)
    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")
    return calls


def test_deploy_run_executes_full_lifecycle_per_step(tmp_path: Path, _capture):
    root = _terraform_solution(tmp_path)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert diagnostics.ok
    commands = [call[1] for call in _capture]
    assert commands == ["init", "validate", "plan", "show", "apply", "output"]


def test_deploy_run_plans_to_a_saved_file_and_applies_it(tmp_path: Path, _capture):
    root = _terraform_solution(tmp_path)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    deploy_run(_context(root), "app", build_path)

    plan_call = next(call for call in _capture if call[1] == "plan")
    apply_call = next(call for call in _capture if call[1] == "apply")
    assert "-out" in plan_call and "apply_infra.tfplan" in plan_call
    assert "apply_infra.tfplan" in apply_call


def test_deploy_run_apply_never_uses_auto_approve(tmp_path: Path, _capture):
    root = _terraform_solution(tmp_path)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    deploy_run(_context(root), "app", build_path, force=True)

    apply_call = next(call for call in _capture if call[1] == "apply")
    assert "-auto-approve" not in apply_call


def test_deploy_run_dry_run_calls_init_validate_plan_but_not_deploy(tmp_path: Path, _capture):
    """`--dry-run` now runs a real preview (`init`/`validate`/`plan`, saved to
    `<step>.tfplan` same as a normal run) and stops — `deploy`/`output`
    are never called. Matches v1's own `setup -> check -> plan` dry-run
    sequence; replaces the old "zero tool contact" meaning, which moved to
    `smoke_test`.
    """
    root = _terraform_solution(tmp_path)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True, dry_run=True)

    assert diagnostics.ok
    commands = [call[1] for call in _capture]
    assert commands == ["init", "validate", "plan", "show"]


def test_deploy_run_stop_after_setup_calls_only_init(tmp_path: Path, _capture):
    """`stop_after="setup"` backs `deploy setup`
    (docs/design/deploy-pipeline-stage-commands.md) — stops right after
    `init()`, never reaching `validate`/`plan`/`deploy`."""
    root = _terraform_solution(tmp_path)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True, stop_after="setup")

    assert diagnostics.ok, diagnostics.messages()
    commands = [call[1] for call in _capture]
    assert commands == ["init"]


def test_deploy_run_stop_after_check_calls_init_then_validate(tmp_path: Path, _capture):
    """`stop_after="check"` backs `deploy check` — stops right after
    `validate()`, never reaching `plan`/`deploy`."""
    root = _terraform_solution(tmp_path)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True, stop_after="check")

    assert diagnostics.ok, diagnostics.messages()
    commands = [call[1] for call in _capture]
    assert commands == ["init", "validate"]


def test_deploy_run_stop_after_setup_gracefully_skips_container_capable_step(tmp_path: Path, _capture):
    """A container-capable (Helm) step has no init/validate phase at all —
    `stop_after` must report a graceful skip, never an error, and never
    call `deploy_namespace()`."""
    root = _helm_solution(tmp_path)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True, stop_after="setup")

    assert diagnostics.ok, diagnostics.messages()
    tf_commands = [call[1] for call in _capture if call[0] == "terraform"]
    assert tf_commands == ["init"]
    assert not any(call[0] == "helm" for call in _capture)


def test_deploy_run_stop_after_check_lints_container_capable_step_without_deploying(tmp_path: Path, _capture):
    """`deploy check` runs the Helm check phase (`helm lint`) and stops there — never `helm upgrade`."""
    root = _helm_solution(tmp_path)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True, stop_after="check")

    assert diagnostics.ok, diagnostics.messages()
    tf_commands = [call[1] for call in _capture if call[0] == "terraform"]
    assert tf_commands == ["init", "validate"]
    helm_calls = [call for call in _capture if call[0] == "helm"]
    assert [call[1] for call in helm_calls] == ["lint"]
    assert helm_calls[0][-1] == str(build_path / "apps" / "auth")


def _fake_helm(monkeypatch, *, lint_returncode: int = 0, lint_stdout: str = "ok"):
    """Stub `run_command` so `helm lint` can fail on demand; records `(argv, timeout)` per call."""
    calls: list[tuple[list[str], int]] = []

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        calls.append((list(args), timeout))
        if args[:2] == ["helm", "lint"]:
            return CommandResult(returncode=lint_returncode, stdout=lint_stdout, stderr="")
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module, "run_command", _fake_run_command)
    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")
    return calls


def test_deploy_run_accepts_a_relative_build_path(tmp_path: Path, monkeypatch):
    """Helm runs with `cwd` in the module directory, so every path it is given must be absolute."""
    calls = _fake_helm(monkeypatch)
    root = _helm_solution(tmp_path)
    monkeypatch.chdir(tmp_path)
    build_run(_context(root), "app", Path("build"))

    diagnostics = deploy_run(_context(root), "app", Path("build"), force=True, stages=("deploy_apps",))

    assert diagnostics.ok, diagnostics.messages()
    lint, upgrade = (argv for argv, _ in calls if argv[0] == "helm")
    module_dir = str(tmp_path / "build" / "apps" / "auth")
    assert lint[-1] == module_dir
    assert upgrade[-1] == module_dir
    assert upgrade[upgrade.index("-f") + 1] == str(Path(module_dir) / "strata-values.yaml")


def test_deploy_run_check_with_no_modules_of_the_type_does_not_claim_a_check_happened(tmp_path: Path, monkeypatch):
    calls = _fake_helm(monkeypatch)
    monkeypatch.setattr("strata.controllers.deploy_controller.resolve_namespace_modules", lambda *args: {})
    root = _helm_solution(tmp_path)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)
    steps: list[str] = []

    diagnostics = deploy_run(
        _context(root), "app", build_path, force=True, stages=("deploy_apps",), stop_after="check", on_step=steps.append
    )

    assert diagnostics.ok, diagnostics.messages()
    assert any("has no modules to check" in step for step in steps)
    assert not any("check complete" in step for step in steps)
    assert [argv for argv, _ in calls if argv[0] == "helm"] == []


@pytest.mark.slow
def test_deploy_run_a_failing_helm_lint_stops_the_step_before_it_deploys(tmp_path: Path, monkeypatch):
    calls = _fake_helm(
        monkeypatch, lint_returncode=1, lint_stdout="==> Linting x\n[INFO] icon\n[ERROR] templates/: boom\n"
    )
    root = _helm_solution(tmp_path)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True, stages=("deploy_apps",))

    assert not diagnostics.ok
    [error] = diagnostics.items
    assert error.code == "helm_lint_failed"
    assert "[ERROR] templates/: boom" in error.message
    assert "[INFO] icon" not in error.message
    assert [argv[1] for argv, _ in calls if argv[0] == "helm"] == ["lint"]


def test_deploy_run_use_saved_plan_does_not_lint_a_container_step(tmp_path: Path, monkeypatch):
    calls = _fake_helm(monkeypatch, lint_returncode=1)
    root = _helm_solution(tmp_path)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    diagnostics = deploy_run(_context(root), "app", build_path, use_saved_plan=True, stages=("deploy_apps",))

    assert diagnostics.ok, diagnostics.messages()
    assert [argv[1] for argv, _ in calls if argv[0] == "helm"] == ["upgrade"]


def test_deploy_run_check_phase_uses_the_check_timeout(tmp_path: Path, monkeypatch):
    calls = _fake_helm(monkeypatch)
    monkeypatch.setenv("STRATA_TIMEOUT_DEPLOY_APPS_CHECK", "7")
    root = _helm_solution(tmp_path)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True, stages=("deploy_apps",), stop_after="check")

    assert diagnostics.ok, diagnostics.messages()
    assert [(argv[1], timeout) for argv, timeout in calls if argv[0] == "helm"] == [("lint", 7)]


def test_deploy_run_helm_upgrade_uses_the_apply_timeout_and_gives_helm_half(tmp_path: Path, monkeypatch):
    """Half for Helm's `--timeout`, so `--atomic` can roll back before strata kills the process (gap 5)."""
    calls = _fake_helm(monkeypatch)
    monkeypatch.setenv("STRATA_TIMEOUT_DEPLOY_APPS_APPLY", "1800")
    root = _helm_solution(tmp_path)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True, stages=("deploy_apps",))

    assert diagnostics.ok, diagnostics.messages()
    [(upgrade, timeout)] = [(argv, timeout) for argv, timeout in calls if argv[:2] == ["helm", "upgrade"]]
    assert timeout == 1800
    assert upgrade[upgrade.index("--timeout") + 1] == "900s"


def test_deploy_run_helm_dry_run_uses_the_plan_timeout(tmp_path: Path, monkeypatch):
    calls = _fake_helm(monkeypatch)
    monkeypatch.setenv("STRATA_TIMEOUT_DEPLOY_APPS_PLAN", "120")
    monkeypatch.setenv("STRATA_TIMEOUT_DEPLOY_APPS_APPLY", "1800")
    root = _helm_solution(tmp_path)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True, stages=("deploy_apps",), dry_run=True)

    assert diagnostics.ok, diagnostics.messages()
    [(upgrade, timeout)] = [(argv, timeout) for argv, timeout in calls if argv[:2] == ["helm", "upgrade"]]
    assert timeout == 120
    assert "--dry-run=client" in upgrade and "--timeout" not in upgrade


@pytest.mark.slow
def test_deploy_run_integration_without_a_check_phase_is_skipped_not_failed(tmp_path: Path, monkeypatch):
    from strata.integrations.errors import CheckPhaseUnsupportedError
    from strata.integrations.helm import HelmIntegration

    def _no_check(self, *args, **kwargs):
        raise CheckPhaseUnsupportedError("no check phase")

    calls = _fake_helm(monkeypatch)
    monkeypatch.setattr(HelmIntegration, "check_namespace", _no_check)
    root = _helm_solution(tmp_path)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)
    steps: list[str] = []

    check = deploy_run(
        _context(root), "app", build_path, force=True, stages=("deploy_apps",), stop_after="check", on_step=steps.append
    )
    run = deploy_run(_context(root), "app", build_path, force=True, stages=("deploy_apps",))

    assert check.ok and run.ok
    assert any("has no check phase" in step for step in steps)
    assert [argv[1] for argv, _ in calls if argv[0] == "helm"] == ["upgrade"]


def test_deploy_run_a_real_integration_error_during_a_check_is_a_failure_not_a_skip(tmp_path: Path, monkeypatch):
    from strata.integrations.errors import IntegrationError
    from strata.integrations.helm import HelmIntegration

    def _broken_check(self, *args, **kwargs):
        raise IntegrationError("helm is misconfigured")

    calls = _fake_helm(monkeypatch)
    monkeypatch.setattr(HelmIntegration, "check_namespace", _broken_check)
    root = _helm_solution(tmp_path)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)
    steps: list[str] = []

    diagnostics = deploy_run(
        _context(root), "app", build_path, force=True, stages=("deploy_apps",), on_step=steps.append
    )

    [error] = diagnostics.items
    assert error.code == "check_failed" and "helm is misconfigured" in error.message
    assert not any("has no check phase" in step for step in steps)
    assert [argv for argv, _ in calls if argv[0] == "helm"] == []


_PROGET_SECRET = "s3cret-key-123"


def _proget_solution(
    tmp_path: Path,
    *,
    authentication: str = "    method: token\n    token:\n      token: PROGET_API_KEY\n      username: api\n",
    secrets: str = f"  secrets:\n    - key: PROGET_API_KEY\n      store: constant\n      value: {_PROGET_SECRET}\n",
    remote_integration: str | None = "proget",
) -> Path:
    """`_helm_solution()` with its one module pulling a chart from a helm remote that names an integration."""
    root = _helm_solution(tmp_path)
    integration_line = f"      integration: {remote_integration}\n" if remote_integration else ""
    _write(
        root,
        "strata.yaml",
        MANIFEST.replace(
            "spec: {}",
            "spec:\n  remotes:\n    - name: proget-charts\n      type: helm\n"
            f"      url: https://proget.example.com/helm/charts\n{integration_line}",
        ),
    )
    _write(
        root,
        "integration.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: integration\nmeta:\n  name: proget\nspec:\n"
        f"  type: proget\n  capabilities: [sources]\n  authentication:\n{authentication}",
    )
    spec = f"spec:\n{secrets}" if secrets else "spec: {}\n"
    _write(
        root,
        "environment.yaml",
        f"apiVersion: strata.huybrechts.xyz/v2\nkind: environment\nmeta:\n  name: prd\n{spec}",
    )
    _write(
        root,
        "module.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: module\nmeta:\n  name: authentik\nspec:\n"
        "  source:\n    remote: proget-charts\n    chart_name: gatus\n    chart_version: 1.0.0\n  type: helm\n"
        "  default_labels:\n    app: authentik\n  services:\n    - name: server\n",
    )
    return root


def _packaged_chart(destination: Path, name: str, version: str, values: str = "replicaCount: 1\n") -> Path:
    """A chart archive as `helm pull` writes it, byte for byte the same every time, as a registry serves it.

    gzip's header carries a timestamp, which would give two pulls a second apart different digests.
    """
    import gzip
    import io
    import tarfile

    archive = destination / f"{name}-{version}.tgz"
    with gzip.GzipFile(archive, "wb", mtime=0) as packed, tarfile.open(fileobj=packed, mode="w") as tar:
        for member, text in (
            (f"{name}/Chart.yaml", f"apiVersion: v2\nname: {name}\nversion: {version}\n"),
            (f"{name}/values.yaml", values),
        ):
            data = text.encode()
            info = tarfile.TarInfo(member)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return archive


def _fake_helm_calls(monkeypatch, *, stream: str | None = None, chart_values: str = "replicaCount: 1\n"):
    """Stub `run_command`, recording argv, env and stdin per call; `stream` is echoed to a `line_callback` if given.

    `helm pull` writes a packaged `gatus` 1.0.0 whose `values.yaml` is `chart_values`.
    """
    calls: list[dict] = []

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        calls.append({"args": list(args), "env": dict(env) if env is not None else None, "input": input})
        if stream is not None and line_callback is not None and args[1] == "upgrade":
            line_callback("stdout", stream)
        if args[1] == "pull":
            _packaged_chart(Path(args[args.index("--destination") + 1]), "gatus", "1.0.0", chart_values)
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module, "run_command", _fake_run_command)
    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")
    return calls


def _build_apps(root: Path, tmp_path: Path):
    build_path = tmp_path / "build"
    return build_path, build_run(_context(root), "app", build_path)


def _deploy_apps(root: Path, tmp_path: Path, **kwargs):
    build_path, _ = _build_apps(root, tmp_path)
    return deploy_run(_context(root), "app", build_path, force=True, stages=("deploy_apps",), **kwargs)


def _helm_cache(root: Path) -> Path:
    return root / ".strata" / "helm"


_PROGET_URL = "https://proget.example.com/helm/charts"


@pytest.mark.chart_pulls
@pytest.mark.slow
def test_build_pins_a_private_registry_chart_with_the_integrations_credentials(tmp_path: Path, monkeypatch):
    calls = _fake_helm_calls(monkeypatch)

    _, diagnostics = _build_apps(_proget_solution(tmp_path), tmp_path)

    assert diagnostics.ok, diagnostics.messages()
    repo_add, pull = calls
    assert repo_add["args"] == [
        "helm",
        "repo",
        "add",
        _repo_alias(_PROGET_URL),
        _PROGET_URL,
        "--force-update",
        "--username",
        "api",
        "--password-stdin",
    ]
    assert repo_add["input"] == _PROGET_SECRET
    assert pull["args"][1:3] == ["pull", f"{_repo_alias(_PROGET_URL)}/gatus"]
    assert pull["args"][-2:] == ["--version", "1.0.0"]
    assert pull["env"]["HELM_REPOSITORY_CONFIG"] == repo_add["env"]["HELM_REPOSITORY_CONFIG"]
    for call in calls:
        assert _PROGET_SECRET not in " ".join(call["args"]) + " ".join((call["env"] or {}).values())


@pytest.mark.chart_pulls
@pytest.mark.slow
def test_deploy_run_installs_the_pinned_archive_without_contacting_the_registry(tmp_path: Path, monkeypatch):
    root = _proget_solution(tmp_path)
    _fake_helm_calls(monkeypatch)
    build_path, _ = _build_apps(root, tmp_path)
    calls = _fake_helm_calls(monkeypatch)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True, stages=("deploy_apps",))

    assert diagnostics.ok, diagnostics.messages()
    assert [call["args"][1] for call in calls] == ["lint", "upgrade"]
    upgrade = calls[1]
    archive = _helm_cache(root) / "proget-charts" / "gatus" / "1.0.0" / "gatus-1.0.0.tgz"
    assert upgrade["args"][1] == "upgrade"
    assert str(archive) in upgrade["args"]
    assert "--version" not in upgrade["args"]


@pytest.mark.chart_pulls
@pytest.mark.slow
def test_deploy_run_pulls_a_pinned_chart_missing_from_the_cache_with_the_registry_credentials(
    tmp_path: Path, monkeypatch
):
    root = _proget_solution(tmp_path)
    _fake_helm_calls(monkeypatch)
    build_path, _ = _build_apps(root, tmp_path)
    shutil.rmtree(_helm_cache(root))  # a deploy job that does not share the build's cache
    calls = _fake_helm_calls(monkeypatch)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True, stages=("deploy_apps",))

    assert diagnostics.ok, diagnostics.messages()
    assert [call["args"][1] for call in calls] == ["repo", "pull", "lint", "upgrade"]
    assert calls[0]["input"] == _PROGET_SECRET
    assert calls[1]["args"][-2:] == ["--version", "1.0.0"]


@pytest.mark.chart_pulls
@pytest.mark.slow
def test_deploy_run_dry_run_previews_the_pinned_archive(tmp_path: Path, monkeypatch):
    root = _proget_solution(tmp_path)
    _fake_helm_calls(monkeypatch)
    build_path, _ = _build_apps(root, tmp_path)
    calls = _fake_helm_calls(monkeypatch)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True, stages=("deploy_apps",), dry_run=True)

    assert diagnostics.ok, diagnostics.messages()
    [preview] = [call for call in calls if call["args"][1] == "upgrade"]
    assert "--dry-run=client" in preview["args"] and any(arg.endswith("gatus-1.0.0.tgz") for arg in preview["args"])


@pytest.mark.chart_pulls
@pytest.mark.slow
def test_deploy_run_never_streams_the_registry_password(tmp_path: Path, monkeypatch):
    root = _proget_solution(tmp_path)
    _fake_helm_calls(monkeypatch)
    build_path, _ = _build_apps(root, tmp_path)
    shutil.rmtree(_helm_cache(root))
    _fake_helm_calls(monkeypatch, stream=f"pulling with {_PROGET_SECRET}")
    lines: list[str] = []

    deploy_run(
        _context(root),
        "app",
        build_path,
        force=True,
        stages=("deploy_apps",),
        on_line=lambda tool, stream, text: lines.append(text),
    )

    assert lines == ["pulling with ***"]


@pytest.mark.chart_pulls
def test_build_pulls_anonymously_from_a_remote_without_an_integration(tmp_path: Path, monkeypatch):
    calls = _fake_helm_calls(monkeypatch)

    _, diagnostics = _build_apps(_proget_solution(tmp_path, remote_integration=None), tmp_path)

    assert diagnostics.ok, diagnostics.messages()
    assert "--username" not in calls[0]["args"] and calls[0]["input"] is None


@pytest.mark.chart_pulls
@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"secrets": ""}, "'PROGET_API_KEY' (integration 'proget') is not declared"),
        ({"authentication": "    method: token\n    token:\n      token: PROGET_API_KEY\n"}, "needs 'username'"),
        (
            {"authentication": "    method: ssh_key\n    ssh_key:\n      private_key: PROGET_API_KEY\n"},
            "method 'ssh_key', which cannot authenticate a chart registry",
        ),
    ],
)
def test_build_unusable_registry_credentials_fail_before_any_helm_call(
    tmp_path: Path, monkeypatch, overrides, expected
):
    calls = _fake_helm_calls(monkeypatch)

    _, diagnostics = _build_apps(_proget_solution(tmp_path, **overrides), tmp_path)

    assert not diagnostics.ok
    [error] = diagnostics.errors
    assert error.code == "helm_registry_credentials_invalid"
    assert error.message.startswith("Namespace 'apps', module 'auth': remote 'proget-charts' (integration 'proget'): ")
    assert expected in error.message
    assert calls == []


@pytest.mark.chart_pulls
@pytest.mark.slow
def test_deploy_run_unusable_registry_credentials_fail_before_any_helm_call(tmp_path: Path, monkeypatch):
    root = _proget_solution(tmp_path)
    _fake_helm_calls(monkeypatch)
    build_path, _ = _build_apps(root, tmp_path)
    shutil.rmtree(_helm_cache(root))
    _write(
        root,
        "environment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: environment\nmeta:\n  name: prd\nspec: {}\n",
    )
    calls = _fake_helm_calls(monkeypatch)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True, stages=("deploy_apps",))

    [error] = diagnostics.errors
    assert error.code == "helm_registry_credentials_invalid"
    assert error.message.startswith("Step 'deploy_apps': remote 'proget-charts' (integration 'proget'): ")
    assert calls == []


@pytest.mark.chart_pulls
@pytest.mark.slow
def test_deploy_run_check_phase_lints_the_pinned_registry_chart(tmp_path: Path, monkeypatch):
    root = _proget_solution(tmp_path)
    _fake_helm_calls(monkeypatch)
    build_path, _ = _build_apps(root, tmp_path)
    calls = _fake_helm_calls(monkeypatch)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True, stages=("deploy_apps",), stop_after="check")

    assert diagnostics.ok, diagnostics.messages()
    [lint] = calls
    assert lint["args"][1] == "lint"
    assert lint["args"][-1] == str(_helm_cache(root) / "proget-charts" / "gatus" / "1.0.0" / "gatus")


@pytest.mark.chart_pulls
@pytest.mark.slow
def test_deploy_run_only_resolves_credentials_for_remotes_a_module_pulls_from(tmp_path: Path, monkeypatch):
    calls = _fake_helm_calls(monkeypatch)
    root = _proget_solution(tmp_path)
    _write(
        root,
        "strata.yaml",
        MANIFEST.replace(
            "spec: {}",
            "spec:\n  remotes:\n"
            "    - name: proget-charts\n      type: helm\n      url: https://proget.example.com/helm/charts\n"
            "      integration: proget\n"
            "    - name: unused\n      type: helm\n      url: https://unused.example.com/charts\n"
            "      integration: unused-registry\n",
        ),
    )
    _write(
        root,
        "unused-integration.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: integration\nmeta:\n  name: unused-registry\nspec:\n"
        "  type: proget\n  capabilities: [sources]\n  authentication:\n    method: token\n"
        "    token:\n      token: NOT_DECLARED_ANYWHERE\n      username: api\n",
    )
    build_path, _ = _build_apps(root, tmp_path)
    shutil.rmtree(_helm_cache(root))

    diagnostics = deploy_run(_context(root), "app", build_path, force=True, stages=("deploy_apps",))

    assert diagnostics.ok, diagnostics.messages()
    assert calls[0]["input"] == _PROGET_SECRET


@pytest.mark.slow
def test_deploy_run_refuses_a_registry_chart_the_build_did_not_pin(tmp_path: Path, monkeypatch):
    root = _proget_solution(tmp_path)
    build_path, build_diagnostics = _build_apps(root, tmp_path)
    assert [item.code for item in build_diagnostics.items] == ["helm_chart_not_pinned"], build_diagnostics.messages()
    calls = _fake_helm_calls(monkeypatch)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True, stages=("deploy_apps",))

    [error] = diagnostics.errors
    assert error.code == "helm_chart_not_pinned"
    assert error.message == (
        "Namespace 'apps', module 'auth': chart 'gatus' 1.0.0 was not pinned by the build, so it cannot be "
        "deployed. Build again where the chart can be pulled (helm installed, its registry credentials readable, "
        "without --offline)."
    )
    assert calls == []


@pytest.mark.slow
def test_deploy_run_refuses_a_local_chart_whose_dependency_the_build_did_not_pin(tmp_path: Path, monkeypatch):
    root = _helm_solution(tmp_path)
    _write(
        root,
        "charts/authentik/Chart.yaml",
        "apiVersion: v2\nname: authentik\nversion: 1.0.0\ndependencies:\n"
        "  - name: redis\n    version: 19.0.1\n    repository: https://charts.example.com\n",
    )
    build_path, build_diagnostics = _build_apps(root, tmp_path)
    assert [item.code for item in build_diagnostics.items] == ["helm_chart_dependency_not_pinned"], (
        build_diagnostics.messages()
    )
    calls = _fake_helm_calls(monkeypatch)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True, stages=("deploy_apps",))

    [error] = diagnostics.errors
    assert error.code == "helm_chart_not_pinned"
    assert error.message == (
        "Namespace 'apps', module 'auth': dependency 'redis' was not pinned by the build, so the chart cannot be "
        "deployed. Build again where the dependency can be pulled (helm installed, its registry credentials "
        "readable, without --offline)."
    )
    assert calls == []


@pytest.mark.chart_pulls
@pytest.mark.slow
def test_deploy_run_stops_when_the_registry_serves_a_different_archive(tmp_path: Path, monkeypatch):
    root = _proget_solution(tmp_path)
    _fake_helm_calls(monkeypatch)
    build_path, _ = _build_apps(root, tmp_path)
    shutil.rmtree(_helm_cache(root))
    calls = _fake_helm_calls(monkeypatch, chart_values="replicaCount: 2\n")

    diagnostics = deploy_run(_context(root), "app", build_path, force=True, stages=("deploy_apps",))

    [error] = diagnostics.errors
    assert error.code == "helm_chart_digest_changed"
    assert "but the build pinned sha256:" in error.message
    assert "upgrade" not in [call["args"][1] for call in calls]
    assert not (_helm_cache(root) / "proget-charts" / "gatus" / "1.0.0").exists()


@pytest.mark.chart_pulls
@pytest.mark.slow
def test_deploy_run_stops_when_the_cached_archive_differs_from_the_pin(tmp_path: Path, monkeypatch):
    root = _proget_solution(tmp_path)
    _fake_helm_calls(monkeypatch)
    build_path, _ = _build_apps(root, tmp_path)
    entry = _helm_cache(root) / "proget-charts" / "gatus" / "1.0.0"
    (entry / "gatus-1.0.0.tgz").unlink()
    _packaged_chart(entry, "gatus", "1.0.0", "tampered: true\n")
    calls = _fake_helm_calls(monkeypatch)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True, stages=("deploy_apps",))

    [error] = diagnostics.errors
    assert error.code == "helm_chart_digest_changed"
    assert calls == []


@pytest.mark.chart_pulls
@pytest.mark.slow
def test_deploy_run_smoke_test_only_says_it_would_verify_the_chart(tmp_path: Path, monkeypatch):
    root = _proget_solution(tmp_path)
    _fake_helm_calls(monkeypatch)
    build_path, _ = _build_apps(root, tmp_path)
    calls = _fake_helm_calls(monkeypatch)
    steps: list[str] = []

    diagnostics = deploy_run(
        _context(root), "app", build_path, force=True, stages=("deploy_apps",), smoke_test=True, on_step=steps.append
    )

    assert diagnostics.ok, diagnostics.messages()
    assert calls == []
    assert any(step.startswith("would verify chart 'gatus' 1.0.0 (sha256:") for step in steps)


def test_deploy_run_use_saved_plan_hard_errors_when_plan_file_missing(tmp_path: Path, _capture):
    """`use_saved_plan` backs `deploy apply` — must never silently fall
    back to computing a fresh plan when no saved `<step>.tfplan` exists."""
    root = _terraform_solution(tmp_path)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    diagnostics = deploy_run(_context(root), "app", build_path, use_saved_plan=True)

    assert not diagnostics.ok
    assert any("no saved plan found" in e.message for e in diagnostics.errors)
    commands = [call[1] for call in _capture]
    assert commands == ["init"]  # init runs; validate/plan/apply never reached


def test_deploy_run_use_saved_plan_applies_existing_plan_without_revalidating_or_replanning(tmp_path: Path, _capture):
    root = _terraform_solution(tmp_path)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)
    (build_path / "infra" / "apply_infra.tfplan").write_text("fake plan", encoding="utf-8")

    diagnostics = deploy_run(_context(root), "app", build_path, use_saved_plan=True)

    assert diagnostics.ok, diagnostics.messages()
    commands = [call[1] for call in _capture]
    assert commands == ["init", "apply", "output"]  # validate/plan skipped entirely
    apply_call = next(call for call in _capture if call[1] == "apply")
    assert "apply_infra.tfplan" in apply_call


@pytest.mark.slow
def test_deploy_run_use_saved_plan_cross_invocation_output_handoff(tmp_path: Path, monkeypatch):
    """Each step applied via `use_saved_plan=True` in its OWN separate
    `deploy_run()` call — simulating two separate `deploy apply`
    invocations (e.g. two separate CI jobs). The downstream step's
    `${output:apply_infra.vm_ip}` token must resolve via the durable
    `DeploymentOutputStore`, not any in-memory state from the first call
    — directly covers docs/design/deploy-pipeline-stage-commands.md's
    Implementation Plan Phase 3 item 5."""
    backend_cls = _register_fake_output_store_backend(monkeypatch)
    root = _output_chained_solution(tmp_path)
    workspace_path = root / "workspace.yaml"
    workspace_path.write_text(
        workspace_path.read_text(encoding="utf-8").replace(
            "spec:\n  providers:", "spec:\n  output_store: fake-output-store\n  providers:"
        ),
        encoding="utf-8",
    )
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)
    (build_path / "infra_a" / "apply_infra.tfplan").write_text("fake plan", encoding="utf-8")

    calls: list[tuple[list[str], Path | None]] = []

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        calls.append((list(args), cwd))
        if args[1] == "output":
            if cwd is not None and cwd.name == "infra_a":
                payload = json.dumps({"vm_ip": {"value": "10.0.0.5", "type": "string", "sensitive": False}})
                return CommandResult(returncode=0, stdout=payload, stderr="")
            return CommandResult(returncode=0, stdout="{}", stderr="")
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module, "run_command", _fake_run_command)
    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

    # First separate invocation: apply only apply_infra, from its saved plan.
    diagnostics_a = deploy_run(_context(root), "app", build_path, use_saved_plan=True, stages=("apply_infra",))
    assert diagnostics_a.ok, diagnostics_a.messages()
    assert "strata/step-outputs/app/apply_infra" in backend_cls.shared_data

    # Second, SEPARATE invocation (fresh deploy_run() call, no shared
    # in-memory state with the first) — apply_apps' backend.configuration
    # references `${output:apply_infra.vm_ip}`, which only exists because
    # the first invocation durably recorded it.
    (build_path / "infra_b" / "apply_apps.tfplan").write_text("fake plan", encoding="utf-8")
    diagnostics_b = deploy_run(_context(root), "app", build_path, use_saved_plan=True, stages=("apply_apps",))
    assert diagnostics_b.ok, diagnostics_b.messages()

    apps_commands = [call[1] for call, cwd in calls if cwd is not None and cwd.name == "infra_b"]
    assert apps_commands == ["init", "apply", "output"]


@pytest.mark.slow
def test_deploy_run_dry_run_plan_failure_is_a_hard_error(tmp_path: Path, monkeypatch):
    root = _terraform_solution(tmp_path)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        if args[1] == "plan":
            return CommandResult(returncode=1, stdout="", stderr="plan exploded")
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module, "run_command", _fake_run_command)
    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

    diagnostics = deploy_run(_context(root), "app", build_path, force=True, dry_run=True)

    assert not diagnostics.ok
    assert any("plan failed" in e.message for e in diagnostics.errors)


def test_deploy_run_init_failure_is_a_hard_error(tmp_path: Path, monkeypatch):
    """Code review finding 1 (2026-10-06): `terraform init`'s own
    `CommandResult` was previously discarded unchecked — a failing init
    silently fell through to `validate`/`plan` instead of aborting."""
    root = _terraform_solution(tmp_path)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        if args[1] == "init":
            return CommandResult(returncode=1, stdout="", stderr="init exploded")
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module, "run_command", _fake_run_command)
    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert not diagnostics.ok
    assert any("init failed" in e.message for e in diagnostics.errors)


def test_deploy_run_validate_failure_is_a_hard_error(tmp_path: Path, monkeypatch):
    """Code review finding 1 (2026-10-06): same gap as init, for
    `terraform validate`."""
    root = _terraform_solution(tmp_path)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        if args[1] == "validate":
            return CommandResult(returncode=1, stdout="", stderr="validate exploded")
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module, "run_command", _fake_run_command)
    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert not diagnostics.ok
    assert any("validate failed" in e.message for e in diagnostics.errors)


def test_deploy_run_dry_run_integration_error_from_plan_is_a_warning_not_a_failure(tmp_path: Path, monkeypatch):
    """A tool whose `plan()` raises `IntegrationError` (no meaningful
    preview supported) is a warning, and the run continues — not a hard
    failure."""
    root = _terraform_solution(tmp_path)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    from strata.integrations.errors import IntegrationError
    from strata.integrations.terraform import TerraformIntegration

    def _raising_plan(self, path, **kwargs):
        raise IntegrationError("no preview mechanism for this tool")

    monkeypatch.setattr(TerraformIntegration, "plan", _raising_plan)

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module, "run_command", _fake_run_command)
    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

    diagnostics = deploy_run(_context(root), "app", build_path, force=True, dry_run=True)

    assert diagnostics.ok
    assert len(diagnostics.warnings) == 1
    assert "no plan preview available" in diagnostics.warnings[0].message


def test_deploy_run_real_apply_integration_error_from_plan_is_a_hard_failure(tmp_path: Path, monkeypatch):
    """Code review finding (2026-10-06): a tool whose `plan()` raises
    `IntegrationError` must NOT silently skip `deploy()` on a real,
    non-dry-run apply — `plan()` is a required prerequisite there, not an
    optional preview, so reporting the run as successful having never
    actually deployed the step would be a real correctness bug. Matches
    Helm/Compose's `deploy_namespace()`, which only ever treats a missing
    plan capability as a graceful skip inside its own `dry_run` branch."""
    root = _terraform_solution(tmp_path)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    from strata.integrations.errors import IntegrationError
    from strata.integrations.terraform import TerraformIntegration

    def _raising_plan(self, path, **kwargs):
        raise IntegrationError("no preview mechanism for this tool")

    monkeypatch.setattr(TerraformIntegration, "plan", _raising_plan)

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module, "run_command", _fake_run_command)
    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert not diagnostics.ok
    assert any("plan is required before apply" in e.message for e in diagnostics.errors)


def test_deploy_run_streams_subprocess_lines_tool_prefixed(tmp_path: Path, monkeypatch):
    """`on_line` receives `(tool, stream, text)` for every subprocess
    output line, enriched with the current step's integration type by the
    orchestrator itself (the CLI layer has no per-step hook of its own)."""
    root = _terraform_solution(tmp_path)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        if line_callback is not None:
            line_callback("stdout", f"fake output for {' '.join(args)}")
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module, "run_command", _fake_run_command)
    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

    lines: list[tuple[str, str, str]] = []
    diagnostics = deploy_run(
        _context(root),
        "app",
        build_path,
        force=True,
        on_line=lambda tool, stream, text: lines.append((tool, stream, text)),
    )

    assert diagnostics.ok
    assert lines  # at least one line streamed
    assert all(tool == "terraform" for tool, _stream, _text in lines)
    assert all(stream == "stdout" for _tool, stream, _text in lines)
    assert any("init" in text for _tool, _stream, text in lines)
    assert any("plan" in text for _tool, _stream, text in lines)
    assert any("apply" in text for _tool, _stream, text in lines)


def _solution_with_secret(tmp_path: Path, secret_value: str) -> Path:
    """One Terraform step, one declared secret — shared by the redaction
    tests below."""
    root = _solution(tmp_path)
    _write(root, "infra/main.tf", "# root module\n")
    _write(
        root,
        "provider.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: provider\nmeta:\n  name: p1\nspec:\n"
        "  type: local\n  region: local\n",
    )
    _write(
        root,
        "resource.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: resource\nmeta:\n  name: r1\nspec:\n"
        "  provider_type: local\n  resource_type: server\n  category: compute\n"
        "  default_tags:\n    managed-by: strata\n",
    )
    _write(
        root,
        "workspace.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: workspace\nmeta:\n  name: main\nspec:\n"
        "  providers:\n    - p1\n"
        "  provisioners:\n    - name: tf_main\n      tool: terraform\n      source:\n        source_path: infra\n"
        "  execution:\n    - name: apply_infra\n      provisioner: tf_main\n      resources:\n        - r1\n"
        "  resources:\n    - name: r1\n      resource: r1\n",
    )
    _write(
        root,
        "environment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: environment\nmeta:\n  name: prd\nspec:\n"
        f"  secrets:\n    - key: db_password\n      store: constant\n      value: {secret_value}\n",
    )
    _write(
        root,
        "deployment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: deployment\nmeta:\n  name: app\nspec:\n"
        "  workspace: main\n  environments:\n    - prd\n",
    )
    return root


def test_deploy_run_redacts_secret_values_from_streamed_output(tmp_path: Path, monkeypatch):
    """A resolved secret value must never reach `on_line` verbatim, since
    some tools (Helm's `--dry-run` rendered manifest) echo substituted
    values in their own output."""
    root = _solution_with_secret(tmp_path, "hunter2")
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        if line_callback is not None:
            line_callback("stdout", "db_password = hunter2")
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module, "run_command", _fake_run_command)
    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

    lines: list[str] = []
    diagnostics = deploy_run(
        _context(root), "app", build_path, force=True, on_line=lambda tool, stream, text: lines.append(text)
    )

    assert diagnostics.ok
    assert lines
    assert all("hunter2" not in text for text in lines)
    assert any("***" in text for text in lines)


def test_deploy_run_does_not_redact_a_secret_shorter_than_the_floor(tmp_path: Path, monkeypatch):
    """A secret value below `_MIN_REDACT_LENGTH` is left unmasked —
    accepted tradeoff, redacting it would turn ordinary short substrings
    throughout the rest of the output into `***` too."""
    root = _solution_with_secret(tmp_path, "abc")
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        if line_callback is not None:
            line_callback("stdout", "db_password = abc")
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module, "run_command", _fake_run_command)
    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

    lines: list[str] = []
    diagnostics = deploy_run(
        _context(root), "app", build_path, force=True, on_line=lambda tool, stream, text: lines.append(text)
    )

    assert diagnostics.ok
    assert any("abc" in text for text in lines)


def test_deploy_run_smoke_test_never_calls_run_command(tmp_path: Path, _capture):
    """`smoke_test` keeps the old `dry_run` meaning permanently: zero tool
    contact. `dry_run` itself was redefined to run a real
    init/validate/plan preview instead (see
    `test_deploy_run_dry_run_calls_init_validate_plan_but_not_deploy`).
    """
    root = _terraform_solution(tmp_path)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True, smoke_test=True)

    assert diagnostics.ok
    assert _capture == []


def _asset_terraform_solution(tmp_path: Path) -> Path:
    """`_terraform_solution` plus one asset selected by its single step."""
    root = _terraform_solution(tmp_path)
    _write(root, "assets/openapi/api.json", "{}")
    _write(
        root,
        "asset.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: asset\nmeta:\n  name: openapi\nspec:\n  source_path: assets/openapi\n",
    )
    _write(
        root,
        "workspace.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: workspace\nmeta:\n  name: main\nspec:\n"
        "  providers:\n    - p1\n"
        "  provisioners:\n    - name: tf_main\n      tool: terraform\n      source:\n        source_path: infra\n"
        "  execution:\n    - name: apply_infra\n      provisioner: tf_main\n      resources:\n        - r1\n"
        "      scope: infra\n      assets:\n        - openapi\n"
        "  resources:\n    - name: r1\n      resource: r1\n"
        "  assets:\n    - openapi\n",
    )
    return root


def test_deploy_run_keeps_the_strata_assets_build_run_projected(tmp_path: Path, _capture):
    """`deploy run` rewrites `strata.auto.tfvars.json` from a graph of its own;
    Terraform plans against that file, so it must still carry `strata.assets`."""
    root = _asset_terraform_solution(tmp_path)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)
    tfvars = build_path / "infra" / "strata.auto.tfvars.json"
    built_assets = json.loads(tfvars.read_text())["strata"]["assets"]
    assert built_assets == {
        "openapi": {
            "asset": "openapi",
            "path": "assets/openapi",
            "path_from_step": "../assets/openapi",
            "files": ["api.json"],
        }
    }

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert diagnostics.ok
    assert json.loads(tfvars.read_text())["strata"]["assets"] == built_assets


def test_deploy_run_keeps_a_slot_keyed_asset_as_build_run_projected_it(tmp_path: Path, _capture):
    root = _asset_terraform_solution(tmp_path)
    workspace = (root / "workspace.yaml").read_text(encoding="utf-8")
    workspace = workspace.replace("        - openapi\n  resources:", "        - api\n  resources:")
    workspace = workspace.replace("  assets:\n    - openapi\n", "  assets:\n    - slot: api\n      asset: openapi\n")
    _write(root, "workspace.yaml", workspace)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)
    tfvars = build_path / "infra" / "strata.auto.tfvars.json"
    built_assets = json.loads(tfvars.read_text())["strata"]["assets"]
    assert list(built_assets) == ["api"]

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert diagnostics.ok
    assert json.loads(tfvars.read_text())["strata"]["assets"] == built_assets


def test_deploy_run_projects_the_deployments_bound_asset(tmp_path: Path, _capture):
    """The slot's default is `openapi`; the deployment rebinds it, and deploy must report the bound document."""
    root = _asset_terraform_solution(tmp_path)
    workspace = (root / "workspace.yaml").read_text(encoding="utf-8")
    workspace = workspace.replace("        - openapi\n  resources:", "        - api\n  resources:")
    workspace = workspace.replace("  assets:\n    - openapi\n", "  assets:\n    - slot: api\n      asset: openapi\n")
    _write(root, "workspace.yaml", workspace)
    _write(root, "assets/alt/alt.json", "{}")
    _write(
        root,
        "asset-alt.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: asset\nmeta:\n  name: openapi-alt\nspec:\n"
        "  source_path: assets/alt\n",
    )
    deployment = (root / "deployment.yaml").read_text(encoding="utf-8")
    _write(root, "deployment.yaml", deployment + "  assets:\n    - slot: api\n      asset: openapi-alt\n")
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert diagnostics.ok
    api = json.loads((build_path / "infra" / "strata.auto.tfvars.json").read_text())["strata"]["assets"]["api"]
    assert (api["asset"], api["files"]) == ("openapi-alt", ["alt.json"])


@pytest.mark.slow
def test_deploy_run_path_from_step_is_per_step_and_leads_to_the_files(tmp_path: Path, _capture):
    root = _asset_terraform_solution(tmp_path)
    _write(root, "terraform/apim/main.tf", "# apim\n")
    _write(
        root,
        "workspace.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: workspace\nmeta:\n  name: main\nspec:\n"
        "  providers:\n    - p1\n"
        "  provisioners:\n"
        "    - name: tf_main\n      tool: terraform\n      source:\n        source_path: infra\n"
        "    - name: tf_apim\n      tool: terraform\n      source:\n        source_path: terraform/apim\n"
        "  execution:\n"
        "    - name: apply_infra\n      provisioner: tf_main\n      resources:\n        - r1\n"
        "      assets:\n        - openapi\n"
        "    - name: apply_apim\n      provisioner: tf_apim\n      resources:\n        - r1\n"
        "      depends_on:\n        - apply_infra\n"
        "      assets:\n        - openapi\n"
        "  resources:\n    - name: r1\n      resource: r1\n"
        "  assets:\n    - openapi\n",
    )
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert diagnostics.ok
    seen = {}
    for step_dir in ("infra", "terraform/apim"):
        asset = json.loads((build_path / step_dir / "strata.auto.tfvars.json").read_text())["strata"]["assets"][
            "openapi"
        ]
        seen[step_dir] = asset["path_from_step"]
        assert (build_path / step_dir / asset["path_from_step"] / asset["files"][0]).exists()
    assert seen == {"infra": "../assets/openapi", "terraform/apim": "../../assets/openapi"}


def test_deploy_run_fails_clearly_when_an_asset_directory_was_not_built(tmp_path: Path, _capture):
    root = _asset_terraform_solution(tmp_path)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)
    shutil.rmtree(build_path / "assets" / "openapi")

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert not diagnostics.ok
    assert any("Run `strata build run` first" in message for message in diagnostics.messages())
    assert _capture == []


def test_deploy_run_smoke_test_does_not_need_the_asset_directories(tmp_path: Path, _capture):
    root = _asset_terraform_solution(tmp_path)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)
    shutil.rmtree(build_path / "assets" / "openapi")

    diagnostics = deploy_run(_context(root), "app", build_path, force=True, smoke_test=True)

    assert diagnostics.ok


def test_deploy_run_filters_by_stage(tmp_path: Path, _capture):
    root = _terraform_solution(tmp_path, second_step=True)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    steps: list[str] = []
    deploy_run(_context(root), "app", build_path, force=True, stages=("apply_infra",), on_step=steps.append)

    assert any("apply_infra" in s for s in steps)
    assert not any("apply_apps" in s for s in steps)


def test_deploy_run_filters_by_scope(tmp_path: Path, _capture):
    root = _terraform_solution(tmp_path, second_step=True)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    steps: list[str] = []
    deploy_run(_context(root), "app", build_path, force=True, scopes=("apps",), on_step=steps.append)

    assert any("apply_apps" in s for s in steps)
    assert not any("apply_infra" in s for s in steps)


def test_deploy_run_repeated_stages_select_each_named_step(tmp_path: Path, _capture):
    root = _terraform_solution(tmp_path, second_step=True)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    steps: list[str] = []
    deploy_run(
        _context(root), "app", build_path, force=True, stages=("apply_infra", "apply_apps"), on_step=steps.append
    )

    assert any("apply_infra" in s for s in steps)
    assert any("apply_apps" in s for s in steps)


def test_deploy_run_repeated_scopes_select_any_of_them(tmp_path: Path, _capture):
    root = _terraform_solution(tmp_path, second_step=True)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    steps: list[str] = []
    deploy_run(_context(root), "app", build_path, force=True, scopes=("ghost", "apps"), on_step=steps.append)

    assert any("apply_apps" in s for s in steps)
    assert not any("apply_infra" in s for s in steps)


def test_deploy_run_stage_and_scope_must_both_match(tmp_path: Path, _capture):
    root = _terraform_solution(tmp_path, second_step=True)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    steps: list[str] = []
    diagnostics = deploy_run(
        _context(root), "app", build_path, force=True, stages=("apply_infra",), scopes=("apps",), on_step=steps.append
    )

    assert diagnostics.ok, diagnostics.messages()
    assert any("no steps match" in s for s in steps)


def test_deploy_run_runs_dependent_steps_in_order(tmp_path: Path, _capture):
    root = _terraform_solution(tmp_path, second_step=True)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    steps: list[str] = []
    deploy_run(_context(root), "app", build_path, force=True, on_step=steps.append)

    infra_index = next(i for i, s in enumerate(steps) if "apply_infra" in s)
    apps_index = next(i for i, s in enumerate(steps) if "apply_apps" in s)
    assert infra_index < apps_index


def test_deploy_run_passes_stage_declared_timeout_overrides(tmp_path: Path, monkeypatch):
    """DeploymentStageModel.timeouts (docs/design/cli-timeout.md) flows into the real
    `run_command(..., timeout=...)` call for each phase it sets; an unset phase keeps that
    integration method's own hardcoded default. Deployment-scoped (not workspace-scoped) so the
    same Workspace recipe can be reused by other Deployments/Environments without inheriting it."""
    root = _terraform_solution(tmp_path, stage_timeouts={"setup": 123, "plan": 456})
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    seen: dict[str, int] = {}

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        seen[args[1]] = timeout
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module, "run_command", _fake_run_command)
    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert diagnostics.ok
    assert seen["init"] == 123
    assert seen["plan"] == 456
    assert seen["validate"] == 60  # unset 'check' field -> TerraformIntegration's own default
    assert seen["apply"] == 1800  # unset 'apply' field -> TerraformIntegration's own default


@pytest.mark.slow
def test_deploy_run_env_var_timeout_override_wins_over_stage_declared(tmp_path: Path, monkeypatch):
    """STRATA_TIMEOUT_<STEP>_<PHASE> always wins over the stage's own 'timeouts' field,
    for a one-off override with no document edit."""
    root = _terraform_solution(tmp_path, stage_timeouts={"setup": 123})
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    monkeypatch.setenv("STRATA_TIMEOUT_APPLY_INFRA_SETUP", "999")

    seen: dict[str, int] = {}

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        seen[args[1]] = timeout
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module, "run_command", _fake_run_command)
    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert diagnostics.ok
    assert seen["init"] == 999


def test_tf_var_env_maps_resolved_values_to_tf_var_prefixed_env():
    resolved = ValueResolution(deployment="app", values={"db_password": "hunter2", "api_key": "abc123"})

    assert tf_var_env(resolved, "TF_VAR_") == {"TF_VAR_db_password": "hunter2", "TF_VAR_api_key": "abc123"}


def test_tf_var_env_empty_when_no_values_resolved():
    resolved = ValueResolution(deployment="app", values={})

    assert tf_var_env(resolved, "TF_VAR_") == {}


def test_tf_var_env_empty_when_prefix_is_none():
    """docs/work/gap_fit_v1.md: a container-capable integration (or any future
    infra tool with no env-var-prefix mechanism) declares `ENV_VAR_PREFIX
    = None` - this whole mechanism has nothing to deliver for it."""
    resolved = ValueResolution(deployment="app", values={"db_password": "hunter2"})

    assert tf_var_env(resolved, None) == {}


@pytest.mark.slow
def test_deploy_run_injects_tf_var_env_for_every_step(tmp_path: Path, monkeypatch):
    root = _solution(tmp_path)
    _write(root, "infra/main.tf", "# root module\n")
    _write(
        root,
        "provider.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: provider\nmeta:\n  name: p1\nspec:\n"
        "  type: local\n  region: local\n",
    )
    _write(
        root,
        "resource.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: resource\nmeta:\n  name: r1\nspec:\n"
        "  provider_type: local\n  resource_type: server\n  category: compute\n"
        "  default_tags:\n    managed-by: strata\n",
    )
    _write(
        root,
        "workspace.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: workspace\nmeta:\n  name: main\nspec:\n"
        "  providers:\n    - p1\n"
        "  provisioners:\n    - name: tf_main\n      tool: terraform\n      source:\n        source_path: infra\n"
        "  execution:\n    - name: apply_infra\n      provisioner: tf_main\n      resources:\n        - r1\n"
        "  resources:\n    - name: r1\n      resource: r1\n",
    )
    _write(
        root,
        "environment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: environment\nmeta:\n  name: prd\nspec:\n"
        "  secrets:\n    - key: db_password\n      store: constant\n      value: hunter2\n",
    )
    _write(
        root,
        "deployment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: deployment\nmeta:\n  name: app\nspec:\n"
        "  workspace: main\n  environments:\n    - prd\n",
    )
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    envs: list[dict[str, str] | None] = []

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        envs.append(env)
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module, "run_command", _fake_run_command)
    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert diagnostics.ok
    assert len(envs) == 6  # init, validate, plan, show, apply, output
    assert all(env is not None and env.get("TF_VAR_db_password") == "hunter2" for env in envs)
    # ADR-0035 Phase 7: one TF_VAR_strata_secrets env var, always present
    # for a step with ENV_VAR_PREFIX set, replacing the old per-category/
    # per-flat-key env vars entirely.
    assert all(env is not None and "TF_VAR_strata_secrets" in env for env in envs)
    resources_file = build_path / "infra" / "strata.auto.tfvars.json"
    assert json.loads(resources_file.read_text())["strata"]["resources"]["r1"]["resource_type"] == "server"


# ---------------------------------------------------------------------------
# deploy_run()'s --pin (docs/archive/version-lifecycle.md Phase 5) — covers the
# `artifacts` pin category, the one that resolves live at deploy time.
# ---------------------------------------------------------------------------


def _artifact_pin_solution(tmp_path: Path, *, reference_version_from_deployment: bool) -> Path:
    """One Terraform provisioner, one Artifact, one Version document pinning
    it, and a `store: artifact` environment variable — `reference_version_from_deployment`
    controls whether `deployment.spec.version` names the Version document
    directly (the hand-edited case) or not at all (the --pin-only case)."""
    root = _solution(tmp_path)
    _write(root, "infra/main.tf", "# root module\n")
    _write(
        root,
        "provider.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: provider\nmeta:\n  name: p1\nspec:\n"
        "  type: local\n  region: local\n",
    )
    _write(
        root,
        "resource.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: resource\nmeta:\n  name: r1\nspec:\n"
        "  provider_type: local\n  resource_type: server\n  category: compute\n"
        "  default_tags:\n    managed-by: strata\n",
    )
    _write(
        root,
        "workspace.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: workspace\nmeta:\n  name: main\nspec:\n"
        "  providers:\n    - p1\n"
        "  provisioners:\n    - name: tf_main\n      tool: terraform\n      source:\n        source_path: infra\n"
        "  execution:\n    - name: apply_infra\n      provisioner: tf_main\n      resources:\n        - r1\n"
        "  resources:\n    - name: r1\n      resource: r1\n",
    )
    _write(
        root,
        "artifact.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: artifact\nmeta:\n  name: api_container\nspec:\n"
        "  image_name: example/scheduler-api\n  image_tag: '1.0.0'\n",
    )
    _write(
        root,
        "version.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: version\nmeta:\n  name: prd\nspec:\n"
        "  pins:\n    artifacts:\n      api_container: '2.0.0'\n",
    )
    _write(
        root,
        "environment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: environment\nmeta:\n  name: prd\nspec:\n"
        "  variables:\n    - key: image_tag\n      store: artifact\n      value: api_container\n"
        "      field: image_tag\n",
    )
    version_line = "  version: prd\n" if reference_version_from_deployment else ""
    _write(
        root,
        "deployment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: deployment\nmeta:\n  name: app\nspec:\n"
        f"  workspace: main\n{version_line}  environments:\n    - prd\n",
    )
    return root


@pytest.mark.slow
def test_deploy_run_pin_resolves_the_artifacts_category(tmp_path: Path, monkeypatch):
    root = _artifact_pin_solution(tmp_path, reference_version_from_deployment=False)
    assert "version" not in (root / "deployment.yaml").read_text(encoding="utf-8")
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    envs: list[dict[str, str] | None] = []

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        envs.append(env)
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module, "run_command", _fake_run_command)
    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

    diagnostics = deploy_run(_context(root), "app", build_path, force=True, pin="prd")

    assert diagnostics.ok, diagnostics.messages()
    # A `tf_var_env()`-delivered environment variable is a raw string,
    # same as a secret's own TF_VAR_ value — HashiCorp's own documented
    # TF_VAR convention for a plain scalar (docs/design/
    # terraform-variable-precedence.md Open Question 7 — json.dumps()-ing a
    # plain string embedded spurious literal quote characters that Terraform
    # never unwraps).
    assert all(env is not None and env.get("TF_VAR_image_tag") == "2.0.0" for env in envs)


def test_deploy_run_without_pin_uses_the_artifacts_own_declared_tag(tmp_path: Path, monkeypatch):
    """Control case: omitting --pin leaves the artifact's own declared
    image_tag in effect, proving the pin (not some other change) is what
    moved the value in the test above."""
    root = _artifact_pin_solution(tmp_path, reference_version_from_deployment=False)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    envs: list[dict[str, str] | None] = []

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        envs.append(env)
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module, "run_command", _fake_run_command)
    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert diagnostics.ok, diagnostics.messages()
    assert all(env is not None and env.get("TF_VAR_image_tag") == "1.0.0" for env in envs)


def test_deploy_run_pin_never_mutates_the_deployment_document_on_disk(tmp_path: Path, monkeypatch):
    root = _artifact_pin_solution(tmp_path, reference_version_from_deployment=False)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)
    deployment_path = root / "deployment.yaml"
    before = deployment_path.read_text(encoding="utf-8")

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module, "run_command", _fake_run_command)
    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

    deploy_run(_context(root), "app", build_path, force=True, pin="prd")

    assert deployment_path.read_text(encoding="utf-8") == before


def test_deploy_run_pin_raises_for_an_unknown_version(tmp_path: Path):
    root = _terraform_solution(tmp_path)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    with pytest.raises(UsageError, match="--pin names an unknown version document: 'ghost'"):
        deploy_run(_context(root), "app", build_path, force=True, pin="ghost")


@pytest.mark.slow
def test_deploy_run_pin_matches_hand_editing_spec_version(tmp_path: Path, monkeypatch):
    """The exact "Done when" criterion, deploy side: a --pin'd deploy
    produces identical resolution to hand-editing spec.version."""
    hand_edited_root = _artifact_pin_solution(tmp_path / "hand-edited", reference_version_from_deployment=True)
    pinned_root = _artifact_pin_solution(tmp_path / "pinned", reference_version_from_deployment=False)

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module, "run_command", _fake_run_command)
    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

    hand_edited_build = tmp_path / "hand-edited-build"
    build_run(_context(hand_edited_root), "app", hand_edited_build)
    hand_edited_diagnostics = deploy_run(_context(hand_edited_root), "app", hand_edited_build, force=True)

    pinned_build = tmp_path / "pinned-build"
    build_run(_context(pinned_root), "app", pinned_build)
    pinned_diagnostics = deploy_run(_context(pinned_root), "app", pinned_build, force=True, pin="prd")

    assert hand_edited_diagnostics.ok and pinned_diagnostics.ok


@pytest.mark.slow
def test_deploy_run_stops_on_plan_failure(tmp_path: Path, monkeypatch):
    root = _terraform_solution(tmp_path)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        if args[1] == "plan":
            return CommandResult(returncode=1, stdout="", stderr="plan exploded")
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module, "run_command", _fake_run_command)
    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert not diagnostics.ok
    assert "plan failed" in diagnostics.messages()[0]


def test_deploy_run_preflight_fails_when_tool_unavailable(tmp_path: Path, monkeypatch):
    root = _terraform_solution(tmp_path)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: None)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert not diagnostics.ok
    assert "not available on PATH" in diagnostics.messages()[0]


def test_deploy_run_reports_an_unavailable_tool_once_for_all_its_steps(tmp_path: Path, monkeypatch):
    root = _terraform_solution(tmp_path, second_step=True)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: None)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    [error] = diagnostics.errors
    assert error.code == "integration_unavailable" and "step 'apply_infra'" in error.message


def _with_helm_integration(root: Path, *, required: bool) -> None:
    _write(
        root,
        "helm.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: integration\nmeta:\n  name: helm\nspec:\n"
        f"  type: helm\n  capabilities: [container]\n  required: {str(required).lower()}\n",
    )


def _helm_missing(monkeypatch) -> None:
    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: None if cmd == "helm" else f"/usr/bin/{cmd}")


def test_build_run_stops_when_a_required_integration_is_not_ready(tmp_path: Path, monkeypatch):
    root = _terraform_solution(tmp_path)
    _with_helm_integration(root, required=True)
    _helm_missing(monkeypatch)
    build_path = tmp_path / "build"

    diagnostics = build_run(_context(root), "app", build_path)

    [error] = diagnostics.errors
    assert error.code == "integration_unavailable" and "Integration 'helm' (required)" in error.message
    assert not build_path.exists()


def test_build_run_warns_about_an_optional_integration_that_is_not_ready(tmp_path: Path, monkeypatch):
    root = _terraform_solution(tmp_path)
    _with_helm_integration(root, required=False)
    _helm_missing(monkeypatch)
    build_path = tmp_path / "build"

    diagnostics = build_run(_context(root), "app", build_path)

    assert diagnostics.ok, diagnostics.messages()
    assert [d.code for d in diagnostics.warnings] == ["integration_unavailable"]
    assert (build_path / "resolved.yaml").exists()


def test_deploy_run_checks_other_required_integrations_once(tmp_path: Path, _capture, monkeypatch):
    root = _terraform_solution(tmp_path)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)
    _with_helm_integration(root, required=True)
    _helm_missing(monkeypatch)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    [error] = diagnostics.errors
    assert error.code == "integration_unavailable" and "'helm'" in error.message
    assert _capture == []


def test_deploy_run_preflight_keys_readiness_by_name_and_command(tmp_path: Path, monkeypatch):
    """A script integration's command depends on its provisioner, so one name can mean two tools (R11)."""
    from strata.controllers import deploy_controller
    from strata.integrations.base import Integration

    root = _terraform_solution(tmp_path, second_step=True)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    def _tool(command: str) -> Integration:
        class _Tool(Integration):
            TYPE = "script"
            CAPABILITIES = frozenset()
            TRANSPORTS = frozenset({"cli"})
            COMMAND = command

        return _Tool(None)

    tools = iter([_tool("tool-a"), _tool("tool-b")])
    monkeypatch.setattr(deploy_controller, "resolve_integration", lambda index, provisioner: next(tools))

    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: "/usr/bin/tool-a" if cmd == "tool-a" else None)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    [error] = diagnostics.errors
    assert error.code == "integration_unavailable"
    assert "'tool-b'" in error.message and "step 'apply_apps'" in error.message


def test_deploy_run_preflight_fails_for_a_provisioner_naming_a_disabled_integration(tmp_path: Path, _capture):
    root = _terraform_solution(tmp_path)
    _write(
        root,
        "integration.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: integration\nmeta:\n  name: tf-off\nspec:\n"
        "  type: terraform\n  capabilities: [infrastructure]\n  enabled: false\n",
    )
    workspace = root / "workspace.yaml"
    workspace.write_text(
        workspace.read_text(encoding="utf-8").replace(
            "      tool: terraform\n", "      tool: terraform\n      integration: tf-off\n"
        ),
        encoding="utf-8",
    )
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    [error] = diagnostics.errors
    assert error.code == "integration_disabled" and "tf-off is disabled" in error.message
    assert _capture == []


def _versioned_terraform(tmp_path: Path, installed: str, **solution) -> tuple[Path, Path, list[list[str]], object]:
    """A Terraform solution whose Integration document pins `>= 1.7`; `terraform version` reports `installed`."""
    root = _terraform_solution(tmp_path, **solution)
    _write(
        root,
        "integration.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: integration\nmeta:\n  name: terraform\nspec:\n"
        "  type: terraform\n  capabilities: [infrastructure]\n  version: '>= 1.7'\n",
    )
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)
    calls: list[list[str]] = []

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        calls.append(list(args))
        stdout = f"Terraform v{installed}\non windows_amd64" if args[1:] == ["version"] else "ok"
        return CommandResult(returncode=0, stdout=stdout, stderr="")

    import strata.integrations.base as base_module

    return root, build_path, calls, (base_module, _fake_run_command)


def _install(monkeypatch, stubs) -> None:
    base_module, fake = stubs
    monkeypatch.setattr(base_module, "run_command", fake)
    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")


@pytest.mark.slow
def test_deploy_run_preflight_fails_on_a_version_mismatch(tmp_path: Path, monkeypatch):
    root, build_path, calls, stubs = _versioned_terraform(tmp_path, "1.5.7")
    _install(monkeypatch, stubs)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    [error] = diagnostics.errors
    assert error.code == "integration_version_mismatch"
    assert "installed version 1.5.7 does not satisfy '>= 1.7'" in error.message
    assert "tf_main" in error.message and "apply_infra" in error.message
    assert calls == [["terraform", "version"]]


@pytest.mark.slow
def test_deploy_run_checks_the_version_once_per_integration(tmp_path: Path, monkeypatch):
    root, build_path, calls, stubs = _versioned_terraform(tmp_path, "1.9.2", second_step=True)
    _install(monkeypatch, stubs)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert diagnostics.ok, diagnostics.messages()
    assert calls.count(["terraform", "version"]) == 1
    assert calls[0] == ["terraform", "version"] and len(calls) > 1


@pytest.mark.slow
def test_deploy_run_smoke_test_reports_the_version_check_without_running_the_tool(tmp_path: Path, monkeypatch):
    root, build_path, calls, stubs = _versioned_terraform(tmp_path, "1.5.7")
    _install(monkeypatch, stubs)
    steps: list[str] = []

    diagnostics = deploy_run(_context(root), "app", build_path, force=True, smoke_test=True, on_step=steps.append)

    assert diagnostics.ok, diagnostics.messages()
    assert calls == []
    assert "would check terraform 'terraform' version '>= 1.7'" in steps


@pytest.mark.slow
def test_deploy_run_names_each_tool_version_once_and_reports_every_step_to_on_tool(tmp_path: Path, monkeypatch):
    root, build_path, _, stubs = _versioned_terraform(tmp_path, "1.9.2", second_step=True)
    _install(monkeypatch, stubs)
    monkeypatch.setattr(
        TerraformIntegration, "version_notices", lambda self, v: [ReadinessProblem("tf_notice", f"{v} is noted")]
    )
    steps: list[str] = []
    tools: list[tuple[str, str | None, str | None]] = []

    diagnostics = deploy_run(
        _context(root),
        "app",
        build_path,
        force=True,
        on_step=steps.append,
        on_tool=lambda provisioner, r: tools.append((provisioner, r.installed_version, r.tool_path)),
    )

    assert diagnostics.ok, diagnostics.messages()
    assert steps.count("terraform 1.9.2 (/usr/bin/terraform)") == 1
    assert [w.code for w in diagnostics.warnings] == ["tf_notice"]
    assert [(version, path) for _, version, path in tools] == [("1.9.2", "/usr/bin/terraform")] * 2


@pytest.mark.slow
def test_deploy_run_smoke_test_names_no_tool_version(tmp_path: Path, monkeypatch):
    root, build_path, calls, stubs = _versioned_terraform(tmp_path, "1.9.2")
    _install(monkeypatch, stubs)
    steps: list[str] = []
    tools: list[str | None] = []

    deploy_run(
        _context(root),
        "app",
        build_path,
        force=True,
        smoke_test=True,
        on_step=steps.append,
        on_tool=lambda provisioner, r: tools.append(r.installed_version),
    )

    assert calls == [] and not any(step.startswith("terraform 1.") for step in steps)
    assert tools == [None]


def _flags_only_problem(monkeypatch) -> None:
    monkeypatch.setattr(
        TerraformIntegration,
        "version_problems",
        lambda self, v: [ReadinessProblem("tf_flags", f"{v} needs other flags", flags_only=True)],
    )


@pytest.mark.slow
def test_a_flags_only_problem_stops_a_deploy(tmp_path: Path, monkeypatch):
    root, build_path, calls, stubs = _versioned_terraform(tmp_path, "1.9.2")
    _install(monkeypatch, stubs)
    _flags_only_problem(monkeypatch)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert [e.code for e in diagnostics.errors] == ["tf_flags"]
    assert calls == [["terraform", "version"]]


@pytest.mark.slow
def test_a_flags_only_problem_is_a_warning_under_destroy_and_the_step_runs(tmp_path: Path, monkeypatch):
    root, build_path, calls, stubs = _versioned_terraform(tmp_path, "1.9.2")
    _install(monkeypatch, stubs)
    _flags_only_problem(monkeypatch)
    tools: list[str] = []

    diagnostics = deploy_run(
        _context(root), "app", build_path, force=True, destroy=True, on_tool=lambda p, r: tools.append(p)
    )

    assert "tf_flags" in [w.code for w in diagnostics.warnings]
    assert "tf_flags" not in [e.code for e in diagnostics.errors]
    assert len(tools) == 1 and any("destroy" in call for call in calls)


# ---------------------------------------------------------------------------
# stage_log — the audit manifest's `stages` (docs/design/audit-trail.md, "Stages")
# ---------------------------------------------------------------------------


@pytest.mark.slow
def test_deploy_run_logs_each_step_with_its_phases(tmp_path: Path, monkeypatch):
    root, build_path, _, stubs = _versioned_terraform(tmp_path, "1.9.2", second_step=True)
    _install(monkeypatch, stubs)
    log = StageLog()

    diagnostics = deploy_run(_context(root), "app", build_path, force=True, stage_log=log)

    assert diagnostics.ok, diagnostics.messages()
    stages = log.stages(diagnostics)
    assert [(s.name, s.provisioner, s.status) for s in stages] == [
        ("apply_infra", "tf_main", "success"),
        ("apply_apps", "tf_main", "success"),
    ]
    for stage in stages:
        assert [(p.step, p.success) for p in stage.steps] == [
            ("setup", True),
            ("check", True),
            ("plan", True),
            ("apply", True),
        ]
        assert stage.started_at and stage.completed_at and stage.duration_seconds is not None


@pytest.mark.slow
def test_a_step_that_fails_to_apply_fails_its_stage_and_skips_the_rest(tmp_path: Path, monkeypatch):
    root, build_path, _, (base_module, fake) = _versioned_terraform(tmp_path, "1.9.2", second_step=True)

    def _apply_fails(args, **kwargs):
        if "apply" in args:
            return CommandResult(returncode=1, stdout="", stderr="quota exceeded")
        return fake(args, **kwargs)

    _install(monkeypatch, (base_module, _apply_fails))
    log = StageLog()

    diagnostics = deploy_run(_context(root), "app", build_path, force=True, stage_log=log)

    infra, apps = log.stages(diagnostics)
    assert infra.status == "failed"
    assert [(p.step, p.success) for p in infra.steps] == [
        ("setup", True),
        ("check", True),
        ("plan", True),
        ("apply", False),
    ]
    assert any("deploy failed" in error for error in infra.errors)
    assert (apps.status, apps.skip_reason, apps.steps) == ("skipped", "an earlier step failed", None)


@pytest.mark.slow
def test_a_preflight_failure_fails_the_step_it_names_and_runs_nothing(tmp_path: Path, monkeypatch):
    root, build_path, _, stubs = _versioned_terraform(tmp_path, "1.5.7")
    _install(monkeypatch, stubs)
    log = StageLog()

    diagnostics = deploy_run(_context(root), "app", build_path, force=True, stage_log=log)

    [stage] = log.stages(diagnostics)
    assert (stage.name, stage.status, stage.steps, stage.started_at) == ("apply_infra", "failed", None, None)
    assert stage.errors and "does not satisfy" in stage.errors[0]


@pytest.mark.slow
def test_a_destroy_logs_its_destroy_phase(tmp_path: Path, monkeypatch):
    root, build_path, _, stubs = _versioned_terraform(tmp_path, "1.9.2")
    _install(monkeypatch, stubs)
    log = StageLog()

    diagnostics = deploy_run(_context(root), "app", build_path, force=True, destroy=True, stage_log=log)

    assert diagnostics.ok, diagnostics.messages()
    [stage] = log.stages(diagnostics)
    assert stage.status == "success"
    assert [p.step for p in stage.steps] == ["setup", "destroy"]


@pytest.mark.slow
def test_a_problem_not_flags_only_still_stops_a_destroy(tmp_path: Path, monkeypatch):
    root, build_path, calls, stubs = _versioned_terraform(tmp_path, "1.5.7")
    _install(monkeypatch, stubs)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True, destroy=True)

    assert [e.code for e in diagnostics.errors] == ["integration_version_mismatch"]
    assert calls == [["terraform", "version"]]


def test_deploy_run_resolves_backend_configuration_tokens(tmp_path: Path):
    root = _solution(tmp_path)
    _write(root, "infra/main.tf", "# root module\n")
    _write(
        root,
        "provider.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: provider\nmeta:\n  name: p1\nspec:\n"
        "  type: local\n  region: local\n",
    )
    _write(
        root,
        "resource.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: resource\nmeta:\n  name: r1\nspec:\n"
        "  provider_type: local\n  resource_type: server\n  category: compute\n"
        "  default_tags:\n    managed-by: strata\n",
    )
    _write(
        root,
        "workspace.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: workspace\nmeta:\n  name: main\nspec:\n"
        "  providers:\n    - p1\n"
        "  provisioners:\n    - name: tf_main\n      tool: terraform\n      source:\n        source_path: infra\n"
        "      backend:\n        type: azurerm\n        configuration:\n"
        "          resource_group_name: ${var:tf_state_resource_group}\n"
        "  execution:\n    - name: apply_infra\n      provisioner: tf_main\n      resources:\n        - r1\n"
        "  resources:\n    - name: r1\n      resource: r1\n",
    )
    _write(
        root,
        "environment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: environment\nmeta:\n  name: prd\nspec:\n"
        "  variables:\n    - key: tf_state_resource_group\n      store: constant\n      value: rg-prd\n",
    )
    _write(
        root,
        "deployment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: deployment\nmeta:\n  name: app\nspec:\n"
        "  workspace: main\n  environments:\n    - prd\n",
    )
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    calls: list[list[str]] = []

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        calls.append(list(args))
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import pytest as _pytest

    with _pytest.MonkeyPatch.context() as monkeypatch:
        import strata.integrations.base as base_module

        monkeypatch.setattr(base_module, "run_command", _fake_run_command)
        monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

        diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert diagnostics.ok
    init_call = next(call for call in calls if call[1] == "init")
    assert "-backend-config" in init_call
    assert "resource_group_name=rg-prd" in init_call


# ---------------------------------------------------------------------------
# tool: script value delivery (docs/design/script-provisioner.md) —
# the widened `step_resolved_values` gate (`tokens`, not bare
# `resolved.values`) and `output_path` threading, both additive and
# harmless for every non-script tool (confirmed above — those tests are
# unaffected by this section's changes).
# ---------------------------------------------------------------------------


def _script_solution(tmp_path: Path, *, output_template: bool = False) -> Path:
    root = _solution(tmp_path)
    _write(root, "scripts/deploy.py", "print('hi')\n")
    if output_template:
        _write(root, "payload.json.j2", '{"region": "{{ variables.REGION }}"}')
    _write(
        root,
        "provider.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: provider\nmeta:\n  name: p1\nspec:\n"
        "  type: local\n  region: local\n",
    )
    _write(
        root,
        "resource.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: resource\nmeta:\n  name: r1\nspec:\n"
        "  provider_type: local\n  resource_type: server\n  category: compute\n"
        "  default_tags:\n    managed-by: strata\n",
    )
    output_field = "      output:\n        template: payload.json.j2\n" if output_template else ""
    _write(
        root,
        "workspace.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: workspace\nmeta:\n  name: main\nspec:\n"
        "  providers:\n    - p1\n"
        "  provisioners:\n    - name: script_main\n      tool: script\n      source:\n        source_path: scripts\n"
        "      script:\n        file: deploy.py\n        args:\n          - --environment\n"
        "          - ${var:REGION}\n"
        f"{output_field}"
        "  execution:\n    - name: run_script\n      provisioner: script_main\n      resources:\n        - r1\n"
        "  resources:\n    - name: r1\n      resource: r1\n",
    )
    _write(
        root,
        "environment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: environment\nmeta:\n  name: prd\nspec:\n"
        "  variables:\n    - key: REGION\n      store: constant\n      value: westeurope\n",
    )
    _write(
        root,
        "deployment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: deployment\nmeta:\n  name: app\nspec:\n"
        "  workspace: main\n  environments:\n    - prd\n",
    )
    return root


@pytest.mark.slow
def test_deploy_run_resolves_script_args_and_delivers_strata_values_env(tmp_path: Path):
    root = _script_solution(tmp_path)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    calls: list[dict[str, object]] = []

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        calls.append({"args": list(args), "env": env})
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import pytest as _pytest

    with _pytest.MonkeyPatch.context() as monkeypatch:
        import strata.integrations.base as base_module

        monkeypatch.setattr(base_module, "run_command", _fake_run_command)
        monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

        diagnostics = deploy_run(_context(root), "app", build_path)

    assert diagnostics.ok, diagnostics.messages()
    assert len(calls) == 2  # real validate() (py_compile), then deploy()
    deploy_call = calls[-1]
    assert "--environment" in deploy_call["args"]
    assert "westeurope" in deploy_call["args"]  # ${var:REGION} resolved, not left as a literal token
    assert "${var:REGION}" not in deploy_call["args"]
    assert "STRATA_VALUES" in deploy_call["env"]
    assert json.loads(deploy_call["env"]["STRATA_VALUES"])["REGION"] == "westeurope"


@pytest.mark.slow
def test_deploy_run_appends_rendered_output_path_as_the_final_script_arg(tmp_path: Path):
    root = _script_solution(tmp_path, output_template=True)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    calls: list[list[str]] = []

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        calls.append(list(args))
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import pytest as _pytest

    with _pytest.MonkeyPatch.context() as monkeypatch:
        import strata.integrations.base as base_module

        monkeypatch.setattr(base_module, "run_command", _fake_run_command)
        monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

        diagnostics = deploy_run(_context(root), "app", build_path)

    assert diagnostics.ok, diagnostics.messages()
    rendered_path = build_path / "scripts" / "payload.json"
    assert rendered_path.exists()
    assert calls[-1][-1] == str(rendered_path)  # deploy() is the last call (validate() ran first)


def test_deploy_run_script_end_to_end_materialises_source_renders_skeleton_and_executes(tmp_path: Path, _capture):
    """Phase 5 (docs/design/script-provisioner.md) — the real CLI command
    path, not just unit-level `ScriptIntegration` calls: `build run`
    materialises the script's own source and renders the build-time
    `strata.auto.json` skeleton; `deploy run` then actually executes it."""
    root = _script_solution(tmp_path)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    script_path = build_path / "scripts" / "deploy.py"
    assert script_path.exists()
    assert script_path.read_text() == "print('hi')\n"

    skeleton = json.loads((build_path / "scripts" / "strata.auto.json").read_text())
    assert skeleton["variables"] == {"REGION": "westeurope"}
    assert "secrets" not in skeleton

    diagnostics = deploy_run(_context(root), "app", build_path)

    assert diagnostics.ok, diagnostics.messages()
    assert len(_capture) == 2  # real validate() (py_compile), then deploy()
    deploy_call = _capture[-1]
    assert deploy_call[0] == "/usr/bin/python3"
    assert str(script_path) in deploy_call
    assert "--environment" in deploy_call
    assert "westeurope" in deploy_call


@pytest.mark.slow
def test_deploy_run_resolves_dns_networks_firewalls_tokens_via_tf_var(tmp_path: Path):
    """ADR-0035 Phase 7: a '${var:KEY}' inside a DNS record's value (or a
    network/firewall field) is delivered as part of the one unified
    `strata.auto.tfvars.json` rewrite, inside its own `dns`/`networks`/
    `firewalls` keys — Terraform's own precedence (a `*.auto.tfvars.json`
    file outranks `TF_VAR_*`) means the on-disk file must carry the
    resolved value directly, not rely on a separate per-category env var
    the way the pre-ADR-0035 shape did."""
    root = _solution(tmp_path)
    _write(root, "infra/main.tf", "# root module\n")
    _write(
        root,
        "provider.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: provider\nmeta:\n  name: p1\nspec:\n"
        "  type: local\n  region: local\n",
    )
    _write(
        root,
        "resource.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: resource\nmeta:\n  name: r1\nspec:\n"
        "  provider_type: local\n  resource_type: server\n  category: compute\n"
        "  default_tags:\n    managed-by: strata\n",
    )
    _write(
        root,
        "dns.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: dns\nmeta:\n  name: public-dns\nspec:\n"
        "  zones:\n    - name: example.com\n      records:\n"
        "        - name: '@'\n          type: A\n          value: '${var:public_ip}'\n"
        "      default_tags:\n        environment: prd\n",
    )
    _write(
        root,
        "workspace.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: workspace\nmeta:\n  name: main\nspec:\n"
        "  providers:\n    - p1\n"
        "  dns_zones:\n    - public-dns\n"
        "  provisioners:\n    - name: tf_main\n      tool: terraform\n      source:\n        source_path: infra\n"
        "  execution:\n    - name: apply_infra\n      provisioner: tf_main\n      resources:\n        - r1\n"
        "  resources:\n    - name: r1\n      resource: r1\n",
    )
    _write(
        root,
        "environment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: environment\nmeta:\n  name: prd\nspec:\n"
        "  variables:\n    - key: public_ip\n      store: constant\n      value: 1.2.3.4\n",
    )
    _write(
        root,
        "deployment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: deployment\nmeta:\n  name: app\nspec:\n"
        "  workspace: main\n  environments:\n    - prd\n",
    )
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    envs: list[dict[str, str] | None] = []

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        envs.append(env)
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(base_module, "run_command", _fake_run_command)
        monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

        diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert diagnostics.ok
    on_disk = json.loads((build_path / "infra" / "strata.auto.tfvars.json").read_text())
    strata = on_disk["strata"]
    assert strata["dns"]["public-dns"]["zones"]["example.com"]["records"][0]["value"] == "1.2.3.4"
    # No networks/firewalls documents in this workspace — both empty.
    assert strata["networks"] == {}
    assert strata["firewalls"] == {}


def test_deploy_run_never_creates_dns_networks_firewalls_files_when_unused(tmp_path: Path, _capture):
    """Original (2026-10-08) finding: a workspace-wide dns/networks/
    firewalls payload that unconditionally returns all three keys, even
    `{}` ones, risked newly CREATING per-category files for a workspace
    declaring none of the three. Since ADR-0035 Phases 4/7 (2026-10-11),
    both `build run` and `deploy run` only ever write the one unified
    `strata.auto.tfvars.json` — there is no separate per-category file
    left to wrongly create at all, so the file *set* itself stays
    identical before/after, trivially satisfying the original guard."""
    root = _terraform_solution(tmp_path)  # no dns/networks/firewalls declared
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    infra = build_path / "infra"
    before = {f.name for f in infra.glob("*.auto.tfvars.json")}
    assert before == {"strata.auto.tfvars.json"}

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert diagnostics.ok, diagnostics.messages()
    after = {f.name for f in infra.glob("*.auto.tfvars.json")}
    assert after == before


@pytest.mark.slow
def test_deploy_run_resolves_configuration_payloads_tokens_via_tf_var(tmp_path: Path):
    """ADR-0035 Phase 7: a '${secret:KEY}' inside a resource's
    'configuration' is delivered via the one TF_VAR_strata_secrets env
    var, keyed by its dotted path into `strata.resources` (flat map,
    Phase 2) — the on-disk `strata.auto.tfvars.json` carries only the
    sentinel at that path, never the real value."""
    root = _solution(tmp_path)
    _write(root, "infra/main.tf", "# root module\n")
    _write(
        root,
        "provider.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: provider\nmeta:\n  name: p1\nspec:\n"
        "  type: local\n  region: local\n",
    )
    _write(
        root,
        "resource.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: resource\nmeta:\n  name: r1\nspec:\n"
        "  provider_type: local\n  resource_type: server\n  category: compute\n"
        "  configuration:\n    admin_password: '${secret:vm_admin_password}'\n"
        "  default_tags:\n    managed-by: strata\n",
    )
    _write(
        root,
        "workspace.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: workspace\nmeta:\n  name: main\nspec:\n"
        "  providers:\n    - p1\n"
        "  provisioners:\n    - name: tf_main\n      tool: terraform\n      source:\n        source_path: infra\n"
        "  execution:\n    - name: apply_infra\n      provisioner: tf_main\n      resources:\n        - r1\n"
        "  resources:\n    - name: r1\n      resource: r1\n",
    )
    _write(
        root,
        "environment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: environment\nmeta:\n  name: prd\nspec:\n"
        "  secrets:\n    - key: vm_admin_password\n      store: constant\n      value: hunter2\n",
    )
    _write(
        root,
        "deployment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: deployment\nmeta:\n  name: app\nspec:\n"
        "  workspace: main\n  environments:\n    - prd\n",
    )
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    envs: list[dict[str, str] | None] = []

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        envs.append(env)
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(base_module, "run_command", _fake_run_command)
        monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

        diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert diagnostics.ok
    on_disk = json.loads((build_path / "infra" / "strata.auto.tfvars.json").read_text())
    resources_payload = on_disk["strata"]["resources"]
    # Secret-shaped leaf is sentineled in the file, never the real value.
    assert resources_payload["r1"]["configuration"]["admin_password"] == (
        "__strata_secret__:resources.r1.configuration.admin_password"
    )
    assert "hunter2" not in (build_path / "infra" / "strata.auto.tfvars.json").read_text()
    # The real value is only reachable via TF_VAR_strata_secrets.
    init_env = next(env for env in envs if env is not None)
    secrets_payload = json.loads(init_env["TF_VAR_strata_secrets"])
    assert secrets_payload["resources.r1.configuration.admin_password"] == "hunter2"


@pytest.mark.slow
def test_deploy_run_merges_multiple_resx_types_into_one_tf_var_resources(tmp_path: Path):
    """ADR-0035 Phase 2: `strata.resources` is one flat map keyed by
    resource name, not nested by resource type — two active resource
    types land as two entries in the same map, never under separate
    per-type keys/files."""
    root = _solution(tmp_path)
    _write(root, "infra/main.tf", "# root module\n")
    _write(
        root,
        "provider.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: provider\nmeta:\n  name: p1\nspec:\n"
        "  type: local\n  region: local\n",
    )
    _write(
        root,
        "resource.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: resource\nmeta:\n  name: r1\nspec:\n"
        "  provider_type: local\n  resource_type: server\n  category: compute\n"
        "  default_tags:\n    managed-by: strata\n",
    )
    _write(
        root,
        "resource2.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: resource\nmeta:\n  name: r2\nspec:\n"
        "  provider_type: local\n  resource_type: storage\n  category: storage\n"
        "  default_tags:\n    managed-by: strata\n",
    )
    _write(
        root,
        "workspace.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: workspace\nmeta:\n  name: main\nspec:\n"
        "  providers:\n    - p1\n"
        "  provisioners:\n    - name: tf_main\n      tool: terraform\n      source:\n        source_path: infra\n"
        "  execution:\n    - name: apply_infra\n      provisioner: tf_main\n      resources:\n        - r1\n        - r2\n"
        "  resources:\n    - name: r1\n      resource: r1\n    - name: r2\n      resource: r2\n",
    )
    _write(
        root,
        "environment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: environment\nmeta:\n  name: prd\nspec: {}\n",
    )
    _write(
        root,
        "deployment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: deployment\nmeta:\n  name: app\nspec:\n"
        "  workspace: main\n  environments:\n    - prd\n",
    )
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    envs: list[dict[str, str] | None] = []

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        envs.append(env)
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(base_module, "run_command", _fake_run_command)
        monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

        diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert diagnostics.ok, diagnostics.messages()
    on_disk = json.loads((build_path / "infra" / "strata.auto.tfvars.json").read_text())
    resources_payload = on_disk["strata"]["resources"]
    assert set(resources_payload) == {"r1", "r2"}
    assert resources_payload["r1"]["resource_type"] == "server"
    assert resources_payload["r2"]["resource_type"] == "storage"


@pytest.mark.slow
def test_deploy_run_delivers_flat_categories_as_one_env_var_per_key(tmp_path: Path):
    """ADR-0035 Phase 2/7: `flags`/`variables` (and `workspace`/`properties`/
    `custom`) are each their own nested key inside the one unified
    `strata.auto.tfvars.json` payload now — never a separate per-key
    TF_VAR_<key> env var the old FLAT_CATEGORIES mechanism used."""
    root = _solution(tmp_path)
    _write(root, "infra/main.tf", "# root module\n")
    _write(
        root,
        "provider.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: provider\nmeta:\n  name: p1\nspec:\n"
        "  type: local\n  region: local\n",
    )
    _write(
        root,
        "resource.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: resource\nmeta:\n  name: r1\nspec:\n"
        "  provider_type: local\n  resource_type: server\n  category: compute\n"
        "  default_tags:\n    managed-by: strata\n",
    )
    _write(
        root,
        "workspace.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: workspace\nmeta:\n  name: main\nspec:\n"
        "  providers:\n    - p1\n"
        "  provisioners:\n    - name: tf_main\n      tool: terraform\n      source:\n        source_path: infra\n"
        "  execution:\n    - name: apply_infra\n      provisioner: tf_main\n      resources:\n        - r1\n"
        "  resources:\n    - name: r1\n      resource: r1\n",
    )
    _write(
        root,
        "environment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: environment\nmeta:\n  name: prd\nspec:\n"
        "  features:\n    - key: NEW_UI\n      store: constant\n      value: true\n"
        "  variables:\n    - key: REGION\n      store: constant\n      value: westeurope\n",
    )
    _write(
        root,
        "deployment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: deployment\nmeta:\n  name: app\nspec:\n"
        "  workspace: main\n  environments:\n    - prd\n",
    )
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    envs: list[dict[str, str] | None] = []

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        envs.append(env)
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(base_module, "run_command", _fake_run_command)
        monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

        diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert diagnostics.ok, diagnostics.messages()
    on_disk = json.loads((build_path / "infra" / "strata.auto.tfvars.json").read_text())
    strata = on_disk["strata"]
    # The old FLAT_CATEGORIES *category-blob* env vars (one per top-level
    # category key) are gone entirely — note `tf_var_env()`'s own,
    # unrelated per-variable/per-flag TF_VAR_<KEY> delivery (unchanged by
    # ADR-0035) still exists alongside this, so only the category blobs
    # themselves are asserted absent here.
    init_env = next(env for env in envs if env is not None)
    assert "TF_VAR_flags" not in init_env
    assert "TF_VAR_variables" not in init_env
    assert "TF_VAR_workspace_name" not in init_env
    # Values land nested under their own real category instead.
    assert strata["flags"]["NEW_UI"] is True
    assert strata["variables"]["REGION"] == "westeurope"
    assert strata["workspace"]["name"] == "main"


def test_deploy_run_no_longer_collides_on_shared_flat_category_key_names(tmp_path: Path, _capture):
    """ADR-0035 Phase 7: the old FLAT_CATEGORIES mechanism delivered every
    flat category's keys into one shared env-var namespace, so a
    user-declared variable named the same as one of `workspace`'s own
    fixed keys used to collide and was rejected as a hard error. The
    unified payload nests each category under its own key instead
    (`strata.variables.workspace_name` vs. `strata.workspace.name`), so
    this scenario is no longer a collision at all — both values coexist
    at their own distinct paths."""
    root = _solution(tmp_path)
    _write(root, "infra/main.tf", "# root module\n")
    _write(
        root,
        "provider.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: provider\nmeta:\n  name: p1\nspec:\n"
        "  type: local\n  region: local\n",
    )
    _write(
        root,
        "resource.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: resource\nmeta:\n  name: r1\nspec:\n"
        "  provider_type: local\n  resource_type: server\n  category: compute\n"
        "  default_tags:\n    managed-by: strata\n",
    )
    _write(
        root,
        "workspace.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: workspace\nmeta:\n  name: main\nspec:\n"
        "  providers:\n    - p1\n"
        "  provisioners:\n    - name: tf_main\n      tool: terraform\n      source:\n        source_path: infra\n"
        "  execution:\n    - name: apply_infra\n      provisioner: tf_main\n      resources:\n        - r1\n"
        "  resources:\n    - name: r1\n      resource: r1\n",
    )
    _write(
        root,
        "environment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: environment\nmeta:\n  name: prd\nspec:\n"
        "  variables:\n    - key: workspace_name\n      store: constant\n      value: collides\n",
    )
    _write(
        root,
        "deployment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: deployment\nmeta:\n  name: app\nspec:\n"
        "  workspace: main\n  environments:\n    - prd\n",
    )
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert diagnostics.ok, diagnostics.messages()
    on_disk = json.loads((build_path / "infra" / "strata.auto.tfvars.json").read_text())
    strata = on_disk["strata"]
    assert strata["variables"]["workspace_name"] == "collides"
    assert strata["workspace"]["name"] == "main"


@pytest.mark.slow
def test_deploy_run_projects_the_deployments_provider_binding(tmp_path: Path, _capture):
    """A deployment rebinding a workspace provider slot reaches the deploy-time payload:
    keyed by the slot, holding the bound document (docs/design/provider-slots.md)."""
    root = _solution(tmp_path)
    _write(root, "infra/main.tf", "# root module\n")
    for name in ("p1", "p2"):
        _write(
            root,
            f"provider-{name}.yaml",
            f"apiVersion: strata.huybrechts.xyz/v2\nkind: provider\nmeta:\n  name: {name}\nspec:\n"
            "  type: local\n  region: local\n",
        )
    _write(
        root,
        "resource.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: resource\nmeta:\n  name: r1\nspec:\n"
        "  provider_type: local\n  resource_type: server\n  category: compute\n"
        "  default_tags:\n    managed-by: strata\n",
    )
    _write(
        root,
        "workspace.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: workspace\nmeta:\n  name: main\nspec:\n"
        "  providers:\n    - {slot: primary, provider: p1}\n"
        "  provisioners:\n    - name: tf_main\n      tool: terraform\n      source:\n        source_path: infra\n"
        "  execution:\n    - name: apply_infra\n      provisioner: tf_main\n      resources:\n        - r1\n"
        "  resources:\n    - name: r1\n      resource: r1\n",
    )
    _write(
        root,
        "environment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: environment\nmeta:\n  name: prd\nspec:\n"
        "  variables:\n    - key: unused\n      store: constant\n      value: x\n",
    )
    _write(
        root,
        "deployment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: deployment\nmeta:\n  name: app\nspec:\n"
        "  workspace: main\n  environments:\n    - prd\n"
        "  providers:\n    - {slot: primary, provider: p2}\n",
    )
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert diagnostics.ok, diagnostics.messages()
    on_disk = json.loads((build_path / "infra" / "strata.auto.tfvars.json").read_text())
    providers = on_disk["strata"]["providers"]
    assert list(providers) == ["primary"]
    assert providers["primary"]["provider"] == "p2"


def test_deploy_run_resolves_provider_configuration_tokens_via_tf_var(tmp_path: Path):
    """docs/work/gap_fit_v1.md gap #17 / value-token-resolution.md's "Decision
    (2026-09-29)": a '${var:}'/'${secret:}' token inside a Provider's
    'configuration'/'custom' used to pass 'strata validate' cleanly but
    was never projected into any Terraform artifact at all — silently
    dropped, not even delivered unresolved. Now delivered as part of the
    one unified `strata.auto.tfvars.json` payload's `providers` key
    (ADR-0035) — a secret-shaped leaf is sentineled in the file and its
    real value only reachable via TF_VAR_strata_secrets."""
    root = _solution(tmp_path)
    _write(root, "infra/main.tf", "# root module\n")
    _write(
        root,
        "provider.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: provider\nmeta:\n  name: p1\nspec:\n"
        "  type: local\n  region: local\n"
        "  configuration:\n    partner_id: '${var:partner_id}'\n"
        "  custom:\n    cost_center: '${secret:cost_center}'\n",
    )
    _write(
        root,
        "resource.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: resource\nmeta:\n  name: r1\nspec:\n"
        "  provider_type: local\n  resource_type: server\n  category: compute\n"
        "  default_tags:\n    managed-by: strata\n",
    )
    _write(
        root,
        "workspace.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: workspace\nmeta:\n  name: main\nspec:\n"
        "  providers:\n    - p1\n"
        "  provisioners:\n    - name: tf_main\n      tool: terraform\n      source:\n        source_path: infra\n"
        "  execution:\n    - name: apply_infra\n      provisioner: tf_main\n      resources:\n        - r1\n"
        "  resources:\n    - name: r1\n      resource: r1\n",
    )
    _write(
        root,
        "environment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: environment\nmeta:\n  name: prd\nspec:\n"
        "  variables:\n    - key: partner_id\n      store: constant\n      value: 'ACME123'\n"
        "  secrets:\n    - key: cost_center\n      store: constant\n      value: platform\n",
    )
    _write(
        root,
        "deployment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: deployment\nmeta:\n  name: app\nspec:\n"
        "  workspace: main\n  environments:\n    - prd\n",
    )
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    envs: list[dict[str, str] | None] = []

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        envs.append(env)
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(base_module, "run_command", _fake_run_command)
        monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

        diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert diagnostics.ok
    on_disk = json.loads((build_path / "infra" / "strata.auto.tfvars.json").read_text())
    providers_payload = on_disk["strata"]["providers"]
    assert providers_payload["p1"]["configuration"]["partner_id"] == "ACME123"
    assert providers_payload["p1"]["custom"]["cost_center"] == ("__strata_secret__:providers.p1.custom.cost_center")
    assert '"platform"' not in (build_path / "infra" / "strata.auto.tfvars.json").read_text()
    init_env = next(env for env in envs if env is not None)
    secrets_payload = json.loads(init_env["TF_VAR_strata_secrets"])
    assert secrets_payload["providers.p1.custom.cost_center"] == "platform"


def test_deploy_run_rejects_output_token_in_configuration_payloads(tmp_path: Path):
    """docs/work/gap_fit_v1.md gap #8: '${output:...}' has no ownership mechanism
    for resx_<type>/topologies/properties/custom/tenant (broadcast-only,
    unlike dns/networks/firewalls) — rejected outright, not silently
    ignored or left unresolved."""
    root = _solution(tmp_path)
    _write(root, "infra/main.tf", "# root module\n")
    _write(
        root,
        "provider.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: provider\nmeta:\n  name: p1\nspec:\n"
        "  type: local\n  region: local\n",
    )
    _write(
        root,
        "resource.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: resource\nmeta:\n  name: r1\nspec:\n"
        "  provider_type: local\n  resource_type: server\n  category: compute\n"
        "  configuration:\n    ip: '${output:apply_infra.vm_ip}'\n"
        "  default_tags:\n    managed-by: strata\n",
    )
    _write(
        root,
        "workspace.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: workspace\nmeta:\n  name: main\nspec:\n"
        "  providers:\n    - p1\n"
        "  provisioners:\n    - name: tf_main\n      tool: terraform\n      source:\n        source_path: infra\n"
        "  execution:\n    - name: apply_infra\n      provisioner: tf_main\n      resources:\n        - r1\n"
        "  resources:\n    - name: r1\n      resource: r1\n",
    )
    _write(
        root,
        "environment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: environment\nmeta:\n  name: prd\nspec: {}\n",
    )
    _write(
        root,
        "deployment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: deployment\nmeta:\n  name: app\nspec:\n"
        "  workspace: main\n  environments:\n    - prd\n",
    )
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert not diagnostics.ok
    assert "not supported outside dns/networks/firewalls" in diagnostics.messages()[0]


@pytest.mark.slow
def test_deploy_run_resolves_output_token_in_dns_via_owning_step_targets(tmp_path: Path):
    """docs/work/gap_fit_v1.md gap #12: a DNS document claimed by a step's `targets`
    resolves '${output:...}' using THAT step's own dependency-scoped
    outputs — the worked example from the design discussion (a VM's public
    IP, produced by 'provision-hearth', consumed by 'apply-dns')."""
    root = _solution(tmp_path)
    _write(root, "infra_hearth/main.tf", "# root module\n")
    _write(root, "infra_dns/main.tf", "# root module\n")
    _write(
        root,
        "provider.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: provider\nmeta:\n  name: p1\nspec:\n"
        "  type: local\n  region: local\n",
    )
    _write(
        root,
        "resource.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: resource\nmeta:\n  name: hearth\nspec:\n"
        "  provider_type: local\n  resource_type: server\n  category: compute\n"
        "  default_tags:\n    managed-by: strata\n",
    )
    _write(
        root,
        "dns.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: dns\nmeta:\n  name: public-dns\nspec:\n"
        "  zones:\n    - name: example.com\n      records:\n"
        "        - name: '@'\n          type: A\n          value: '${output:provision-hearth.public_ip}'\n"
        "      default_tags:\n        environment: prd\n",
    )
    _write(
        root,
        "workspace.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: workspace\nmeta:\n  name: main\nspec:\n"
        "  providers:\n    - p1\n"
        "  dns_zones:\n    - public-dns\n"
        "  provisioners:\n"
        "    - name: tf_hearth\n      tool: terraform\n      source:\n        source_path: infra_hearth\n"
        "    - name: tf_dns\n      tool: terraform\n      source:\n        source_path: infra_dns\n"
        "  execution:\n"
        "    - name: provision-hearth\n      provisioner: tf_hearth\n      resources:\n        - hearth\n"
        "    - name: apply-dns\n      provisioner: tf_dns\n      resources:\n        - hearth\n"
        "      dns_zones:\n        - public-dns\n"
        "      depends_on:\n        - provision-hearth\n"
        "  resources:\n    - name: hearth\n      resource: hearth\n",
    )
    _write(
        root,
        "environment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: environment\nmeta:\n  name: prd\nspec: {}\n",
    )
    _write(
        root,
        "deployment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: deployment\nmeta:\n  name: app\nspec:\n"
        "  workspace: main\n  environments:\n    - prd\n",
    )
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    envs_by_step: dict[str, list[dict[str, str] | None]] = {"provision-hearth": [], "apply-dns": []}
    current_step = {"name": None}

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        if cwd is not None and "infra_hearth" in str(cwd):
            envs_by_step["provision-hearth"].append(env)
        elif cwd is not None and "infra_dns" in str(cwd):
            envs_by_step["apply-dns"].append(env)
        if args[1] == "output":
            return CommandResult(returncode=0, stdout=json.dumps({"public_ip": {"value": "20.1.2.3"}}), stderr="")
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(base_module, "run_command", _fake_run_command)
        monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

        diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert diagnostics.ok, diagnostics.messages()
    hearth_payload = json.loads((build_path / "infra_hearth" / "strata.auto.tfvars.json").read_text())
    dns_payload = json.loads((build_path / "infra_dns" / "strata.auto.tfvars.json").read_text())
    # provision-hearth doesn't target public-dns — its own file excludes it
    # entirely (dns is claimed by apply-dns, gap #12).
    assert hearth_payload["strata"]["dns"] == {}
    # apply-dns targets public-dns — sees the real, resolved output value.
    record_value = dns_payload["strata"]["dns"]["public-dns"]["zones"]["example.com"]["records"][0]["value"]
    assert record_value == "20.1.2.3"


@pytest.mark.slow
def test_deploy_run_sentinels_an_output_token_when_the_real_output_is_sensitive(tmp_path: Path):
    """Regression test for the real gap found 2026-10-10: an
    '${output:...}' reference to a Terraform output marked
    `sensitive = true` must be treated exactly like a `${secret:}` leaf —
    sentineled in the on-disk file, real value only reachable via
    `TF_VAR_strata_secrets` — never written to disk in plain text the way
    'provision-hearth.public_ip' (not sensitive) legitimately is above."""
    root = _solution(tmp_path)
    _write(root, "infra_hearth/main.tf", "# root module\n")
    _write(root, "infra_dns/main.tf", "# root module\n")
    _write(
        root,
        "provider.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: provider\nmeta:\n  name: p1\nspec:\n"
        "  type: local\n  region: local\n",
    )
    _write(
        root,
        "resource.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: resource\nmeta:\n  name: hearth\nspec:\n"
        "  provider_type: local\n  resource_type: server\n  category: compute\n"
        "  default_tags:\n    managed-by: strata\n",
    )
    _write(
        root,
        "dns.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: dns\nmeta:\n  name: public-dns\nspec:\n"
        "  zones:\n    - name: example.com\n      records:\n"
        "        - name: '@'\n          type: A\n          value: '${output:provision-hearth.admin_password}'\n"
        "      default_tags:\n        environment: prd\n",
    )
    _write(
        root,
        "workspace.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: workspace\nmeta:\n  name: main\nspec:\n"
        "  providers:\n    - p1\n"
        "  dns_zones:\n    - public-dns\n"
        "  provisioners:\n"
        "    - name: tf_hearth\n      tool: terraform\n      source:\n        source_path: infra_hearth\n"
        "    - name: tf_dns\n      tool: terraform\n      source:\n        source_path: infra_dns\n"
        "  execution:\n"
        "    - name: provision-hearth\n      provisioner: tf_hearth\n      resources:\n        - hearth\n"
        "    - name: apply-dns\n      provisioner: tf_dns\n      resources:\n        - hearth\n"
        "      dns_zones:\n        - public-dns\n"
        "      depends_on:\n        - provision-hearth\n"
        "  resources:\n    - name: hearth\n      resource: hearth\n",
    )
    _write(
        root,
        "environment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: environment\nmeta:\n  name: prd\nspec: {}\n",
    )
    _write(
        root,
        "deployment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: deployment\nmeta:\n  name: app\nspec:\n"
        "  workspace: main\n  environments:\n    - prd\n",
    )
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    envs_by_step: dict[str, list[dict[str, str] | None]] = {"apply-dns": []}

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        if cwd is not None and "infra_dns" in str(cwd):
            envs_by_step["apply-dns"].append(env)
        if args[1] == "output":
            return CommandResult(
                returncode=0,
                stdout=json.dumps({"admin_password": {"value": "hunter2", "sensitive": True}}),
                stderr="",
            )
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(base_module, "run_command", _fake_run_command)
        monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

        diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert diagnostics.ok, diagnostics.messages()
    dns_file = build_path / "infra_dns" / "strata.auto.tfvars.json"
    dns_payload = json.loads(dns_file.read_text())
    record_value = dns_payload["strata"]["dns"]["public-dns"]["zones"]["example.com"]["records"][0]["value"]
    assert record_value == "__strata_secret__:dns.public-dns.zones.example\\.com.records.0.value"
    assert "hunter2" not in dns_file.read_text()
    apply_dns_env = next(e for e in envs_by_step["apply-dns"] if e is not None)
    secrets_payload = json.loads(apply_dns_env["TF_VAR_strata_secrets"])
    assert secrets_payload["dns.public-dns.zones.example\\.com.records.0.value"] == "hunter2"


def test_deploy_run_rejects_unclaimed_output_token_in_dns(tmp_path: Path):
    """docs/work/gap_fit_v1.md gap #12: a DNS document using '${output:...}' with no
    step naming it in `targets` is a clear, single diagnostic error — not a
    per-step crash or silently inconsistent resolution."""
    root = _solution(tmp_path)
    _write(root, "infra/main.tf", "# root module\n")
    _write(
        root,
        "provider.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: provider\nmeta:\n  name: p1\nspec:\n"
        "  type: local\n  region: local\n",
    )
    _write(
        root,
        "resource.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: resource\nmeta:\n  name: r1\nspec:\n"
        "  provider_type: local\n  resource_type: server\n  category: compute\n"
        "  default_tags:\n    managed-by: strata\n",
    )
    _write(
        root,
        "dns.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: dns\nmeta:\n  name: public-dns\nspec:\n"
        "  zones:\n    - name: example.com\n      records:\n"
        "        - name: '@'\n          type: A\n          value: '${output:provision-hearth.public_ip}'\n"
        "      default_tags:\n        environment: prd\n",
    )
    _write(
        root,
        "workspace.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: workspace\nmeta:\n  name: main\nspec:\n"
        "  providers:\n    - p1\n"
        "  dns_zones:\n    - public-dns\n"
        "  provisioners:\n    - name: tf_main\n      tool: terraform\n      source:\n        source_path: infra\n"
        "  execution:\n    - name: apply_infra\n      provisioner: tf_main\n      resources:\n        - r1\n"
        "  resources:\n    - name: r1\n      resource: r1\n",
    )
    _write(
        root,
        "environment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: environment\nmeta:\n  name: prd\nspec: {}\n",
    )
    _write(
        root,
        "deployment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: deployment\nmeta:\n  name: app\nspec:\n"
        "  workspace: main\n  environments:\n    - prd\n",
    )
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert not diagnostics.ok
    message = diagnostics.messages()[0]
    assert "public-dns" in message
    assert "output" in message
    assert "claims this document" in message


def _output_chained_solution(tmp_path: Path) -> Path:
    """Two Terraform steps, two provisioners: `apply_infra` (no backend
    tokens) and `apply_apps` (depends_on apply_infra, backend.configuration
    references `${output:apply_infra.vm_ip}`) — the fixture for cross-step
    output context tests."""
    root = _solution(tmp_path)
    _write(root, "infra_a/main.tf", "# root module\n")
    _write(root, "infra_b/main.tf", "# root module\n")
    _write(
        root,
        "provider.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: provider\nmeta:\n  name: p1\nspec:\n"
        "  type: local\n  region: local\n",
    )
    _write(
        root,
        "resource.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: resource\nmeta:\n  name: r1\nspec:\n"
        "  provider_type: local\n  resource_type: server\n  category: compute\n"
        "  default_tags:\n    managed-by: strata\n",
    )
    _write(
        root,
        "workspace.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: workspace\nmeta:\n  name: main\nspec:\n"
        "  providers:\n    - p1\n"
        "  provisioners:\n"
        "    - name: tf_infra\n      tool: terraform\n      source:\n        source_path: infra_a\n"
        "    - name: tf_apps\n      tool: terraform\n      source:\n        source_path: infra_b\n"
        "      backend:\n        type: local\n        configuration:\n"
        "          host: ${output:apply_infra.vm_ip}\n"
        "  execution:\n"
        "    - name: apply_infra\n      provisioner: tf_infra\n      resources:\n        - r1\n"
        "    - name: apply_apps\n      provisioner: tf_apps\n      resources:\n        - r1\n"
        "      depends_on:\n        - apply_infra\n"
        "  resources:\n    - name: r1\n      resource: r1\n",
    )
    _write(
        root,
        "environment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: environment\nmeta:\n  name: prd\nspec: {}\n",
    )
    _write(
        root,
        "deployment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: deployment\nmeta:\n  name: app\nspec:\n"
        "  workspace: main\n  environments:\n    - prd\n",
    )
    return root


def test_deploy_run_resolves_output_token_from_upstream_step(tmp_path: Path, monkeypatch):
    root = _output_chained_solution(tmp_path)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    calls: list[tuple[list[str], Path | None]] = []

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        calls.append((list(args), cwd))
        if args[1] == "output":
            if cwd is not None and cwd.name == "infra_a":
                payload = json.dumps({"vm_ip": {"value": "10.0.0.5", "type": "string", "sensitive": False}})
                return CommandResult(returncode=0, stdout=payload, stderr="")
            return CommandResult(returncode=0, stdout="{}", stderr="")
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module, "run_command", _fake_run_command)
    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

    diagnostics = deploy_run(_context(root), "app", build_path)

    assert diagnostics.ok, diagnostics.messages()
    apps_init_call = next(
        call for call, cwd in calls if cwd is not None and cwd.name == "infra_b" and call[1] == "init"
    )
    assert "-backend-config" in apps_init_call
    assert "host=10.0.0.5" in apps_init_call


def test_deploy_run_reports_a_diagnostic_when_a_backend_configuration_token_is_unresolved(tmp_path: Path, monkeypatch):
    """A referenced key genuinely missing from `tokens` (here: an upstream
    step's Terraform output never produced it) must not escape as a bare
    `ValueError`. Caught earlier now than the 2026-10-12 fix that first
    closed this crash (docs/design/output-declarations.md Phase 2, 2026-10-14):
    the output pre-flight check reports a clean, specific diagnostic before
    `resolve_value_tokens_in_mapping()` is even called — the backend.
    configuration call site's own `except ValueError` remains as
    defense-in-depth for any other value-token kind, unreachable for this
    exact `${output:...}` scenario now."""
    root = _output_chained_solution(tmp_path)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        if args[1] == "output":
            # `apply_infra`'s real Terraform output never declared `vm_ip` —
            # `apply_apps`'s backend.configuration still references it.
            return CommandResult(returncode=0, stdout="{}", stderr="")
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module, "run_command", _fake_run_command)
    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

    diagnostics = deploy_run(_context(root), "app", build_path)

    assert not diagnostics.ok
    message = diagnostics.messages()[0]
    assert "'${output:apply_infra.vm_ip}'" in message
    assert "references step 'apply_infra'" in message
    assert "was not produced by it" in message


@pytest.mark.slow
def test_deploy_run_output_preflight_reports_every_missing_key_in_one_pass(tmp_path: Path, monkeypatch):
    """docs/design/output-declarations.md Phase 2 — the concrete proof this
    phase adds real value over the already-shipped (2026-10-12)
    first-error-only exception catch: a step referencing TWO distinct
    missing '${output:...}' keys, one via backend.configuration and one via
    a claimed DNS document (part of `step_payload`), must report BOTH in a
    single `deploy run`, not just whichever call site happens to raise
    first."""
    root = _solution(tmp_path)
    _write(root, "infra_a/main.tf", "# root module\n")
    _write(root, "infra_b/main.tf", "# root module\n")
    _write(
        root,
        "provider.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: provider\nmeta:\n  name: p1\nspec:\n"
        "  type: local\n  region: local\n",
    )
    _write(
        root,
        "resource.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: resource\nmeta:\n  name: r1\nspec:\n"
        "  provider_type: local\n  resource_type: server\n  category: compute\n"
        "  default_tags:\n    managed-by: strata\n",
    )
    _write(
        root,
        "dns.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: dns\nmeta:\n  name: public-dns\nspec:\n"
        "  zones:\n    - name: example.com\n      records:\n"
        "        - name: '@'\n          type: A\n          value: '${output:apply_infra.public_ip}'\n"
        "      default_tags:\n        environment: prd\n",
    )
    _write(
        root,
        "workspace.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: workspace\nmeta:\n  name: main\nspec:\n"
        "  providers:\n    - p1\n"
        "  dns_zones:\n    - public-dns\n"
        "  provisioners:\n"
        "    - name: tf_infra\n      tool: terraform\n      source:\n        source_path: infra_a\n"
        "    - name: tf_apps\n      tool: terraform\n      source:\n        source_path: infra_b\n"
        "      backend:\n        type: local\n        configuration:\n"
        "          host: ${output:apply_infra.vm_ip}\n"
        "  execution:\n"
        "    - name: apply_infra\n      provisioner: tf_infra\n      resources:\n        - r1\n"
        "    - name: apply_apps\n      provisioner: tf_apps\n      resources:\n        - r1\n"
        "      dns_zones:\n        - public-dns\n"
        "      depends_on:\n        - apply_infra\n"
        "  resources:\n    - name: r1\n      resource: r1\n",
    )
    _write(
        root,
        "environment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: environment\nmeta:\n  name: prd\nspec: {}\n",
    )
    _write(
        root,
        "deployment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: deployment\nmeta:\n  name: app\nspec:\n"
        "  workspace: main\n  environments:\n    - prd\n",
    )
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        if args[1] == "output":
            # apply_infra's real Terraform output never declares either
            # 'vm_ip' or 'public_ip' — both of apply_apps's references stay
            # unresolved.
            return CommandResult(returncode=0, stdout="{}", stderr="")
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module, "run_command", _fake_run_command)
    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

    diagnostics = deploy_run(_context(root), "app", build_path)

    assert not diagnostics.ok
    messages = " ".join(diagnostics.messages())
    assert "'${output:apply_infra.vm_ip}'" in messages
    assert "'${output:apply_infra.public_ip}'" in messages


@pytest.mark.slow
def test_deploy_run_output_preflight_runs_under_dry_run_too(tmp_path: Path, monkeypatch):
    """The output pre-flight check is unconditional, placed before any
    `dry_run` branching — a missing key must be reported, and the
    referencing step's own `terraform` commands must never run, under
    `--dry-run` exactly as under a real run (not merely skipped past)."""
    root = _output_chained_solution(tmp_path)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    calls: list[tuple[list[str], Path | None]] = []

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        calls.append((list(args), cwd))
        if args[1] == "output":
            # apply_infra's real Terraform output never declares 'vm_ip' —
            # apply_apps's backend.configuration still references it.
            return CommandResult(returncode=0, stdout="{}", stderr="")
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module, "run_command", _fake_run_command)
    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

    diagnostics = deploy_run(_context(root), "app", build_path, dry_run=True)

    assert not diagnostics.ok
    assert "'${output:apply_infra.vm_ip}'" in diagnostics.messages()[0]
    # apply_apps's own tool is never invoked at all — not even a dry-run
    # init/validate/plan — the check runs before any of that.
    assert not any(cwd is not None and cwd.name == "infra_b" for _, cwd in calls)


def test_deploy_run_reports_a_diagnostic_when_a_strata_payload_token_is_unresolved(tmp_path: Path, monkeypatch):
    """Same bug, different call site: a resource's `custom` field (part of
    the unified `strata.auto.tfvars.json` payload, ADR-0035) referencing an
    undeclared `${var:...}` key must not escape `rewrite_strata_payload()`'s
    bare `ValueError` either — distinct from the backend.configuration call
    site above, no `provisioner.backend` at all here. `${output:...}` can't
    be used for this repro (rejected earlier, outside dns/networks/
    firewalls, by its own dedicated pre-flight check)."""
    root = _solution(tmp_path)
    _write(root, "infra/main.tf", "# root module\n")
    _write(
        root,
        "provider.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: provider\nmeta:\n  name: p1\nspec:\n"
        "  type: local\n  region: local\n",
    )
    _write(
        root,
        "resource.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: resource\nmeta:\n  name: r1\nspec:\n"
        "  provider_type: local\n  resource_type: server\n  category: compute\n"
        "  default_tags:\n    managed-by: strata\n"
        "  custom:\n    vm_ip: '${var:undeclared_var}'\n",
    )
    _write(
        root,
        "workspace.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: workspace\nmeta:\n  name: main\nspec:\n"
        "  providers:\n    - p1\n"
        "  provisioners:\n    - name: tf_main\n      tool: terraform\n      source:\n        source_path: infra\n"
        "  execution:\n    - name: apply_infra\n      provisioner: tf_main\n      resources:\n        - r1\n"
        "  resources:\n    - name: r1\n      resource: r1\n",
    )
    _write(
        root,
        "environment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: environment\nmeta:\n  name: prd\nspec: {}\n",
    )
    _write(
        root,
        "deployment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: deployment\nmeta:\n  name: app\nspec:\n"
        "  workspace: main\n  environments:\n    - prd\n",
    )
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    import strata.integrations.base as base_module

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        return CommandResult(returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(base_module, "run_command", _fake_run_command)
    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert not diagnostics.ok
    assert "did not resolve to a value" in diagnostics.messages()[0]


def test_deploy_run_rejects_output_token_from_non_dependency(tmp_path: Path, monkeypatch):
    """Previously asserted the bare `ValueError` this very bug fix removes
    (`resolve_value_tokens_in_mapping()`'s "key not in values" is now
    caught and reported as a clean diagnostic, same as every other
    unresolved-token case) — updated to assert the fixed behavior instead
    of the crash."""
    root = _solution(tmp_path)
    _write(root, "infra/main.tf", "# root module\n")
    _write(
        root,
        "provider.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: provider\nmeta:\n  name: p1\nspec:\n"
        "  type: local\n  region: local\n",
    )
    _write(
        root,
        "resource.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: resource\nmeta:\n  name: r1\nspec:\n"
        "  provider_type: local\n  resource_type: server\n  category: compute\n"
        "  default_tags:\n    managed-by: strata\n",
    )
    _write(
        root,
        "workspace.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: workspace\nmeta:\n  name: main\nspec:\n"
        "  providers:\n    - p1\n"
        "  provisioners:\n"
        "    - name: tf_infra\n      tool: terraform\n      source:\n        source_path: infra\n"
        "    - name: tf_apps\n      tool: terraform\n      source:\n        source_path: infra\n"
        "      backend:\n        type: local\n        configuration:\n"
        "          host: ${output:apply_infra.vm_ip}\n"
        "  execution:\n"
        "    - name: apply_infra\n      provisioner: tf_infra\n      resources:\n        - r1\n"
        "    - name: apply_apps\n      provisioner: tf_apps\n      resources:\n        - r2\n"
        "  resources:\n    - name: r1\n      resource: r1\n    - name: r2\n      resource: r1\n",
    )
    _write(
        root,
        "environment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: environment\nmeta:\n  name: prd\nspec: {}\n",
    )
    _write(
        root,
        "deployment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: deployment\nmeta:\n  name: app\nspec:\n"
        "  workspace: main\n  environments:\n    - prd\n",
    )
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        if args[1] == "output":
            return CommandResult(returncode=0, stdout="{}", stderr="")
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module, "run_command", _fake_run_command)
    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

    diagnostics = deploy_run(_context(root), "app", build_path)

    assert not diagnostics.ok
    assert "output:apply_infra.vm_ip" in diagnostics.messages()[0]


def test_collect_step_outputs_parses_terraform_json():
    from strata.controllers.deploy_controller import collect_step_outputs
    from strata.integrations.terraform import TerraformIntegration

    class _FakeResult:
        is_successful = True
        stdout = json.dumps(
            {
                "vm_ip": {"value": "10.0.0.5", "type": "string", "sensitive": False},
                "vm_count": {"value": 3, "type": "number", "sensitive": False},
            }
        )

    integration = TerraformIntegration()
    original_output = integration.output
    try:
        integration.output = lambda *a, **kw: _FakeResult()  # type: ignore[method-assign]
        values, sensitive_keys = collect_step_outputs(integration, Path("/work"), {})
    finally:
        integration.output = original_output  # type: ignore[method-assign]

    assert values == {"vm_ip": "10.0.0.5", "vm_count": "3"}
    assert sensitive_keys == set()


def test_collect_step_outputs_marks_sensitive_outputs_separately():
    """Regression test for the real gap found 2026-10-10: an
    `${output:step.key}` reference to a Terraform output marked
    `sensitive = true` must be resolvable as secret-shaped by the caller —
    `collect_step_outputs()` is the one place that sees the real
    `-json` `sensitive` flag at all, so it must surface it, not just the
    value."""
    from strata.controllers.deploy_controller import collect_step_outputs
    from strata.integrations.terraform import TerraformIntegration

    class _FakeResult:
        is_successful = True
        stdout = json.dumps(
            {
                "db_password": {"value": "hunter2", "type": "string", "sensitive": True},
                "vm_ip": {"value": "10.0.0.5", "type": "string", "sensitive": False},
            }
        )

    integration = TerraformIntegration()
    integration.output = lambda *a, **kw: _FakeResult()  # type: ignore[method-assign]

    values, sensitive_keys = collect_step_outputs(integration, Path("/work"), {})

    assert values == {"db_password": "hunter2", "vm_ip": "10.0.0.5"}
    assert sensitive_keys == {"db_password"}


def test_collect_step_outputs_empty_for_integration_without_output():
    from strata.controllers.deploy_controller import collect_step_outputs
    from strata.integrations.compose import ComposeIntegration

    assert collect_step_outputs(ComposeIntegration(), Path("/work"), {}) == ({}, set())


def test_collect_step_outputs_empty_on_failed_output_call():
    from strata.controllers.deploy_controller import collect_step_outputs
    from strata.integrations.terraform import TerraformIntegration

    class _FakeResult:
        is_successful = False
        stdout = ""
        stderr = ""

    integration = TerraformIntegration()
    integration.output = lambda *a, **kw: _FakeResult()  # type: ignore[method-assign]

    assert collect_step_outputs(integration, Path("/work"), {}) == ({}, set())


@pytest.mark.parametrize(("stderr", "expected"), [("no state found\n", ["no state found"]), ("  \n", [])])
def test_collect_step_outputs_says_why_a_failed_output_call_lost_the_outputs(stderr, expected):
    from strata.controllers.deploy_controller import collect_step_outputs
    from strata.integrations.terraform import TerraformIntegration

    class _FakeResult:
        is_successful = False
        stdout = ""

    _FakeResult.stderr = stderr  # type: ignore[attr-defined]
    integration = TerraformIntegration()
    integration.output = lambda *a, **kw: _FakeResult()  # type: ignore[method-assign]
    warnings: list[str] = []

    assert collect_step_outputs(integration, Path("/work"), {}, on_warning=warnings.append) == ({}, set())
    assert warnings == expected


def test_collect_step_outputs_does_not_warn_when_the_output_call_worked():
    from strata.controllers.deploy_controller import collect_step_outputs
    from strata.integrations.terraform import TerraformIntegration

    class _FakeResult:
        is_successful = True
        stdout = json.dumps({"vm_ip": {"value": "10.0.0.5", "sensitive": False}})
        stderr = "terraform noise on stderr"

    integration = TerraformIntegration()
    integration.output = lambda *a, **kw: _FakeResult()  # type: ignore[method-assign]
    warnings: list[str] = []

    values, _ = collect_step_outputs(integration, Path("/work"), {}, on_warning=warnings.append)

    assert values == {"vm_ip": "10.0.0.5"}
    assert warnings == []


# ---------------------------------------------------------------------------
# collect_step_outputs() auth/resolved_values (docs/design/gitops-integration.md
# Implementation Plan Phase 5) — must stay a no-op call shape for every tool
# except an actual GitOps step, found on review: TerraformIntegration.output()
# has no `**kwargs: Any` of its own, so unconditionally passing these two
# kwargs would break every real Terraform deploy's output collection.
# ---------------------------------------------------------------------------


def test_collect_step_outputs_without_auth_calls_output_with_no_extra_kwargs():
    from strata.controllers.deploy_controller import collect_step_outputs
    from strata.integrations.terraform import TerraformIntegration

    captured: dict[str, object] = {}

    class _FakeResult:
        is_successful = True
        stdout = "{}"

    def _fake_output(path, **kwargs):
        captured.update(kwargs)
        return _FakeResult()

    integration = TerraformIntegration()
    integration.output = _fake_output  # type: ignore[method-assign]

    collect_step_outputs(integration, Path("/work"), {})

    assert "auth" not in captured
    assert "resolved_values" not in captured


def test_collect_step_outputs_with_auth_forwards_both_kwargs():
    from strata.controllers.deploy_controller import collect_step_outputs
    from strata.integrations.gitops import ArgoCDIntegration
    from strata.models.auth_models import AuthenticationModel, CLIAuthenticationModel

    captured: dict[str, object] = {}

    class _FakeResult:
        is_successful = True
        stdout = "{}"

    def _fake_output(path, **kwargs):
        captured.update(kwargs)
        return _FakeResult()

    integration = ArgoCDIntegration()
    integration.output = _fake_output  # type: ignore[method-assign]
    auth = AuthenticationModel(method="cli", cli=CLIAuthenticationModel())

    collect_step_outputs(integration, Path("/work"), {}, auth=auth, resolved_values={"k": "v"})

    assert captured["auth"] is auth
    assert captured["resolved_values"] == {"k": "v"}


def test_collect_step_outputs_resolved_values_alone_still_forwards_both():
    """Only one of the two being set is enough to trigger forwarding —
    matches `collect_step_outputs()`'s own `if auth is not None or
    resolved_values is not None` condition."""
    from strata.controllers.deploy_controller import collect_step_outputs
    from strata.integrations.gitops import ArgoCDIntegration

    captured: dict[str, object] = {}

    class _FakeResult:
        is_successful = True
        stdout = "{}"

    def _fake_output(path, **kwargs):
        captured.update(kwargs)
        return _FakeResult()

    integration = ArgoCDIntegration()
    integration.output = _fake_output  # type: ignore[method-assign]

    collect_step_outputs(integration, Path("/work"), {}, resolved_values={"k": "v"})

    assert captured["auth"] is None
    assert captured["resolved_values"] == {"k": "v"}


def test_collect_step_outputs_real_terraform_output_tolerates_auth_kwargs():
    """Regression test for the exact bug found on review: real
    `TerraformIntegration.output()` must not raise `TypeError` when `auth`/
    `resolved_values` are passed (its own new `**kwargs: Any` absorbs them)
    — this would have silently degraded to `{}` before that fix."""
    from strata.controllers.deploy_controller import collect_step_outputs
    from strata.integrations.terraform import TerraformIntegration
    from strata.models.auth_models import AuthenticationModel, CLIAuthenticationModel

    class _FakeResult:
        is_successful = True
        stdout = json.dumps({"vm_ip": {"value": "10.0.0.5"}})

    integration = TerraformIntegration()
    integration.output = lambda *a, **kw: _FakeResult()  # type: ignore[method-assign]
    auth = AuthenticationModel(method="cli", cli=CLIAuthenticationModel())

    result = collect_step_outputs(integration, Path("/work"), {}, auth=auth, resolved_values={"k": "v"})

    assert result == ({"vm_ip": "10.0.0.5"}, set())


def test_upstream_step_names_is_transitive():
    from strata.controllers.deploy_controller import _upstream_step_names
    from strata.models.provisioning_model import ProvisioningStepModel

    steps = [
        ProvisioningStepModel(name="a", provisioner="p", resources=["r1"]),
        ProvisioningStepModel(name="b", provisioner="p", resources=["r1"], depends_on=["a"]),
        ProvisioningStepModel(name="c", provisioner="p", resources=["r1"], depends_on=["b"]),
    ]

    assert _upstream_step_names("c", steps) == {"a", "b"}
    assert _upstream_step_names("a", steps) == set()


# ---------------------------------------------------------------------------
# _merge_durable_outputs() — docs/archive/cross-run-step-output-delivery.md's
# Implementation Plan step 4. Direct unit tests against a stub
# DeploymentOutputStore (same "test the private helper directly" convention
# as _upstream_step_names above) — asymmetric by design: not-found is
# forgiving, stale/unreachable stop the pipeline immediately.
# ---------------------------------------------------------------------------


class _StubOutputStore:
    """Duck-types `DeploymentOutputStore.read()` only — `_merge_durable_outputs()`
    never calls anything else on it."""

    def __init__(self, read_results: dict) -> None:
        self._read_results = read_results
        self.read_calls: list[str] = []

    def read(self, step: str) -> dict[str, str]:
        self.read_calls.append(step)
        result = self._read_results[step]
        if isinstance(result, Exception):
            raise result
        return result


def test_merge_durable_outputs_returns_true_and_does_nothing_when_output_store_is_none():
    from strata.controllers.deploy_controller import _merge_durable_outputs
    from strata.utils.diagnostics import Diagnostics

    visible_outputs: dict[str, str] = {}
    diagnostics = Diagnostics()

    result = _merge_durable_outputs(
        None, {"apply_infra"}, {}, visible_outputs, step_name="apply_apps", diagnostics=diagnostics
    )

    assert result is True
    assert visible_outputs == {}
    assert diagnostics.ok


def test_merge_durable_outputs_only_consults_steps_not_already_in_memory():
    from strata.controllers.deploy_controller import _merge_durable_outputs
    from strata.utils.diagnostics import Diagnostics

    store = _StubOutputStore({})
    step_outputs = {"apply_infra": {"vm_ip": "10.0.0.5"}}

    result = _merge_durable_outputs(
        store, {"apply_infra"}, step_outputs, {}, step_name="apply_apps", diagnostics=Diagnostics()
    )

    assert result is True
    assert store.read_calls == []


def test_merge_durable_outputs_skips_silently_when_never_recorded_anywhere():
    from strata.controllers.deploy_controller import OutputRecordNotFoundError, _merge_durable_outputs
    from strata.utils.diagnostics import Diagnostics

    store = _StubOutputStore({"apply_infra": OutputRecordNotFoundError("no record")})
    visible_outputs: dict[str, str] = {}
    diagnostics = Diagnostics()

    result = _merge_durable_outputs(
        store, {"apply_infra"}, {}, visible_outputs, step_name="apply_apps", diagnostics=diagnostics
    )

    assert result is True
    assert visible_outputs == {}
    assert diagnostics.ok


def test_merge_durable_outputs_merges_values_on_success():
    from strata.controllers.deploy_controller import _merge_durable_outputs
    from strata.utils.diagnostics import Diagnostics

    store = _StubOutputStore({"apply_infra": {"vm_ip": "10.0.0.5"}})
    visible_outputs: dict[str, str] = {}

    result = _merge_durable_outputs(
        store, {"apply_infra"}, {}, visible_outputs, step_name="apply_apps", diagnostics=Diagnostics()
    )

    assert result is True
    assert visible_outputs == {"apply_infra.vm_ip": "10.0.0.5"}


def test_merge_durable_outputs_fails_loudly_on_a_stale_record():
    from strata.controllers.deploy_controller import OutputRecordStaleError, _merge_durable_outputs
    from strata.utils.diagnostics import Diagnostics

    store = _StubOutputStore({"apply_infra": OutputRecordStaleError("too old")})
    diagnostics = Diagnostics()

    result = _merge_durable_outputs(store, {"apply_infra"}, {}, {}, step_name="apply_apps", diagnostics=diagnostics)

    assert result is False
    assert not diagnostics.ok
    assert any("apply_apps" in m and "apply_infra" in m for m in diagnostics.messages())


def test_merge_durable_outputs_fails_loudly_when_the_backend_is_unreachable():
    from strata.controllers.deploy_controller import _merge_durable_outputs
    from strata.integrations.errors import IntegrationError
    from strata.utils.diagnostics import Diagnostics

    store = _StubOutputStore({"apply_infra": IntegrationError("unreachable")})
    diagnostics = Diagnostics()

    result = _merge_durable_outputs(store, {"apply_infra"}, {}, {}, step_name="apply_apps", diagnostics=diagnostics)

    assert result is False
    assert not diagnostics.ok


# ---------------------------------------------------------------------------
# deploy_run() wired end to end to a configured output_store (docs/archive/
# cross-run-step-output-delivery.md's Implementation Plan step 4) — a fake
# KeyValueStoreIntegration registered as a real entry-point plugin (same
# pattern test_integrations_registry.py's own tests use), so no real SDK is
# needed.
# ---------------------------------------------------------------------------


def _register_fake_output_store_backend(monkeypatch):
    """Registers `fake-output-store` as a real, resolvable integration type
    for the duration of one test — returns the class so a test can inspect
    its shared, class-level backing store afterward."""
    from dataclasses import dataclass, field
    from typing import Any

    from strata.integrations import registry as registry_module
    from strata.integrations.capabilities import NEW_KEY_VERSION, KeyValueStoreIntegration
    from strata.integrations.errors import KeyValueConflictError
    from strata.integrations.resolved_context import KeyValueEntry

    class _FakeOutputStoreBackend(KeyValueStoreIntegration):
        TYPE = "fake-output-store"
        CAPABILITIES = frozenset({"key_value"})
        TRANSPORTS = frozenset({"sdk"})

        # Class-level, not instance-level: registry.get() never caches
        # (ADR-0021 D3), so real cross-invocation persistence in this test
        # needs the data to survive across separate fresh instances.
        shared_data: dict[str, tuple[bytes, str]] = {}
        version_counter = 0

        def get(self, key: str) -> KeyValueEntry | None:
            if key not in type(self).shared_data:
                return None
            value, version = type(self).shared_data[key]
            return KeyValueEntry(value=value, version=version)

        def put(self, key: str, value: bytes, *, if_version: str | None = None) -> str:
            existing = type(self).shared_data.get(key)
            if if_version == NEW_KEY_VERSION and existing is not None:
                raise KeyValueConflictError("already exists")
            if if_version is not None and if_version != NEW_KEY_VERSION:
                current = existing[1] if existing is not None else None
                if current != if_version:
                    raise KeyValueConflictError("modified concurrently")
            type(self).version_counter += 1
            new_version = str(type(self).version_counter)
            type(self).shared_data[key] = (value, new_version)
            return new_version

    _FakeOutputStoreBackend.shared_data = {}
    _FakeOutputStoreBackend.version_counter = 0

    @dataclass
    class _FakeEntryPoint:
        name: str
        value: str
        _target: Any = field(default=_FakeOutputStoreBackend)

        def load(self) -> Any:
            return self._target

    monkeypatch.setattr(
        registry_module,
        "entry_points",
        lambda group: [_FakeEntryPoint(name="fake-output-store", value="does.not.matter:Ignored")],
    )
    return _FakeOutputStoreBackend


@pytest.mark.slow
def test_deploy_run_records_step_output_to_the_configured_output_store(tmp_path: Path, monkeypatch):
    backend_cls = _register_fake_output_store_backend(monkeypatch)
    root = _output_chained_solution(tmp_path)
    path = root / "workspace.yaml"
    path.write_text(
        path.read_text(encoding="utf-8").replace(
            "spec:\n  providers:", "spec:\n  output_store: fake-output-store\n  providers:"
        ),
        encoding="utf-8",
    )
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        if args[1] == "output":
            if cwd is not None and cwd.name == "infra_a":
                payload = json.dumps({"vm_ip": {"value": "10.0.0.5", "type": "string", "sensitive": False}})
                return CommandResult(returncode=0, stdout=payload, stderr="")
            return CommandResult(returncode=0, stdout="{}", stderr="")
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module, "run_command", _fake_run_command)
    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

    diagnostics = deploy_run(_context(root), "app", build_path)

    assert diagnostics.ok, diagnostics.messages()
    record_bytes, _version = backend_cls.shared_data["strata/step-outputs/app/apply_infra"]
    record = json.loads(record_bytes)
    assert record["values"] == {"vm_ip": "10.0.0.5"}


@pytest.mark.parametrize(
    ("value_length", "expected"),
    [
        (8_500, "close to the 10000 bytes"),  # above 8 KB: recorded, with a warning
        (10_500, "could not durably record output"),  # above the limit: not recorded, still a warning
    ],
)
@pytest.mark.slow
def test_deploy_run_warns_about_an_output_record_near_or_over_the_backends_limit(
    tmp_path: Path, monkeypatch, value_length: int, expected: str
):
    """ADR-0057: the size check reaches the run's diagnostics, and never fails a step that already deployed."""
    backend_cls = _register_fake_output_store_backend(monkeypatch)
    monkeypatch.setattr(backend_cls, "MAX_VALUE_BYTES", 10_000, raising=False)
    root = _output_chained_solution(tmp_path)
    path = root / "workspace.yaml"
    path.write_text(
        path.read_text(encoding="utf-8").replace(
            "spec:\n  providers:", "spec:\n  output_store: fake-output-store\n  providers:"
        ),
        encoding="utf-8",
    )
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        if args[1] == "output":
            if cwd is not None and cwd.name == "infra_a":
                payload = json.dumps({"vm_ip": {"value": "x" * value_length, "type": "string", "sensitive": False}})
                return CommandResult(returncode=0, stdout=payload, stderr="")
            return CommandResult(returncode=0, stdout="{}", stderr="")
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module, "run_command", _fake_run_command)
    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

    diagnostics = deploy_run(_context(root), "app", build_path)

    assert diagnostics.ok, diagnostics.messages()
    assert any(expected in warning.message for warning in diagnostics.warnings), diagnostics.messages()


@pytest.mark.slow
def test_deploy_run_resolves_output_token_from_a_durable_record_not_produced_this_invocation(
    tmp_path: Path, monkeypatch
):
    """apply_infra is filtered OUT via --stage (simulating 'ran in a
    different, earlier invocation') — its output only exists because it
    was already durably recorded, never because this run produced it."""
    import json as json_module

    backend_cls = _register_fake_output_store_backend(monkeypatch)
    root = _output_chained_solution(tmp_path)
    path = root / "workspace.yaml"
    path.write_text(
        path.read_text(encoding="utf-8").replace(
            "spec:\n  providers:", "spec:\n  output_store: fake-output-store\n  providers:"
        ),
        encoding="utf-8",
    )
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    backend_cls.shared_data["strata/deployment-outputs/app"] = (
        json_module.dumps(
            {"apply_infra": {"collected_at": "2026-10-12T00:00:00+00:00", "values": {"vm_ip": "10.0.0.5"}}}
        ).encode("utf-8"),
        "1",
    )

    calls: list[tuple[list[str], Path | None]] = []

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        calls.append((list(args), cwd))
        if args[1] == "output":
            return CommandResult(returncode=0, stdout="{}", stderr="")
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module, "run_command", _fake_run_command)
    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

    diagnostics = deploy_run(_context(root), "app", build_path, stages=("apply_apps",))

    assert diagnostics.ok, diagnostics.messages()
    apps_init_call = next(
        call for call, cwd in calls if cwd is not None and cwd.name == "infra_b" and call[1] == "init"
    )
    assert "host=10.0.0.5" in apps_init_call


@pytest.mark.slow
def test_deploy_run_fails_when_durable_record_is_older_than_the_workspace_max_age(tmp_path: Path, monkeypatch):
    """`WorkspaceSpecModel.output_store_max_age` is the default trust window
    \u2014 a record older than it is a hard pre-flight failure, before
    apply_apps' own tool ever runs."""
    import json as json_module

    backend_cls = _register_fake_output_store_backend(monkeypatch)
    root = _output_chained_solution(tmp_path)
    path = root / "workspace.yaml"
    path.write_text(
        path.read_text(encoding="utf-8").replace(
            "spec:\n  providers:",
            "spec:\n  output_store: fake-output-store\n  output_store_max_age: 60\n  providers:",
        ),
        encoding="utf-8",
    )
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    backend_cls.shared_data["strata/deployment-outputs/app"] = (
        json_module.dumps(
            {"apply_infra": {"collected_at": "2020-01-01T00:00:00+00:00", "values": {"vm_ip": "10.0.0.5"}}}
        ).encode("utf-8"),
        "1",
    )

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        if args[1] == "output":
            return CommandResult(returncode=0, stdout="{}", stderr="")
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module, "run_command", _fake_run_command)
    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

    diagnostics = deploy_run(_context(root), "app", build_path, stages=("apply_apps",))

    assert not diagnostics.ok
    assert any("unusable" in message for message in diagnostics.messages())


@pytest.mark.slow
def test_deploy_run_output_max_age_overrides_the_workspace_setting(tmp_path: Path, monkeypatch):
    """`output_max_age` (CLI's '--output-max-age') wins over the workspace's
    own 'output_store_max_age' for a single invocation \u2014 a generous
    workspace default is overridden down to something small enough that a
    record which would otherwise pass is now treated as stale."""
    import json as json_module

    backend_cls = _register_fake_output_store_backend(monkeypatch)
    root = _output_chained_solution(tmp_path)
    path = root / "workspace.yaml"
    path.write_text(
        path.read_text(encoding="utf-8").replace(
            "spec:\n  providers:",
            "spec:\n  output_store: fake-output-store\n  output_store_max_age: 31536000\n  providers:",
        ),
        encoding="utf-8",
    )
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    backend_cls.shared_data["strata/deployment-outputs/app"] = (
        json_module.dumps(
            {"apply_infra": {"collected_at": "2020-01-01T00:00:00+00:00", "values": {"vm_ip": "10.0.0.5"}}}
        ).encode("utf-8"),
        "1",
    )

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        if args[1] == "output":
            return CommandResult(returncode=0, stdout="{}", stderr="")
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module, "run_command", _fake_run_command)
    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

    diagnostics = deploy_run(_context(root), "app", build_path, stages=("apply_apps",), output_max_age=60)

    assert not diagnostics.ok
    assert any("unusable" in message for message in diagnostics.messages())


# ---------------------------------------------------------------------------
# output.template's actual render (docs/design/deploy-command.md
# Implementation Plan phase 8) — build run only validates it; deploy run
# renders it for real, with fully-resolved values, before init() runs.
# ---------------------------------------------------------------------------


def _output_template_solution(tmp_path: Path) -> Path:
    root = _solution(tmp_path)
    _write(root, "infra/main.tf", "# root module\n")
    _write(root, "variables.json.j2", '{"region": "{{ variables.REGION }}"}')
    _write(
        root,
        "provider.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: provider\nmeta:\n  name: p1\nspec:\n"
        "  type: local\n  region: local\n",
    )
    _write(
        root,
        "resource.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: resource\nmeta:\n  name: r1\nspec:\n"
        "  provider_type: local\n  resource_type: server\n  category: compute\n"
        "  default_tags:\n    managed-by: strata\n",
    )
    _write(
        root,
        "workspace.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: workspace\nmeta:\n  name: main\nspec:\n"
        "  providers:\n    - p1\n"
        "  provisioners:\n    - name: tf_main\n      tool: terraform\n      source:\n        source_path: infra\n"
        "      output:\n        template: variables.json.j2\n"
        "  execution:\n    - name: apply_infra\n      provisioner: tf_main\n      resources:\n        - r1\n"
        "  resources:\n    - name: r1\n      resource: r1\n",
    )
    _write(
        root,
        "environment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: environment\nmeta:\n  name: prd\nspec:\n"
        "  variables:\n    - key: REGION\n      store: constant\n      value: westeurope\n",
    )
    _write(
        root,
        "deployment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: deployment\nmeta:\n  name: app\nspec:\n"
        "  workspace: main\n  environments:\n    - prd\n",
    )
    return root


def test_deploy_run_renders_output_template_before_init(tmp_path: Path, _capture):
    root = _output_template_solution(tmp_path)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)
    # build run only validates output.template — confirms nothing was written yet.
    assert not (build_path / "infra" / "variables.json").exists()

    diagnostics = deploy_run(_context(root), "app", build_path)

    assert diagnostics.ok, diagnostics.messages()
    rendered = build_path / "infra" / "variables.json"
    assert rendered.exists()
    assert rendered.read_text() == '{"region": "westeurope"}'
    # rendered before init, not after
    assert _capture[0][1] == "init"


def _pinned_chart_template_solution(tmp_path: Path, *, pin: bool = True) -> Path:
    """`_output_template_solution()` whose workspace namespace holds chart module `api` (1.0.0), a version document
    pinning it to 2.0.0 when `pin`, and a template reading the chart version from `graph.modules`."""
    root = _output_template_solution(tmp_path)
    _write(
        root,
        "module.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: module\nmeta:\n  name: api\nspec:\n"
        "  source:\n    chart_repository: https://charts.example.com\n    chart_name: api\n    chart_version: 1.0.0\n"
        "  type: helm\n  release_name: api-release\n  default_labels:\n    app: api\n  services:\n    - name: server\n",
    )
    _write(
        root,
        "namespace.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: namespace\nmeta:\n  name: apps\nspec:\n"
        "  default_labels:\n    app: apps\n  modules:\n    - name: api\n      module: api\n",
    )
    workspace = root / "workspace.yaml"
    workspace.write_text(
        workspace.read_text(encoding="utf-8").replace("  providers:\n", "  namespaces:\n    - apps\n  providers:\n", 1),
        encoding="utf-8",
    )
    _write(
        root,
        "variables.json.j2",
        "{% for name, module in graph.modules.items() %}"
        "{{ module.spec.release_name }} {{ module.spec.source.chart_name }} {{ module.spec.source.chart_version }}"
        "{% endfor %}",
    )
    if pin:
        _write(
            root,
            "version.yaml",
            "apiVersion: strata.huybrechts.xyz/v2\nkind: version\nmeta:\n  name: prd\nspec:\n"
            "  pins:\n    charts:\n      api: 2.0.0\n",
        )
        deployment = root / "deployment.yaml"
        deployment.write_text(deployment.read_text(encoding="utf-8") + "  version: prd\n", encoding="utf-8")
    return root


@pytest.mark.parametrize(("pin", "expected"), [(True, "api-release api 2.0.0"), (False, "api-release api 1.0.0")])
def test_an_output_template_reads_the_modules_as_the_version_pins_them(tmp_path: Path, _capture, pin, expected):
    """docs/design/argocd-on-aks.md, D2 and D8: a GitOps file names the chart Argo CD installs, so a promotion (a new
    pin) must change it."""
    root = _pinned_chart_template_solution(tmp_path, pin=pin)
    build_path = tmp_path / "build"
    build_diagnostics = build_run(_context(root), "app", build_path)
    assert build_diagnostics.ok, build_diagnostics.messages()

    diagnostics = deploy_run(_context(root), "app", build_path)

    assert diagnostics.ok, diagnostics.messages()
    assert (build_path / "infra" / "variables.json").read_text() == expected


def test_deploy_run_reports_a_template_render_failure(tmp_path: Path, _capture):
    root = _output_template_solution(tmp_path)
    _write(root, "variables.json.j2", "{{ graph.workspace.meta.ghost_field }}")
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    diagnostics = deploy_run(_context(root), "app", build_path)

    assert not diagnostics.ok
    assert "failed to render" in diagnostics.messages()[0]
    assert _capture == []  # never reached init


# ---------------------------------------------------------------------------
# Helm/Compose namespace dispatch (docs/work/gap_fit_v1.md gap #13,
# docs/design/deploy-command.md) - a "container"-capable step deploys the
# namespace(s) its own `targets` names directly, bypassing Terraform's
# init/validate/plan/apply sequence entirely.
# ---------------------------------------------------------------------------


def _helm_solution(tmp_path: Path) -> Path:
    """One Terraform infra step plus one Helm-provisioner step targeting a
    namespace - real dispatch evidence for gap #13 (v1's real
    `DeployerFactory.resolve_type()`: the step's own provisioner picks the
    tool, never inferred from namespace linkage)."""
    root = _terraform_solution(tmp_path)
    _write(root, "charts/authentik/Chart.yaml", "name: authentik\n")
    _write(
        root,
        "module.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: module\nmeta:\n  name: authentik\nspec:\n"
        "  source:\n    source_path: charts/authentik\n  type: helm\n"
        "  default_labels:\n    app: authentik\n"
        "  services:\n    - name: server\n",
    )
    _write(
        root,
        "namespace.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: namespace\nmeta:\n  name: apps\nspec:\n"
        "  default_labels:\n    app: apps\n"
        "  modules:\n    - name: auth\n      module: authentik\n",
    )
    _write(
        root,
        "workspace.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: workspace\nmeta:\n  name: main\nspec:\n"
        "  sbom:\n    render_charts: false\n"
        "  providers:\n    - p1\n"
        "  namespaces:\n    - apps\n"
        "  provisioners:\n    - name: tf_main\n      tool: terraform\n      source:\n        source_path: infra\n"
        "    - name: helm_main\n      tool: helm\n      source:\n        source_path: infra\n"
        "  execution:\n    - name: apply_infra\n      provisioner: tf_main\n      resources:\n        - r1\n"
        "      scope: infra\n"
        "    - name: deploy_apps\n      provisioner: helm_main\n      namespaces:\n        - apps\n"
        "      scope: apps\n"
        "  resources:\n    - name: r1\n      resource: r1\n",
    )
    return root


def _helm_two_namespace_solution(tmp_path: Path) -> Path:
    """Same shape as `_helm_solution()`, but one Helm step names TWO
    namespaces, declared in reverse-alphabetical YAML order — regression
    fixture for the deterministic-ordering fix (`effective_resources_and_
    namespaces()` returns a set, not a list; deploy order must come from
    `sorted()`, not declaration order or set/hash order)."""
    root = _terraform_solution(tmp_path)
    _write(root, "charts/authentik/Chart.yaml", "name: authentik\n")
    _write(
        root,
        "module.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: module\nmeta:\n  name: authentik\nspec:\n"
        "  source:\n    source_path: charts/authentik\n  type: helm\n"
        "  default_labels:\n    app: authentik\n"
        "  services:\n    - name: server\n",
    )
    _write(
        root,
        "namespace.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: namespace\nmeta:\n  name: zzz\nspec:\n"
        "  default_labels:\n    app: zzz\n"
        "  modules:\n    - name: auth\n      module: authentik\n",
    )
    _write(
        root,
        "namespace2.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: namespace\nmeta:\n  name: aaa\nspec:\n"
        "  default_labels:\n    app: aaa\n"
        "  modules:\n    - name: auth\n      module: authentik\n",
    )
    _write(
        root,
        "workspace.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: workspace\nmeta:\n  name: main\nspec:\n"
        "  sbom:\n    render_charts: false\n"
        "  providers:\n    - p1\n"
        "  namespaces:\n    - zzz\n    - aaa\n"
        "  provisioners:\n    - name: tf_main\n      tool: terraform\n      source:\n        source_path: infra\n"
        "    - name: helm_main\n      tool: helm\n      source:\n        source_path: infra\n"
        "  execution:\n    - name: apply_infra\n      provisioner: tf_main\n      resources:\n        - r1\n"
        "      scope: infra\n"
        "    - name: deploy_apps\n      provisioner: helm_main\n      namespaces:\n        - zzz\n        - aaa\n"
        "      scope: apps\n"
        "  resources:\n    - name: r1\n      resource: r1\n",
    )
    return root


@pytest.mark.slow
def test_deploy_run_deploys_container_capable_step_namespaces_in_sorted_order(tmp_path: Path, _capture):
    """`namespaces:` listed as `[zzz, aaa]` must still deploy `aaa` before
    `zzz` — the effective namespace set is derived (a `set`, no inherent
    order), so deploy order must be sorted, not declaration order."""
    root = _helm_two_namespace_solution(tmp_path)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert diagnostics.ok, diagnostics.messages()
    helm_namespaces = [
        call[call.index("--namespace") + 1] for call in _capture if call[0] == "helm" and call[1] == "upgrade"
    ]
    assert helm_namespaces == ["aaa", "zzz"]


@pytest.mark.slow
def test_deploy_run_dispatches_container_capable_step_to_deploy_namespace(tmp_path: Path, _capture):
    root = _helm_solution(tmp_path)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert diagnostics.ok, diagnostics.messages()

    # Terraform step ran its normal lifecycle, unchanged.
    tf_commands = [call[1] for call in _capture if call[0] == "terraform"]
    assert tf_commands == ["init", "validate", "plan", "show", "apply", "output"]

    # The Helm step never goes through init/validate/plan, but it is linted first (the container
    # counterpart to `validate`), then one `helm upgrade` per namespace module.
    helm_calls = [call for call in _capture if call[0] == "helm"]
    assert [call[1] for call in helm_calls] == ["lint", "upgrade"]
    module_dir = build_path / "apps" / "auth"
    assert helm_calls[0][:3] == ["helm", "lint", "-f"]
    assert helm_calls[0][-1] == str(module_dir)
    assert helm_calls[1] == [
        "helm",
        "upgrade",
        "--install",
        "--create-namespace",
        "--wait=watcher",
        "--rollback-on-failure",
        "--timeout",
        "5m",
        "--namespace",
        "apps",
        "-f",
        str(module_dir / "strata-values.yaml"),
        "auth",
        str(module_dir),
    ]


def _helm_versioned(
    tmp_path: Path, monkeypatch, installed: str, *, declared: str | None = None, required: bool = False
):
    """`_helm_solution()` with `helm version` reporting `installed`, the version probe on (ADR-0055), and an
    optional `helm` integration declaring `declared`. Returns the solution root, the build path and every call.

    The document is written after the build: the build's own preflight would otherwise read the real `helm` on `PATH`.
    """
    monkeypatch.setattr(HelmIntegration, "READ_VERSION", True)
    root = _helm_solution(tmp_path)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)
    if declared is not None:
        _write(
            root,
            "integration.yaml",
            "apiVersion: strata.huybrechts.xyz/v2\nkind: integration\nmeta:\n  name: helm\nspec:\n"
            f"  type: helm\n  capabilities: [container]\n  version: '{declared}'\n  required: {str(required).lower()}\n",
        )
    calls: list[list[str]] = []

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        calls.append(list(args))
        version = f'version.BuildInfo{{Version:"v{installed}", GoVersion:"go1.24"}}'
        return CommandResult(returncode=0, stdout=version if args[:2] == ["helm", "version"] else "ok", stderr="")

    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module, "run_command", _fake_run_command)
    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")
    return root, build_path, calls


@pytest.mark.slow
def test_undeclared_helm_3_stops_the_deploy_before_any_step_runs(tmp_path: Path, monkeypatch):
    root, build_path, calls = _helm_versioned(tmp_path, monkeypatch, "3.13.2")

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    [error] = diagnostics.errors
    assert error.code == "helm_3_not_declared" and "deploy_apps" in error.message
    assert [call for call in calls if call[0] == "helm"] == [["helm", "version"]]
    assert not any(call[0] == "terraform" and call[1] == "apply" for call in calls)


@pytest.mark.slow
def test_declared_helm_3_deploys_with_the_v1_flags_and_a_deprecation_warning(tmp_path: Path, monkeypatch):
    root, build_path, calls = _helm_versioned(tmp_path, monkeypatch, "3.13.2", declared="<4")
    steps: list[str] = []

    diagnostics = deploy_run(_context(root), "app", build_path, force=True, on_step=steps.append)

    assert diagnostics.ok, diagnostics.messages()
    assert [w.code for w in diagnostics.warnings] == ["helm_3_deprecated"]
    [upgrade] = [call for call in calls if call[:2] == ["helm", "upgrade"]]
    assert upgrade[2:6] == ["--install", "--create-namespace", "--wait", "--atomic"]
    assert "helm 3.13.2 (/usr/bin/helm)" in steps


@pytest.mark.slow
def test_helm_4_deploys_with_its_own_flags_and_no_finding(tmp_path: Path, monkeypatch):
    root, build_path, calls = _helm_versioned(tmp_path, monkeypatch, "4.3.1")
    steps: list[str] = []

    diagnostics = deploy_run(_context(root), "app", build_path, force=True, on_step=steps.append)

    assert diagnostics.ok and not diagnostics.warnings, diagnostics.messages()
    [upgrade] = [call for call in calls if call[:2] == ["helm", "upgrade"]]
    assert upgrade[2:6] == ["--install", "--create-namespace", "--wait=watcher", "--rollback-on-failure"]
    assert "helm 4.3.1 (/usr/bin/helm)" in steps


@pytest.mark.slow
def test_declared_helm_3_with_helm_4_installed_stops_on_the_spec_version(tmp_path: Path, monkeypatch):
    root, build_path, calls = _helm_versioned(tmp_path, monkeypatch, "4.3.1", declared="<4")

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert [e.code for e in diagnostics.errors] == ["integration_version_mismatch"]
    assert not any(call[:2] == ["helm", "upgrade"] for call in calls)


@pytest.mark.slow
def test_a_required_helm_document_does_not_block_a_destroy_of_other_steps(tmp_path: Path, monkeypatch):
    # The Helm step is filtered out, so the document is checked by the integration preflight, not the step loop.
    root, build_path, calls = _helm_versioned(tmp_path, monkeypatch, "3.13.2", declared=">=3", required=True)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True, destroy=True, stages=("apply_infra",))

    assert "helm_3_not_declared" in [w.code for w in diagnostics.warnings]
    assert not diagnostics.errors, diagnostics.messages()
    assert any(call[:2] == ["terraform", "destroy"] for call in calls)


@pytest.mark.slow
def test_a_required_helm_document_still_blocks_a_deploy_of_other_steps(tmp_path: Path, monkeypatch):
    root, build_path, calls = _helm_versioned(tmp_path, monkeypatch, "3.13.2", declared=">=3", required=True)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True, stages=("apply_infra",))

    assert [e.code for e in diagnostics.errors] == ["helm_3_not_declared"]
    assert not any(call[:2] == ["terraform", "apply"] for call in calls)


@pytest.mark.slow
def test_an_unparseable_tool_version_is_not_printed(tmp_path: Path, monkeypatch):
    root, build_path, _ = _helm_versioned(tmp_path, monkeypatch, "4.3.1")
    monkeypatch.setattr(HelmIntegration, "get_version", lambda self: "Welcome to the wrapper")
    steps: list[str] = []
    tools: list[str | None] = []

    deploy_run(
        _context(root),
        "app",
        build_path,
        force=True,
        on_step=steps.append,
        on_tool=lambda provisioner, r: tools.append(r.reported_version),
    )

    assert not any(step.startswith("helm ") for step in steps) and None in tools


def test_undeclared_helm_3_still_destroys(tmp_path: Path, monkeypatch):
    root, build_path, calls = _helm_versioned(tmp_path, monkeypatch, "3.13.2")

    diagnostics = deploy_run(_context(root), "app", build_path, force=True, destroy=True)

    assert "helm_3_not_declared" in [w.code for w in diagnostics.warnings]
    assert "helm_3_not_declared" not in [e.code for e in diagnostics.errors]
    assert any(call[:2] == ["helm", "uninstall"] for call in calls)


@pytest.mark.slow
def test_deploy_run_dry_run_previews_container_capable_step_via_plan(tmp_path: Path, _capture):
    """A container-capable step gets a real preview under `--dry-run` too:
    `helm upgrade --dry-run --install` via `deploy_namespace()`'s
    `plan_or_warn()` call, never a real `helm upgrade`/`deploy()`."""
    root = _helm_solution(tmp_path)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True, dry_run=True)

    assert diagnostics.ok, diagnostics.messages()

    # Terraform step: real init/validate/plan, stops before apply.
    tf_commands = [call[1] for call in _capture if call[0] == "terraform"]
    assert tf_commands == ["init", "validate", "plan", "show"]

    # Helm step: lint, then one real preview call, `--dry-run`, never `deploy()`'s
    # `--install --create-namespace --wait --atomic --timeout 5m` shape.
    helm_calls = [call for call in _capture if call[0] == "helm"]
    assert [call[1] for call in helm_calls] == ["lint", "upgrade"]
    module_dir = build_path / "apps" / "auth"
    assert helm_calls[1] == [
        "helm",
        "upgrade",
        "--dry-run=client",
        "--install",
        "--namespace",
        "apps",
        "-f",
        str(module_dir / "strata-values.yaml"),
        "auth",
        str(module_dir),
    ]


def test_deploy_run_filters_helm_steps_by_scope_like_terraform_steps(tmp_path: Path, _capture):
    root = _helm_solution(tmp_path)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    steps: list[str] = []
    deploy_run(_context(root), "app", build_path, force=True, scopes=("apps",), on_step=steps.append)

    assert any("deploy_apps" in s for s in steps)
    assert not any("apply_infra" in s for s in steps)
    assert [call[:2] for call in _capture] == [["helm", "lint"], ["helm", "upgrade"]]


@pytest.mark.slow
def test_deploy_run_container_step_with_no_matching_namespace_target_errors(tmp_path: Path, _capture):
    root = _helm_solution(tmp_path)
    _write(
        root,
        "workspace.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: workspace\nmeta:\n  name: main\nspec:\n"
        "  sbom:\n    render_charts: false\n"
        "  providers:\n    - p1\n"
        "  namespaces:\n    - apps\n"
        "  provisioners:\n    - name: tf_main\n      tool: terraform\n      source:\n        source_path: infra\n"
        "    - name: helm_main\n      tool: helm\n      source:\n        source_path: infra\n"
        "  execution:\n    - name: apply_infra\n      provisioner: tf_main\n      resources:\n        - r1\n"
        "      scope: infra\n"
        "    - name: deploy_apps\n      provisioner: helm_main\n      resources:\n        - r1\n"
        "      depends_on:\n        - apply_infra\n"
        "      scope: apps\n"
        "  resources:\n    - name: r1\n      resource: r1\n",
    )
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert not diagnostics.ok
    assert "names no namespace" in diagnostics.messages()[0]


def _compose_solution(tmp_path: Path) -> Path:
    """Same shape as `_helm_solution()`, but `tool: compose` - proves the
    orchestrator's container-capability branch is genuinely tool-agnostic
    (docs/work/gap_fit_v1.md gap #13), not accidentally Helm-specific."""
    root = _terraform_solution(tmp_path)
    _write(root, "services/portainer/.keep", "")
    _write(
        root,
        "module.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: module\nmeta:\n  name: portainer\nspec:\n"
        "  source:\n    source_path: services/portainer\n  type: compose\n"
        "  default_labels:\n    app: portainer\n"
        "  services:\n    - name: portainer\n      image: portainer/portainer-ce\n",
    )
    _write(
        root,
        "namespace.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: namespace\nmeta:\n  name: apps\nspec:\n"
        "  default_labels:\n    app: apps\n"
        "  modules:\n    - name: mgmt\n      module: portainer\n",
    )
    _write(
        root,
        "workspace.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: workspace\nmeta:\n  name: main\nspec:\n"
        "  providers:\n    - p1\n"
        "  namespaces:\n    - apps\n"
        "  provisioners:\n    - name: tf_main\n      tool: terraform\n      source:\n        source_path: infra\n"
        "    - name: compose_main\n      tool: compose\n      source:\n        source_path: infra\n"
        "  execution:\n    - name: apply_infra\n      provisioner: tf_main\n      resources:\n        - r1\n"
        "      scope: infra\n"
        "    - name: deploy_apps\n      provisioner: compose_main\n      namespaces:\n        - apps\n"
        "      scope: apps\n"
        "  resources:\n    - name: r1\n      resource: r1\n",
    )
    return root


def test_deploy_run_dispatches_compose_step_to_deploy_namespace(tmp_path: Path, _capture):
    root = _compose_solution(tmp_path)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert diagnostics.ok, diagnostics.messages()

    # Terraform step ran its normal lifecycle, unchanged.
    tf_commands = [call[1] for call in _capture if call[0] == "terraform"]
    assert tf_commands == ["init", "validate", "plan", "show", "apply", "output"]

    # The Compose step never goes through init/validate/plan at all -
    # straight to one `docker stack deploy` for the whole namespace.
    docker_calls = [call for call in _capture if call[0] == "docker"]
    assert len(docker_calls) == 1
    compose_file = build_path / "apps" / "docker-compose.deploy.yml"
    assert docker_calls[0] == [
        "docker",
        "stack",
        "deploy",
        "--detach=false",
        "--with-registry-auth",
        "-c",
        str(compose_file),
        "apps",
    ]


def test_deploy_run_does_not_leak_tf_var_env_into_container_capable_steps(tmp_path: Path):
    """docs/work/gap_fit_v1.md: Helm/Compose declare no `ENV_VAR_PREFIX` (base
    default `None`) - `tf_var_env()` now returns `{}` for them, so a
    container-capable step's own subprocess never receives TF_VAR_-
    prefixed secrets meant for Terraform."""
    root = _helm_solution(tmp_path)
    _write(
        root,
        "environment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: environment\nmeta:\n  name: prd\nspec:\n"
        "  secrets:\n    - key: db_password\n      store: constant\n      value: hunter2\n",
    )
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    calls: list[tuple[str, dict[str, str] | None]] = []

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        calls.append((args[0], env))
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(base_module, "run_command", _fake_run_command)
        monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

        diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert diagnostics.ok
    terraform_env = next(env for command, env in calls if command == "terraform")
    assert terraform_env is not None and terraform_env.get("TF_VAR_db_password") == "hunter2"
    helm_env = next(env for command, env in calls if command == "helm")
    assert not helm_env


# ---------------------------------------------------------------------------
# ${deployment:KEY} (docs/design/deployment-tokens.md Phase 3): the deployment's own
# name and tenant are in the deploy-time token map
# ---------------------------------------------------------------------------


def _write_tenant(root: Path, name: str) -> None:
    _write(
        root,
        "tenant.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: tenant\nmeta:\n  name: "
        f"{name}\nspec:\n  display_name: Example\n  geographies:\n    - europe\n",
    )


def _backend_key_solution(tmp_path: Path, key: str, *, tenant: str | None = None) -> Path:
    """`_terraform_solution()` with a backend whose `key` is `key`, and optionally a tenant."""
    root = _terraform_solution(tmp_path)
    workspace = root / "workspace.yaml"
    workspace.write_text(
        workspace.read_text(encoding="utf-8").replace(
            "        source_path: infra\n",
            "        source_path: infra\n"
            f'      backend:\n        type: azurerm\n        configuration:\n          key: "{key}"\n',
            1,
        ),
        encoding="utf-8",
    )
    if tenant is not None:
        _write_tenant(root, tenant)
        deployment = root / "deployment.yaml"
        deployment.write_text(
            deployment.read_text(encoding="utf-8").replace(
                "  workspace: main\n", f"  workspace: main\n  tenant: {tenant}\n", 1
            ),
            encoding="utf-8",
        )
    return root


def _init_call(calls: list[list[str]]) -> list[str]:
    return next(call for call in calls if call[1] == "init")


def test_deploy_run_resolves_the_deployment_name_in_a_backend(tmp_path: Path, _capture):
    root = _backend_key_solution(tmp_path, "${deployment:name}.tfstate")
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert diagnostics.ok, diagnostics.messages()
    assert "key=app.tfstate" in _init_call(_capture)


def test_deploy_run_resolves_the_deployment_tenant_in_a_backend(tmp_path: Path, _capture):
    root = _backend_key_solution(tmp_path, "${deployment:tenant}/${deployment:name}.tfstate", tenant="contoso")
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert diagnostics.ok, diagnostics.messages()
    assert "key=contoso/app.tfstate" in _init_call(_capture)


def test_deploy_run_reports_a_missing_tenant_as_a_diagnostic_before_running_anything(tmp_path: Path, _capture):
    """`deploy run` does not run `validate`, so a tenant-less deployment must fail here, cleanly."""
    root = _backend_key_solution(tmp_path, "${deployment:tenant}.tfstate")
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert not diagnostics.ok
    assert "${deployment:tenant}" in diagnostics.messages()[0]
    assert "needs a tenant" in diagnostics.messages()[0]
    assert _capture == []


@pytest.mark.slow
def test_deploy_run_resolves_a_deployment_token_in_a_compose_module(tmp_path: Path, _capture):
    """The token map is shared, so a container module sees it too, not only the backend."""
    root = _compose_solution(tmp_path)
    module = root / "module.yaml"
    module.write_text(
        module.read_text(encoding="utf-8").replace(
            "image: portainer/portainer-ce\n",
            "image: portainer/portainer-ce\n"
            "      environment:\n        - key: DEPLOYMENT_LABEL\n          value: label-${deployment:name}\n",
            1,
        ),
        encoding="utf-8",
    )
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert diagnostics.ok, diagnostics.messages()
    compose_text = (build_path / "apps" / "docker-compose.deploy.yml").read_text(encoding="utf-8")
    assert "label-app" in compose_text
    assert "${deployment:name}" not in compose_text


def test_deploy_run_resolves_a_tenant_that_only_a_base_deployment_sets(tmp_path: Path, _capture):
    """The tenant comes through `extends`, as `strata validate` already allows."""
    root = _backend_key_solution(tmp_path, "${deployment:tenant}.tfstate")
    _write_tenant(root, "contoso")
    _write(
        root,
        "base.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: deployment\nmeta:\n  name: base\nspec:\n"
        "  partial: true\n  tenant: contoso\n",
    )
    deployment = root / "deployment.yaml"
    deployment.write_text(
        deployment.read_text(encoding="utf-8").replace(
            "  workspace: main\n", "  extends: base\n  workspace: main\n", 1
        ),
        encoding="utf-8",
    )
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert diagnostics.ok, diagnostics.messages()
    assert "key=contoso.tfstate" in _init_call(_capture)


@pytest.mark.slow
def test_deploy_run_resolves_a_deployment_token_in_the_terraform_variables_file(tmp_path: Path, _capture):
    """Not only a backend: a workspace `custom` value reaches Terraform through the rewritten `strata.auto.tfvars.json`,
    which `build run` leaves unresolved and `deploy run` rewrites."""
    root = _terraform_solution(tmp_path)
    workspace = root / "workspace.yaml"
    workspace.write_text(
        workspace.read_text(encoding="utf-8") + "  custom:\n    state_label: lbl-${deployment:name}\n", encoding="utf-8"
    )
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)
    tfvars = build_path / "infra" / "strata.auto.tfvars.json"
    assert json.loads(tfvars.read_text())["strata"]["custom"]["state_label"] == "lbl-${deployment:name}"

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert diagnostics.ok, diagnostics.messages()
    assert json.loads(tfvars.read_text())["strata"]["custom"]["state_label"] == "lbl-app"


# ---------------------------------------------------------------------------
# The kube context a deployment names (docs/design/helm-chart-deployment.md)
# ---------------------------------------------------------------------------

KUBECONFIG = """apiVersion: v1
kind: Config
contexts:
  - name: forge-dev
    context: {cluster: dev, user: dev}
  - name: forge-prd
    context: {cluster: prd, user: prd}
current-context: forge-dev
"""


def _kube_context_solution(tmp_path: Path, monkeypatch, kube_context: str | None = "forge-prd") -> Path:
    """`_helm_solution()` with `kube_context` on the deployment, and a kubeconfig whose active context is another."""
    root = _helm_solution(tmp_path)
    if kube_context is not None:
        deployment = root / "deployment.yaml"
        deployment.write_text(
            deployment.read_text(encoding="utf-8") + f"  kube_context: {kube_context}\n", encoding="utf-8"
        )
    kubeconfig = tmp_path / "kubeconfig"
    kubeconfig.write_text(KUBECONFIG, encoding="utf-8")
    monkeypatch.setenv("KUBECONFIG", str(kubeconfig))
    monkeypatch.delenv("HELM_KUBECONTEXT", raising=False)
    monkeypatch.delenv("HELM_KUBEAPISERVER", raising=False)
    return root


def _fake_tools_with_env(monkeypatch) -> list[tuple[list[str], dict[str, str]]]:
    """Stub `run_command`; records `(argv, env)` per call, `env` being what strata adds over `os.environ`."""
    calls: list[tuple[list[str], dict[str, str]]] = []

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        calls.append((list(args), dict(env or {})))
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module, "run_command", _fake_run_command)
    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")
    return calls


def _deploy_kube(root: Path, tmp_path: Path, **kwargs):
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)
    steps: list[str] = []
    diagnostics = deploy_run(_context(root), "app", build_path, on_step=steps.append, **kwargs)
    return diagnostics, steps


@pytest.mark.slow
def test_every_helm_call_runs_against_the_deployments_kube_context(tmp_path: Path, monkeypatch):
    calls = _fake_tools_with_env(monkeypatch)
    root = _kube_context_solution(tmp_path, monkeypatch)

    diagnostics, steps = _deploy_kube(root, tmp_path, force=True)

    assert diagnostics.ok, diagnostics.messages()
    helm = [(argv[1], env.get("HELM_KUBECONTEXT")) for argv, env in calls if argv[0] == "helm" and argv[1] != "version"]
    assert helm == [("lint", "forge-prd"), ("upgrade", "forge-prd")]
    assert all("HELM_KUBECONTEXT" not in env for argv, env in calls if argv[0] == "terraform")
    assert "step 'deploy_apps' via HelmIntegration: kube context 'forge-prd'" in steps


@pytest.mark.slow
def test_a_helm_dry_run_runs_against_the_deployments_kube_context(tmp_path: Path, monkeypatch):
    calls = _fake_tools_with_env(monkeypatch)
    root = _kube_context_solution(tmp_path, monkeypatch)

    diagnostics, _ = _deploy_kube(root, tmp_path, dry_run=True, stages=("deploy_apps",))

    assert diagnostics.ok, diagnostics.messages()
    [upgrade] = [(argv, env) for argv, env in calls if argv[:2] == ["helm", "upgrade"]]
    assert "--dry-run=client" in upgrade[0]
    assert upgrade[1]["HELM_KUBECONTEXT"] == "forge-prd"


@pytest.mark.slow
def test_a_kube_context_missing_from_the_kubeconfig_stops_the_deploy_before_any_tool_runs(tmp_path: Path, monkeypatch):
    calls = _fake_tools_with_env(monkeypatch)
    root = _kube_context_solution(tmp_path, monkeypatch, kube_context="forge-test")

    diagnostics, _ = _deploy_kube(root, tmp_path, force=True)

    [error] = diagnostics.errors
    assert error.code == "helm_kube_context_missing"
    assert "Deployment 'app' deploys Helm to kube context 'forge-test'" in error.message
    assert "contexts: 'forge-dev', 'forge-prd'" in error.message
    assert [argv for argv, _ in calls if argv[0] in ("terraform", "helm") and argv[1] != "version"] == []


@pytest.mark.slow
def test_a_different_helm_kubecontext_in_the_environment_is_a_conflict(tmp_path: Path, monkeypatch):
    calls = _fake_tools_with_env(monkeypatch)
    root = _kube_context_solution(tmp_path, monkeypatch)
    monkeypatch.setenv("HELM_KUBECONTEXT", "forge-dev")

    diagnostics, _ = _deploy_kube(root, tmp_path, force=True)

    [error] = diagnostics.errors
    assert error.code == "helm_kube_context_conflict"
    assert "HELM_KUBECONTEXT is set to 'forge-dev'" in error.message
    assert [argv for argv, _ in calls if argv[0] == "helm" and argv[1] != "version"] == []


def test_the_same_helm_kubecontext_in_the_environment_is_accepted(tmp_path: Path, monkeypatch):
    _fake_tools_with_env(monkeypatch)
    root = _kube_context_solution(tmp_path, monkeypatch)
    monkeypatch.setenv("HELM_KUBECONTEXT", "forge-prd")

    diagnostics, _ = _deploy_kube(root, tmp_path, force=True)

    assert diagnostics.ok, diagnostics.messages()


@pytest.mark.slow
def test_helm_kubeapiserver_in_the_environment_is_a_conflict(tmp_path: Path, monkeypatch):
    _fake_tools_with_env(monkeypatch)
    root = _kube_context_solution(tmp_path, monkeypatch)
    monkeypatch.setenv("HELM_KUBEAPISERVER", "https://127.0.0.1:6443")

    diagnostics, _ = _deploy_kube(root, tmp_path, force=True)

    [error] = diagnostics.errors
    assert error.code == "helm_kube_context_conflict"
    assert "HELM_KUBEAPISERVER" in error.message


def test_a_smoke_test_does_not_read_the_kubeconfig(tmp_path: Path, monkeypatch):
    _fake_tools_with_env(monkeypatch)
    root = _kube_context_solution(tmp_path, monkeypatch, kube_context="forge-test")

    diagnostics, steps = _deploy_kube(root, tmp_path, smoke_test=True)

    assert diagnostics.ok, diagnostics.messages()
    assert "would check kube context 'forge-test'" in steps


def test_a_run_without_a_helm_step_does_not_check_the_kube_context(tmp_path: Path, monkeypatch):
    _fake_tools_with_env(monkeypatch)
    root = _kube_context_solution(tmp_path, monkeypatch, kube_context="forge-test")

    diagnostics, _ = _deploy_kube(root, tmp_path, force=True, stages=("apply_infra",))

    assert diagnostics.ok, diagnostics.messages()


@pytest.mark.slow
def test_without_a_kube_context_helm_uses_the_active_context(tmp_path: Path, monkeypatch):
    calls = _fake_tools_with_env(monkeypatch)
    root = _kube_context_solution(tmp_path, monkeypatch, kube_context=None)
    monkeypatch.setenv("KUBECONFIG", str(tmp_path / "missing"))

    diagnostics, _ = _deploy_kube(root, tmp_path, force=True)

    assert diagnostics.ok, diagnostics.messages()
    assert all("HELM_KUBECONTEXT" not in env for argv, env in calls if argv[0] == "helm")


# ---------------------------------------------------------------------------
# The docker context a deployment names (docs/design/deploy-command.md)
# ---------------------------------------------------------------------------


def _with_deployment_field(root: Path, line: str) -> None:
    deployment = root / "deployment.yaml"
    deployment.write_text(deployment.read_text(encoding="utf-8") + f"  {line}\n", encoding="utf-8")


def _docker_context_solution(tmp_path: Path, monkeypatch, docker_context: str | None = "hearth-prd") -> Path:
    root = _compose_solution(tmp_path)
    if docker_context is not None:
        _with_deployment_field(root, f"docker_context: {docker_context}")
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    return root


def _fake_docker(monkeypatch, contexts: tuple[str, ...] = ("default", "hearth-dev", "hearth-prd")):
    """Stub `run_command`: Docker knows `contexts`; every other call succeeds. Records `(argv, env)` per call."""
    calls: list[tuple[list[str], dict[str, str]]] = []

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        calls.append((list(args), dict(env or {})))
        if args[1:3] == ["context", "inspect"]:
            known = args[3] in contexts
            return CommandResult(returncode=0 if known else 1, stdout="", stderr="" if known else "not found")
        if args[1:3] == ["context", "ls"]:
            return CommandResult(returncode=0, stdout="\n".join(contexts) + "\n", stderr="")
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module, "run_command", _fake_run_command)
    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")
    return calls


def _stack_calls(calls) -> list[tuple[str, str | None]]:
    return [(argv[2], env.get("DOCKER_CONTEXT")) for argv, env in calls if argv[:2] == ["docker", "stack"]]


@pytest.mark.slow
def test_every_compose_call_runs_against_the_deployments_docker_context(tmp_path: Path, monkeypatch):
    calls = _fake_docker(monkeypatch)
    root = _docker_context_solution(tmp_path, monkeypatch)

    diagnostics, steps = _deploy_kube(root, tmp_path, force=True)

    assert diagnostics.ok, diagnostics.messages()
    assert _stack_calls(calls) == [("deploy", "hearth-prd")]
    assert all("DOCKER_CONTEXT" not in env for argv, env in calls if argv[0] == "terraform")
    assert "step 'deploy_apps' via ComposeIntegration: docker context 'hearth-prd'" in steps
    assert [argv[1:] for argv, _ in calls if argv[1:3] == ["context", "inspect"]] == [
        ["context", "inspect", "hearth-prd"]
    ]


def test_a_compose_dry_run_runs_against_the_deployments_docker_context(tmp_path: Path, monkeypatch):
    calls = _fake_docker(monkeypatch)
    root = _docker_context_solution(tmp_path, monkeypatch)

    diagnostics, _ = _deploy_kube(root, tmp_path, dry_run=True, stages=("deploy_apps",))

    assert diagnostics.ok, diagnostics.messages()
    assert _stack_calls(calls) == [("config", "hearth-prd")]


def test_a_missing_docker_context_stops_even_a_dry_run_before_any_tool_runs(tmp_path: Path, monkeypatch):
    """`docker stack config` never resolves the context, so only this check catches it before the real deploy."""
    calls = _fake_docker(monkeypatch)
    root = _docker_context_solution(tmp_path, monkeypatch, docker_context="hearth-test")

    diagnostics, _ = _deploy_kube(root, tmp_path, dry_run=True)

    [error] = diagnostics.errors
    assert error.code == "compose_docker_context_missing"
    assert (
        "Deployment 'app' deploys Compose to docker context 'hearth-test', but Docker has no such context "
        "(contexts: 'default', 'hearth-dev', 'hearth-prd')." == error.message
    )
    assert _stack_calls(calls) == []
    assert [argv for argv, _ in calls if argv[0] == "terraform" and argv[1] != "version"] == []


def test_docker_host_in_the_environment_is_a_conflict(tmp_path: Path, monkeypatch):
    calls = _fake_docker(monkeypatch)
    root = _docker_context_solution(tmp_path, monkeypatch)
    monkeypatch.setenv("DOCKER_HOST", "ssh://deploy@hearth")

    diagnostics, _ = _deploy_kube(root, tmp_path, force=True)

    [error] = diagnostics.errors
    assert error.code == "compose_docker_context_conflict"
    assert "DOCKER_HOST is set in the environment, and it overrides the context" in error.message
    assert _stack_calls(calls) == []


def test_another_docker_context_in_the_environment_is_a_conflict(tmp_path: Path, monkeypatch):
    _fake_docker(monkeypatch)
    root = _docker_context_solution(tmp_path, monkeypatch)
    monkeypatch.setenv("DOCKER_CONTEXT", "hearth-dev")

    diagnostics, _ = _deploy_kube(root, tmp_path, force=True)

    [error] = diagnostics.errors
    assert error.code == "compose_docker_context_conflict"
    assert "DOCKER_CONTEXT is set to 'hearth-dev'" in error.message


def test_the_same_docker_context_in_the_environment_is_accepted(tmp_path: Path, monkeypatch):
    _fake_docker(monkeypatch)
    root = _docker_context_solution(tmp_path, monkeypatch)
    monkeypatch.setenv("DOCKER_CONTEXT", "hearth-prd")

    diagnostics, _ = _deploy_kube(root, tmp_path, force=True)

    assert diagnostics.ok, diagnostics.messages()


def test_a_smoke_test_does_not_ask_docker_about_the_context(tmp_path: Path, monkeypatch):
    calls = _fake_docker(monkeypatch, contexts=())
    root = _docker_context_solution(tmp_path, monkeypatch)

    diagnostics, steps = _deploy_kube(root, tmp_path, smoke_test=True)

    assert diagnostics.ok, diagnostics.messages()
    assert "would check docker context 'hearth-prd'" in steps
    assert [argv for argv, _ in calls if argv[1:2] == ["context"]] == []


def test_a_run_without_a_compose_step_does_not_check_the_docker_context(tmp_path: Path, monkeypatch):
    calls = _fake_docker(monkeypatch, contexts=())
    root = _docker_context_solution(tmp_path, monkeypatch)

    diagnostics, _ = _deploy_kube(root, tmp_path, force=True, stages=("apply_infra",))

    assert diagnostics.ok, diagnostics.messages()
    assert [argv for argv, _ in calls if argv[1:2] == ["context"]] == []


def test_without_a_docker_context_compose_uses_the_environment(tmp_path: Path, monkeypatch):
    calls = _fake_docker(monkeypatch)
    root = _docker_context_solution(tmp_path, monkeypatch, docker_context=None)
    monkeypatch.setenv("DOCKER_HOST", "ssh://deploy@hearth")

    diagnostics, _ = _deploy_kube(root, tmp_path, force=True)

    assert diagnostics.ok, diagnostics.messages()
    assert _stack_calls(calls) == [("deploy", None)]


@pytest.mark.slow
def test_helm_and_compose_steps_are_each_pinned_to_their_own_context(tmp_path: Path, monkeypatch):
    calls = _fake_docker(monkeypatch)
    root = _docker_context_solution(tmp_path, monkeypatch)
    _write(root, "charts/authentik/Chart.yaml", "name: authentik\n")
    _write(
        root,
        "helm-module.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: module\nmeta:\n  name: authentik\nspec:\n"
        "  source:\n    source_path: charts/authentik\n  type: helm\n",
    )
    _write(
        root,
        "helm-namespace.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: namespace\nmeta:\n  name: forge\nspec:\n"
        "  modules:\n    - name: auth\n      module: authentik\n",
    )
    workspace = root / "workspace.yaml"
    workspace.write_text(
        workspace.read_text(encoding="utf-8")
        .replace("  namespaces:\n    - apps\n", "  namespaces:\n    - apps\n    - forge\n")
        .replace(
            "  execution:\n",
            "    - name: helm_main\n      tool: helm\n      source:\n        source_path: infra\n  execution:\n"
            "    - name: deploy_forge\n      provisioner: helm_main\n      namespaces:\n        - forge\n",
        ),
        encoding="utf-8",
    )
    _with_deployment_field(root, "kube_context: forge-prd")
    kubeconfig = tmp_path / "kubeconfig"
    kubeconfig.write_text(KUBECONFIG, encoding="utf-8")
    monkeypatch.setenv("KUBECONFIG", str(kubeconfig))
    monkeypatch.delenv("HELM_KUBECONTEXT", raising=False)
    monkeypatch.delenv("HELM_KUBEAPISERVER", raising=False)

    diagnostics, _ = _deploy_kube(root, tmp_path, force=True)

    assert diagnostics.ok, diagnostics.messages()
    [upgrade] = [env for argv, env in calls if argv[:2] == ["helm", "upgrade"]]
    assert upgrade.get("HELM_KUBECONTEXT") == "forge-prd" and "DOCKER_CONTEXT" not in upgrade
    [deploy] = [env for argv, env in calls if argv[:3] == ["docker", "stack", "deploy"]]
    assert deploy.get("DOCKER_CONTEXT") == "hearth-prd" and "HELM_KUBECONTEXT" not in deploy


# ---------------------------------------------------------------------------
# The report record (docs/design/deployment-documentation.md, section 1): sensitive output names and the root
# module's output descriptions, next to the output record, never a value.
# ---------------------------------------------------------------------------

_DESCRIBED_OUTPUTS_TF = (
    'output "vm_ip" {\n  value = "x"\n  description = "Public IP of the VM"\n}\n'
    'output "admin_password" {\n  value = "x"\n  sensitive = true\n  description = "Also in kv-web as vm-admin"\n}\n'
    'output "not_returned" {\n  value = "x"\n  description = "Declared, but not in terraform output"\n}\n'
)


def _report_record_solution(tmp_path: Path, monkeypatch):
    backend_cls = _register_fake_output_store_backend(monkeypatch)
    root = _output_chained_solution(tmp_path)
    (root / "infra_a" / "main.tf").write_text(_DESCRIBED_OUTPUTS_TF, encoding="utf-8")
    path = root / "workspace.yaml"
    path.write_text(
        path.read_text(encoding="utf-8").replace(
            "spec:\n  providers:", "spec:\n  output_store: fake-output-store\n  providers:"
        ),
        encoding="utf-8",
    )

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        if args[1] == "output":
            if cwd is not None and cwd.name == "infra_a":
                payload = json.dumps(
                    {
                        "vm_ip": {"value": "10.0.0.5", "type": "string", "sensitive": False},
                        "admin_password": {"value": "s3cr3t-Pa55word", "type": "string", "sensitive": True},
                    }
                )
                return CommandResult(returncode=0, stdout=payload, stderr="")
            return CommandResult(returncode=0, stdout="{}", stderr="")
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module, "run_command", _fake_run_command)
    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")
    return backend_cls, root


def test_deploy_run_records_sensitive_names_and_descriptions_but_no_value(tmp_path: Path, monkeypatch):
    backend_cls, root = _report_record_solution(tmp_path, monkeypatch)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    diagnostics = deploy_run(_context(root), "app", build_path)

    assert diagnostics.ok, diagnostics.messages()
    report = json.loads(backend_cls.shared_data["strata/deployment-report/app/apply_infra"][0])
    output = json.loads(backend_cls.shared_data["strata/step-outputs/app/apply_infra"][0])
    assert report["sensitive"] == ["admin_password"]
    # Only outputs the step returned; a description is source code, kept for a sensitive output too.
    assert report["d"] == {"admin_password": "Also in kv-web as vm-admin", "vm_ip": "Public IP of the VM"}
    assert report["collected_at"] == output["collected_at"]
    assert "s3cr3t-Pa55word" not in json.dumps({k: v[0].decode() for k, v in backend_cls.shared_data.items()})
    # A step without .tf outputs still gets a record: "recorded, nothing sensitive", not "not recorded".
    assert json.loads(backend_cls.shared_data["strata/deployment-report/app/apply_apps"][0]).keys() == {
        "collected_at",
        "secrets",
    }


def test_deploy_run_dry_run_writes_no_report_record(tmp_path: Path, monkeypatch):
    backend_cls, root = _report_record_solution(tmp_path, monkeypatch)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    deploy_run(_context(root), "app", build_path, dry_run=True)

    assert not any(key.startswith("strata/deployment-report/") for key in backend_cls.shared_data)


def test_deploy_run_warns_and_still_succeeds_when_the_report_record_cannot_be_written(tmp_path: Path, monkeypatch):
    from strata.integrations.errors import IntegrationError

    backend_cls, root = _report_record_solution(tmp_path, monkeypatch)
    original_put = backend_cls.put

    def _put(self, key, value, *, if_version=None):
        if key.startswith("strata/deployment-report/"):
            raise IntegrationError("store unavailable")
        return original_put(self, key, value, if_version=if_version)

    monkeypatch.setattr(backend_cls, "put", _put)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    diagnostics = deploy_run(_context(root), "app", build_path)

    assert diagnostics.ok, diagnostics.messages()
    assert any(
        warning.code == "report_store_record" and "store unavailable" in warning.message
        for warning in diagnostics.warnings
    )
    assert "strata/step-outputs/app/apply_infra" in backend_cls.shared_data


@pytest.mark.slow
def test_deploy_run_destroy_marks_the_report_record_destroyed(tmp_path: Path, monkeypatch):
    backend_cls, root = _report_record_solution(tmp_path, monkeypatch)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)
    assert deploy_run(_context(root), "app", build_path).ok

    diagnostics = deploy_run(_context(root), "app", build_path, force=True, destroy=True)

    assert diagnostics.ok, diagnostics.messages()
    report = json.loads(backend_cls.shared_data["strata/deployment-report/app/apply_infra"][0])
    assert report.keys() == {"destroyed_at"}


@pytest.mark.slow
def test_build_run_estimates_the_report_record_and_warns_near_the_limit(tmp_path: Path, monkeypatch):
    backend_cls, root = _report_record_solution(tmp_path, monkeypatch)
    monkeypatch.setattr(backend_cls, "MAX_VALUE_BYTES", 10_000, raising=False)
    long_outputs = "".join(f'output "o{i}" {{\n  value = "x"\n  description = "{"d" * 400}"\n}}\n' for i in range(21))
    (root / "infra_a" / "main.tf").write_text(long_outputs, encoding="utf-8")
    steps: list[str] = []

    diagnostics = build_run(_context(root), "app", tmp_path / "build", on_step=steps.append)

    assert any(
        "step 'apply_infra': 21 output(s) declared, 0 secret(s) used, report record" in step for step in steps
    ), steps
    assert any(
        warning.code == "report_record_size" and "close to the 10000 bytes" in warning.message
        for warning in diagnostics.warnings
    ), diagnostics.messages()
    assert not any(key.startswith("strata/") for key in backend_cls.shared_data)  # build never writes


@pytest.mark.slow
def test_deploy_run_records_the_secrets_a_compose_step_used(tmp_path: Path, monkeypatch, _capture):
    """The scan reads the built docker-compose.yml, whose `${secret:KEY}` tokens a deploy leaves as they are."""
    backend_cls = _register_fake_output_store_backend(monkeypatch)
    root = _compose_solution(tmp_path)
    _write(
        root,
        "environment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: environment\nmeta:\n  name: prd\nspec:\n"
        "  secrets:\n    - key: DB_PWD\n      store: environment\n      value: APP_DB_PWD\n"
        "    - key: UNUSED\n      store: environment\n      value: APP_UNUSED\n",
    )
    monkeypatch.setenv("APP_DB_PWD", "hunter2")
    monkeypatch.setenv("APP_UNUSED", "x")
    module = root / "module.yaml"
    module.write_text(
        module.read_text(encoding="utf-8").replace(
            "image: portainer/portainer-ce\n",
            "image: portainer/portainer-ce\n"
            "      environment:\n        - key: DB_PASSWORD\n          value: ${secret:DB_PWD}\n",
            1,
        ),
        encoding="utf-8",
    )
    workspace = root / "workspace.yaml"
    workspace.write_text(
        workspace.read_text(encoding="utf-8").replace(
            "spec:\n  providers:", "spec:\n  output_store: fake-output-store\n  providers:"
        ),
        encoding="utf-8",
    )
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert diagnostics.ok, diagnostics.messages()
    assert "${secret:DB_PWD}" not in (build_path / "apps" / "docker-compose.deploy.yml").read_text(encoding="utf-8")
    report = json.loads(backend_cls.shared_data["strata/deployment-report/app/deploy_apps"][0])
    assert [secret["k"] for secret in report["secrets"]] == ["DB_PWD"]
    assert "hunter2" not in json.dumps(report)


def test_build_run_skips_the_report_estimate_with_a_warning_when_the_output_store_cannot_be_resolved(
    tmp_path: Path, monkeypatch
):
    """The estimate is best-effort: an output store type installed only on the deploy runner must not fail the
    build that only wanted to size a record."""
    import strata.controllers.build_controller as build_module
    from strata.utils.errors import UsageError

    _, root = _report_record_solution(tmp_path, monkeypatch)

    def _unknown_type(index, workspace):
        raise UsageError("Integration type 'fake-output-store' is not installed.")

    monkeypatch.setattr(build_module, "resolve_output_store_integration", _unknown_type)
    steps: list[str] = []

    diagnostics = build_run(_context(root), "app", tmp_path / "build", on_step=steps.append)

    assert diagnostics.ok, diagnostics.messages()
    assert [w.code for w in diagnostics.warnings if w.code == "report_estimate_skipped"] == ["report_estimate_skipped"]
    assert not any("report record" in step for step in steps), steps


@pytest.mark.slow
def test_a_compose_deploy_after_a_dry_run_still_delivers_its_secrets(tmp_path: Path, monkeypatch):
    """`deploy run --dry-run` then `deploy run` on one build: the second must not start from the first's
    resolved docker-compose.yml, where `${secret:DB_PWD}` is already `${DB_PWD}` and no token is left."""
    root = _compose_solution(tmp_path)
    _write(
        root,
        "environment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: environment\nmeta:\n  name: prd\nspec:\n"
        "  secrets:\n    - key: DB_PWD\n      store: environment\n      value: APP_DB_PWD\n",
    )
    monkeypatch.setenv("APP_DB_PWD", "hunter2")
    module = root / "module.yaml"
    module.write_text(
        module.read_text(encoding="utf-8").replace(
            "image: portainer/portainer-ce\n",
            "image: portainer/portainer-ce\n"
            "      environment:\n        - key: DB_PASSWORD\n          value: ${secret:DB_PWD}\n",
            1,
        ),
        encoding="utf-8",
    )
    calls: list[tuple[list[str], dict[str, str] | None]] = []

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        calls.append((list(args), env))
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module, "run_command", _fake_run_command)
    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    assert deploy_run(_context(root), "app", build_path, force=True, dry_run=True).ok
    calls.clear()
    assert deploy_run(_context(root), "app", build_path, force=True).ok

    stack_deploys = [env for args, env in calls if args[:3] == ["docker", "stack", "deploy"]]
    assert len(stack_deploys) == 1
    assert (stack_deploys[0] or {}).get("DB_PWD") == "hunter2"


# ---------------------------------------------------------------------------
# ${artifact:NAME.FIELD} (docs/archive/artifact-gap-analysis.md, design 1): the artifacts' pinned
# images are in the deploy-time token map
# ---------------------------------------------------------------------------


def _write_artifact(root: Path, *, image_tag: str | None, pin: str | None = None) -> None:
    """Artifact `api` (`example/api`), and with `pin` a version `prd` pinning it (selected with `--pin prd`)."""
    tag_line = f'  image_tag: "{image_tag}"\n' if image_tag else ""
    _write(
        root,
        "artifact.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: artifact\nmeta:\n  name: api\n"
        f"spec:\n  image_name: example/api\n{tag_line}",
    )
    if pin is not None:
        _write(
            root,
            "version.yaml",
            "apiVersion: strata.huybrechts.xyz/v2\nkind: version\nmeta:\n  name: prd\n"
            f'spec:\n  pins:\n    artifacts:\n      api: "{pin}"\n',
        )


def test_deploy_run_resolves_an_artifact_tag_in_a_backend(tmp_path: Path, _capture):
    root = _backend_key_solution(tmp_path, "${artifact:api.image_tag}.tfstate")
    _write_artifact(root, image_tag="1.0.0")
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert diagnostics.ok, diagnostics.messages()
    assert "key=1.0.0.tfstate" in _init_call(_capture)


def test_deploy_run_applies_the_pin_to_an_artifact_token(tmp_path: Path, _capture, monkeypatch):
    """`--pin` picks the version. The token map is built once for the run, logging its pins, not once per step;
    the audit manifest's `effective_images()` re-derives the tag without logging it again."""
    import strata.controllers.deploy_controller as deploy_controller

    builds: list[bool] = []
    real = deploy_controller.artifact_token_values

    def _spy(index, deployment, *, log: bool = False):
        builds.append(log)
        return real(index, deployment, log=log)

    monkeypatch.setattr(deploy_controller, "artifact_token_values", _spy)
    root = _backend_key_solution(tmp_path, "${artifact:api.image_tag}.tfstate")
    _write_artifact(root, image_tag="1.0.0", pin="2.0.0")
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path, pin="prd")

    import strata.controllers.artifact_tokens as artifact_tokens

    logged: list[str] = []
    monkeypatch.setattr(artifact_tokens, "log_pin_applied", lambda _category, name, *_args: logged.append(name))
    diagnostics = deploy_run(_context(root), "app", build_path, force=True, pin="prd")

    assert diagnostics.ok, diagnostics.messages()
    assert "key=2.0.0.tfstate" in _init_call(_capture)
    assert builds == [True]
    assert logged == ["api"], "the pin is logged once for the run: not per step, not again by the audit manifest"


def test_deploy_run_reports_an_untagged_artifact_before_running_anything(tmp_path: Path, _capture):
    """`deploy run` does not run `validate`, so a tag that is missing for this deployment fails here, cleanly."""
    root = _backend_key_solution(tmp_path, "${artifact:api.image_tag}.tfstate")
    _write_artifact(root, image_tag=None)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert not diagnostics.ok
    assert "${artifact:api.image_tag}" in diagnostics.messages()[0]
    assert "has no image_tag" in diagnostics.messages()[0]
    assert _capture == []


@pytest.mark.slow
def test_deploy_run_resolves_an_artifact_token_in_a_compose_module(tmp_path: Path, _capture):
    root = _compose_solution(tmp_path)
    _write_artifact(root, image_tag="1.0.0")
    module = root / "module.yaml"
    module.write_text(
        module.read_text(encoding="utf-8").replace(
            "image: portainer/portainer-ce\n",
            "image: portainer/portainer-ce\n"
            "      environment:\n        - key: API_IMAGE\n          value: ${artifact:api.image_ref}\n",
            1,
        ),
        encoding="utf-8",
    )
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert diagnostics.ok, diagnostics.messages()
    compose_text = (build_path / "apps" / "docker-compose.deploy.yml").read_text(encoding="utf-8")
    assert "example/api:1.0.0" in compose_text
    assert "${artifact:" not in compose_text


@pytest.mark.slow
def test_deploy_run_delivers_a_pinned_artifact_to_a_helm_chart_through_its_values(tmp_path: Path, _capture):
    """Design 2 (docs/archive/artifact-gap-analysis.md): the chart's own keys, the deployment's pin."""
    root = _helm_solution(tmp_path)
    _write_artifact(root, image_tag="1.0.0", pin="2.0.0")
    module = root / "module.yaml"
    module.write_text(
        module.read_text(encoding="utf-8").replace(
            "  services:\n    - name: server\n",
            "  services:\n    - name: server\n      artifact: api\n"
            "  configuration:\n    image:\n"
            '      repository: "${artifact:api.image_name}"\n      tag: "${artifact:api.image_tag}"\n',
            1,
        ),
        encoding="utf-8",
    )
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path, pin="prd")

    diagnostics = deploy_run(_context(root), "app", build_path, force=True, pin="prd")

    assert diagnostics.ok, diagnostics.messages()
    values = yaml.safe_load((build_path / "apps" / "auth" / "strata-values.yaml").read_text(encoding="utf-8"))
    assert values["image"] == {"repository": "example/api", "tag": "2.0.0"}


# ---------------------------------------------------------------------------
# A Helm module's pins come from the build (docs/design/helm-chart-deployment.md, "Version pins at deploy")
# ---------------------------------------------------------------------------


def _helm_solution_with_version(tmp_path: Path) -> Path:
    root = _helm_solution(tmp_path)
    _write(
        root,
        "version.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: version\nmeta:\n  name: prd\nspec:\n  pins: {}\n",
    )
    return root


def test_deploy_run_refuses_a_pin_the_helm_build_was_not_made_with(tmp_path: Path, _capture):
    """The chart would install the build's versions while the run and its audit record name `--pin prd`."""
    root = _helm_solution_with_version(tmp_path)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True, pin="prd")

    [error] = diagnostics.errors
    assert error.code == "build_version_mismatch"
    assert error.message.startswith("This deploy uses --pin prd, but the build was made with no version.")
    assert "apps/auth" in error.message and "strata build run --pin prd" in error.message
    assert _capture == [], "nothing runs before the check"


@pytest.mark.slow
def test_deploy_run_takes_the_pin_the_helm_build_was_made_with(tmp_path: Path, _capture):
    root = _helm_solution_with_version(tmp_path)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path, pin="prd")

    diagnostics = deploy_run(_context(root), "app", build_path, force=True, pin="prd", stop_after="setup")

    assert "build_version_mismatch" not in [d.code for d in diagnostics.items]
    assert diagnostics.ok, diagnostics.messages()


@pytest.mark.slow
def test_deploy_run_catches_a_version_document_edited_after_the_helm_build(tmp_path: Path, _capture):
    """docs/design/version-composition.md V8: same `--pin`, but the artifact pin the chart's values got at build time
    changed since; compared by value against the build's `version.yaml`."""
    root = _helm_solution(tmp_path)
    _write_artifact(root, image_tag="1.0.0", pin="2.0.0")
    module = root / "module.yaml"
    module.write_text(
        module.read_text(encoding="utf-8").replace(
            "  services:\n    - name: server\n",
            "  services:\n    - name: server\n      artifact: api\n"
            "  configuration:\n    image:\n"
            '      repository: "${artifact:api.image_name}"\n      tag: "${artifact:api.image_tag}"\n',
            1,
        ),
        encoding="utf-8",
    )
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path, pin="prd")
    built = yaml.safe_load((build_path / "version.yaml").read_text(encoding="utf-8"))
    assert built["spec"]["pins"]["artifacts"] == {"api": {"version": "2.0.0"}}
    _write_artifact(root, image_tag="1.0.0", pin="2.1.0")

    diagnostics = deploy_run(_context(root), "app", build_path, force=True, pin="prd")

    [error] = diagnostics.errors
    assert error.code == "build_version_mismatch"
    assert error.message.startswith("artifacts/api is '2.1.0' now (prd) but '2.0.0' in the build.")
    assert _capture == [], "nothing runs before the check"


def test_a_destroy_is_not_held_to_the_builds_version(tmp_path: Path, _capture):
    """Uninstalling a release does not depend on the versions it was installed with."""
    root = _helm_solution_with_version(tmp_path)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)

    diagnostics = deploy_run(_context(root), "app", build_path, destroy=True, smoke_test=True, pin="prd")

    assert "build_version_mismatch" not in [d.code for d in diagnostics.items]


def _build(tmp_path: Path, resolved: str | None, *, helm: bool = True) -> Path:
    build_path = tmp_path / "build"
    build_path.mkdir()
    if resolved is not None:
        (build_path / "resolved.yaml").write_text(resolved, encoding="utf-8")
    if helm:
        (build_path / "apps" / "auth").mkdir(parents=True)
        (build_path / "apps" / "auth" / "meta.yaml").write_text("releaseName: auth\n", encoding="utf-8")
    return build_path


@pytest.mark.parametrize(
    ("resolved", "helm", "version"),
    [
        ("version: prd\n", True, "prd"),
        ("version: null\n", True, None),
        ("version: prd\n", False, "acc"),
        ("variables: []\n", True, "acc"),
        (None, True, "acc"),
        ("[not, a, mapping]\n", True, "acc"),
    ],
    ids=["same", "both-none", "no-helm-module", "build-before-the-key", "no-resolved-yaml", "not-a-mapping"],
)
@pytest.mark.slow
def test_check_build_version_has_nothing_to_report(tmp_path: Path, resolved, helm, version):
    assert (
        check_build_version(_build(tmp_path, resolved, helm=helm), _version(version), pinned_by_flag=True).items == []
    )


def _version(name: str | None, **pins: str) -> VersionModel | None:
    """A version document named `name` with `charts` pins, or `None`."""
    if name is None:
        return None
    return VersionModel.model_validate({"meta": {"name": name}, "spec": {"pins": {"charts": pins} if pins else {}}})


def test_check_build_version_names_a_changed_spec_version(tmp_path: Path):
    """Without `--pin`, the deployment's own `spec.version` changed since the build."""
    build_path = _build(tmp_path, "version: prd-1\n")

    [error] = check_build_version(build_path, _version("prd-2"), pinned_by_flag=False).errors

    assert error.message.startswith("This deploy uses version 'prd-2', but the build was made with version 'prd-1'.")
    assert "strata build run --pin prd-2" in error.message


def _write_built_version(build_path: Path, **charts: str) -> None:
    (build_path / "version.yaml").write_text(
        yaml.safe_dump({"kind": "version", "meta": {"name": "auth-prd"}, "spec": {"pins": {"charts": charts}}}),
        encoding="utf-8",
    )


def test_check_build_version_compares_values_with_the_builds_version_file(tmp_path: Path):
    """docs/design/version-composition.md V8: same document name, but its chart pin was edited after the build."""
    build_path = _build(tmp_path, "version: prd\n")
    _write_built_version(build_path, auth="1.0.0")

    [error] = check_build_version(build_path, _version("prd", auth="1.1.0"), pinned_by_flag=False).errors

    assert error.code == "build_version_mismatch"
    assert error.message.startswith("charts/auth is '1.1.0' now (prd) but '1.0.0' in the build.")


def test_check_build_version_by_value_passes_when_the_values_agree(tmp_path: Path):
    """A different list of documents is fine when the pins the build applied are the same values."""
    build_path = _build(tmp_path, "version: [prd-core, prd-auth]\n")
    _write_built_version(build_path, auth="1.0.0")

    assert check_build_version(build_path, _version("prd-rc", auth="1.0.0"), pinned_by_flag=True).items == []


def test_check_build_version_ignores_a_pin_on_a_target_the_deployment_does_not_use(tmp_path: Path):
    """A shared document pins `charts/other` for another product; the build left it out of `version.yaml`."""
    build_path = _build(tmp_path, "version: [prd-core, prd-auth]\n")
    _write_built_version(build_path, auth="1.0.0")

    found = check_build_version(
        build_path,
        _version("datahub-prd", auth="1.0.0", other="9.9.9"),
        pinned_by_flag=False,
        targets={("charts", "auth")},
    )

    assert found.items == []


def test_check_build_version_by_value_names_a_pin_the_deploy_dropped(tmp_path: Path):
    build_path = _build(tmp_path, "version: prd\n")
    _write_built_version(build_path, auth="1.0.0")

    [error] = check_build_version(build_path, _version("other"), pinned_by_flag=True).errors

    assert "charts/auth is not pinned now but '1.0.0' in the build." in error.message
    assert error.hint == "Rebuild (strata build run --pin other), or deploy what the build holds."
