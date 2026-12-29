#!/usr/bin/env python3
"""`deploy` passes a step's `var_files` to Terraform (docs/work/central-config-repositories.md, D4 and D5).

Each Terraform command is recorded instead of run, so these tests read the `-var-file` flags off the commands.
"""

import json
from pathlib import Path

import pytest

from strata.controllers.build_controller import build_run
from strata.controllers.deploy_controller import deploy_run
from strata.controllers.deploy_stage_log import StageLog
from strata.controllers.deployment_steps import deployment_steps
from strata.controllers.solution_context import open_solution
from strata.integrations.terraform import TerraformIntegration
from strata.utils.diagnostics import Diagnostics
from strata.utils.transport import CommandResult

_FLAGS = [
    "-var-file",
    "../assets/shared/shared.tfvars",
    "-var-file",
    "../assets/deployment_files/deployment.tfvars",
]


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _solution(tmp_path: Path, *, tool: str = "terraform") -> Path:
    """Two central config repositories as folders of the solution, one deployment in each."""
    root = tmp_path / "sln"
    _write(root / "strata.yaml", "apiVersion: strata.huybrechts.xyz/v2\nkind: solution\nmeta:\n  name: s\nspec: {}\n")
    _write(root / "infra" / "main.tf", 'variable "size" { type = string }\n')
    _write(root / "platform" / "shared.tfvars", 'network = "hub"\n')
    _write(root / "central1" / "acme" / "001" / "deployment.tfvars", 'size = "small"\n')
    _write(root / "central2" / "acme" / "002" / "deployment.tfvars", 'size = "large"\n')
    documents = f"""apiVersion: strata.huybrechts.xyz/v2
kind: provider
meta: {{ name: p1 }}
spec: {{ type: local, region: local }}
---
apiVersion: strata.huybrechts.xyz/v2
kind: resource
meta: {{ name: r1 }}
spec: {{ provider_type: local, resource_type: server, category: compute }}
---
apiVersion: strata.huybrechts.xyz/v2
kind: environment
meta: {{ name: prd }}
spec: {{}}
---
apiVersion: strata.huybrechts.xyz/v2
kind: asset
meta: {{ name: shared-files }}
spec: {{ source_path: platform }}
---
apiVersion: strata.huybrechts.xyz/v2
kind: asset
meta: {{ name: central1-files }}
spec: {{ source_path: "central1/{{customer}}/{{sequence}}" }}
---
apiVersion: strata.huybrechts.xyz/v2
kind: asset
meta: {{ name: central2-files }}
spec: {{ source_path: "central2/{{customer}}/{{sequence}}" }}
---
apiVersion: strata.huybrechts.xyz/v2
kind: workspace
meta: {{ name: main }}
spec:
  providers: [p1]
  resources: [{{ name: r1, resource: r1 }}]
  provisioners:
    - {{ name: tf_main, tool: {tool}, source: {{ source_path: infra }} }}
  assets:
    - {{ slot: shared, asset: shared-files }}
    - {{ slot: deployment_files, asset: central1-files }}
  execution:
    - name: apply_infra
      provisioner: tf_main
      resources: [r1]
      assets: [shared, deployment_files]
      var_files: [shared/shared.tfvars, deployment_files/deployment.tfvars]
---
apiVersion: strata.huybrechts.xyz/v2
kind: deployment
meta: {{ name: app }}
spec:
  workspace: main
  environments: [prd]
  properties: {{ customer: acme, sequence: "001" }}
---
apiVersion: strata.huybrechts.xyz/v2
kind: deployment
meta: {{ name: app2 }}
spec:
  workspace: main
  environments: [prd]
  properties: {{ customer: acme, sequence: "002" }}
  assets:
    - {{ slot: deployment_files, asset: central2-files }}
"""
    _write(root / "documents.yaml", documents)
    return root


def _context(root: Path):
    context = open_solution(root)
    assert context.ok, context.diagnostics.messages()
    return context


def _built(tmp_path: Path, deployment: str = "app", **solution) -> tuple[Path, Path]:
    root = _solution(tmp_path, **solution)
    build_path = tmp_path / "build" / deployment
    diagnostics = build_run(_context(root), deployment, build_path)
    assert diagnostics.ok, diagnostics.messages()
    return root, build_path


@pytest.fixture(autouse=True)
def _show_answers_a_plan(monkeypatch):
    """`terraform show -json` must print a plan with a change, or the apply is skipped as empty."""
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
    """Every tool command succeeds without a real binary; each one's arguments are recorded, in order."""
    calls: list[list[str]] = []

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        calls.append(list(args))
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module, "run_command", _fake_run_command)
    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")
    return calls


def _call(calls: list[list[str]], command: str) -> list[str]:
    return next(call for call in calls if call[1] == command)


def _var_file_flags(call: list[str]) -> list[str]:
    return [arg for i, arg in enumerate(call) if arg == "-var-file" or (i and call[i - 1] == "-var-file")]


@pytest.mark.parametrize("tool", ["terraform", "opentofu"])
def test_deploy_run_plans_with_the_var_files_in_order_and_applies_the_saved_plan(tmp_path: Path, _capture, tool: str):
    root, build_path = _built(tmp_path, tool=tool)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert diagnostics.ok, diagnostics.messages()
    assert _var_file_flags(_call(_capture, "plan")) == _FLAGS
    assert _var_file_flags(_call(_capture, "apply")) == []
    assert _var_file_flags(_call(_capture, "init")) == []
    assert _var_file_flags(_call(_capture, "validate")) == []


def test_the_paths_reach_the_files_from_the_step_root(tmp_path: Path, _capture):
    root, build_path = _built(tmp_path)

    deploy_run(_context(root), "app", build_path, force=True)

    flags = _var_file_flags(_call(_capture, "plan"))
    step_root = build_path / "infra"
    assert [(step_root / path).resolve().read_text(encoding="utf-8") for path in flags[1::2]] == [
        'network = "hub"\n',
        'size = "small"\n',
    ]


def test_a_dry_run_plans_with_the_var_files(tmp_path: Path, _capture):
    root, build_path = _built(tmp_path)

    diagnostics = deploy_run(_context(root), "app", build_path, dry_run=True)

    assert diagnostics.ok, diagnostics.messages()
    assert _var_file_flags(_call(_capture, "plan")) == _FLAGS


def test_deploy_apply_uses_the_saved_plan_without_var_files(tmp_path: Path, _capture):
    """`deploy apply` applies the plan `deploy plan` made, which already holds the variables."""
    root, build_path = _built(tmp_path)
    deploy_run(_context(root), "app", build_path, dry_run=True)
    (build_path / "infra" / "apply_infra.tfplan").write_text("plan", encoding="utf-8")
    # The saved plan holds the variables, so applying it needs the files no more.
    (build_path / "assets" / "deployment_files" / "deployment.tfvars").unlink()
    _capture.clear()

    diagnostics = deploy_run(_context(root), "app", build_path, force=True, use_saved_plan=True)

    assert diagnostics.ok, diagnostics.messages()
    assert [call[1] for call in _capture if call[1] in ("plan", "apply")] == ["apply"]
    assert _var_file_flags(_call(_capture, "apply")) == []


def test_a_destroy_preview_and_a_destroy_get_the_var_files(tmp_path: Path, _capture):
    root, build_path = _built(tmp_path)

    preview = deploy_run(_context(root), "app", build_path, destroy=True, dry_run=True)
    assert preview.ok, preview.messages()
    plan = _call(_capture, "plan")
    assert "-destroy" in plan
    assert _var_file_flags(plan) == _FLAGS

    _capture.clear()
    destroyed = deploy_run(_context(root), "app", build_path, destroy=True, force=True)
    assert destroyed.ok, destroyed.messages()
    assert _var_file_flags(_call(_capture, "destroy")) == _FLAGS


def test_a_deployment_that_rebinds_the_slot_gets_its_own_repositorys_file(tmp_path: Path, _capture):
    root, build_path = _built(tmp_path, deployment="app2")

    deploy_run(_context(root), "app2", build_path, force=True)

    flags = _var_file_flags(_call(_capture, "plan"))
    assert (build_path / "infra" / flags[3]).resolve().read_text(encoding="utf-8") == 'size = "large"\n'


def test_a_file_gone_from_the_build_stops_the_step_before_terraform_runs(tmp_path: Path, _capture):
    root, build_path = _built(tmp_path)
    (build_path / "assets" / "deployment_files" / "deployment.tfvars").unlink()

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert not diagnostics.ok
    assert [d.code for d in diagnostics.errors] == ["var_file_missing"]
    assert _capture == []


def test_the_manifest_stage_records_the_var_files_as_the_workspace_lists_them(tmp_path: Path, _capture):
    root, build_path = _built(tmp_path)
    log = StageLog()

    diagnostics = deploy_run(_context(root), "app", build_path, force=True, stage_log=log)

    [stage] = log.stages(diagnostics)
    assert stage.var_files == ["shared/shared.tfvars", "deployment_files/deployment.tfvars"]
    assert stage.model_dump(exclude_none=True)["var_files"] == stage.var_files


def test_a_step_without_var_files_leaves_them_out_of_its_stage():
    log = StageLog()
    log.begin("apply_infra")
    log.finish()

    [stage] = log.stages(Diagnostics())
    assert stage.var_files is None


def test_deploy_steps_lists_each_steps_var_files_in_order(tmp_path: Path):
    result = deployment_steps(_context(_solution(tmp_path)), "app")

    [row] = result.steps
    assert row.var_files == ["shared/shared.tfvars", "deployment_files/deployment.tfvars"]
    assert result.to_data()["steps"][0]["var_files"] == row.var_files
