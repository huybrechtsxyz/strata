#!/usr/bin/env python3
"""Pydantic models for provisioner and provisioning-step configuration validation.

See ADR-0011 for the conceptual design: `Topology` (grouping) and
`ProvisionerModel` (tool) are deliberately decoupled — `ProvisioningStepModel`
is the only place a tool binding and a set of targets (resources/namespaces)
come together, ordered via `depends_on` (not `priority` — see ADR-0011).

Neither model here is a standalone kind (no `PlatformKind`/`apiVersion`
wrapper, no dedicated service) — both are sub-models used as fields within
the future `Workspace` kind, the same way `SourceModel`/`AuthenticationModel`
are reusable sub-models, not documents of their own.

`ProvisionerModel.version` (this ADR's original field) is **removed** by
ADR-0021 D4 and replaced by `.integration`, naming an `Integration` document
that owns the expected version instead. Three places modelled the same fact
in v1 with nothing arbitrating between them; see that ADR for the evidence
and the reasoning for which one won.
"""

import re
from collections.abc import Collection
from typing import Annotated, Any, ClassVar, Literal

from pydantic import Field, ValidationInfo, field_validator, model_validator

from strata.models.common_models import (
    PlatformBaseModel,
    PlatformKind,
    PlatformName,
    SourceModel,
    validate_script_file,
)
from strata.models.reference_fields import References, RemoteReference
from strata.utils.builtin_types import SYNC_PROVISIONER_TYPES, TERRAFORM_COMPATIBLE_TYPES, ProvisionerType
from strata.utils.dependency_order import topological_order
from strata.utils.names import check_unique_names
from strata.utils.path_safety import validate_not_option_like, validate_relative_path

#: The slot segment of a `var_files` entry: a `PlatformName`, as `WorkspaceAssetModel.slot` is.
_VAR_FILE_SLOT = re.compile(r"^[a-z][a-z0-9_-]*$")
_WILDCARD_CHARACTERS = frozenset("*?[]")


def _var_file_entry_problem(entry: str) -> str | None:
    """Why `entry` is not `<slot>/<path inside the asset>`, or None when it is.

    A backslash, an absolute path, a `..`, a `.` or an empty segment would all let the entry name something other
    than one file inside the slot's copied folder, and a wildcard has no order.
    """
    if "\\" in entry:
        return "uses '\\': write the path with '/'"
    if entry.startswith("/") or (len(entry) >= 2 and entry[1] == ":"):
        return "is absolute: write it as <slot>/<path inside the asset>"
    segments = entry.split("/")
    if len(segments) < 2:
        return "names no file: write it as <slot>/<path inside the asset>"
    if not _VAR_FILE_SLOT.match(segments[0]):
        return f"starts with '{segments[0]}', which is not a slot name (lowercase letters, digits, '-' and '_')"
    if any(segment in ("", ".", "..") for segment in segments[1:]):
        return "has an empty, '.' or '..' segment: name one file inside the slot's folder"
    if _WILDCARD_CHARACTERS & set(entry):
        return "has a wildcard: list each file, in the order Terraform should read them"
    return None


class ProvisionerBackendModel(PlatformBaseModel):
    """IaC state backend configuration. Only valid when a Provisioner's `tool` is 'terraform' or 'opentofu'."""

    type: str = Field(
        ..., min_length=1, description="Backend type (e.g. 'terraform_cloud', 's3', 'azurerm', 'gcs', 'local')"
    )
    configuration: dict[str, Any] = Field(
        description="Backend settings, each passed to `terraform init` as one `-backend-config key=value`. Values "
        "may contain `${var:}`, `${secret:}`, `${feature:}`, `${output:STEP.KEY}`, `${artifact:NAME.FIELD}` and the "
        "deployment's own `${deployment:name}` / `${deployment:tenant}` tokens, resolved when `deploy run` starts the "
        "step. A "
        'non-string value is converted with Python\'s `str()`, so write a boolean as a quoted string (`"true"`).'
    )


class ProvisionerAnsiblePropertiesModel(PlatformBaseModel):
    """Deprecated: use `ansible` instead. Nothing reads these properties; they still validate, with a warning, for
    one minor release.

    Design notes:
    Deprecated by ADR-0070.
    """

    playbook: str | None = Field(None, description="Deprecated: use `ansible.playbook`.")
    inventory: str | None = Field(None, description="Deprecated: use `ansible.inventory`.")
    ssh_private_key_secret: str | None = Field(None, description="Deprecated: use `ansible.ssh.private_key`.")
    extra_vars: dict[str, str] | None = Field(None, description="Deprecated: use `ansible.vars`.")


#: An Ansible variable name: what `-e` accepts as a top-level key (Ansible's own `isidentifier()` rule, ASCII only).
_ANSIBLE_VAR_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

#: The variable the build-time payload file sets (ADR-0070); a declared variable may not shadow it.
ANSIBLE_PAYLOAD_VAR = "strata"

#: Connection variables that would replace the SSH options strata sets to check host keys (ADR-0070).
ANSIBLE_HOST_KEY_OVERRIDES = frozenset(
    {
        "ansible_ssh_args",
        "ansible_host_key_checking",
        "ansible_ssh_host_key_checking",
        "ansible_paramiko_host_key_checking",
    }
)

#: Playbook file extensions `ansible-playbook` reads.
_PLAYBOOK_EXTENSIONS = (".yml", ".yaml")


def _validate_ansible_var_names(names: list[str], where: str) -> None:
    """Raise when a name is not a valid Ansible variable name, is the reserved payload variable, or would turn off
    host-key checking."""
    for name in names:
        if not _ANSIBLE_VAR_NAME.fullmatch(name):
            raise ValueError(f"{where}: '{name}' is not an Ansible variable name (letters, digits and '_').")
        if name == ANSIBLE_PAYLOAD_VAR:
            raise ValueError(f"{where}: '{ANSIBLE_PAYLOAD_VAR}' is reserved for the platform model strata passes.")
        if name in ANSIBLE_HOST_KEY_OVERRIDES:
            raise ValueError(f"{where}: '{name}' would turn off the host-key checking strata always does.")


def _validate_source_file(value: str, field: str, extensions: tuple[str, ...] | None = None) -> str:
    """A path relative to the provisioner's source: no traversal, not read as an option, with an allowed suffix."""
    validate_not_option_like(value, field)
    path = validate_relative_path(value)
    if not path:
        raise ValueError(f"'{field}' must name a file.")
    if extensions is not None and not path.endswith(extensions):
        raise ValueError(f"'{field}' must be a {' or '.join(extensions)} file: '{value}'.")
    return path


class AnsibleHostModel(PlatformBaseModel):
    """How Ansible reaches one target resource: its address, or a map or list output of addresses, and its
    connection variables.

    Rules:
    - `address` resolves to one host, named after the resource.
    - `addresses` must resolve to a JSON map or list (a Terraform map or list output): one host per entry, named
      `<resource>_<key>` or `<resource>_<index>`, each also in a group named after the resource.
    """

    schema_rules: ClassVar[tuple[str, ...]] = ("Set exactly one of `address` and `addresses`.",)

    address: str | None = Field(
        None,
        description="The host's address or DNS name. Value tokens are resolved, for example "
        "`${output:infrastructure.vm_ip}`.",
    )
    addresses: str | None = Field(
        None,
        description="A token that resolves to a JSON map or list of addresses, for example a Terraform map output "
        "`${output:infrastructure.vm_ips}`. Each entry becomes one host named `<resource>_<key>` (a list: "
        "`<resource>_<index>`), in a group named after the resource.",
    )
    vars: dict[str, Any] | None = Field(
        None,
        description="Host variables, for example `ansible_user`, `ansible_become`, `ansible_connection: winrm` or "
        "`ansible_ssh_common_args` for a jump host. String values may hold value tokens, secrets included; the "
        "inventory is written to a private directory and removed after the run.",
    )

    @model_validator(mode="after")
    def validate_one_address(self) -> "AnsibleHostModel":
        """Exactly one of `address` and `addresses`."""
        if (self.address is None) == (self.addresses is None):
            raise ValueError("set exactly one of 'address' and 'addresses'.")
        return self

    @field_validator("vars")
    @classmethod
    def validate_var_names(cls, v: dict[str, Any] | None) -> dict[str, Any] | None:
        """Host variables are Ansible variables."""
        if v is not None:
            _validate_ansible_var_names(list(v), "vars")
        return v


class AnsibleSshModel(PlatformBaseModel):
    """The SSH credentials and host keys an Ansible run uses. Without this block the control node's own SSH setup
    (an agent, `~/.ssh`) is used."""

    private_key: str | None = Field(
        None,
        description="The SSH private key, as a token such as `${secret:VM_SSH_KEY}`. Written to a file only this "
        "run can read, passed as `--private-key`, and removed afterwards.",
    )
    known_hosts: str | None = Field(
        None,
        description="Lines in OpenSSH `known_hosts` format (`address keytype key`), usually a token such as "
        "`${output:infrastructure.known_hosts}`. When set, host keys are checked strictly against these lines; "
        "when unset, a new host's key is accepted on first contact and a changed key fails "
        "(`StrictHostKeyChecking=accept-new`). Checking is never turned off.",
    )


class ProvisionerAnsibleModel(PlatformBaseModel):
    """What an `ansible` provisioner runs: the team's own playbook, unchanged, with the inventory, values and
    credentials strata supplies.

    Rules:
    - `target: hosts` (the default): each resource the step targets is a host, in a group named after its
      topology, and `hosts` gives its address. Every targeted resource needs a `hosts` entry.
    - `target: local`: the inventory is `localhost` alone, for a playbook that reaches its targets through an API
      (a cloud). `hosts`, `inventory` and `ssh` are not valid with it.
    - `target: kube`: the same, against the deployment's cluster: its `kube_context` reaches `kubernetes.core` as
      `K8S_AUTH_CONTEXT`, and a deployment that names none cannot run the step.
    - `inventory`: the team's own inventory file or inventory plugin configuration, instead of `hosts`.
    - The playbook receives the platform model as `strata` (no secrets) and exactly the `vars` listed here.
    - Without `destroy_playbook` the step cannot be destroyed.

    Design notes:
    Only valid when a Provisioner's `tool` is 'ansible'
    (docs/decisions/0070-ansible-runs-the-teams-playbook-with-declared-values.md).
    """

    schema_rules: ClassVar[tuple[str, ...]] = (
        "`target: local` and `target: kube` take no `hosts`, `inventory` or `ssh`.",
        "With `target: hosts`, set `hosts` or `inventory`, not both.",
        "`playbook` and `destroy_playbook` are `.yml` or `.yaml` files inside the source directory; `inventory` and "
        "`requirements` are files inside it too.",
        "Variable names are Ansible variable names (letters, digits and `_`); `strata` is reserved, and so are "
        "`ansible_ssh_args` and the `host_key_checking` variables (`ansible_`, `ansible_ssh_`, `ansible_paramiko_`), "
        "here and in host `vars`.",
        "A tag holds no `,`.",
    )

    playbook: str = Field(description="Playbook to run, relative to this provisioner's `source` directory.")
    target: Literal["hosts", "local", "kube"] = Field(
        "hosts",
        description="`hosts`: the step's target resources are the inventory, addressed through `hosts` or "
        "`inventory`. `local`: the inventory is `localhost`, for playbooks that work through an API. `kube`: "
        "`localhost`, against the deployment's `kube_context` (`K8S_AUTH_CONTEXT`), which the deployment must set.",
    )
    hosts: dict[PlatformName, AnsibleHostModel] | None = Field(
        None,
        description="Per target resource (the resource name as key): its address and host variables. Only with "
        "`target: hosts`, and not with `inventory`.",
    )
    inventory: str | None = Field(
        None,
        description="The team's own inventory file or inventory plugin configuration (for example `azure_rm.yml`), "
        "relative to the source directory, used instead of `hosts`. Only with `target: hosts`.",
    )
    ssh: AnsibleSshModel | None = Field(None, description="SSH private key and host keys. Only with `target: hosts`.")
    vars: dict[str, Any] | None = Field(
        None,
        description="The variables the playbook receives, and the only way a secret reaches it. A literal keeps its "
        "YAML type; a string with value tokens (`${var:}`, `${secret:}`, `${output:}`) is resolved to a string. "
        "Written to a file only this run can read, passed with `-e`, and removed afterwards. `strata` is reserved.",
    )
    requirements: str | None = Field(
        None,
        description="A `requirements.yml` relative to the source directory: its collections and roles are installed "
        "into a cache before the playbook runs.",
    )
    tags: list[str] | None = Field(None, description="Run only the tasks with these tags (`--tags`).")
    check: bool = Field(
        False,
        description="When true, a preview (`--dry-run`, `deploy plan`) runs the playbook with `--check --diff`. Only as "
        "safe as the playbook's modules: `command` and `shell` tasks are skipped or run, depending on the task. When "
        "false, a preview only prints what would run.",
    )
    destroy_playbook: str | None = Field(
        None,
        description="Playbook `deploy destroy --force` runs, relative to the source directory. When unset, the step "
        "cannot be destroyed.",
    )

    @field_validator("playbook", "destroy_playbook")
    @classmethod
    def validate_playbook(cls, v: str | None, info: ValidationInfo) -> str | None:
        """A `.yml` or `.yaml` file inside the source directory."""
        return None if v is None else _validate_source_file(v, str(info.field_name), _PLAYBOOK_EXTENSIONS)

    @field_validator("inventory", "requirements")
    @classmethod
    def validate_source_paths(cls, v: str | None, info: ValidationInfo) -> str | None:
        """A file inside the source directory."""
        return None if v is None else _validate_source_file(v, str(info.field_name))

    @field_validator("vars")
    @classmethod
    def validate_var_names(cls, v: dict[str, Any] | None) -> dict[str, Any] | None:
        """Variables are Ansible variables, and `strata` is the payload's."""
        if v is not None:
            _validate_ansible_var_names(list(v), "vars")
        return v

    @field_validator("tags")
    @classmethod
    def validate_tags(cls, v: list[str] | None) -> list[str] | None:
        """Tags are joined into one `--tags` argument, so none may hold a comma or be empty."""
        if v is not None:
            for tag in v:
                if not tag or "," in tag or tag.startswith("-"):
                    raise ValueError(f"tags: '{tag}' must be non-empty, hold no ',' and not start with '-'.")
        return v

    def declared_values(self, resources: Collection[str] | None = None) -> dict[str, Any]:
        """What strata resolves for a run: `hosts`, `ssh` and `vars`. With `resources`, only those resources'
        `hosts` entries: a step never resolves the address of a resource it does not target."""
        values = self.model_dump(mode="json", include={"hosts", "ssh", "vars"})
        if resources is not None and values.get("hosts"):
            values["hosts"] = {name: entry for name, entry in values["hosts"].items() if name in resources}
        return values

    @model_validator(mode="after")
    def validate_target(self) -> "ProvisionerAnsibleModel":
        """One way to say where the playbook runs: `hosts`, `inventory`, or `target: local` or `kube`."""
        if self.target != "hosts":
            extra = [name for name in ("hosts", "inventory", "ssh") if getattr(self, name) is not None]
            if extra:
                raise ValueError(f"target '{self.target}' runs against localhost only; remove {', '.join(extra)}.")
            return self
        if self.hosts is not None and self.inventory is not None:
            raise ValueError("set 'hosts' or 'inventory', not both.")
        if not self.hosts and self.inventory is None:
            raise ValueError("target 'hosts' needs 'hosts' (an address per target resource) or 'inventory'.")
        return self


class ProvisionerGitOpsModel(PlatformBaseModel):
    """Where a GitOps provisioner (`argocd` or `flux`) pushes the file it renders: an already-declared git
    `remote` and the `output_file` path inside it. The Argo CD Application or Flux Kustomization that
    watches that repository is set up separately and is outside strata.

    Design notes:
    Only valid when a Provisioner's `tool` is a `SYNC_PROVISIONER_TYPES` member
    (argocd, flux) — docs/design/gitops-integration.md.

    GitOps provisioners render a values/config file (via `output.template`,
    already tool-agnostic — ADR-0023 D3) and push it to an already-declared
    git remote, where the in-cluster ArgoCD Application/Flux Kustomization
    (bootstrapped separately, entirely out of strata's scope) watches for
    changes. This model carries only the push *destination* — not v1's
    loose `stage.backend.integration`/`.remote` (that field is earmarked for
    terraform state config in this schema; reusing it here would be the
    exact "type lie" `RemoteFetch`'s own docstring already warns against
    elsewhere).
    """

    remote: Annotated[PlatformName, RemoteReference()] = Field(
        description="The already-declared git remote (strata.yaml spec.remotes) holding the GitOps config repo."
    )
    output_file: str = Field(
        description="Path inside the remote's repository of the file this provisioner renders and "
        "pushes. Relative, without `..`.\n\n"
        "Design notes: Path, relative to the remote's root, of the file this "
        "provisioner renders and pushes."
    )
    branch: str | None = Field(
        default=None,
        description="The branch pushed to, when `remote` has a `path` (a checkout your pipeline made). Required "
        "there with `action: push`. A remote with a `reference` pushes to that reference, so `branch` is not "
        "valid with one.",
    )
    action: Literal["none", "commit", "push"] = Field(
        default="push",
        description="How far strata goes in a `path` remote's checkout: `push` (default) writes, commits and "
        "pushes; `commit` writes and commits; `none` writes the file only. A later pipeline step does the rest. "
        "`commit` and `none` need a `path` remote.\n\n"
        "Design notes: docs/design/remote-commit-provenance.md, 'Writing to a path remote'. The remote is in another "
        "document, so "
        "`validate` checks the pairing, not this schema.",
    )

    @field_validator("branch")
    @classmethod
    def validate_branch(cls, v: str | None) -> str | None:
        """A branch name is an argument to `git push`, so it must not read as an option."""
        if v is not None:
            validate_not_option_like(v, "branch")
        return v

    @field_validator("output_file")
    @classmethod
    def validate_output_file(cls, v: str) -> str:
        """Reject an absolute path or a '..' segment (found on code review,
        2026-10-02) — `git_push.py` joins this verbatim onto the GitOps
        checkout directory (`checkout_path / output_file`) and writes there
        directly, before `git add` ever runs. `pathlib`'s `/` operator does
        not sanitise '..', and silently *discards* the left side entirely
        when the right side is absolute — an unvalidated `output_file` could
        write anywhere on disk the process can reach. Same guard
        `SourceModel.source_path`/`.target_path` already use
        (`strata.utils.path_safety.validate_relative_path`) — this field is
        the same risk class and had no reason to be the one exception.
        """
        return validate_relative_path(v)


#: Narrower than the general SCRIPT_EXTENSIONS (common_models.py) — this
#: tool's own supported interpreters only (ps1/sh/bash/py/bat), not the
#: lifecycle-hook set's .js/.mjs/.go (docs/design/script-provisioner.md).
SCRIPT_PROVISIONER_EXTENSIONS = frozenset({".ps1", ".sh", ".bash", ".py", ".bat"})

#: The characters a `${var:KEY}` token key may hold (utils/value_tokens.py), so a listed key can name any value.
_VALUE_KEY = re.compile(r"[A-Za-z0-9_.-]+")


class ProvisionerScriptModel(PlatformBaseModel):
    """What a `script` provisioner runs: a `file` relative to the provisioner's `source` directory, and the
    arguments for each phase it can run in.

    Rules:
    - `args` are used by `deploy run` (the apply). `plan_args` are used only when a preview is requested
      (`--dry-run`, `deploy plan`), and `destroy_args` only by `deploy destroy`.
    - Without `plan_args`, a preview never executes the script; it only prints what would run.
    - Without `destroy_args`, the step cannot be destroyed.
    - strata cannot check that the script is free of side effects when it runs with `plan_args`. Every run sets
      `STRATA_PHASE` to `plan`, `apply` or `destroy`, so the script can refuse an action that does not fit the phase.
    - Without `values`, `STRATA_VALUES` holds every resolved value. With it, only the listed keys (and the
      `deployment:` entries). `args`, `plan_args` and `destroy_args` still resolve any token.

    Design notes:
    Only valid when a Provisioner's `tool` is 'script' (docs/design/script-provisioner.md).
    """

    file: str = Field(description="Script path, relative to this provisioner's 'source' directory")
    args: list[str] | None = Field(
        None,
        description="Arguments passed to the script by `deploy run` (the apply). Value tokens are resolved. "
        "The rendered `output.template` path, if any, is appended as the last argument.",
    )
    plan_args: list[str] | None = Field(
        None,
        description="Arguments for a preview run (`--dry-run`, `deploy plan`). When set, a preview runs the script "
        "with these arguments, so the script must not change anything in that mode; the environment variable "
        "`STRATA_PHASE` is `plan`. A real `deploy run` never runs them. When unset, a preview only prints what "
        "would run.",
    )
    destroy_args: list[str] | None = Field(
        None,
        description="Arguments for `deploy destroy --force`. When set, the step can be destroyed and the script runs "
        "with these arguments and `STRATA_PHASE=destroy`; `deploy destroy --dry-run` only prints what would run. "
        "When unset, the step cannot be destroyed.",
    )
    values: list[str] | None = Field(
        None,
        description="Keys the script may read from the environment variable `STRATA_VALUES`: variable, secret and "
        "feature keys, and `<step>.<key>` outputs of earlier steps. When unset, the script receives every resolved "
        "value; when set (an empty list is allowed), only these, plus the `deployment:name` and `deployment:tenant` "
        "entries. It limits `STRATA_VALUES` only: arguments can still use any token, and a secret in an argument is "
        "visible in the process list. A listed key that does not resolve fails the step.",
    )

    @field_validator("values")
    @classmethod
    def validate_values(cls, v: list[str] | None) -> list[str] | None:
        """Plain keys only, each once: `deployment:` entries are always delivered, so they are not listed."""
        if v is None:
            return v
        for key in v:
            if not _VALUE_KEY.fullmatch(key):
                raise ValueError(f"'{key}' is not a value key: use letters, digits, '_', '-' and '.' only")
        duplicates = sorted({key for key in v if v.count(key) > 1})
        if duplicates:
            raise ValueError(f"listed more than once: {duplicates}")
        return v

    @field_validator("file")
    @classmethod
    def validate_file(cls, v: str) -> str:
        """Solution-relative containment + a supported extension — reuses
        `validate_script_file()` (common_models.py), same function
        `ScriptPathModel.file` already calls, narrowed to this tool's own
        extension set. Filesystem existence is deliberately not checked —
        same precedent as `ScriptPathModel`: the file may live in a remote
        not yet materialised."""
        return validate_script_file(v, allowed=SCRIPT_PROVISIONER_EXTENSIONS)


class OutputModel(PlatformBaseModel):
    """Replaces the default Terraform output with a file rendered from a Jinja2 template, for cases the
    default output does not cover. Valid for any tool. `build run` only validates the template; it
    cannot render it because not every value is resolved at build time.

    Design notes:
    The Jinja2 full-file-template escape hatch (ADR-0023 D3;
    docs/design/value-token-resolution.md's "Value Supply Mechanisms", option
    C) - generating an entire custom file `default_output()`'s built-in
    projection doesn't produce. Valid for any `tool` - unlike `backend`/
    `properties`, nothing about this field is tool-specific (same mechanism
    on the workload pipeline's `ModuleModel.spec.output` too, once that's
    wired up).

    `build run` can only **validate** `template` (its referenced names exist
    somewhere in the declared schema - no rendering, since build never has
    every value resolved). The actual render is deploy-time only: `deploy run` does it,
    once every value is resolved - see docs/design/value-token-resolution.md.
    """

    template: str | None = Field(
        None,
        description="Path of a Jinja2 template rendered in place of the default output. "
        "`@<remote>/` paths are not supported.\n\n"
        "Design notes: Workspace-relative path to a Jinja2 template rendered in place "
        "of the default output projection. '@repo/' cross-repo templates not supported "
        "yet - no evidenced need for it.",
    )


class ProvisionerModel(PlatformBaseModel):
    """A tool definition: which `tool` runs, where its code is (`source`) and its tool-specific settings. A
    provisioner does not say what it acts on: an `execution` step binds it to targets.

    Design notes:
    A tool, its source location, and tool-specific config.

    Deliberately has no topology/targets binding (ADR-0011) — see
    `ProvisioningStepModel` for that. `tool` is an open string, not a closed
    `ProvisionerType` enum: v1's real `DeployerFactory` supports
    user-registered provisioner plugins beyond the known built-ins, so a
    custom tool name must remain schema-valid (same reasoning as
    `Module.spec.type`, ADR-0009 Decision 9). Fields below that are only
    meaningful for a specific known tool (`backend` for terraform,
    `ansible` and the deprecated `properties` for ansible, `script` for script) are only rejected when
    `tool` is a *recognized* built-in that's known to be wrong — an
    unrecognized `tool` (a possible custom plugin) is never rejected by
    these checks.
    """

    schema_rules: ClassVar[tuple[str, ...]] = (
        "`source` is required unless `tool` is `argocd` or `flux`, which render from the platform artifact.",
        "Tool-specific blocks are rejected for other known tools: `backend` only for terraform and "
        "opentofu, `ansible` and `properties` only for ansible, `gitops` only for argocd and flux, `script` only "
        "for script. A custom tool name is never rejected.",
        "`script` is required when `tool` is `script`.",
        "`ansible` is required when `tool` is `ansible`, unless the deprecated `properties` is set.",
        "A provisioner cannot depend on itself.",
    )

    name: PlatformName = Field(description="Unique provisioner name")
    description: str | None = Field(None, description="Optional description for documentation purposes")
    tool: PlatformName = Field(
        description="Tool this provisioner runs: terraform, opentofu, ansible, bicep, script, "
        "helm, compose, argocd or flux, or a custom provisioner plugin name.\n\n"
        "Design notes: Tool this provisioner runs (e.g. terraform, ansible, helm, "
        "compose, argocd, flux, bicep, or a custom provisioner plugin name)"
    )
    source: SourceModel | None = Field(
        None,
        description="Source location for this provisioner's IaC/chart code. Required unless `tool` is a known "
        "sync/GitOps type (argocd, flux), which render from the platform artifact instead.",
    )
    backend: ProvisionerBackendModel | None = Field(
        None, description="State backend configuration. Only valid when tool is 'terraform' or 'opentofu'."
    )
    properties: ProvisionerAnsiblePropertiesModel | None = Field(
        None, description="Deprecated: use `ansible`. Nothing reads it; it validates with a warning."
    )
    ansible: ProvisionerAnsibleModel | None = Field(
        None, description="The playbook to run and what it receives. Required when tool is 'ansible'."
    )
    gitops: ProvisionerGitOpsModel | None = Field(
        None, description="GitOps push destination. Only valid when tool is a sync type ('argocd', 'flux')."
    )
    script: ProvisionerScriptModel | None = Field(
        None, description="Script file + args to run. Required when tool is 'script'."
    )
    configuration: dict[str, Any] | None = Field(
        None, description="Tool-specific passthrough configuration, not validated by strata."
    )
    integration: Annotated[PlatformName, References(PlatformKind.INTEGRATION)] | None = Field(
        None,
        description="Name of an Integration document this provisioner binds to, supplying the "
        "tool's expected version, transport and authentication. When unset, strata "
        "binds the single compatible registered Integration and reports an error, "
        "rather than guessing, when several match. Valid for any tool.\n\n"
        "Design notes: Name of an Integration document this provisioner binds to, for "
        "the tool's expected version, transport and authentication (ADR-0021 D4). If "
        "unset, resolution auto-binds to the sole compatible registered Integration "
        "and errors — rather than guessing — when more than one candidate exists. "
        "Valid for any 'tool' (unlike v1, which only allowed this for "
        "terraform/ansible/bicep): every tool eventually needs a binding, not just the "
        "ones v1 happened to build CLI checks for.",
    )
    output: OutputModel | None = Field(
        None,
        description="Replace the default output with a rendered Jinja2 template. Valid for any "
        "tool; `build run` only validates it.\n\n"
        "Design notes: Jinja2 full-file-template escape hatch, replacing the default "
        "output projection. Valid for any 'tool' (ADR-0023 D3) — build run only "
        "validates it, see OutputModel.",
    )
    depends_on: list[PlatformName] | None = Field(
        None,
        description="Names of other provisioners in this workspace whose `source` must be "
        "materialised before this one's, so this provisioner's code can use their "
        "files (for example a relative Terraform module path). A dependency needs no "
        "execution step of its own. It does not imply an execution order: use a step's "
        "`depends_on` for that.\n\n"
        "Design notes: Names of other Provisioners in this same workspace whose "
        "'source' must be materialised before this one's, independent of "
        "'execution'/'targets' (ADR-0029). A dependency provisioner named here does "
        "not need its own execution step — it is synced purely to make its files "
        "available on disk for this provisioner's own source code to compose (e.g. a "
        "relative Terraform module path) at build time. Never implies an execution "
        "order or deploy-time relationship by itself — see "
        "ProvisioningStepModel.depends_on for that, which names steps, not "
        "provisioners.",
    )

    @model_validator(mode="after")
    def validate_source_required_unless_sync(self) -> "ProvisionerModel":
        """`source` is required when `tool` is a *recognized* non-sync built-in.

        v1's `WorkspaceIacModel.validate_provisioner_fields()` does an
        unconditional string check with no unrecognized-tool exception — but
        that's an artifact of simple code, not a deliberate "custom plugins
        can't be sync-like" design decision (v1 never reasoned about this
        case). A custom provisioner plugin could legitimately be its own
        sync/GitOps-style tool needing no `source`, just as argocd/flux are
        built-in — we have no basis to assume otherwise for an unrecognized
        `tool`, so it's not enforced either way. Only *recognized* non-sync
        built-ins (terraform, ansible, ...) are required to have a `source`.
        """
        if self.tool in {t.value for t in SYNC_PROVISIONER_TYPES}:
            return self
        try:
            ProvisionerType(self.tool)
        except ValueError:
            return self  # unrecognized — may be a custom sync-like plugin
        if self.source is None:
            raise ValueError(
                f"Provisioner '{self.name}': 'source' is required for tool '{self.tool}' (not a sync/GitOps type)."
            )
        return self

    @model_validator(mode="after")
    def validate_backend_only_for_terraform(self) -> "ProvisionerModel":
        """`backend` is rejected only for a *recognized* non-terraform built-in.

        v1's real ADR-0071 added strict rejection after finding `backend`/
        `output` validated successfully but were silently ignored for the
        wrong *known* provisioner type (e.g. `tool: ansible`) — a genuine,
        valuable protection, kept here. But a custom/unrecognized `tool` has
        no such known-wrong answer: its own plugin code is the only consumer
        of `ProvisionerModel`, and the plugin author may legitimately reuse
        the typed `backend` shape for their own tool's state config. Adding
        official, first-party support for a brand-new tool (elevating it out
        of "unrecognized") is a code change — updating `ProvisionerType`/
        `TERRAFORM_COMPATIBLE_TYPES` alongside it is an expected part of that
        same contribution, not something to force through schema leniency.
        """
        if self.backend is not None:
            try:
                known = ProvisionerType(self.tool)
            except ValueError:
                return self  # unrecognized — plugin's own code decides
            if known not in TERRAFORM_COMPATIBLE_TYPES:
                raise ValueError(
                    f"Provisioner '{self.name}': 'backend' is only valid for tool 'terraform' or 'opentofu'."
                )
        return self

    @model_validator(mode="after")
    def validate_properties_only_for_ansible(self) -> "ProvisionerModel":
        """`properties` is rejected only for a *recognized* non-ansible built-in.

        Same reasoning as `backend` above: reject a known mismatch (real
        ADR-0071 protection), but allow an unrecognized/custom tool through
        — its own plugin code, not strata core, is the consumer.
        """
        if self.properties is not None:
            try:
                known = ProvisionerType(self.tool)
            except ValueError:
                return self
            if known != ProvisionerType.ANSIBLE:
                raise ValueError(f"Provisioner '{self.name}': 'properties' is only valid for tool 'ansible'.")
        return self

    @model_validator(mode="after")
    def validate_ansible_required_and_scoped(self) -> "ProvisionerModel":
        """`ansible` is required for tool 'ansible' and rejected for every other *recognized* built-in, as
        `script` is. A provisioner that still sets only the deprecated `properties` validates (with a warning from
        `strata validate`) and fails at deploy, since nothing reads `properties` (ADR-0070).
        """
        try:
            known = ProvisionerType(self.tool)
        except ValueError:
            return self  # unrecognized — plugin's own code decides
        if known == ProvisionerType.ANSIBLE and self.ansible is None and self.properties is None:
            raise ValueError(f"Provisioner '{self.name}': 'ansible' is required for tool 'ansible'.")
        if known != ProvisionerType.ANSIBLE and self.ansible is not None:
            raise ValueError(f"Provisioner '{self.name}': 'ansible' is only valid for tool 'ansible'.")
        return self

    @model_validator(mode="after")
    def validate_gitops_only_for_sync_tools(self) -> "ProvisionerModel":
        """`gitops` is rejected only for a *recognized* non-sync built-in.

        Same reasoning as `backend`/`properties` above: reject a known
        mismatch, but allow an unrecognized/custom tool through — a custom
        plugin could legitimately be its own sync/GitOps-style tool, same
        leniency `validate_source_required_unless_sync()` already applies.
        """
        if self.gitops is not None:
            try:
                known = ProvisionerType(self.tool)
            except ValueError:
                return self
            if known not in SYNC_PROVISIONER_TYPES:
                raise ValueError(f"Provisioner '{self.name}': 'gitops' is only valid for tool 'argocd' or 'flux'.")
        return self

    @model_validator(mode="after")
    def validate_script_required_and_scoped(self) -> "ProvisionerModel":
        """`script` is required for tool 'script' (nothing else says what to
        run) and rejected for every other *recognized* built-in — same
        recognized-vs-custom leniency as `validate_backend_only_for_terraform`/
        `validate_properties_only_for_ansible` above (docs/design/
        script-provisioner.md).
        """
        try:
            known = ProvisionerType(self.tool)
        except ValueError:
            return self  # unrecognized — plugin's own code decides
        if known == ProvisionerType.SCRIPT and self.script is None:
            raise ValueError(f"Provisioner '{self.name}': 'script' is required for tool 'script'.")
        if known != ProvisionerType.SCRIPT and self.script is not None:
            raise ValueError(f"Provisioner '{self.name}': 'script' is only valid for tool 'script'.")
        return self

    @model_validator(mode="after")
    def validate_no_self_dependency(self) -> "ProvisionerModel":
        """A provisioner cannot depend on itself (ADR-0029).

        Mirrors `ProvisioningStepModel.validate_no_self_dependency()` below —
        same rule, same reasoning, different name-space (provisioner names,
        not step names).
        """
        if self.depends_on and self.name in self.depends_on:
            raise ValueError(f"Provisioner '{self.name}' cannot depend on itself.")
        return self


class ProvisioningStepModel(PlatformBaseModel):
    """One step of the execution recipe: run a provisioner against its targets, after the steps in
    `depends_on`.

    Targets are `resources`, `namespaces`, `topologies` (every resource and namespace the topology
    groups) and `dns_zones`, `firewalls` and `networks` (to own their `${output:...}` values). `assets`
    lists input files to materialise before the provisioner runs.

    Design notes:
    One recipe entry: run a Provisioner against a set of targets, after other steps.

    `resources`/`namespaces` name Resources/Namespaces this step acts on
    directly. `topologies` (docs/design/workspace-execution-model.md)
    names a `WorkspaceSpecModel.topology` grouping instead — its
    member resources/namespaces are derived (expanded) at the Workspace
    container level (`effective_resources_and_namespaces()` in
    `workspace_model.py`), not declared redundantly here; this is still
    deliberately NOT a Topology *reference* that this model resolves itself
    (ADR-0011: Topology and Provisioning are decoupled) — "this step
    realizes topology X" states which topology's members to pull in, not
    that the step IS that topology. `dns_zones`/`firewalls`/`networks`
    (point 8) are a direct escape hatch for claiming one of those documents'
    `${output:...}` ownership without needing a resource/topology link to
    it at all. Ordering uses `depends_on` (explicit graph), not `priority`
    — see ADR-0011.

    `assets` (docs/design/asset-management.md Phase 2) names non-code input
    files (from the workspace's own `spec.assets` pool) this step needs
    materialised into the build output before its provisioner runs — a
    separate concept from the six fields above, which a step acts *on*.
    """

    schema_rules: ClassVar[tuple[str, ...]] = (
        "A name may appear only once in each target list.",
        "A step needs at least one of `resources`, `namespaces`, `topologies`, `dns_zones`, `firewalls` or `networks`.",
        "A step cannot depend on itself.",
        "Each `var_files` entry is `<slot>/<path inside the asset>`: a relative path, without `..`, `.` or an "
        "empty segment, and without a wildcard. An entry may appear only once.",
    )

    name: PlatformName = Field(description="Unique step name")
    provisioner: PlatformName = Field(
        description="Name of a provisioner declared in this workspace's `provisioners`.\n\n"
        "Design notes: Name reference to a Provisioner (existence checked once "
        "Workspace ties these together)"
    )
    resources: list[PlatformName] | None = Field(
        None, description="Resource name references this step acts on directly"
    )
    namespaces: list[PlatformName] | None = Field(
        None, description="Namespace name references this step acts on directly"
    )
    topologies: list[PlatformName] | None = Field(
        None,
        description="Topology name references — this step acts on every resource/namespace that topology "
        "groups (expanded at the Workspace container level, not declared redundantly here).",
    )
    dns_zones: list[PlatformName] | None = Field(
        None,
        description="Names of DNS documents this step owns, which allows `${output:STEP.KEY}` "
        "tokens in them. Use it when none of the step's resources references the "
        "document.\n\n"
        "Design notes: DNS document name references — direct escape hatch for "
        "${output:...} claiming",
    )
    firewalls: list[PlatformName] | None = Field(
        None,
        description="Names of firewall documents this step owns, which allows `${output:STEP.KEY}` "
        "tokens in them. Use it when none of the step's resources references the "
        "document.\n\n"
        "Design notes: Firewall document name references — direct escape hatch for "
        "${output:...} claiming",
    )
    networks: list[PlatformName] | None = Field(
        None,
        description="Names of network documents this step owns, which allows `${output:STEP.KEY}` "
        "tokens in them. Use it when none of the step's resources references the "
        "document.\n\n"
        "Design notes: Network document name references — direct escape hatch for "
        "${output:...} claiming",
    )
    assets: list[PlatformName] | None = Field(
        None,
        description="Asset slot names (from the workspace's `assets`) whose files are materialised "
        "into the build output before the provisioner runs. An asset is input the step "
        "consumes, not a target it acts on.\n\n"
        "Design notes: Asset names (from this workspace's spec.assets pool, "
        "docs/design/asset-management.md) this step needs materialised into the build "
        "output before its provisioner runs. Existence checked against spec.assets "
        "once Workspace ties these together (WorkspaceSpecModel.validate_execution()) "
        "— deliberately a second, independent set from the fields above, not folded "
        "into them: an asset is materialised input a step consumes, not a provisioning "
        "target a step acts on.",
    )
    var_files: list[str] | None = Field(
        None,
        description="Variables files passed to Terraform or OpenTofu as `-var-file`, in this order (a later "
        "file wins). Each entry is `<slot>/<path inside the asset>`: the slot must be one this step "
        "selects in `assets`, so a file always comes from an asset copied into the build. Only for a "
        "step whose provisioner's tool is `terraform` or `opentofu`.\n\n"
        "Design notes: docs/work/central-config-repositories.md, D1-D11. Shape checked here; the slot "
        "and the tool by `semantic_checks._check_var_files()`, which can give each finding a code.",
    )
    depends_on: list[PlatformName] | None = Field(
        None, description="Names of other ProvisioningSteps that must complete before this one runs"
    )
    scope: str | None = Field(
        None,
        description="Free-form label for filtering steps on the command line (`strata deploy run "
        "--scope <label>`), for example `infra` or `apps`. Several steps may share a "
        "label.\n\n"
        "Design notes: Free-form label for CLI-level step filtering (`strata deploy "
        "run --scope <label>`) — e.g. 'infra'/'apps'. Not a fixed vocabulary (matches "
        "v1's real, identically-documented field). Lives here, not on "
        "DeploymentStageModel: whether a step is 'infra' or 'apps' is a fact about "
        "what the step does, not about which environment/deployment runs it "
        "(docs/design/deploy-command.md) — same reasoning as this model's own "
        "'topology is a derived fact, not declared' rule above. Multiple steps may "
        "share a scope label by design; uniqueness is deliberately not enforced.",
    )

    @field_validator("var_files")
    @classmethod
    def validate_var_files(cls, value: list[str] | None) -> list[str] | None:
        """Each entry is `<slot>/<path inside the asset>`, and appears once.

        The order is the point of the list (a later file wins), so a wildcard, whose matches have no order of their
        own, is refused. The slot is only checked for its shape here: whether the step selects it, and whether the
        step's tool takes variables files, are `_check_var_files()` findings with their own codes.
        """
        if value is None:
            return None
        problems: list[str] = []
        for entry in value:
            problem = _var_file_entry_problem(entry)
            if problem is not None:
                problems.append(f"var_files entry '{entry}' {problem}")
        repeated = sorted({entry for entry in value if value.count(entry) > 1})
        problems.extend(f"var_files entry '{entry}' appears more than once" for entry in repeated)
        if problems:
            raise ValueError("; ".join(problems))
        return value

    @model_validator(mode="after")
    def validate_unique_targets(self) -> "ProvisioningStepModel":
        """Validate that each target field's own names are unique within this step.

        Checked per-field, collecting every field's violations before
        raising once, rather than stopping at the first offending field
        (matches this file's dominant error-collection style elsewhere)."""
        errors: list[str] = []
        for field_name in ("resources", "namespaces", "topologies", "dns_zones", "firewalls", "networks"):
            values = getattr(self, field_name)
            if not values:
                continue
            try:
                check_unique_names(values, f"{field_name} in provisioning step '{self.name}'")
            except ValueError as exc:
                errors.append(str(exc))
        if self.assets:
            try:
                check_unique_names(self.assets, f"assets in provisioning step '{self.name}'")
            except ValueError as exc:
                errors.append(str(exc))
        if errors:
            raise ValueError("; ".join(errors))
        return self

    @model_validator(mode="after")
    def validate_at_least_one_target(self) -> "ProvisioningStepModel":
        """A step must act on at least one resource/namespace/topology/dns_zone/firewall/network."""
        if not (
            self.resources or self.namespaces or self.topologies or self.dns_zones or self.firewalls or self.networks
        ):
            raise ValueError(f"Provisioning step '{self.name}': at least one target field is required.")
        return self

    @model_validator(mode="after")
    def validate_no_self_dependency(self) -> "ProvisioningStepModel":
        """A step cannot depend on itself."""
        if self.depends_on and self.name in self.depends_on:
            raise ValueError(f"Provisioning step '{self.name}' cannot depend on itself.")
        return self


def _step_own_target_names(step: ProvisioningStepModel) -> set[str]:
    """A step's own directly-declared target names across all six kind-specific
    fields, with no topology expansion or resource-derived dns/firewall/
    network claiming applied — used only as the fallback touched-name set
    when `validate_provisioning_steps()` is called with no richer
    `touched_names_by_step` mapping (e.g. a direct unit test constructing a
    bare `ProvisioningStepModel` with no surrounding workspace context).
    `WorkspaceSpecModel.validate_execution()`, this function's one real
    caller, always supplies the fuller, derived mapping instead (see
    docs/design/workspace-execution-model.md's "Derivation" sections)."""
    return (
        set(step.resources or [])
        | set(step.namespaces or [])
        | set(step.topologies or [])
        | set(step.dns_zones or [])
        | set(step.firewalls or [])
        | set(step.networks or [])
    )


def validate_provisioning_steps(
    steps: list[ProvisioningStepModel], touched_names_by_step: dict[str, set[str]] | None = None
) -> None:
    """Cross-step validation over a full list of ProvisioningSteps.

    Not a `model_validator` on either model above — both need sibling
    awareness (all steps at once), so this is a plain function, meant to be
    called by whatever container eventually holds a
    `list[ProvisioningStepModel]` (Workspace, once built) — the same way
    `check_unique_names` is a shared utility other models' validators call,
    rather than a method on any single model.

    Validates:
    - Step names are unique.
    - Every `depends_on` name references a real step in `steps`.
    - No cycles in the `depends_on` graph (Kahn's algorithm).
    - Two steps sharing a target must have a `depends_on` edge (direct or
      transitive) between them — undefined execution order on a shared
      target is a hard error, not a warning (ADR-0011).

    `touched_names_by_step` (keyed by step name) is the full set of names a
    step actually touches once topology expansion and resource-derived
    dns/firewall/network claiming are taken into account
    (`effective_resources_and_namespaces()` ∪ `claimed_names()` in
    `workspace_model.py`) — this function deliberately has no dependency on
    those models/helpers itself (would create a circular import, since
    `workspace_model.py` already imports from this module), so it accepts
    the already-computed result instead. When omitted (direct unit tests
    with no workspace context), falls back to each step's own directly-
    declared fields via `_step_own_target_names()`.

    Raises:
        ValueError: with all violations joined, if any are found.
    """
    if not steps:
        return

    check_unique_names([s.name for s in steps], "provisioning step names")

    step_names = {s.name for s in steps}
    errors: list[str] = []
    for step in steps:
        for dep in step.depends_on or []:
            if dep not in step_names:
                errors.append(f"Provisioning step '{step.name}': depends_on '{dep}' is not a defined step.")
    if errors:
        raise ValueError("; ".join(errors))

    graph: dict[str, set[str]] = {s.name: set(s.depends_on or []) for s in steps}
    # Order discarded — only used here to detect a cycle. `topological_order()`
    # (docs/design/provisioner-source-dependencies.md) is the same
    # Kahn's-algorithm shape this function used to run inline; build_controller.
    # ordered_by_depends_on() is the other caller, which keeps the real order.
    topological_order(
        list(graph), {name: list(deps) for name, deps in graph.items()}, label="provisioning step depends_on"
    )

    def reachable_from(start: str) -> set[str]:
        seen: set[str] = set()
        stack = list(graph[start])
        while stack:
            node = stack.pop()
            if node not in seen:
                seen.add(node)
                stack.extend(graph.get(node, ()))
        return seen

    reach = {name: reachable_from(name) for name in graph}

    target_owners: dict[str, list[str]] = {}
    for step in steps:
        names = touched_names_by_step[step.name] if touched_names_by_step is not None else _step_own_target_names(step)
        for target in names:
            target_owners.setdefault(target, []).append(step.name)

    ambiguous: list[str] = []
    for target, owners in target_owners.items():
        if len(owners) <= 1:
            continue
        for i in range(len(owners)):
            for j in range(i + 1, len(owners)):
                a, b = owners[i], owners[j]
                if b not in reach[a] and a not in reach[b]:
                    ambiguous.append(f"steps '{a}' and '{b}' both target '{target}' with no depends_on ordering")
    if ambiguous:
        raise ValueError("Ambiguous provisioning order: " + "; ".join(ambiguous))
