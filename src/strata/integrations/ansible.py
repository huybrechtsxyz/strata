#!/usr/bin/env python3
"""Ansible integration (docs/decisions/0070-ansible-runs-the-teams-playbook-with-declared-values.md): runs the
team's own playbook, unchanged, with the inventory, values and credentials strata supplies.

What strata writes, and where:

- **Build time:** `strata.auto.json` beside the copied source, `{"strata": payload}`, the payload Terraform's
  `strata.auto.tfvars.json` carries (ADR-0035). `deploy run` rewrites it with the step's own view and every
  non-secret value resolved; a secret-backed field holds the `__strata_secret__:<path>` sentinel.
- **Deploy time,** in a private temporary directory removed after the run: the inventory, the declared `vars`, the
  payload, the SSH private key and the `known_hosts` lines. Never in the build tree, never in the environment or
  argv. The first three are YAML in which every resolved value is tagged `!unsafe`, so Ansible never templates a
  secret or an output; the team's own literals keep their Jinja.

The inventory follows the step's targets (`bind_targets()`, called by `deploy run`): with `target: hosts`, one host
per targeted resource, addressed through `ansible.hosts`, in a group per topology that holds it; an `addresses`
entry resolving to a JSON map or list becomes one host per entry, also in a group named after the resource. With
`target: local` or `kube` the inventory is `localhost` alone; `kube` also binds the deployment's `kube_context`.
With `inventory` the team's own file is used.

Host keys are always checked: strictly against `ssh.known_hosts`, else `accept-new`. The options go first in
`ANSIBLE_SSH_ARGS`, ahead of the team's own `ssh_args`; ssh keeps the first value of an option, so neither
`host_key_checking = False` nor a host's `ansible_ssh_common_args` turns checking off. The model rejects the
variables that would replace `ssh_args` itself or turn checking off for the paramiko connection
(`ANSIBLE_HOST_KEY_OVERRIDES`).

`ansible-playbook` does not run on Windows; `is_available()` is false there.
"""

import configparser
import json
import os
import re
import shlex
import shutil
import tempfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from strata.integrations.capabilities import InfraIntegration
from strata.integrations.errors import IntegrationError
from strata.integrations.helm import kubeconfig_context_names
from strata.integrations.resolved_context import ResolvedWorkspaceGraph, ValueResolution
from strata.integrations.script import read_output_file
from strata.integrations.terraform_projection import build_strata_payload
from strata.models.integration_model import Capability, IntegrationModel
from strata.models.provisioning_model import ProvisionerAnsibleModel, ProvisionerModel
from strata.utils.transport import CommandResult, run_command
from strata.utils.value_tokens import resolve_value_tokens

#: The build-time payload file, in the step's source directory (ADR-0070).
PAYLOAD_FILE = "strata.auto.json"

#: The variable `kubernetes.core` reads its kubeconfig context from.
KUBE_CONTEXT_ENV = "K8S_AUTH_CONTEXT"

#: Default timeouts, in seconds, when the deployment sets none (ADR-0032): a playbook that upgrades packages or
#: installs a cluster takes far longer than the 300 seconds other tools default to.
_INIT_TIMEOUT = 900
_CHECK_TIMEOUT = 300
_RUN_TIMEOUT = 3600

#: A line of the play recap: `host : ok=3 changed=1 unreachable=0 failed=0 ...`.
_RECAP_LINE = re.compile(
    r"^(?P<host>\S+)\s*:\s*ok=\d+\s+changed=\d+\s+unreachable=(?P<unreachable>\d+)\s+failed=(?P<failed>\d+)"
)

#: `ansible-playbook --version`'s first line: `ansible-playbook [core 2.17.1]` (or `ansible-playbook 2.9.27`).
_VERSION = re.compile(r"(\d+\.\d+\.\d+)")


@dataclass(frozen=True)
class _RunFiles:
    """What one run of `ansible-playbook` gets, written to a private directory."""

    argv: list[str]
    env: dict[str, str]
    output_file: Path


def _group_name(name: str) -> str:
    """An Ansible group name for a strata name: `-` is not valid in one (Ansible warns and may rewrite it), so
    it becomes `_`."""
    return name.replace("-", "_")


class _Unsafe(str):
    """A string Ansible must not template: it came from a resolved value, not from the team's own files."""


class _AnsibleDumper(yaml.SafeDumper):
    """Writes an `_Unsafe` string with Ansible's `!unsafe` tag, so a `{{` in a secret or an output stays text."""


_AnsibleDumper.add_representer(_Unsafe, lambda dumper, value: dumper.represent_scalar("!unsafe", str(value)))


def _ansible_yaml(node: Any) -> str:
    """`node` as YAML for Ansible, `_Unsafe` strings tagged `!unsafe`."""
    return yaml.dump(node, Dumper=_AnsibleDumper, sort_keys=False, allow_unicode=True)


def _all_unsafe(node: Any) -> Any:
    """`node` with every string value marked `_Unsafe`; keys stay plain."""
    if isinstance(node, str):
        return _Unsafe(node)
    if isinstance(node, list):
        return [_all_unsafe(item) for item in node]
    if isinstance(node, dict):
        return {key: _all_unsafe(value) for key, value in node.items()}
    return node


def _resolve(node: Any, tokens: Mapping[str, str] | None, where: str) -> Any:
    """`node` with every value token in its strings resolved; other literals keep their type.

    A string that held a token comes back `_Unsafe`: Ansible gets the value, never a template. A literal string is
    the team's own and may use Jinja.

    Raises:
        ValueError: a token names a value `tokens` does not have, or there are no tokens to resolve with.
    """
    if isinstance(node, str):
        if "${" not in node:
            return node
        if tokens is None:
            raise ValueError(f"{where}: '{node}' holds a value token, but no values were resolved for this step.")
        try:
            return _Unsafe(resolve_value_tokens(node, dict(tokens)))
        except ValueError as exc:
            raise ValueError(f"{where}: {exc}") from exc
    if isinstance(node, list):
        return [_resolve(item, tokens, f"{where}[{index}]") for index, item in enumerate(node)]
    if isinstance(node, dict):
        return {key: _resolve(value, tokens, f"{where}.{key}") for key, value in node.items()}
    return node


def recap_problems(text: str) -> str:
    """The hosts the play recap in `text` reports unreachable or failed, as one sentence, or `""`."""
    unreachable: list[str] = []
    failed: list[str] = []
    for line in text.splitlines():
        match = _RECAP_LINE.match(line.strip())
        if match is None:
            continue
        if int(match["unreachable"]):
            unreachable.append(match["host"])
        if int(match["failed"]):
            failed.append(match["host"])
    parts = [
        f"unreachable: {', '.join(unreachable)}" if unreachable else "",
        f"failed: {', '.join(failed)}" if failed else "",
    ]
    return "; ".join(part for part in parts if part)


def _write_private(path: Path, content: str) -> Path:
    """Write `content` to a new file only this user can read (0600 on POSIX)."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(content)
    return path


@contextmanager
def _private_directory() -> Iterator[Path]:
    """A directory outside the build tree, only this user can enter (`mkdtemp`: 0700), removed afterwards."""
    directory = Path(tempfile.mkdtemp(prefix="strata-ansible-"))
    try:
        yield directory
    finally:
        shutil.rmtree(directory, ignore_errors=True)


#: Ansible's own default `ssh_args`, kept after strata's host-key options when the team's `ansible.cfg` sets none.
_DEFAULT_SSH_ARGS = "-C -o ControlMaster=auto -o ControlPersist=60s"

#: The files of one run, in its private directory.
KNOWN_HOSTS_FILE = "known_hosts"
INVENTORY_FILE = "inventory.yml"
VARS_FILE = "vars.yml"
PAYLOAD_RUN_FILE = "strata.yml"


def _payload(path: Path) -> dict[str, Any] | None:
    """The platform model `deploy run` wrote to `strata.auto.json`, every string `!unsafe`; `None` without the file.

    Raises:
        ValueError: the file is not a JSON object.
    """
    file = path / PAYLOAD_FILE
    if not file.is_file():
        return None
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"{PAYLOAD_FILE} could not be read: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{PAYLOAD_FILE} is not a JSON object.")
    return dict(_all_unsafe(data))


def _team_ssh_args(config: Path) -> str:
    """The `ssh_args` the team's `ansible.cfg` sets under `[ssh_connection]`, else Ansible's default."""
    if config.is_file():
        parser = configparser.ConfigParser(interpolation=None)
        try:
            parser.read(config, encoding="utf-8")
        except configparser.Error:
            return _DEFAULT_SSH_ARGS
        value = parser.get("ssh_connection", "ssh_args", fallback=None)
        if value is not None:
            return value.strip()
    return _DEFAULT_SSH_ARGS


class AnsibleIntegration(InfraIntegration):
    """Runs a team's Ansible playbook as a provisioning step."""

    TYPE = "ansible"
    CAPABILITIES = frozenset({Capability.INFRASTRUCTURE})
    TRANSPORTS = frozenset({"cli"})
    COMMAND = "ansible-playbook"
    SUPPORTS_DESTROY = False
    SUPPORTS_SAVED_PLAN = False

    def __init__(self, config: IntegrationModel | None = None) -> None:
        super().__init__(config)
        self._ansible: ProvisionerAnsibleModel | None = None
        self._targets: dict[str, list[str]] = {}
        self._outputs: CommandResult | None = None  # what the last apply wrote, for `output()`

    # ------------------------------------------------------------------
    # binding
    # ------------------------------------------------------------------

    def bind(self, provisioner: ProvisionerModel) -> None:
        """Keeps `provisioner.ansible`, which every phase reads."""
        self._ansible = provisioner.ansible

    def bind_targets(self, targets: Mapping[str, Sequence[str]]) -> None:
        """The resources the step targets, each with the topologies that hold it: the inventory's hosts and groups.
        `deploy run` calls it before the step's first phase."""
        self._targets = {name: sorted(groups) for name, groups in targets.items()}

    def _model(self) -> ProvisionerAnsibleModel:
        if self._ansible is None:
            raise IntegrationError(
                f"{self.name}: the provisioner sets no `ansible` block (the deprecated `properties` is not read, "
                "ADR-0070)."
            )
        return self._ansible

    @property
    def supports_destroy(self) -> bool:
        """Only with a `destroy_playbook`."""
        return self._ansible is not None and self._ansible.destroy_playbook is not None

    @property
    def target_context_field(self) -> str | None:
        """`kube_context` only for `target: kube`: any other playbook never reaches the cluster through strata, so a
        deployment's `kube_context` (set for its Helm steps) must not require a kubeconfig on this agent."""
        return "kube_context" if self.target_context_required else None

    @property
    def target_context_required(self) -> bool:
        """`target: kube` must never act on whichever cluster is current: the deployment has to name one."""
        return self._ansible is not None and self._ansible.target == "kube"

    @classmethod
    def target_context_env(cls, context: str) -> dict[str, str]:
        """`kubernetes.core` reads its context from `K8S_AUTH_CONTEXT`."""
        return {KUBE_CONTEXT_ENV: context}

    def target_context_problem(self, context: str, environ: Mapping[str, str]) -> tuple[str, str] | None:
        """The caller's own `K8S_AUTH_CONTEXT` may only repeat `context`, which must be in the kubeconfig."""
        caller_context = environ.get(KUBE_CONTEXT_ENV)
        if caller_context and caller_context != context:
            return (
                "ansible_kube_context_conflict",
                f"{KUBE_CONTEXT_ENV} is set to '{caller_context}' in the environment. Unset it, or deploy with a "
                "deployment that names that context.",
            )
        kubeconfig = kubeconfig_context_names(environ)
        if context in kubeconfig.names:
            return None
        known = ", ".join(f"'{name}'" for name in kubeconfig.names) or "none"
        return ("ansible_kube_context_missing", f"it is not in the kubeconfig (contexts: {known}).")

    # ------------------------------------------------------------------
    # availability and version
    # ------------------------------------------------------------------

    def is_available(self) -> bool:
        """`ansible-playbook` on PATH, on a control node it runs on (not Windows)."""
        return os.name != "nt" and super().is_available()

    def parse_version(self, raw: str) -> str:
        """`ansible-playbook [core 2.17.1]` -> `2.17.1`."""
        first = raw.strip().splitlines()[0] if raw.strip() else ""
        match = _VERSION.search(first)
        return match.group(1) if match else raw.strip()

    def _galaxy_command(self) -> str:
        """`ansible-galaxy`, beside `ansible-playbook` when the integration names a path to it."""
        command = self.command or "ansible-playbook"
        if os.sep in command or "/" in command:
            return str(Path(command).with_name("ansible-galaxy"))
        return "ansible-galaxy"

    # ------------------------------------------------------------------
    # build time
    # ------------------------------------------------------------------

    def default_output(
        self,
        path: Path,
        resolved: ValueResolution,
        provisioner: ProvisionerModel,
        graph: ResolvedWorkspaceGraph,
    ) -> dict[str, str]:
        """`strata.auto.json`: `{"strata": payload}`, the platform model Terraform also gets, with no secrets. `deploy
        run` rewrites it with the step's own view and the resolved values."""
        del path, resolved, provisioner
        return {PAYLOAD_FILE: json.dumps({"strata": build_strata_payload(graph)})}

    # ------------------------------------------------------------------
    # the run's files
    # ------------------------------------------------------------------

    def _environment(self, path: Path, directory: Path | None) -> dict[str, str]:
        """What every `ansible-playbook` and `ansible-galaxy` call gets: the team's `ansible.cfg`, the collection
        cache when `requirements` is set, and host-key checking that the team's configuration cannot turn off."""
        ansible = self._model()
        env: dict[str, str] = {}
        config = path / "ansible.cfg"
        if config.is_file():
            # Explicit: Ansible ignores an `ansible.cfg` in a world-writable working directory.
            env["ANSIBLE_CONFIG"] = str(config)
        if ansible.requirements is not None:
            cache = path / ".strata-ansible"
            env["ANSIBLE_COLLECTIONS_PATH"] = os.pathsep.join(
                [str(cache / "collections"), "~/.ansible/collections", "/usr/share/ansible/collections"]
            )
            env["ANSIBLE_ROLES_PATH"] = os.pathsep.join(
                [str(cache / "roles"), "~/.ansible/roles", "/usr/share/ansible/roles", "/etc/ansible/roles"]
            )
        if ansible.target == "hosts":
            env["ANSIBLE_HOST_KEY_CHECKING"] = "True"
            env["ANSIBLE_PARAMIKO_HOST_KEY_CHECKING"] = "True"
            if directory is not None and ansible.ssh is not None and ansible.ssh.known_hosts is not None:
                checking = f"-o StrictHostKeyChecking=yes -o UserKnownHostsFile={shlex.quote(str(directory / KNOWN_HOSTS_FILE))}"
            else:
                # The files pinned too: a host's `-o UserKnownHostsFile=/dev/null` would make every key new.
                checking = (
                    "-o StrictHostKeyChecking=accept-new -o UserKnownHostsFile=~/.ssh/known_hosts "
                    "-o GlobalKnownHostsFile=/etc/ssh/ssh_known_hosts"
                )
            # `ssh_args` come first on the ssh command line and ssh keeps the first value of each option, so a
            # host's `ansible_ssh_common_args` or `host_key_checking = False` cannot undo these. The team's own
            # `ssh_args` follow ours.
            env["ANSIBLE_SSH_ARGS"] = f"{checking} {_team_ssh_args(config)}"
        return env

    def _hosts(self, tokens: Mapping[str, str] | None) -> dict[str, Any]:
        """The inventory for `target: hosts` with `hosts`: `{"all": {"hosts": ..., "children": ...}}`.

        Raises:
            ValueError: a targeted resource has no `hosts` entry, a token does not resolve, or `addresses` is not a
                map or list.
        """
        ansible = self._model()
        assert ansible.hosts is not None
        if not self._targets:
            raise ValueError("the step targets no resource, so the inventory would be empty.")
        hosts: dict[str, dict[str, Any]] = {}
        groups: dict[str, set[str]] = {}
        for resource, topologies in sorted(self._targets.items()):
            entry = ansible.hosts.get(resource)
            if entry is None:
                raise ValueError(f"resource '{resource}' is targeted by the step but has no `ansible.hosts` entry.")
            where = f"ansible.hosts.{resource}"
            host_vars = _resolve(entry.vars or {}, tokens, f"{where}.vars")
            names: list[str]
            if entry.address is not None:
                address = str(_resolve(entry.address, tokens, f"{where}.address")).strip()
                if not address:
                    raise ValueError(f"{where}.address resolved to an empty value.")
                names = [resource]
                self._add_host(hosts, resource, address, host_vars, where)
            else:
                assert entry.addresses is not None
                expanded = self._expand(resource, _resolve(entry.addresses, tokens, f"{where}.addresses"), where)
                for name, address in expanded.items():
                    self._add_host(hosts, name, address, host_vars, where)
                names = list(expanded)
                groups.setdefault(_group_name(resource), set()).update(names)
            for topology in topologies:
                groups.setdefault(_group_name(topology), set()).update(names)
        clash = sorted(set(hosts) & set(groups))
        if clash:
            raise ValueError(
                f"'{clash[0]}' would be both a host and a group in the inventory; rename the resource or topology."
            )
        return {
            "all": {
                "hosts": hosts,
                "children": {
                    group: {"hosts": {name: None for name in sorted(members)}}
                    for group, members in sorted(groups.items())
                },
            }
        }

    @staticmethod
    def _add_host(
        hosts: dict[str, dict[str, Any]], name: str, address: str, host_vars: dict[str, Any], where: str
    ) -> None:
        """Add one inventory host; a second host with the same name is an error, never a silent overwrite."""
        if name in hosts:
            raise ValueError(f"{where}: host '{name}' is already in the inventory; rename the resource.")
        hosts[name] = {"ansible_host": _Unsafe(address), **host_vars}

    @staticmethod
    def _expand(resource: str, value: Any, where: str) -> dict[str, str]:
        """`addresses`' resolved value, a JSON map or list, as `{host name: address}`.

        Raises:
            ValueError: it is not a JSON map or list of non-empty strings.
        """
        try:
            parsed = json.loads(value) if isinstance(value, str) else value
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, list):
            items = [(str(index), item) for index, item in enumerate(parsed)]
        elif isinstance(parsed, dict):
            items = [(str(key), item) for key, item in parsed.items()]
        else:
            raise ValueError(f"{where}.addresses must resolve to a JSON map or list of addresses.")
        if not items:
            raise ValueError(f"{where}.addresses resolved to an empty map or list.")
        expanded: dict[str, str] = {}
        for key, address in items:
            if not isinstance(address, str) or not address.strip():
                raise ValueError(f"{where}.addresses: entry '{key}' is not an address.")
            expanded[f"{resource}_{key}"] = address.strip()
        return expanded

    def _inventory(self, tokens: Mapping[str, str] | None) -> dict[str, Any] | None:
        """The inventory strata writes, or `None` when the team's own `inventory` is used."""
        ansible = self._model()
        if ansible.target != "hosts":
            return {
                "all": {
                    "hosts": {
                        "localhost": {
                            "ansible_connection": "local",
                            "ansible_python_interpreter": "{{ ansible_playbook_python }}",
                        }
                    }
                }
            }
        if ansible.inventory is not None:
            return None
        return self._hosts(tokens)

    def _prepare(
        self,
        path: Path,
        directory: Path,
        playbook: str,
        tokens: Mapping[str, str] | None,
        phase: str,
        *,
        check: bool = False,
        write: bool = True,
    ) -> _RunFiles:
        """The argv and environment of one run, with its files written to `directory` (when `write`).

        Raises:
            ValueError: a value does not resolve, or a targeted resource has no address.
        """
        ansible = self._model()
        inventory = self._inventory(tokens)
        variables = _resolve(ansible.vars or {}, tokens, "ansible.vars")
        private_key = known_hosts = None
        if ansible.ssh is not None:
            if ansible.ssh.private_key is not None:
                private_key = str(_resolve(ansible.ssh.private_key, tokens, "ansible.ssh.private_key"))
                if not private_key.strip():
                    raise ValueError("ansible.ssh.private_key resolved to an empty value.")
            if ansible.ssh.known_hosts is not None:
                known_hosts = str(_resolve(ansible.ssh.known_hosts, tokens, "ansible.ssh.known_hosts"))

        inventory_path = directory / INVENTORY_FILE if inventory is not None else path / str(ansible.inventory)
        argv = [str(path / playbook), "-i", str(inventory_path)]
        payload = _payload(path)
        if payload is not None:
            argv += ["-e", f"@{directory / PAYLOAD_RUN_FILE}"]
        if variables:
            argv += ["-e", f"@{directory / VARS_FILE}"]
        if private_key is not None:
            argv += ["--private-key", str(directory / "id_key")]
        if ansible.tags:
            argv += ["--tags", ",".join(ansible.tags)]
        if check:
            argv += ["--check", "--diff"]

        output_file = directory / "outputs.json"
        if write:
            if inventory is not None:
                _write_private(inventory_path, _ansible_yaml(inventory))
            if payload is not None:
                _write_private(directory / PAYLOAD_RUN_FILE, _ansible_yaml(payload))
            if variables:
                _write_private(directory / VARS_FILE, _ansible_yaml(variables))
            if private_key is not None:
                _write_private(directory / "id_key", private_key if private_key.endswith("\n") else f"{private_key}\n")
            if known_hosts is not None:
                _write_private(
                    directory / KNOWN_HOSTS_FILE, known_hosts if known_hosts.endswith("\n") else f"{known_hosts}\n"
                )
        env = {
            **self._environment(path, directory),
            "STRATA_PHASE": phase,
            "STRATA_OUTPUT_FILE": str(output_file),
        }
        return _RunFiles(argv=argv, env=env, output_file=output_file)

    @staticmethod
    def _shown(files: _RunFiles, path: Path, directory: Path) -> str:
        """The argv of a run as `would run:` shows it: the private directory as `<run>`, the source as `.`."""
        text = " ".join(files.argv).replace(str(directory), "<run>").replace(str(path), ".")
        return text.replace(os.sep, "/")

    def _execute(
        self,
        path: Path,
        playbook: str,
        tokens: Mapping[str, str] | None,
        phase: str,
        *,
        env: Mapping[str, str] | None,
        line_callback: Callable[[str, str], None] | None,
        timeout: int,
        check: bool = False,
        keep_outputs: bool = False,
    ) -> CommandResult:
        """Run `playbook` once, in a private directory removed afterwards. A failure names the hosts the recap
        reports unreachable or failed."""
        with _private_directory() as directory:
            try:
                files = self._prepare(path, directory, playbook, tokens, phase, check=check)
            except ValueError as exc:
                return CommandResult(returncode=1, stdout="", stderr=str(exc))
            result = self.run(
                *files.argv,
                cwd=path,
                env={**(env or {}), **files.env},
                timeout=timeout,
                line_callback=line_callback,
            )
            if keep_outputs and result.is_successful:
                self._outputs = read_output_file(files.output_file)
        if result.is_successful:
            return result
        notes = [result.stderr.rstrip()] if result.stderr.strip() else []
        problems = recap_problems(result.stdout)
        if problems:
            notes.append(f"Play recap: {problems}.")
        if result.timed_out:
            notes.append(f"ansible-playbook did not finish within {timeout} seconds.")
        return CommandResult(
            returncode=result.returncode, stdout=result.stdout, stderr="\n".join(notes), timed_out=result.timed_out
        )

    # ------------------------------------------------------------------
    # phases
    # ------------------------------------------------------------------

    def init(
        self,
        path: Path,
        *,
        env: Mapping[str, str] | None = None,
        line_callback: Callable[[str, str], None] | None = None,
        timeout: int = _INIT_TIMEOUT,
        **kwargs: Any,
    ) -> CommandResult:
        """Install the collections and roles `requirements` lists into the cache; nothing to do without it."""
        ansible = self._model()
        if ansible.requirements is None:
            return CommandResult(returncode=0, stdout="", stderr="")
        requirements = path / ansible.requirements
        if not requirements.is_file():
            return CommandResult(returncode=1, stdout="", stderr=f"requirements file not found: {requirements}")
        return run_command(
            [self._galaxy_command(), "install", "-r", str(requirements)],
            cwd=path,
            env={**(env or {}), **self._environment(path, None)},
            timeout=timeout,
            line_callback=line_callback,
        )

    def validate(
        self,
        path: Path,
        *,
        env: Mapping[str, str] | None = None,
        line_callback: Callable[[str, str], None] | None = None,
        timeout: int = _CHECK_TIMEOUT,
        **kwargs: Any,
    ) -> CommandResult:
        """`--syntax-check` against `localhost` only, with the platform model so an `import_playbook` that names
        `strata` resolves; contacts no host. The declared `vars` are not passed: they may need upstream outputs."""
        ansible = self._model()
        playbook = path / ansible.playbook
        if not playbook.is_file():
            return CommandResult(returncode=1, stdout="", stderr=f"playbook not found: {playbook}")
        try:
            payload = _payload(path)
        except ValueError as exc:
            return CommandResult(returncode=1, stdout="", stderr=str(exc))
        with _private_directory() as directory:
            extra: list[str] = []
            if payload is not None:
                _write_private(directory / PAYLOAD_RUN_FILE, _ansible_yaml(payload))
                extra = ["-e", f"@{directory / PAYLOAD_RUN_FILE}"]
            return self.run(
                "--syntax-check",
                "-i",
                "localhost,",
                *extra,
                str(playbook),
                cwd=path,
                env={**(env or {}), **self._environment(path, None)},
                timeout=timeout,
                line_callback=line_callback,
            )

    def plan(
        self,
        path: Path,
        *,
        env: Mapping[str, str] | None = None,
        resolved_values: Mapping[str, str] | None = None,
        line_callback: Callable[[str, str], None] | None = None,
        dry_run: bool = False,
        timeout: int = _RUN_TIMEOUT,
        **kwargs: Any,
    ) -> CommandResult:
        """A preview: `--check --diff` when the provisioner sets `check` and a preview was asked for (`dry_run`);
        otherwise `would run: ...`, after checking that every value resolves and every target has an address.

        A real `deploy run` calls this before the apply too, and never runs the check there.
        """
        ansible = self._model()
        if not (path / ansible.playbook).is_file():
            return CommandResult(returncode=1, stdout="", stderr=f"playbook not found: {path / ansible.playbook}")
        if dry_run and ansible.check:
            return self._execute(
                path,
                ansible.playbook,
                resolved_values,
                "plan",
                env=env,
                line_callback=line_callback,
                timeout=timeout,
                check=True,
            )
        with _private_directory() as directory:
            try:
                files = self._prepare(path, directory, ansible.playbook, resolved_values, "plan", write=False)
            except ValueError as exc:
                return CommandResult(returncode=1, stdout="", stderr=str(exc))
            shown = self._shown(files, path, directory)
        return CommandResult(returncode=0, stdout=f"would run: ansible-playbook {shown}", stderr="")

    def deploy(
        self,
        path: Path,
        *,
        env: Mapping[str, str] | None = None,
        resolved_values: Mapping[str, str] | None = None,
        line_callback: Callable[[str, str], None] | None = None,
        timeout: int = _RUN_TIMEOUT,
        **kwargs: Any,
    ) -> CommandResult:
        """Run the playbook, then keep what it wrote to `STRATA_OUTPUT_FILE` for `output()`."""
        ansible = self._model()
        self._outputs = None
        return self._execute(
            path,
            ansible.playbook,
            resolved_values,
            "apply",
            env=env,
            line_callback=line_callback,
            timeout=timeout,
            keep_outputs=True,
        )

    def output(self, path: Path, **kwargs: Any) -> CommandResult:
        """What the last `deploy()` wrote to `STRATA_OUTPUT_FILE`, read like a script's (`_sensitive` included)."""
        return CommandResult(returncode=0, stdout="{}", stderr="") if self._outputs is None else self._outputs

    def _cannot_destroy(self) -> IntegrationError:
        return IntegrationError(f"{self.name} does not support destroy: set `ansible.destroy_playbook` (ADR-0070).")

    def destroy(
        self,
        path: Path,
        *,
        env: Mapping[str, str] | None = None,
        resolved_values: Mapping[str, str] | None = None,
        line_callback: Callable[[str, str], None] | None = None,
        timeout: int = _RUN_TIMEOUT,
        **kwargs: Any,
    ) -> CommandResult:
        """Run `destroy_playbook` with `STRATA_PHASE=destroy`.

        Raises:
            IntegrationError: the provisioner sets no `destroy_playbook`.
        """
        if not self.supports_destroy:
            raise self._cannot_destroy()
        ansible = self._model()
        assert ansible.destroy_playbook is not None
        if not (path / ansible.destroy_playbook).is_file():
            return CommandResult(
                returncode=1, stdout="", stderr=f"playbook not found: {path / ansible.destroy_playbook}"
            )
        return self._execute(
            path,
            ansible.destroy_playbook,
            resolved_values,
            "destroy",
            env=env,
            line_callback=line_callback,
            timeout=timeout,
        )

    def plan_destroy(
        self, path: Path, *, resolved_values: Mapping[str, str] | None = None, **kwargs: Any
    ) -> CommandResult:
        """What `destroy()` would run. Never executes.

        Raises:
            IntegrationError: the provisioner sets no `destroy_playbook`.
        """
        if not self.supports_destroy:
            raise self._cannot_destroy()
        ansible = self._model()
        assert ansible.destroy_playbook is not None
        with _private_directory() as directory:
            try:
                files = self._prepare(
                    path, directory, ansible.destroy_playbook, resolved_values, "destroy", write=False
                )
            except ValueError as exc:
                return CommandResult(returncode=1, stdout="", stderr=str(exc))
            shown = self._shown(files, path, directory)
        return CommandResult(returncode=0, stdout=f"would run: ansible-playbook {shown}", stderr="")
