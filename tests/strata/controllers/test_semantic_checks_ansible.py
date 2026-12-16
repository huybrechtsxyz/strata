#!/usr/bin/env python3
"""Tests for the Ansible provisioner checks `strata validate` runs (`_check_ansible_provisioners`, ADR-0070)."""

from typing import Any

from strata.controllers.semantic_checks import _check_ansible_provisioners
from strata.models.workspace_model import WorkspaceModel


def _workspace(ansible: dict[str, Any] | None = None, **provisioner: Any) -> WorkspaceModel:
    entry: dict[str, Any] = {"name": "config", "tool": "ansible", "source": {"source_path": "ansible"}, **provisioner}
    if ansible is not None:
        entry["ansible"] = {"playbook": "site.yml", **ansible}
    return WorkspaceModel.model_validate(
        {
            "meta": {"name": "haven"},
            "spec": {
                "providers": ["hetzner"],
                "provisioners": [entry],
                "resources": [
                    {"name": "hearth", "resource": "vm"},
                    {"name": "forge", "resource": "vm"},
                    {"name": "bucket", "resource": "bucket"},
                ],
                "topology": [
                    {"name": "hosts", "type": "compose", "components": [{"resource": "hearth"}, {"resource": "forge"}]}
                ],
                "execution": [{"name": "configure", "provisioner": "config", "topologies": ["hosts"]}],
            },
        }
    )


def _codes(workspace: WorkspaceModel) -> dict[str, str]:
    found = _check_ansible_provisioners(workspace)
    return {
        **{d.code: "warning" for d in found.warnings if d.code},
        **{d.code: "error" for d in found.errors if d.code},
    }


def test_every_targeted_resource_with_an_address_is_clean():
    workspace = _workspace({"hosts": {"hearth": {"address": "a"}, "forge": {"address": "b"}}})
    assert _codes(workspace) == {}


def test_a_targeted_resource_without_an_address_is_an_error():
    found = _check_ansible_provisioners(_workspace({"hosts": {"hearth": {"address": "a"}}}))
    assert [d.code for d in found.errors] == ["ansible_host_missing"]
    assert "'forge'" in found.errors[0].message


def test_a_host_for_an_unknown_resource_is_an_error():
    workspace = _workspace(
        {"hosts": {"hearth": {"address": "a"}, "forge": {"address": "b"}, "ghost": {"address": "c"}}}
    )
    assert _codes(workspace) == {"ansible_host_unknown": "error"}


def test_a_host_no_step_targets_is_a_warning():
    workspace = _workspace(
        {"hosts": {"hearth": {"address": "a"}, "forge": {"address": "b"}, "bucket": {"address": "c"}}}
    )
    assert _codes(workspace) == {"ansible_host_unused": "warning"}


def test_a_local_target_or_own_inventory_is_not_checked_for_hosts():
    assert _codes(_workspace({"target": "local"})) == {}
    assert _codes(_workspace({"inventory": "azure_rm.yml"})) == {}


def test_properties_is_deprecated():
    assert _codes(_workspace(None, properties={"playbook": "site.yml"})) == {"ansible_properties_deprecated": "warning"}
    found = _check_ansible_provisioners(_workspace({"target": "local"}, properties={"playbook": "site.yml"}))
    assert "Remove it" in found.warnings[0].message
