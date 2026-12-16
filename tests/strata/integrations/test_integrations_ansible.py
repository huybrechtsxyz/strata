#!/usr/bin/env python3
"""Tests for `AnsibleIntegration` (docs/decisions/0070-ansible-runs-the-teams-playbook-with-declared-values.md)."""

import json
import os
import shlex
from pathlib import Path
from typing import Any

import pytest
import yaml

from strata.integrations.ansible import KUBE_CONTEXT_ENV, PAYLOAD_FILE, AnsibleIntegration, recap_problems
from strata.integrations.errors import IntegrationError
from strata.integrations.registry import get, is_unported_v1_type
from strata.models.common_models import SourceModel
from strata.models.provisioning_model import ProvisionerModel
from strata.utils.transport import CommandResult

#: Strata's host-key options without `ssh.known_hosts`, first in `ANSIBLE_SSH_ARGS`.
ACCEPT_NEW = "-o StrictHostKeyChecking=accept-new -o UserKnownHostsFile=~/.ssh/known_hosts -o GlobalKnownHostsFile=/etc/ssh/ssh_known_hosts"

RECAP_FAILED = """
PLAY RECAP *********************************************************************
hearth                     : ok=4    changed=1    unreachable=0    failed=1    skipped=0    rescued=0    ignored=0
forge                      : ok=0    changed=0    unreachable=1    failed=0    skipped=0    rescued=0    ignored=0
"""


class _AnsibleLoader(yaml.SafeLoader):
    """Reads the run files back: an `!unsafe` scalar becomes a plain string."""


_AnsibleLoader.add_constructor("!unsafe", lambda loader, node: loader.construct_scalar(node))


def _load(text: str) -> Any:
    return yaml.load(text, Loader=_AnsibleLoader)  # noqa: S506 - SafeLoader subclass


class _Calls:
    """Every command the integration ran, with a copy of its private files taken while they still existed."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.result = CommandResult(returncode=0, stdout="ok", stderr="")
        self.write_outputs: str | None = None

    def __call__(self, args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        files: dict[str, str] = {}
        modes: dict[str, int] = {}
        for index, arg in enumerate(args):
            candidates = [arg[1:]] if arg.startswith("@") else [arg]
            if index > 0 and args[index - 1] in ("-i", "--private-key"):
                candidates = [arg]
            for candidate in candidates:
                path = Path(candidate)
                if "strata-ansible-" in candidate and path.is_file():
                    files[path.name] = path.read_text(encoding="utf-8")
                    modes[path.name] = path.stat().st_mode & 0o777
        for option in shlex.split((env or {}).get("ANSIBLE_SSH_ARGS", "")):
            if option.startswith("UserKnownHostsFile=") and "strata-ansible-" in option:
                files["known_hosts"] = Path(option.split("=", 1)[1]).read_text(encoding="utf-8")
        if self.write_outputs is not None and env and "STRATA_OUTPUT_FILE" in env:
            Path(env["STRATA_OUTPUT_FILE"]).write_text(self.write_outputs, encoding="utf-8")
        self.calls.append(
            {"args": list(args), "cwd": cwd, "env": dict(env or {}), "timeout": timeout, "files": files, "modes": modes}
        )
        return self.result

    @property
    def last(self) -> dict[str, Any]:
        return self.calls[-1]


@pytest.fixture
def calls(monkeypatch) -> _Calls:
    recorder = _Calls()
    import strata.integrations.ansible as ansible_module
    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module, "run_command", recorder)
    monkeypatch.setattr(ansible_module, "run_command", recorder)
    return recorder


@pytest.fixture
def source(tmp_path: Path) -> Path:
    (tmp_path / "site.yml").write_text("- hosts: all\n  tasks: []\n", encoding="utf-8")
    (tmp_path / "teardown.yml").write_text("- hosts: all\n  tasks: []\n", encoding="utf-8")
    return tmp_path


def _bound(targets: dict[str, list[str]] | None = None, **ansible: Any) -> AnsibleIntegration:
    ansible.setdefault("playbook", "site.yml")
    provisioner = ProvisionerModel(
        name="config", tool="ansible", source=SourceModel(source_path="ansible"), ansible=ansible
    )
    integration = AnsibleIntegration()
    integration.bind(provisioner)
    if targets is not None:
        integration.bind_targets(targets)
    return integration


TOKENS = {
    "infra.vm_ip": "10.0.0.4",
    "infra.agent_ips": json.dumps({"build": "10.0.1.4", "release": "10.0.1.5"}),
    "infra.known_hosts": "10.0.0.4 ssh-ed25519 AAAAkey",
    "SSH_KEY": "-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n-----END OPENSSH PRIVATE KEY-----",
    "BORG_PASSPHRASE": "pa ss'\"word\n2",
    "TIMEZONE": "Europe/Brussels",
}


# ---------------------------------------------------------------------------
# class contract / registration
# ---------------------------------------------------------------------------


def test_registered_as_a_built_in_and_no_longer_an_unported_v1_type():
    assert isinstance(get("ansible"), AnsibleIntegration)
    assert not is_unported_v1_type("ansible")


def test_class_declares_its_contract():
    assert AnsibleIntegration.TYPE == "ansible"
    assert AnsibleIntegration.CAPABILITIES == {"infrastructure"}
    assert AnsibleIntegration.COMMAND == "ansible-playbook"
    assert AnsibleIntegration.SUPPORTS_SAVED_PLAN is False
    # No class-level context: `strata validate` must not ask an SSH-only deployment for a kube context.
    assert AnsibleIntegration.TARGET_CONTEXT_FIELD is None


def test_kube_context_only_for_a_kube_target():
    kube = _bound(target="kube")
    assert kube.target_context_field == "kube_context"
    assert kube.target_context_required is True
    for other in (_bound(target="local"), _bound(hosts={"vm": {"address": "x"}})):
        assert other.target_context_field is None
        assert other.target_context_required is False
    assert AnsibleIntegration.target_context_env("aks-prd") == {KUBE_CONTEXT_ENV: "aks-prd"}


def test_kube_context_conflict_and_missing(tmp_path: Path):
    integration = _bound(target="kube")
    kubeconfig = tmp_path / "config"
    kubeconfig.write_text("contexts:\n  - name: aks-prd\n", encoding="utf-8")
    assert integration.target_context_problem("aks-prd", {"KUBECONFIG": str(kubeconfig)}) is None
    code, _ = integration.target_context_problem("aks-tst", {"KUBECONFIG": str(kubeconfig)})
    assert code == "ansible_kube_context_missing"
    code, _ = integration.target_context_problem("aks-prd", {KUBE_CONTEXT_ENV: "other", "KUBECONFIG": str(kubeconfig)})
    assert code == "ansible_kube_context_conflict"


def test_unavailable_on_windows(monkeypatch):
    import strata.integrations.ansible as ansible_module

    monkeypatch.setattr(ansible_module.os, "name", "nt")
    assert AnsibleIntegration().is_available() is False


def test_parse_version():
    assert AnsibleIntegration().parse_version("ansible-playbook [core 2.17.1]\n  config file = None\n") == "2.17.1"


def test_supports_destroy_only_with_a_destroy_playbook():
    assert _bound(target="local").supports_destroy is False
    assert _bound(target="local", destroy_playbook="teardown.yml").supports_destroy is True


def test_a_provisioner_with_only_the_deprecated_properties_fails_clearly(source: Path):
    provisioner = ProvisionerModel(
        name="old", tool="ansible", source=SourceModel(source_path="ansible"), properties={"playbook": "site.yml"}
    )
    integration = AnsibleIntegration()
    integration.bind(provisioner)
    with pytest.raises(IntegrationError, match="properties"):
        integration.deploy(source)


# ---------------------------------------------------------------------------
# build time
# ---------------------------------------------------------------------------


def test_default_output_is_the_strata_payload(monkeypatch, tmp_path: Path):
    import strata.integrations.ansible as ansible_module

    monkeypatch.setattr(ansible_module, "build_strata_payload", lambda graph: {"workspace": {"name": "w"}})
    output = _bound(target="local").default_output(tmp_path, None, None, None)  # type: ignore[arg-type]
    assert json.loads(output[PAYLOAD_FILE]) == {"strata": {"workspace": {"name": "w"}}}


# ---------------------------------------------------------------------------
# local target
# ---------------------------------------------------------------------------


def test_local_runs_against_localhost_with_the_payload_and_declared_vars(calls: _Calls, source: Path):
    (source / PAYLOAD_FILE).write_text('{"strata": {}}', encoding="utf-8")
    integration = _bound(
        target="local",
        vars={"cluster": "${output:infra.vm_ip}", "replicas": 3, "zones": ["a", "${var:TIMEZONE}"], "on": True},
        tags=["config", "ingress"],
    )
    result = integration.deploy(source, resolved_values=TOKENS)
    assert result.is_successful
    args = calls.last["args"]
    assert args[0] == "ansible-playbook"
    assert args[1] == str(source / "site.yml")
    assert args[4] == "-e" and args[5].endswith("strata.yml")
    assert _load(calls.last["files"]["strata.yml"]) == {"strata": {}}
    # The payload first, the declared vars after it, so a declared value wins.
    assert args.index(args[5]) < next(i for i, a in enumerate(args) if a.endswith("vars.yml"))
    assert args[-2:] == ["--tags", "config,ingress"]
    inventory = _load(calls.last["files"]["inventory.yml"])
    assert list(inventory["all"]["hosts"]) == ["localhost"]
    assert inventory["all"]["hosts"]["localhost"]["ansible_connection"] == "local"
    # Literals keep their type; tokens resolve to strings.
    assert _load(calls.last["files"]["vars.yml"]) == {
        "cluster": "10.0.0.4",
        "replicas": 3,
        "zones": ["a", "Europe/Brussels"],
        "on": True,
    }
    env = calls.last["env"]
    assert env["STRATA_PHASE"] == "apply"
    assert "ANSIBLE_HOST_KEY_CHECKING" not in env  # no SSH for a local target


def test_resolved_values_reach_ansible_as_text_never_as_templates(calls: _Calls, source: Path):
    (source / PAYLOAD_FILE).write_text('{"strata": {"note": "{{ lookup(\'pipe\', \'id\') }}"}}', encoding="utf-8")
    tokens = {**TOKENS, "BORG_PASSPHRASE": "ab{{cd"}
    integration = _bound(
        target="local", vars={"borg_passphrase": "${secret:BORG_PASSPHRASE}", "greeting": "{{ inventory_hostname }}"}
    )
    integration.deploy(source, resolved_values=tokens)
    files = calls.last["files"]
    # A resolved value is tagged `!unsafe`; the team's own literal keeps its Jinja.
    assert "borg_passphrase: !unsafe 'ab{{cd'" in files["vars.yml"]
    assert "greeting: '{{ inventory_hostname }}'" in files["vars.yml"]
    assert "note: !unsafe" in files["strata.yml"]
    assert _load(files["vars.yml"])["borg_passphrase"] == "ab{{cd"


def test_two_hosts_with_one_name_are_an_error(calls: _Calls, source: Path):
    integration = _bound(
        hosts={"web": {"addresses": '["10.0.0.1"]'}, "web_0": {"address": "10.0.0.9"}},
        targets={"web": [], "web_0": []},
    )
    result = integration.deploy(source, resolved_values=TOKENS)
    assert not result.is_successful
    assert "web_0" in result.stderr
    assert calls.calls == []


def test_a_host_and_a_group_with_one_name_are_an_error(calls: _Calls, source: Path):
    integration = _bound(hosts={"vm": {"address": "x"}}, targets={"vm": ["vm"]})
    result = integration.deploy(source, resolved_values=TOKENS)
    assert not result.is_successful
    assert "both a host and a group" in result.stderr


def test_a_kube_target_runs_against_localhost_without_ssh_settings(calls: _Calls, source: Path):
    _bound(target="kube").deploy(source, resolved_values=TOKENS)
    assert list(_load(calls.last["files"]["inventory.yml"])["all"]["hosts"]) == ["localhost"]
    assert "ANSIBLE_SSH_ARGS" not in calls.last["env"]
    assert "ANSIBLE_HOST_KEY_CHECKING" not in calls.last["env"]


def test_no_secret_reaches_argv_or_the_environment(calls: _Calls, source: Path):
    integration = _bound(target="local", vars={"borg_passphrase": "${secret:BORG_PASSPHRASE}"})
    integration.deploy(source, resolved_values=TOKENS, env={"CALLER": "1"})
    secret = TOKENS["BORG_PASSPHRASE"]
    assert not any(secret in arg for arg in calls.last["args"])
    assert not any(secret in value for value in calls.last["env"].values())
    assert _load(calls.last["files"]["vars.yml"]) == {"borg_passphrase": secret}
    assert calls.last["env"]["CALLER"] == "1"


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_private_files_are_owner_only(calls: _Calls, source: Path):
    _bound(target="local", vars={"x": "1"}).deploy(source, resolved_values=TOKENS)
    assert calls.last["modes"]["vars.yml"] == 0o600
    assert calls.last["modes"]["inventory.yml"] == 0o600


def test_private_directory_is_removed_after_the_run(calls: _Calls, source: Path):
    _bound(target="local", vars={"x": "1"}).deploy(source, resolved_values=TOKENS)
    vars_arg = next(a for a in calls.last["args"] if a.endswith("vars.yml"))
    assert not Path(vars_arg[1:]).parent.exists()


def test_an_unresolved_token_fails_before_running(calls: _Calls, source: Path):
    result = _bound(target="local", vars={"x": "${secret:MISSING}"}).deploy(source, resolved_values=TOKENS)
    assert not result.is_successful
    assert "ansible.vars.x" in result.stderr
    assert calls.calls == []


def test_ansible_cfg_is_used_when_present(calls: _Calls, source: Path):
    (source / "ansible.cfg").write_text("[defaults]\nhost_key_checking = False\n", encoding="utf-8")
    _bound(hosts={"vm": {"address": "${output:infra.vm_ip}"}}, targets={"vm": []}).deploy(
        source, resolved_values=TOKENS
    )
    env = calls.last["env"]
    assert env["ANSIBLE_CONFIG"] == str(source / "ansible.cfg")
    # The environment overrides `host_key_checking = False` in the team's file.
    assert env["ANSIBLE_HOST_KEY_CHECKING"] == "True"


# ---------------------------------------------------------------------------
# hosts target
# ---------------------------------------------------------------------------


def test_inventory_from_the_step_targets(calls: _Calls, source: Path):
    integration = _bound(
        hosts={
            "hearth": {"address": "${output:infra.vm_ip}", "vars": {"ansible_user": "root"}},
            "agents": {"addresses": "${output:infra.agent_ips}", "vars": {"ansible_become": True}},
        },
        targets={"hearth": ["haven-hosts"], "agents": ["spoke"]},
    )
    assert integration.deploy(source, resolved_values=TOKENS).is_successful
    inventory = _load(calls.last["files"]["inventory.yml"])["all"]
    assert inventory["hosts"] == {
        "hearth": {"ansible_host": "10.0.0.4", "ansible_user": "root"},
        "agents_build": {"ansible_host": "10.0.1.4", "ansible_become": True},
        "agents_release": {"ansible_host": "10.0.1.5", "ansible_become": True},
    }
    # Topology groups with '-' as '_'; expanded hosts also in a group named after the resource.
    assert inventory["children"] == {
        "agents": {"hosts": {"agents_build": None, "agents_release": None}},
        "haven_hosts": {"hosts": {"hearth": None}},
        "spoke": {"hosts": {"agents_build": None, "agents_release": None}},
    }


def test_a_list_output_expands_by_index(calls: _Calls, source: Path):
    tokens = {**TOKENS, "infra.ips": '["10.0.2.4", "10.0.2.5"]'}
    _bound(hosts={"pool": {"addresses": "${output:infra.ips}"}}, targets={"pool": []}).deploy(
        source, resolved_values=tokens
    )
    inventory = _load(calls.last["files"]["inventory.yml"])["all"]
    assert set(inventory["hosts"]) == {"pool_0", "pool_1"}


@pytest.mark.parametrize("value", ["10.0.0.4", "[]", '{"a": 1}'])
def test_addresses_must_be_a_map_or_list_of_addresses(calls: _Calls, source: Path, value: str):
    tokens = {**TOKENS, "infra.ips": value}
    result = _bound(hosts={"pool": {"addresses": "${output:infra.ips}"}}, targets={"pool": []}).deploy(
        source, resolved_values=tokens
    )
    assert not result.is_successful
    assert "addresses" in result.stderr
    assert calls.calls == []


def test_a_targeted_resource_without_an_address_fails(calls: _Calls, source: Path):
    result = _bound(hosts={"vm": {"address": "x"}}, targets={"vm": [], "db": []}).deploy(source, resolved_values=TOKENS)
    assert not result.is_successful
    assert "'db'" in result.stderr


def test_no_targets_fails(calls: _Calls, source: Path):
    result = _bound(hosts={"vm": {"address": "x"}}, targets={}).deploy(source, resolved_values=TOKENS)
    assert "targets no resource" in result.stderr


def test_ssh_key_and_strict_known_hosts(calls: _Calls, source: Path):
    integration = _bound(
        hosts={"vm": {"address": "${output:infra.vm_ip}"}},
        ssh={"private_key": "${secret:SSH_KEY}", "known_hosts": "${output:infra.known_hosts}"},
        targets={"vm": []},
    )
    integration.deploy(source, resolved_values=TOKENS)
    args = calls.last["args"]
    key_path = args[args.index("--private-key") + 1]
    assert calls.last["files"][Path(key_path).name] == TOKENS["SSH_KEY"] + "\n"
    assert calls.last["files"]["known_hosts"] == "10.0.0.4 ssh-ed25519 AAAAkey\n"
    assert calls.last["env"]["ANSIBLE_SSH_ARGS"].startswith("-o StrictHostKeyChecking=yes -o UserKnownHostsFile=")
    assert TOKENS["SSH_KEY"] not in " ".join(args)


def test_without_known_hosts_a_new_key_is_accepted_and_a_changed_one_fails(calls: _Calls, source: Path):
    _bound(hosts={"vm": {"address": "x"}}, targets={"vm": []}).deploy(source, resolved_values=TOKENS)
    assert calls.last["env"]["ANSIBLE_SSH_ARGS"] == (f"{ACCEPT_NEW} -C -o ControlMaster=auto -o ControlPersist=60s")
    assert "ANSIBLE_SSH_COMMON_ARGS" not in calls.last["env"]
    assert "--private-key" not in calls.last["args"]


def test_the_teams_ssh_args_follow_the_host_key_options(calls: _Calls, source: Path):
    (source / "ansible.cfg").write_text(
        "[defaults]\nhost_key_checking = False\n[ssh_connection]\nssh_args = -o ForwardAgent=yes\n", encoding="utf-8"
    )
    _bound(hosts={"vm": {"address": "x"}}, targets={"vm": []}).deploy(source, resolved_values=TOKENS)
    env = calls.last["env"]
    assert env["ANSIBLE_SSH_ARGS"] == f"{ACCEPT_NEW} -o ForwardAgent=yes"
    assert env["ANSIBLE_HOST_KEY_CHECKING"] == "True"
    assert env["ANSIBLE_PARAMIKO_HOST_KEY_CHECKING"] == "True"


def test_the_teams_own_inventory_is_used_as_is(calls: _Calls, source: Path):
    _bound(inventory="azure_rm.yml").deploy(source, resolved_values=TOKENS)
    args = calls.last["args"]
    assert args[args.index("-i") + 1] == str(source / "azure_rm.yml")
    assert "inventory.yml" not in calls.last["files"]


# ---------------------------------------------------------------------------
# phases
# ---------------------------------------------------------------------------


def test_validate_is_a_syntax_check_against_localhost(calls: _Calls, source: Path):
    result = _bound(hosts={"vm": {"address": "${output:infra.vm_ip}"}}).validate(source)
    assert result.is_successful
    assert calls.last["args"][1:] == ["--syntax-check", "-i", "localhost,", str(source / "site.yml")]


def test_validate_passes_the_platform_model_when_there_is_one(calls: _Calls, source: Path):
    (source / PAYLOAD_FILE).write_text('{"strata": {"environment": {"name": "prd"}}}', encoding="utf-8")
    _bound(target="local", vars={"x": "${secret:BORG_PASSPHRASE}"}).validate(source)
    args = calls.last["args"]
    assert args[4] == "-e" and args[5].endswith("strata.yml")
    assert _load(calls.last["files"]["strata.yml"]) == {"strata": {"environment": {"name": "prd"}}}
    assert not any(a.endswith("vars.yml") for a in args)


def test_validate_reports_a_missing_playbook(calls: _Calls, tmp_path: Path):
    result = _bound(target="local").validate(tmp_path)
    assert "playbook not found" in result.stderr
    assert calls.calls == []


def test_plan_without_check_runs_nothing_but_resolves_everything(calls: _Calls, source: Path):
    integration = _bound(hosts={"vm": {"address": "${output:infra.vm_ip}"}}, targets={"vm": []})
    result = integration.plan(source, resolved_values=TOKENS, dry_run=True)
    assert result.is_successful
    assert result.stdout.startswith("would run: ansible-playbook ./site.yml -i <run>")
    assert calls.calls == []
    failed = _bound(hosts={"vm": {"address": "${output:infra.missing}"}}, targets={"vm": []}).plan(
        source, resolved_values=TOKENS, dry_run=True
    )
    assert not failed.is_successful


def test_plan_with_check_runs_check_and_diff_only_for_a_preview(calls: _Calls, source: Path):
    integration = _bound(target="local", check=True)
    integration.plan(source, resolved_values=TOKENS, dry_run=False)
    assert calls.calls == []  # a real deploy's plan never runs the check
    integration.plan(source, resolved_values=TOKENS, dry_run=True)
    assert calls.last["args"][-2:] == ["--check", "--diff"]
    assert calls.last["env"]["STRATA_PHASE"] == "plan"


def test_init_installs_requirements_into_the_cache(calls: _Calls, source: Path):
    (source / "requirements.yml").write_text("collections: []\n", encoding="utf-8")
    integration = _bound(target="local", requirements="requirements.yml")
    assert integration.init(source).is_successful
    assert calls.last["args"] == ["ansible-galaxy", "install", "-r", str(source / "requirements.yml")]
    env = calls.last["env"]
    assert env["ANSIBLE_COLLECTIONS_PATH"].startswith(str(source / ".strata-ansible" / "collections"))
    assert env["ANSIBLE_ROLES_PATH"].startswith(str(source / ".strata-ansible" / "roles"))
    # The playbook run finds them in the same cache.
    integration.deploy(source, resolved_values=TOKENS)
    assert calls.last["env"]["ANSIBLE_COLLECTIONS_PATH"] == env["ANSIBLE_COLLECTIONS_PATH"]


def test_init_does_nothing_without_requirements(calls: _Calls, source: Path):
    assert _bound(target="local").init(source).is_successful
    assert calls.calls == []


def test_galaxy_beside_a_configured_ansible_playbook_path():
    from strata.models.integration_model import IntegrationModel

    config = IntegrationModel.model_validate(
        {
            "apiVersion": "strata.huybrechts.xyz/v2",
            "kind": "integration",
            "meta": {"name": "ansible"},
            "spec": {"type": "ansible", "command": "/opt/ansible/bin/ansible-playbook"},
        }
    )
    assert AnsibleIntegration(config)._galaxy_command() == str(Path("/opt/ansible/bin/ansible-galaxy"))


def test_a_failure_names_the_hosts_the_recap_reports(calls: _Calls, source: Path):
    calls.result = CommandResult(returncode=2, stdout=RECAP_FAILED, stderr="fatal: boom")
    result = _bound(target="local").deploy(source, resolved_values=TOKENS)
    assert not result.is_successful
    assert "fatal: boom" in result.stderr
    assert "Play recap: unreachable: forge; failed: hearth." in result.stderr


def test_a_timeout_says_so(calls: _Calls, source: Path):
    calls.result = CommandResult(returncode=-1, stdout="", stderr="", timed_out=True)
    result = _bound(target="local").deploy(source, resolved_values=TOKENS, timeout=42)
    assert "within 42 seconds" in result.stderr


def test_recap_problems_ignores_healthy_hosts():
    assert recap_problems("vm : ok=3 changed=0 unreachable=0 failed=0 skipped=0") == ""


def test_outputs_are_read_like_a_scripts(calls: _Calls, source: Path):
    calls.write_outputs = json.dumps({"repokey": "secret-key", "url": "https://x", "_sensitive": ["repokey"]})
    integration = _bound(target="local")
    integration.deploy(source, resolved_values=TOKENS)
    outputs = json.loads(integration.output(source).stdout)
    assert outputs == {
        "repokey": {"value": "secret-key", "sensitive": True},
        "url": {"value": "https://x", "sensitive": False},
    }


def test_destroy_runs_the_destroy_playbook(calls: _Calls, source: Path):
    integration = _bound(target="local", destroy_playbook="teardown.yml")
    assert integration.plan_destroy(source, resolved_values=TOKENS).stdout.startswith(
        "would run: ansible-playbook ./teardown.yml"
    )
    assert calls.calls == []
    integration.destroy(source, resolved_values=TOKENS)
    assert calls.last["args"][1] == str(source / "teardown.yml")
    assert calls.last["env"]["STRATA_PHASE"] == "destroy"


def test_destroy_is_refused_without_a_destroy_playbook(source: Path):
    with pytest.raises(IntegrationError, match="destroy_playbook"):
        _bound(target="local").destroy(source)
