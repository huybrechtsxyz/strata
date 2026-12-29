#!/usr/bin/env python3
"""The `var_files` checks `strata validate` runs (`_check_var_files`, docs/work/central-config-repositories.md, D7)."""

from typing import Any

import pytest

from strata.controllers.semantic_checks import _check_var_files
from strata.models.workspace_model import WorkspaceModel


def _workspace(*, tool: str = "terraform", var_files: list[str], assets: list[str] | None = None) -> WorkspaceModel:
    step: dict[str, Any] = {"name": "stack", "provisioner": "stack", "resources": ["platform"], "var_files": var_files}
    if assets is not None:
        step["assets"] = assets
    provisioner: dict[str, Any] = {"name": "stack", "tool": tool, "source": {"source_path": "stack"}}
    if tool == "ansible":
        provisioner["ansible"] = {"playbook": "site.yml", "target": "local"}
    if tool == "script":
        provisioner["script"] = {"file": "run.py"}
    return WorkspaceModel.model_validate(
        {
            "meta": {"name": "platform"},
            "spec": {
                "providers": ["cloud"],
                "provisioners": [provisioner],
                "resources": [{"name": "platform", "resource": "platform"}],
                "assets": [{"slot": "deployment_files", "asset": "central1-files"}, "shared"],
                "execution": [step],
            },
        }
    )


def _codes(workspace: WorkspaceModel) -> list[str]:
    found = _check_var_files(workspace)
    assert not found.warnings
    return [d.code for d in found.errors if d.code]


@pytest.mark.parametrize("tool", ["terraform", "opentofu"])
def test_a_terraform_family_step_with_its_slots_selected_is_clean(tool: str):
    workspace = _workspace(
        tool=tool,
        var_files=["shared/shared.tfvars", "deployment_files/deployment.tfvars"],
        assets=["deployment_files", "shared"],
    )
    assert _codes(workspace) == []


@pytest.mark.parametrize("tool", ["helm", "ansible", "script"])
def test_another_tool_cannot_take_var_files(tool: str):
    workspace = _workspace(tool=tool, var_files=["deployment_files/deployment.tfvars"], assets=["deployment_files"])

    found = _check_var_files(workspace)

    assert [d.code for d in found.errors] == ["var_files_unsupported_tool"]
    assert f"runs '{tool}'" in found.errors[0].message
    assert found.errors[0].location == "spec.execution.0.var_files"


def test_a_slot_the_step_does_not_select_is_an_error_naming_it():
    workspace = _workspace(
        var_files=["deployment_files/deployment.tfvars", "shared/shared.tfvars"], assets=["deployment_files"]
    )

    found = _check_var_files(workspace)

    assert [d.code for d in found.errors] == ["var_files_slot_not_selected"]
    assert "slot 'shared'" in found.errors[0].message
    assert found.errors[0].location == "spec.execution.0.var_files.1"


def test_a_step_with_no_assets_reports_every_entry():
    workspace = _workspace(var_files=["deployment_files/deployment.tfvars", "shared/shared.tfvars"])
    assert _codes(workspace) == ["var_files_slot_not_selected", "var_files_slot_not_selected"]


def test_a_step_without_var_files_is_not_checked():
    workspace = WorkspaceModel.model_validate(
        {
            "meta": {"name": "platform"},
            "spec": {
                "providers": ["cloud"],
                "provisioners": [{"name": "charts", "tool": "helm", "source": {"source_path": "charts"}}],
                "resources": [{"name": "platform", "resource": "platform"}],
                "execution": [{"name": "charts", "provisioner": "charts", "resources": ["platform"]}],
            },
        }
    )
    assert _codes(workspace) == []
