#!/usr/bin/env python3
"""The shape of a step's `var_files` entries (docs/work/central-config-repositories.md, D2)."""

import pytest
from pydantic import ValidationError

from strata.models.provisioning_model import ProvisioningStepModel


def _step(var_files: list[str] | None) -> ProvisioningStepModel:
    return ProvisioningStepModel.model_validate(
        {
            "name": "stack",
            "provisioner": "stack",
            "resources": ["platform"],
            "assets": ["deployment_files", "shared"],
            "var_files": var_files,
        }
    )


def test_var_files_is_optional():
    assert _step(None).var_files is None


def test_entries_keep_their_order():
    entries = ["shared/shared.tfvars", "deployment_files/deployment.tfvars", "deployment_files/switches.tfvars"]
    assert _step(entries).var_files == entries


def test_a_file_in_a_subfolder_of_the_slot_is_accepted():
    assert _step(["deployment_files/terraform/deployment.tfvars.json"]).var_files == [
        "deployment_files/terraform/deployment.tfvars.json"
    ]


def test_a_file_name_with_two_dots_is_not_traversal():
    assert _step(["deployment_files/archive..tfvars"]).var_files == ["deployment_files/archive..tfvars"]


@pytest.mark.parametrize(
    ("entry", "problem"),
    [
        ("deployment.tfvars", "names no file"),
        ("deployment_files/", "empty"),
        ("/deployment_files/deployment.tfvars", "is absolute"),
        ("C:/deployment_files/deployment.tfvars", "is absolute"),
        ("deployment_files\\deployment.tfvars", "uses '\\'"),
        ("deployment_files/../secrets.tfvars", "'..'"),
        ("deployment_files/./deployment.tfvars", "'.'"),
        ("deployment_files//deployment.tfvars", "empty"),
        ("Deployment_Files/deployment.tfvars", "not a slot name"),
        ("deployment_files/*.tfvars", "wildcard"),
        ("deployment_files/deployment.tfvar?", "wildcard"),
        ("deployment_files/[ab].tfvars", "wildcard"),
    ],
)
def test_an_entry_that_is_not_slot_and_path_is_refused(entry: str, problem: str):
    with pytest.raises(ValidationError) as raised:
        _step([entry])

    message = str(raised.value)
    assert "var_files entry" in message
    assert problem in message


def test_an_entry_listed_twice_is_refused():
    with pytest.raises(ValidationError, match="appears more than once"):
        _step(["deployment_files/deployment.tfvars", "deployment_files/deployment.tfvars"])


def test_every_bad_entry_is_reported_at_once():
    with pytest.raises(ValidationError) as raised:
        _step(["deployment.tfvars", "deployment_files/*.tfvars"])

    message = str(raised.value)
    assert "names no file" in message
    assert "wildcard" in message
