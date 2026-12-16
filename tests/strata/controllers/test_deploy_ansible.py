#!/usr/bin/env python3
"""`tool: ansible` through `build_run()` and `deploy_run()` (ADR-0070).

`run_command` is stubbed, so no Ansible is needed: each call records its argv, environment and a copy of the
private run files, taken while they still exist.
"""

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
import yaml

from strata.controllers.build_controller import build_run
from strata.controllers.deploy_controller import deploy_run
from strata.controllers.solution_context import open_solution
from strata.integrations.ansible import PAYLOAD_FILE, AnsibleIntegration
from strata.utils.diagnostics import Severity
from strata.utils.transport import CommandResult

MANIFEST = "apiVersion: strata.huybrechts.xyz/v2\nkind: solution\nmeta:\n  name: test-solution\nspec: {}\n"
SECRET = "b0rg-passphrase-123"
HOST_IP = "192.0.2.10"


class _AnsibleLoader(yaml.SafeLoader):
    """Reads the run files back: an `!unsafe` scalar becomes a plain string."""


_AnsibleLoader.add_constructor("!unsafe", lambda loader, node: loader.construct_scalar(node))


def _load(text: str) -> Any:
    return yaml.load(text, Loader=_AnsibleLoader)  # noqa: S506 - SafeLoader subclass


def _write(root: Path, relative: str, content: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _context(root: Path):
    context = open_solution(root)
    assert context.ok, context.diagnostics.messages()
    return context


def _solution(tmp_path: Path, ansible: str, *, deployment_extra: str = "") -> Path:
    """One Ansible step over resource `vm` in topology `hosts`; `ansible` is the provisioner's `ansible:` block."""
    root = tmp_path / "sln"
    _write(root, "strata.yaml", MANIFEST)
    _write(root, "ansible/site.yml", "- hosts: all\n  tasks: []\n")
    _write(
        root,
        "provider.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: provider\nmeta:\n  name: p1\nspec:\n  type: local\n  region: local\n",
    )
    _write(
        root,
        "resource.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: resource\nmeta:\n  name: vm\nspec:\n"
        "  provider_type: local\n  resource_type: server\n  category: compute\n"
        "  default_tags:\n    managed-by: strata\n",
    )
    block = "".join(f"        {line}\n" for line in ["playbook: site.yml", *ansible.strip("\n").splitlines()])
    _write(
        root,
        "workspace.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: workspace\nmeta:\n  name: main\nspec:\n"
        "  providers:\n    - p1\n"
        "  provisioners:\n    - name: config\n      tool: ansible\n      source:\n        source_path: ansible\n"
        f"      ansible:\n{block}"
        "  execution:\n    - name: configure\n      provisioner: config\n      topologies:\n        - hosts\n"
        "  resources:\n    - name: vm\n      resource: vm\n"
        "  topology:\n    - name: hosts\n      type: compose\n      components:\n        - resource: vm\n",
    )
    _write(
        root,
        "environment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: environment\nmeta:\n  name: prd\nspec:\n"
        f"  variables:\n    - key: HOST_IP\n      store: constant\n      value: {HOST_IP}\n"
        f"  secrets:\n    - key: BORG_PASSPHRASE\n      store: constant\n      value: {SECRET}\n",
    )
    _write(
        root,
        "deployment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: deployment\nmeta:\n  name: app\nspec:\n"
        f"  workspace: main\n  environments:\n    - prd\n{deployment_extra}",
    )
    return root


HOSTS = """
hosts:
  vm:
    address: ${var:HOST_IP}
    vars:
      ansible_user: admin
vars:
  borg_passphrase: ${secret:BORG_PASSPHRASE}
  retention_days: 14
"""


@dataclass
class _Run:
    calls: list[dict[str, Any]] = field(default_factory=list)

    def playbook_runs(self) -> list[dict[str, Any]]:
        return [c for c in self.calls if c["args"][0] == "ansible-playbook" and "--syntax-check" not in c["args"]]


@pytest.fixture
def run(monkeypatch):
    recorder = _Run()

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        files: dict[str, str] = {}
        for arg in args:
            candidate = arg[1:] if arg.startswith("@") else arg
            if "strata-ansible-" in candidate and Path(candidate).is_file():
                files[Path(candidate).name] = Path(candidate).read_text(encoding="utf-8")
        recorder.calls.append({"args": list(args), "env": dict(env or {}), "files": files, "timeout": timeout})
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.ansible as ansible_module
    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module, "run_command", _fake_run_command)
    monkeypatch.setattr(ansible_module, "run_command", _fake_run_command)
    monkeypatch.setattr(AnsibleIntegration, "is_available", lambda self: True)
    return recorder


def _built(tmp_path: Path, root: Path) -> Path:
    build_path = tmp_path / "build"
    diagnostics = build_run(_context(root), "app", build_path)
    assert diagnostics.ok, diagnostics.messages()
    return build_path


def test_build_writes_the_payload_file_beside_the_playbook(tmp_path: Path, run):
    build_path = _built(tmp_path, _solution(tmp_path, HOSTS))
    payload = json.loads((build_path / "ansible" / PAYLOAD_FILE).read_text(encoding="utf-8"))
    assert "workspace" in payload["strata"]
    assert (build_path / "ansible" / "site.yml").is_file()


def test_a_real_run_gets_its_inventory_vars_and_payload(tmp_path: Path, run):
    root = _solution(tmp_path, HOSTS)
    build_path = _built(tmp_path, root)

    diagnostics = deploy_run(_context(root), "app", build_path)

    assert diagnostics.ok, diagnostics.messages()
    assert any("--syntax-check" in c["args"] for c in run.calls)
    [playbook] = run.playbook_runs()
    inventory = _load(playbook["files"]["inventory.yml"])["all"]
    assert inventory["hosts"] == {"vm": {"ansible_host": HOST_IP, "ansible_user": "admin"}}
    assert inventory["children"] == {"hosts": {"hosts": {"vm": None}}}
    assert _load(playbook["files"]["vars.yml"]) == {"borg_passphrase": SECRET, "retention_days": 14}
    assert "workspace" in _load(playbook["files"]["strata.yml"])["strata"]
    # The secret reaches the playbook only through the private vars file.
    assert not any(SECRET in arg for arg in playbook["args"])
    assert not any(SECRET in value for value in playbook["env"].values())
    assert SECRET not in (build_path / "ansible" / PAYLOAD_FILE).read_text(encoding="utf-8")


def test_a_dry_run_shows_what_would_run_and_runs_no_playbook(tmp_path: Path, run):
    root = _solution(tmp_path, HOSTS)
    build_path = _built(tmp_path, root)
    steps: list[str] = []

    diagnostics = deploy_run(_context(root), "app", build_path, dry_run=True, on_step=steps.append)

    assert diagnostics.ok, diagnostics.messages()
    assert any(s.startswith("would run: ansible-playbook") for s in steps)
    assert run.playbook_runs() == []


def test_a_kube_target_runs_against_localhost_with_the_kube_context(tmp_path: Path, run, monkeypatch):
    kubeconfig = tmp_path / "kubeconfig"
    kubeconfig.write_text("contexts:\n  - name: aks-prd\n", encoding="utf-8")
    monkeypatch.setenv("KUBECONFIG", str(kubeconfig))
    monkeypatch.delenv("K8S_AUTH_CONTEXT", raising=False)
    root = _solution(
        tmp_path,
        "target: kube\nvars:\n  ingress_ip: ${var:HOST_IP}\n",
        deployment_extra="  kube_context: aks-prd\n",
    )
    build_path = _built(tmp_path, root)

    diagnostics = deploy_run(_context(root), "app", build_path)

    assert diagnostics.ok, diagnostics.messages()
    [playbook] = run.playbook_runs()
    assert list(_load(playbook["files"]["inventory.yml"])["all"]["hosts"]) == ["localhost"]
    assert playbook["env"]["K8S_AUTH_CONTEXT"] == "aks-prd"


def test_a_kube_target_without_the_deployments_kube_context_fails_before_any_step(tmp_path: Path, run):
    root = _solution(tmp_path, "target: kube\n")
    build_path = _built(tmp_path, root)

    diagnostics = deploy_run(_context(root), "app", build_path)

    assert [d.code for d in diagnostics.errors] == ["ansible_kube_context_unset"]
    assert run.calls == []


def test_a_local_target_needs_no_kubeconfig_and_gets_no_context(tmp_path: Path, run, monkeypatch):
    """An Azure-only playbook on an agent without the cluster's kubeconfig, in a deployment that names one."""
    monkeypatch.setenv("KUBECONFIG", str(tmp_path / "missing"))
    monkeypatch.delenv("K8S_AUTH_CONTEXT", raising=False)
    root = _solution(tmp_path, "target: local\n", deployment_extra="  kube_context: aks-prd\n")
    build_path = _built(tmp_path, root)

    diagnostics = deploy_run(_context(root), "app", build_path)

    assert diagnostics.ok, diagnostics.messages()
    [playbook] = run.playbook_runs()
    assert "K8S_AUTH_CONTEXT" not in playbook["env"]


def test_an_ssh_step_ignores_the_deployments_kube_context(tmp_path: Path, run, monkeypatch):
    """A deployment sets `kube_context` for its Helm steps; an Ansible step on machines must not need it."""
    monkeypatch.setenv("KUBECONFIG", str(tmp_path / "missing"))
    root = _solution(tmp_path, HOSTS, deployment_extra="  kube_context: aks-prd\n")
    build_path = _built(tmp_path, root)

    diagnostics = deploy_run(_context(root), "app", build_path)

    assert diagnostics.ok, diagnostics.messages()
    [playbook] = run.playbook_runs()
    assert "K8S_AUTH_CONTEXT" not in playbook["env"]


def test_a_missing_upstream_output_fails_before_contacting_a_host(tmp_path: Path, run):
    root = _solution(tmp_path, HOSTS.replace("${var:HOST_IP}", "${output:configure.ip}"))
    build_path = _built(tmp_path, root)

    diagnostics = deploy_run(_context(root), "app", build_path)

    assert not diagnostics.ok
    assert run.playbook_runs() == []


def test_a_provisioner_with_only_the_deprecated_properties_fails_as_a_step_error(tmp_path: Path, run):
    root = _solution(tmp_path, "")
    workspace = root / "workspace.yaml"
    text = workspace.read_text(encoding="utf-8")
    workspace.write_text(text.replace("      ansible:\n", "      properties:\n"), encoding="utf-8")
    build_path = _built(tmp_path, root)

    diagnostics = deploy_run(_context(root), "app", build_path)

    assert [d.code for d in diagnostics.errors] == ["ansible_block_missing"]
    assert run.calls == []


def _context_findings(root: Path) -> list:
    context = _context(root)
    context.resolve()
    return [d for d in context.diagnostics.items if d.code and d.code.endswith("kube_context_unset")]


def test_validate_reports_a_kube_target_whose_deployment_names_no_context_as_an_error(tmp_path: Path):
    [finding] = _context_findings(_solution(tmp_path, "target: kube\n"))
    assert finding.code == "ansible_kube_context_unset"
    assert finding.severity == Severity.ERROR
    assert "'configure'" in finding.message


def test_validate_is_quiet_for_a_kube_target_with_a_context_and_for_a_local_target(tmp_path: Path):
    assert _context_findings(_solution(tmp_path / "a", "target: kube\n", deployment_extra="  kube_context: x\n")) == []
    assert _context_findings(_solution(tmp_path / "b", "target: local\n")) == []
