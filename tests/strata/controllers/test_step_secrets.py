#!/usr/bin/env python3
"""Tests for `step_secret_keys()` (docs/design/deployment-documentation.md, section 1): which declared secrets a
non-container step used, per delivery path."""

from pathlib import Path

from strata.controllers.step_secrets import step_secret_keys
from strata.integrations.ansible import AnsibleIntegration
from strata.integrations.script import ScriptIntegration
from strata.integrations.terraform import TerraformIntegration
from strata.models.provisioning_model import ProvisionerModel

_DECLARED = {"A", "B", "C", "D"}


def _provisioner(**spec) -> ProvisionerModel:
    return ProvisionerModel.model_validate({"name": "p", "source": {"source_path": "src"}, **spec})


def test_terraform_counts_payload_and_backend_tokens_and_declared_variables(tmp_path: Path):
    (tmp_path / "variables.tf").write_text('variable "C" {}\nvariable "not_a_secret" {}\n', encoding="utf-8")
    provisioner = _provisioner(tool="terraform", backend={"type": "local", "configuration": {"key": "${secret:B}"}})

    keys, every = step_secret_keys(
        provisioner=provisioner,
        integration=TerraformIntegration(),
        path=tmp_path,
        declared=_DECLARED,
        root=tmp_path,
        payload={"resources": {"r1": {"tags": {"x": "${secret:A}"}}}},
    )

    assert (keys, every) == ({"A", "B", "C"}, False)


def test_an_ansible_step_uses_the_secrets_its_vars_hosts_and_ssh_name(tmp_path: Path):
    """ADR-0070: declared values only; the payload file holds sentinels, never a secret."""
    provisioner = _provisioner(
        tool="ansible",
        ansible={
            "playbook": "site.yml",
            "hosts": {"vm": {"address": "x", "vars": {"ansible_password": "${secret:B}"}}},
            "ssh": {"private_key": "${secret:C}"},
            "vars": {"passphrase": "${secret:A}", "plain": "x"},
        },
    )
    keys, every = step_secret_keys(
        provisioner=provisioner,
        integration=AnsibleIntegration(),
        path=tmp_path,
        declared=_DECLARED,
        root=tmp_path,
        payload={"resources": {"r1": {"tags": {"x": "${secret:D}"}}}},
    )
    assert (keys, every) == ({"A", "B", "C"}, False)


def test_an_ansible_step_counts_only_the_hosts_it_targets(tmp_path: Path):
    provisioner = _provisioner(
        tool="ansible",
        ansible={
            "playbook": "site.yml",
            "hosts": {
                "web": {"address": "x", "vars": {"ansible_password": "${secret:A}"}},
                "db": {"address": "y", "vars": {"ansible_password": "${secret:B}"}},
            },
        },
    )
    keys, _ = step_secret_keys(
        provisioner=provisioner,
        integration=AnsibleIntegration(),
        path=tmp_path,
        declared=_DECLARED,
        root=tmp_path,
        resources={"web"},
    )
    assert keys == {"A"}


def test_a_script_without_values_receives_every_secret(tmp_path: Path):
    provisioner = _provisioner(tool="script", script={"file": "run.py"})
    keys, every = step_secret_keys(
        provisioner=provisioner, integration=ScriptIntegration(), path=tmp_path, declared=_DECLARED, root=tmp_path
    )
    assert (keys, every) == (_DECLARED, True)


def test_a_script_with_values_uses_the_listed_keys_and_its_args(tmp_path: Path):
    provisioner = _provisioner(
        tool="script", script={"file": "run.py", "args": ["--pwd", "${secret:D}"], "values": ["A", "NOT_SECRET"]}
    )
    keys, every = step_secret_keys(
        provisioner=provisioner, integration=ScriptIntegration(), path=tmp_path, declared=_DECLARED, root=tmp_path
    )
    assert (keys, every) == ({"A", "D"}, False)


def test_an_output_template_adds_the_secrets_it_reads_or_all_when_dynamic(tmp_path: Path):
    (tmp_path / "static.j2").write_text("{{ secrets.B }}", encoding="utf-8")
    (tmp_path / "dynamic.j2").write_text("{% for k, v in secrets.items() %}{{ k }}{% endfor %}", encoding="utf-8")

    def _run(template: str):
        return step_secret_keys(
            provisioner=_provisioner(tool="terraform", output={"template": template}),
            integration=TerraformIntegration(),
            path=tmp_path,
            declared=_DECLARED,
            root=tmp_path,
            payload={},
        )

    assert _run("static.j2") == ({"B"}, False)
    assert _run("dynamic.j2") == (_DECLARED, True)
