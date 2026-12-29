#!/usr/bin/env python3
"""Cross-document semantic checks — the seven cross-checks that existed but
were never called.

Reference *existence* (`strata.controllers.references`) answers "does the
name point at something real?". This module answers the harder question for
each pair of documents that already resolve to each other: is the *content*
consistent — right region for that provider, right component roles for that
topology type, tokens that actually resolve, stages that name real steps?

Each check already existed as a tested method on its service — built while
adding the corresponding kind, since a document naming another one invites
the question immediately. None of them were ever called from anywhere: each
needs the *other* document already loaded to check against, which is
precisely the resolution pass this module is.

Every check here uses `BaseService.from_model()` to wrap an already-validated
model without re-running Phase 1 — the model came out of the index, which
means it already passed schema validation. `IndexEntry.model` is typed as the
base `PlatformBaseModel` (the index holds every kind), so each helper below
casts to the concrete type its own kind guarantees — the index's own identity
(`DocumentRef.kind`) is what backs that guarantee.

Every lookup uses `index.get()`, so a reference this checks is one reference
existence already vetted; an unresolved reference produces no duplicate
finding here — `validate_references` already reported it.
"""

import os
import re
import ssl
from collections.abc import Callable, Mapping
from difflib import get_close_matches
from fnmatch import fnmatchcase
from itertools import combinations
from pathlib import Path, PureWindowsPath
from typing import Any, cast

from referencing.exceptions import Unresolvable

from strata.controllers.artifact_tokens import artifact_token_values, helm_delivered_artifacts
from strata.controllers.checkout_state import checkout_branch, checkout_tags, is_release_tag
from strata.controllers.deployment_resolution import deployment_of, deployment_workspace
from strata.controllers.document_chains import chain_params
from strata.controllers.document_reachability import check_unreferenced_documents, check_unused_bases
from strata.controllers.reachable_documents import documents_reached_by_deployment, reachable_environment_names
from strata.controllers.review_instructions import INSTRUCTIONS_LIMIT, InstructionsError, read_instructions
from strata.controllers.solution_controller import DocumentIndex, IndexEntry
from strata.controllers.source_path_checks import check_source_paths
from strata.controllers.value_references import resolve_document_value_references
from strata.controllers.version_composition import VersionMatrix, check_version_composition
from strata.integrations.base import Integration
from strata.integrations.capabilities import ImageFindingsIntegration, KeyValueStoreIntegration, ReleaseGateIntegration
from strata.integrations.errors import IntegrationError
from strata.integrations.git_push import FETCH_METHODS, credential_keys
from strata.integrations.helm import (
    REGISTRY_AUTH_METHODS,
    kubernetes_namespace_problem,
    release_identity,
    release_name_problem,
)
from strata.integrations.registry import get_class as get_integration_class
from strata.logging.config import get_logger
from strata.models.artifact_model import ArtifactModel
from strata.models.asset_model import AssetModel
from strata.models.attributeconfig_model import AttributeConfigModel
from strata.models.common_models import ModuleReferenceModel, PlatformKind, SourceModel
from strata.models.configuration_model import ConfigurationModel, ConfigurationSecurityModel, PathConventionModel
from strata.models.deployment_model import AnyDeploymentModel, DeploymentModel, DeploymentVerifyModel
from strata.models.dns_model import DnsModel, dns_domain_key
from strata.models.environment_model import EnvironmentModel
from strata.models.integration_model import Capability, IntegrationModel
from strata.models.module_model import ModuleModel
from strata.models.namespace_model import NamespaceModel
from strata.models.network_model import NetworkModel
from strata.models.provider_config_model import ProviderConfigModel
from strata.models.provider_model import ProviderModel
from strata.models.provisioning_model import ProvisionerGitOpsModel, ProvisioningStepModel
from strata.models.resource_model import ResourceModel
from strata.models.solution_model import RemoteFetch, RemoteType, SolutionModel, SolutionRemoteModel
from strata.models.template_model import DocumentTemplateModel
from strata.models.tenant_model import TenantModel
from strata.models.topology_config_model import TopologyConfigModel
from strata.models.workspace_model import WorkspaceModel, effective_resources_and_namespaces
from strata.services.artifact_service import ArtifactService
from strata.services.attributeconfig_evaluator import (
    ATTRIBUTECONFIG_INVALID_CODE,
    build_validator,
    evaluate_selector,
    reshape_block_value,
    selectors_compatible,
    translate_validation_error,
)
from strata.services.deployment_service import DeploymentService
from strata.services.environment_service import (
    EnvironmentService,
    merge_environment_models,
    merge_workspace_environment_deployment_properties,
    unresolved_artifact_tokens,
    unresolved_deployment_tokens,
    unresolved_value_tokens,
)
from strata.services.provider_service import ProviderService
from strata.services.resource_service import ResourceService
from strata.services.tenant_service import TenantService
from strata.services.workspace_service import WorkspaceService, effective_assets, effective_providers
from strata.utils.builtin_types import ProvisionerType
from strata.utils.dependency_order import upstream_of
from strata.utils.diagnostics import Diagnostics, Fix, FixAction
from strata.utils.layout import manifest_path, path_remote_location
from strata.utils.path_conventions import (
    in_scope,
    match_directory,
    match_filename,
    matches_segment_pattern,
    segment_tokens,
)
from strata.utils.path_safety import CASE_MISMATCH, case_mismatch
from strata.utils.report_template import check_report_template
from strata.utils.templater import template_reads, template_secret_keys
from strata.utils.value_tokens import deployment_token_values, extract_value_tokens, resolve_value_tokens
from strata.utils.version_constraints import version_satisfies

log = get_logger(__name__)


def run_semantic_checks(
    index: DocumentIndex,
    resolved_deployments: dict[str, DeploymentModel] | None = None,
    solution: SolutionModel | None = None,
    root: Path | None = None,
    version_matrix: VersionMatrix | None = None,
) -> Diagnostics:
    """Run every cross-document semantic check over an already-loaded index.

    Args:
        index: The loaded `DocumentIndex`.
        resolved_deployments: Deployments with their `extends` chain already
            folded in (`deployment_resolution.resolve_deployment_chains`).
            When a deployment's name is present here, its resolved (complete)
            spec is checked instead of the raw indexed one — otherwise a
            deployment that gets `workspace`/`environments` only through
            `extends` would silently skip these checks, since the raw model
            never has them.
        solution: The manifest, for `spec.remotes` (`_check_remotes()`, gap
            #3). Its own kind is never indexed (`SolutionController._load_manifest()`'s
            own docstring), so this is the only cross-document check here
            that cannot get its second document from `index` alone — same
            reason `check_version_pins()` also takes `solution` directly.
        root: The solution root, for `_check_paths()`/the `DeploymentLayersModel`
            cross-check (docs/design/path-conventions.md) — needed to turn
            each `IndexEntry.source` (absolute) into a path relative to the
            solution, which is what a `Configuration.spec.paths` convention's
            `pattern` is written against. `None` (the default) skips both
            checks entirely — same "nothing to check against" rule every
            other Configuration-backed check here already uses.
        version_matrix: Every deployable deployment's composed versions and used targets, built once by
            `SolutionContext.resolve()` and shared with the promotion checks; built here when not given.

    Returns:
        Every finding, from all thirteen checks combined.
    """
    resolved = resolved_deployments or {}
    diagnostics = Diagnostics()
    diagnostics.extend(_check_deployments(index, resolved, root, solution))
    diagnostics.extend(_check_base_usage(index, resolved))
    diagnostics.extend(_check_tenants(index))
    diagnostics.extend(_check_providers(index))
    diagnostics.extend(_check_resources(index))
    diagnostics.extend(_check_attributeconfigs(index, resolved))
    diagnostics.extend(_check_attributeconfig_conflicts(index))
    diagnostics.extend(_check_workspaces(index, root))
    diagnostics.extend(_check_environments(index))
    diagnostics.extend(_check_artifacts(index))
    diagnostics.extend(_check_deployment_value_tokens(index, resolved, root, solution))
    diagnostics.extend(_check_script_values(index, resolved))
    diagnostics.extend(_check_remotes(index, solution))
    diagnostics.extend(_check_asset_locations(index))
    diagnostics.extend(_check_remote_integrations(index, solution, root))
    diagnostics.extend(_check_remote_requires(solution, root))
    diagnostics.extend(_check_path_remote_pushes(index, solution))
    diagnostics.extend(_check_gitops_template_secrets(index, root))
    diagnostics.extend(_check_gitops_output_files(index, resolved, root, solution))
    diagnostics.extend(_check_value_references(index))
    diagnostics.extend(_check_paths(index, root, solution))
    diagnostics.extend(check_source_paths(index, solution, root, resolved))
    diagnostics.extend(check_version_composition(index, resolved, version_matrix))
    diagnostics.extend(check_unreferenced_documents(index, resolved))
    diagnostics.extend(check_unused_bases(index))
    diagnostics.extend(_check_dns_records(index))
    diagnostics.extend(_check_helm_release_names(index))
    diagnostics.extend(_check_helm_artifact_delivery(index))
    diagnostics.extend(_check_integration_versions(index))
    diagnostics.extend(_check_terraform_family_commands(index))
    diagnostics.extend(_check_integration_required_disabled(index))
    return diagnostics


# ---------------------------------------------------------------------------
# Deployment -> Workspace: stages name real execution steps
# ---------------------------------------------------------------------------


def _check_deployments(
    index: DocumentIndex,
    resolved: dict[str, DeploymentModel],
    root: Path | None = None,
    solution: SolutionModel | None = None,
) -> Diagnostics:
    diagnostics = Diagnostics()
    for entry in index.all_of(PlatformKind.DEPLOYMENT):
        raw = cast(AnyDeploymentModel, entry.model)
        deployment = deployment_of(entry, resolved)
        if deployment is None:
            continue  # a template that did not resolve: checked through the deployments that resolve it
        workspace = deployment_workspace(index, deployment)
        if workspace is not None:
            service = DeploymentService.from_model(deployment)
            diagnostics.extend(
                service.validate_stages_against_workspace(workspace), source=str(entry.source), document=str(entry.ref)
            )
        diagnostics.extend(
            _check_deployment_layers(index, entry, deployment, root, solution),
            source=str(entry.source),
            document=str(entry.ref),
        )
        diagnostics.extend(
            _check_deployment_tenant_geography(index, deployment), source=str(entry.source), document=str(entry.ref)
        )
        diagnostics.extend(
            _check_deployment_provider_bindings(index, deployment, uses_extends=raw.spec.extends is not None),
            source=str(entry.source),
            document=str(entry.ref),
        )
        diagnostics.extend(
            _check_deployment_asset_bindings(index, deployment, uses_extends=raw.spec.extends is not None),
            source=str(entry.source),
            document=str(entry.ref),
        )
        diagnostics.extend(
            _check_deployment_fetch_credentials(index, deployment, solution),
            source=str(entry.source),
            document=str(entry.ref),
        )
        diagnostics.extend(
            _check_deployment_target_contexts(index, deployment), source=str(entry.source), document=str(entry.ref)
        )
        diagnostics.extend(
            _check_deployment_documentation(index, deployment, root), source=str(entry.source), document=str(entry.ref)
        )
        diagnostics.extend(
            _check_deployment_verify_files(deployment, root), source=str(entry.source), document=str(entry.ref)
        )
        if workspace is not None:
            diagnostics.extend(
                _check_deployment_verify_outputs(deployment, workspace),
                source=str(entry.source),
                document=str(entry.ref),
            )
    return diagnostics


#: A string inside a deployment's `verify` block (a stage's, or `spec.verify`), as `unresolved_value_tokens()` writes
#: its path.
_VERIFY_CHECK_PATH = re.compile(r"^spec\.(stages\[\d+\]\.)?verify\.")


def _is_verify_check_path(path: str) -> bool:
    """`${output:}` tokens here are judged by `_check_deployment_verify_outputs()`, not refused as unsupported."""
    return _VERIFY_CHECK_PATH.match(path) is not None


def _check_deployment_verify_outputs(deployment: DeploymentModel, workspace: WorkspaceModel) -> Diagnostics:
    """Every `${output:STEP.KEY}` in a `verify` check names a step whose outputs the check will have.

    A stage's check runs right after its step, with that step's outputs and those of the steps it depends on
    (directly or through others), from this run or the `output_store` (docs/design/post-deploy-verification.md, D5).
    Any other step may not have run yet, or may not run at all with `--stage`, so it is refused here rather than
    failing as an unknown check at deploy. A `spec.verify` check runs after every step, so it may read any step of
    the workspace. Only the step is checked: which keys a step outputs is known only once it ran. A disabled block
    or check is not judged.
    """
    diagnostics = Diagnostics()
    execution = {step.name: step for step in workspace.spec.execution or []}
    # (owner, path, block, steps it may read, why another step is refused, hint)
    blocks: list[tuple[str, str, DeploymentVerifyModel, set[str], str, str]] = []
    for stage_index, stage in enumerate(deployment.spec.stages or []):
        if stage.verify is None or stage.step not in execution:
            continue  # an unknown stage step is reported by `validate_stages_against_workspace()`
        available = _step_and_upstream(stage.step, execution)
        blocks.append(
            (
                f"of stage '{stage.step}'",
                f"spec.stages.{stage_index}.verify",
                stage.verify,
                available,
                f"is neither '{stage.step}' nor a step it depends on, so it may not have run",
                f"Use an output of '{stage.step}' or of a step it depends on: {sorted(available)}; or add the step to "
                f"'{stage.step}''s depends_on in the workspace.",
            )
        )
    if deployment.spec.verify is not None:
        blocks.append(
            (
                "of the deployment",
                "spec.verify",
                deployment.spec.verify,
                set(execution),
                "is not in the workspace",
                f"Use an output of a step of workspace '{workspace.meta.name}': {sorted(execution)}.",
            )
        )
    for owner, path, block, available, not_available, hint in blocks:
        if not block.enabled:
            continue
        for check_index, check in enumerate(block.checks):
            if not check.enabled:
                continue  # how a child drops a base's check: it never runs, so what it reads does not matter
            base = f"{path}.checks.{check_index}"
            for field_path, text in check.token_fields():
                location = f"{base}.{field_path}"
                for kind, key in extract_value_tokens(text):
                    if kind != "output":
                        continue
                    step, dot, output_key = key.partition(".")
                    if step in available and dot and output_key:
                        continue
                    if not (dot and output_key):
                        why = "it must name a step and an output, as '${output:STEP.KEY}'"
                    elif step not in execution:
                        why = f"step '{step}' is not in workspace '{workspace.meta.name}'"
                    else:
                        why = f"step '{step}' {not_available}"
                    diagnostics.error(
                        f"Deployment '{deployment.meta.name}': verify check '{check.name}' {owner} uses "
                        f"'${{output:{key}}}', but {why}.",
                        location=location,
                        code="verify_output_unavailable",
                        hint=hint,
                    )
    return diagnostics


#: Interpreters whose script argument `_verify_script_paths()` finds: the value after `-File` for PowerShell, the
#: first argument that is not an option for the others. An inline program (`-c`, `-m`, `-e`, `-Command`) has none.
_FILE_OPTION_INTERPRETERS = frozenset({"pwsh", "powershell"})
_FIRST_ARGUMENT_INTERPRETERS = frozenset({"bash", "sh", "zsh", "python", "python3", "py", "node"})
_INLINE_PROGRAM_OPTIONS = frozenset({"-c", "-m", "-e", "-p", "--eval", "--print", "-command", "-encodedcommand"})
#: Options of those interpreters whose value is the next argument (`bash -o pipefail`, `python -W ignore`), so the
#: value is not taken for the script.
_OPTIONS_WITH_A_VALUE = frozenset(
    {"-o", "+o", "-O", "+O", "--rcfile", "--init-file", "-W", "-X", "-r", "--require", "--import", "--loader"}
)


def _looks_like_a_file(value: str) -> bool:
    """A directory part or an extension: an argument the parsing above misread (the value of an option it does not
    know) is then not reported as a missing script."""
    return "/" in value or "\\" in value or bool(PureWindowsPath(value).suffix)


def _in_solution(value: str) -> bool:
    """A path `validate` can judge: relative, so the check resolves it against the solution root, and without
    tokens. An absolute path (on Linux or on Windows) names a file on the machine that deploys, which need not be
    this one."""
    absolute = value.startswith(("/", "\\")) or PureWindowsPath(value).is_absolute() or Path(value).is_absolute()
    return bool(value) and "${" not in value and "://" not in value and not absolute


def _verify_script_paths(run: list[str]) -> list[tuple[int, str]]:
    """The files of the solution a `script` check's `run` needs, with their index in `run`: `run[0]` when it is a
    path (a bare name is found on PATH, which only the deploying machine knows), and the script an interpreter
    runs (`[pwsh, -File, checks/x.ps1]`, `[python, checks/x.py]`), resolved against the solution root like the
    check's working directory."""
    if not run:
        return []
    found: list[tuple[int, str]] = []
    executable = run[0]
    if ("/" in executable or os.sep in executable) and _in_solution(executable):
        found.append((0, executable))
    interpreter = Path(executable.replace("\\", "/")).name.lower().removesuffix(".exe")
    arguments = list(enumerate(run))[1:]
    if interpreter in _FILE_OPTION_INTERPRETERS:
        for (_, option), (index, value) in zip(arguments, arguments[1:], strict=False):
            if option.lower() in ("-file", "-f"):
                found.append((index, value))
                break
    elif interpreter in _FIRST_ARGUMENT_INTERPRETERS:
        skip_next = False
        for index, value in arguments:
            if skip_next:
                skip_next = False
                continue
            if value.lower() in _INLINE_PROGRAM_OPTIONS:
                break
            if value in _OPTIONS_WITH_A_VALUE:
                skip_next = True
                continue
            if not value.startswith(("-", "+")):
                if _looks_like_a_file(value):
                    found.append((index, value))
                break
    return [(index, value) for index, value in found if _in_solution(value)]


def _solution_file_problem(root: Path, relative: str, *, missing: str = "does not exist in the solution") -> str | None:
    """Why `relative` names no file in the solution as Linux and git see it, or `None` when it does: `missing`, or a
    name in another case than on disk (`path_safety.case_mismatch()`), which Windows and macOS would accept, but the
    pipeline would not find."""
    if not (root / relative).is_file():
        return missing
    on_disk = case_mismatch(root, relative)
    return None if on_disk is None else f"{CASE_MISMATCH} '{on_disk}'"


def _check_deployment_verify_files(deployment: DeploymentModel, root: Path | None) -> Diagnostics:
    """The solution's files an enabled check needs are there (docs/design/post-deploy-verification.md, D12): the
    script a `script` check runs, and the PEM file an `http` check's `ca_file` trusts, loaded as the check will.
    Found at deploy time instead, the check could not answer, and by default (`on_unknown: block`) the run would stop
    after its step was applied. Only relative paths without tokens are judged (`_in_solution()`). A disabled check or
    block is not judged; neither is a partial base, which a deployment that extends it is judged for."""
    diagnostics = Diagnostics()
    if root is None or deployment.spec.partial:
        return diagnostics
    name = deployment.meta.name
    blocks = [(f"spec.stages.{index}.verify", stage.verify) for index, stage in enumerate(deployment.spec.stages or [])]
    blocks.append(("spec.verify", deployment.spec.verify))
    for path, block in blocks:
        if block is None or not block.enabled:
            continue
        for check_index, check in enumerate(block.checks):
            if not check.enabled:
                continue
            base = f"{path}.checks.{check_index}"
            if check.type == "script":
                for run_index, script in _verify_script_paths(check.run or []):
                    script_problem = _solution_file_problem(root, script)
                    if script_problem is None:
                        continue
                    diagnostics.error(
                        f"Deployment '{name}': verify check '{check.name}' runs '{script}', which {script_problem}. "
                        "The check could not answer at deploy time.",
                        location=f"{base}.run.{run_index}",
                        code="verify_script_missing",
                        hint="A relative path in run is resolved against the solution root: fix the path, or commit "
                        "the script with the solution.",
                    )
            if check.ca_file is None or not _in_solution(check.ca_file):
                continue
            ca_path = root / check.ca_file
            missing = _solution_file_problem(root, check.ca_file, missing="does not exist")
            if missing is not None:
                problem = missing
            else:
                try:
                    ssl.create_default_context(cafile=str(ca_path))
                    continue
                except (OSError, ssl.SSLError, ValueError) as exc:
                    problem = f"holds no certificate strata can read ({exc})"
            diagnostics.error(
                f"Deployment '{name}': verify check '{check.name}' trusts ca_file '{check.ca_file}', which "
                f"{problem}. The check could not answer at deploy time.",
                location=f"{base}.ca_file",
                code="verify_ca_file_unusable",
                hint="Point ca_file at a PEM file of the certificate authorities to trust, relative to the solution "
                "root, and commit it with the solution.",
            )
    return diagnostics


def _step_and_upstream(name: str, execution: Mapping[str, ProvisioningStepModel]) -> set[str]:
    """`name` and every step it depends on, directly or through others: what `deploy run` gives its checks, by
    the same `upstream_of()`."""
    return {name} | upstream_of(name, {step: model.depends_on or [] for step, model in execution.items()})


def _check_deployment_documentation(
    index: DocumentIndex, deployment: DeploymentModel, root: Path | None
) -> Diagnostics:
    """`spec.documentation` (docs/design/deployment-documentation.md, section 4): every gap shows up before a deploy,
    not at the end of one. The document is built from the `output_store`; `sink: audit` needs an enabled `git`
    audit sink, the only kind that stores files; a `template` must exist and use only the report's data.
    """
    diagnostics = Diagnostics()
    documentation = deployment.spec.documentation
    if documentation is None or deployment.spec.partial:
        return diagnostics
    name = deployment.meta.name
    workspace = deployment_workspace(index, deployment)
    if workspace is not None and not (workspace.spec.output_store or workspace.spec.output_store_integration):
        diagnostics.error(
            f"Deployment '{name}' sets spec.documentation, but workspace '{workspace.meta.name}' sets no "
            "output_store: the document is built from what deploy run records there.",
            location="spec.documentation",
            code="documentation_needs_output_store",
        )
    if documentation.sink == "audit":
        configuration = _single_configuration(index)
        audit = configuration.spec.audit if configuration is not None else None
        git_sinks = [sink for sink in ((audit.sinks or []) if audit else []) if sink.enabled and sink.git is not None]
        if not git_sinks:
            diagnostics.error(
                f"Deployment '{name}' sets spec.documentation with sink 'audit', but no enabled git audit sink is "
                "configured (Configuration spec.audit.sinks[].git). Only a git sink stores files.",
                location="spec.documentation.sink",
                code="documentation_needs_git_audit_sink",
            )
    if documentation.template and root is not None:
        template_path = root / documentation.template
        template_problem = _solution_file_problem(root, documentation.template, missing="does not exist")
        if template_problem is not None:
            diagnostics.error(
                f"Deployment '{name}': spec.documentation.template '{documentation.template}' {template_problem}.",
                location="spec.documentation.template",
                code="documentation_template_missing",
            )
        else:
            for problem in check_report_template(template_path.read_text(encoding="utf-8")):
                diagnostics.error(
                    f"Deployment '{name}': spec.documentation.template '{documentation.template}': {problem}",
                    location="spec.documentation.template",
                    code="documentation_template_invalid",
                )
    return diagnostics


def _pinnable_steps(index: DocumentIndex, workspace: WorkspaceModel) -> dict[str, tuple[str, list[str]]]:
    """The workspace's execution steps whose tool deploys to a target context, by the deployment field that pins it.

    Each value is `(integration type, step names)`. The tool is the type of the provisioner's named integration, else
    its `tool`; an unknown type is skipped (reported elsewhere).
    """
    provisioners = {provisioner.name: provisioner for provisioner in workspace.spec.provisioners}
    pinnable: dict[str, tuple[str, list[str]]] = {}
    for step in workspace.spec.execution or []:
        provisioner = provisioners.get(step.provisioner)
        if provisioner is None:
            continue
        tool = provisioner.tool
        if provisioner.integration:
            entry = index.get(PlatformKind.INTEGRATION, provisioner.integration)
            tool = cast(IntegrationModel, entry.model).spec.type if entry is not None else tool
        try:
            integration_class = get_integration_class(tool)
        except IntegrationError:
            continue
        field = getattr(integration_class, "TARGET_CONTEXT_FIELD", None)
        if field:
            pinnable.setdefault(field, (integration_class.TYPE, []))[1].append(step.name)
    return pinnable


def _check_deployment_target_contexts(index: DocumentIndex, deployment: DeploymentModel) -> Diagnostics:
    """A deployment that runs Helm or Compose names the context each deploys to (docs/design/deploy-command.md).

    Without it the step deploys to whatever the environment points at: a warning, since it worked that way before
    the fields existed. An Ansible step with `target: kube` without it is an error: that target exists to reach
    the deployment's cluster. A partial base is not deployed, so only the deployments built from it are checked.
    """
    diagnostics = Diagnostics()
    if deployment.spec.partial:
        return diagnostics
    workspace = deployment_workspace(index, deployment)
    if workspace is None:
        return diagnostics
    for field, (tool, steps) in _pinnable_steps(index, workspace).items():
        if getattr(deployment.spec, field) is not None:
            continue
        label = field.replace("_", " ")
        diagnostics.warning(
            f"Deployment '{deployment.meta.name}' runs {tool.capitalize()} in "
            f"{'step' if len(steps) == 1 else 'steps'} {_quoted(steps)} with no spec.{field}, so it deploys to "
            f"whichever {label} is active. Set spec.{field} to the {label} of the deployment's target.",
            location=f"spec.{field}",
            code=f"{tool}_{field}_unset",
        )
    if deployment.spec.kube_context is None:
        provisioners = {provisioner.name: provisioner for provisioner in workspace.spec.provisioners}
        cluster_steps = [
            step.name
            for step in workspace.spec.execution or []
            if (provisioner := provisioners.get(step.provisioner)) is not None
            and provisioner.tool == ProvisionerType.ANSIBLE.value
            and provisioner.ansible is not None
            and provisioner.ansible.target == "kube"
        ]
        if cluster_steps:
            # Unlike Helm's warning: `target: kube` was chosen to reach the deployment's cluster, never another.
            diagnostics.error(
                f"Deployment '{deployment.meta.name}' runs Ansible with `target: kube` in "
                f"{'step' if len(cluster_steps) == 1 else 'steps'} {_quoted(cluster_steps)}, but sets no "
                "spec.kube_context. Set spec.kube_context to the cluster's context.",
                location="spec.kube_context",
                code="ansible_kube_context_unset",
            )
    return diagnostics


def _single_configuration(index: DocumentIndex) -> ConfigurationModel | None:
    """The one `Configuration` document, or `None` when absent or ambiguous.

    Shared by `_check_paths()` and `_check_deployment_layers()` — both need
    "the one declared source of truth, or nothing to check against at all"
    (ADR-0003's already-known "ambiguous merging not implemented" case for
    more than one), the same rule `_check_workspace_topology_components()`
    already applies inline for `spec.topologies`.
    """
    entries = index.all_of(PlatformKind.CONFIGURATION)
    if len(entries) != 1:
        return None
    return cast(ConfigurationModel, entries[0].model)


def _check_deployment_layers(
    index: DocumentIndex,
    entry: IndexEntry,
    deployment: DeploymentModel,
    root: Path | None,
    solution: SolutionModel | None = None,
) -> Diagnostics:
    """Cross-check `Deployment.spec.layers` against the deployment document's
    own real file path (docs/design/path-conventions.md Phase 3) — the check
    that finally makes `DeploymentLayersModel` (previously "inert in v2")
    mean something. Validation only, never mutates `segments` — auto-
    derivation when absent is deliberately out of scope (no consumer of
    `layers` exists yet to feed).

    The path is relative to the root the document was discovered in, as in
    `_check_paths()`. A file the followed convention does not describe is
    `layers_follows_unmatched`: outside its scope, or in scope while another
    convention's pattern matches it. Either way `_check_paths()` never holds
    the file to the followed convention, so without this a misplaced leaf
    would pass. A file no in-scope convention matches is left to
    `_check_paths()`'s own `path_convention_mismatch`.
    """
    diagnostics = Diagnostics()
    layers = deployment.spec.layers
    if layers is None or layers.follows is None or root is None:
        return diagnostics

    configuration = _single_configuration(index)
    if configuration is None:
        return diagnostics  # nothing declared, nothing to check against (Open Question #2, resolved)

    conventions = {c.name: c for c in (configuration.spec.paths or [])}
    convention = conventions.get(layers.follows)
    if convention is None:
        diagnostics.error(
            f"Deployment '{deployment.meta.name}': layers.follows names unknown path convention "
            f"'{layers.follows}'. Available: {sorted(conventions)}",
            code="unknown_path_convention",
        )
        return diagnostics

    relative = _discovered_relative_path(entry.source, _discovery_roots(root, solution))
    if relative is None:
        return diagnostics
    severity = diagnostics.error if convention.enforcement == "deny" else diagnostics.warning
    covered = in_scope(relative, convention.scope)
    match = match_directory(relative, convention.pattern) if covered else None
    if match is None:
        in_scope_conventions = [c for c in configuration.spec.paths or [] if in_scope(relative, c.scope)]
        other = _matching_convention(relative, in_scope_conventions)
        if not covered:
            severity(
                f"Deployment '{deployment.meta.name}': layers.follows names path convention '{convention.name}', "
                f"but its file '{relative}' is outside that convention's scope '{convention.scope}', so its path "
                "is never checked against it.",
                code="layers_follows_unmatched",
                hint=f"Move the file under '{convention.scope}' where '{convention.pattern}' puts it, or set "
                "layers.follows to the convention its path does follow.",
            )
        elif other is not None:
            severity(
                f"Deployment '{deployment.meta.name}': layers.follows names path convention '{convention.name}', "
                f"but its file '{relative}' does not match that convention's pattern '{convention.pattern}' "
                f"(it matches '{other.name}').",
                code="layers_follows_unmatched",
                hint=f"Move the file to where '{convention.pattern}' puts it, or set layers.follows to '{other.name}'.",
            )
        return diagnostics  # otherwise _check_paths() already reports this structural mismatch itself

    if not layers.segments:
        return diagnostics  # nothing declared yet to cross-check

    captures = match.groupdict()
    for name, declared_value in layers.segments.items():
        captured_value = captures.get(name)
        if captured_value is not None and captured_value != declared_value:
            severity(
                f"Deployment '{deployment.meta.name}': layers.segments['{name}'] = '{declared_value}', but "
                f"its real file path resolves '{name}' = '{captured_value}'.",
                code="path_convention_layers_drift",
            )
    return diagnostics


def _check_deployment_tenant_geography(index: DocumentIndex, deployment: DeploymentModel) -> Diagnostics:
    """Cross-check a deployment's provider region(s) against its tenant's allowed
    geographies (the removed tenant-zone-policy work doc's "static tier" — the
    cheap, config-time equivalent of v1's real, plan-time `tenant_zone` policy).

    Fully automatic — no config field anywhere turns this on or off; it
    activates purely from data that already exists (`deployment.spec.tenant`/
    `.workspace`, each provider's resolved region), and skips silently
    wherever any link in that chain is genuinely absent (see the design doc's
    scenario matrix) rather than treating an absence as a violation. A
    provider whose region isn't found in its `ProviderConfig` at all, or whose
    matching region entry has no `geography` tag, is skipped the same way —
    both are either already reported elsewhere (`_check_providers()`) or
    structurally unknowable, never duplicated or guessed at here.

    Every provider on the workspace is checked independently — never
    short-circuits on the first violation, matching `_check_deployment_layers()`'s
    own "report every mismatch" behavior. Severity is a fixed `Severity.ERROR`
    (no `warn` option): there is no field anywhere to hold that choice, and
    data residency is a governance boundary that should fail closed, matching
    the one real production config's own `enforcement: deny` choice for this
    exact policy.
    """
    diagnostics = Diagnostics()
    if deployment.spec.tenant is None:
        return diagnostics
    tenant_entry = index.get(PlatformKind.TENANT, deployment.spec.tenant)
    if tenant_entry is None:
        return diagnostics  # reference existence already reports this
    tenant = tenant_entry.model
    if not isinstance(tenant, TenantModel) or not tenant.spec.geographies:
        return diagnostics  # a partial tenant template: naming it is tenant_not_selectable

    workspace = deployment_workspace(index, deployment)
    if workspace is None:
        return diagnostics
    if not workspace.spec.providers:
        return diagnostics

    allowed_geographies = set(tenant.spec.geographies)

    for provider_name in dict.fromkeys(effective_providers(workspace, deployment).values()):
        provider_entry = index.get(PlatformKind.PROVIDER, provider_name)
        if provider_entry is None:
            continue  # reference existence already reports this
        provider = cast(ProviderModel, provider_entry.model)

        config_entry = index.get(PlatformKind.PROVIDERCONFIG, provider.spec.type)
        if config_entry is None:
            continue  # unregistered type — _check_providers()'s own existing skip
        provider_config = cast(ProviderConfigModel, config_entry.model)

        region = next((r for r in (provider_config.spec.regions or []) if r.name == provider.spec.region), None)
        if region is None or region.geography is None:
            continue  # invalid region (already reported by _check_providers()) or no geography tag declared

        if region.geography not in allowed_geographies:
            diagnostics.error(
                f"Deployment '{deployment.meta.name}': provider '{provider_name}' is in region "
                f"'{provider.spec.region}' (geography '{region.geography}'), which is not in "
                f"tenant '{tenant.meta.name}''s allowed geographies: {sorted(allowed_geographies)}",
                code="tenant_geography_mismatch",
            )
    return diagnostics


def _check_slot_bindings(
    index: DocumentIndex,
    deployment: DeploymentModel,
    *,
    noun: str,
    field: str,
    bindings: list[tuple[str, str]],
    defaults_of: Callable[[WorkspaceModel], dict[str, str]],
    uses_extends: bool,
    on_rebound: Callable[[str, str, str, str], Diagnostics] | None = None,
) -> Diagnostics:
    """The slot-binding rules shared by providers and assets (docs/design/provider-slots.md,
    docs/design/asset-management.md): `{noun}_slot_unknown` (error) and `{noun}_binding_redundant` (warning).

    `bindings` are the deployment's `(slot, document)` pairs and `defaults_of` reads the workspace's
    `{slot: default document}`. `on_rebound(slot, default, bound, inherited)` is called for a binding that
    names a different document than the slot's default, for checks only one noun has (a provider's type).

    `*_binding_redundant` is skipped when the *raw* document uses `extends`: after the merge a child
    resetting a base's binding back to the default is indistinguishable from a pointless one, and
    resetting is legitimate.

    Only a deployable (non-`partial`) document is checked: a partial base's workspace may still be
    overridden by whichever leaf extends it, so judging its slots against its own `workspace` could be a
    false positive — the leaf's merged result is checked instead. Existence of the bound document is
    `validate_references`' job, so a missing one is skipped here.
    """
    diagnostics = Diagnostics()
    if not bindings or deployment.spec.partial:
        return diagnostics
    workspace = deployment_workspace(index, deployment)
    if workspace is None:
        return diagnostics  # reference existence already reports this
    defaults = defaults_of(workspace)
    # The merged binding may come from a base in another file; the finding is attributed to this one.
    inherited = " (the binding may be inherited through 'extends')" if uses_extends else ""

    for slot, bound_name in bindings:
        default_name = defaults.get(slot)
        if default_name is None:
            diagnostics.error(
                f"Deployment '{deployment.meta.name}': {noun} binding names slot '{slot}', which "
                f"workspace '{workspace.meta.name}' does not declare. Available: {sorted(defaults)}{inherited}",
                location=f"spec.{field}",
                code=f"{noun}_slot_unknown",
            )
            continue
        if bound_name == default_name:
            if not uses_extends:
                diagnostics.warning(
                    f"Deployment '{deployment.meta.name}': {noun} binding for slot '{slot}' names "
                    f"'{bound_name}', which is already the workspace default — it has no effect.",
                    location=f"spec.{field}",
                    code=f"{noun}_binding_redundant",
                )
            continue
        if on_rebound is not None:
            diagnostics.extend(on_rebound(slot, default_name, bound_name, inherited))
    return diagnostics


def _check_deployment_asset_bindings(
    index: DocumentIndex, deployment: DeploymentModel, *, uses_extends: bool
) -> Diagnostics:
    """Check a deployment's `spec.assets` slot bindings against its workspace (docs/design/asset-management.md).

    - `asset_slot_unknown` (error) — the slot is not declared by the workspace;
      `effective_assets()` ignores it, so without this it would silently do nothing.
    - `asset_binding_redundant` (warning) — the binding names the slot's own default.

    No type check: every asset is the same kind. See `_check_slot_bindings()` for the shared rules.
    """
    return _check_slot_bindings(
        index,
        deployment,
        noun="asset",
        field="assets",
        bindings=[(b.slot, b.asset) for b in deployment.spec.assets or []],
        defaults_of=lambda workspace: {a.slot: a.asset for a in workspace.spec.assets or []},
        uses_extends=uses_extends,
    )


def _fetch_integration_problems(
    integration: IntegrationModel, remote_type: RemoteType | None = None
) -> list[tuple[str, str]]:
    """`(code suffix, description)` for what stops `integration` from authenticating a fetch.

    For a git remote or asset the build-time resolver (`remote_credentials.py`) refuses both, so `strata validate`
    reports them before a pipeline does. For a `helm`/`oci` remote it is deploy that pulls the chart, only `token`
    (or ambient `cli`) can authenticate a chart registry, and the token needs a literal `username`
    (ADR-0042).
    """
    spec = integration.spec
    chart_registry = remote_type in (RemoteType.HELM, RemoteType.OCI)
    problems: list[tuple[str, str]] = []
    if not spec.enabled:
        problems.append(("disabled", "is disabled (spec.enabled: false)"))
    auth = spec.authentication
    if chart_registry:
        if auth is not None and auth.method not in REGISTRY_AUTH_METHODS:
            problems.append(
                (
                    "auth_unsupported",
                    f"uses authentication method '{auth.method}', which cannot authenticate a chart registry "
                    f"(supported: {', '.join(REGISTRY_AUTH_METHODS)})",
                )
            )
        elif auth is not None and auth.method == "token" and auth.token is not None and not auth.token.username:
            problems.append(
                ("username_required", "uses token authentication without 'username', which a chart registry needs")
            )
    elif auth is not None and auth.method not in FETCH_METHODS:
        problems.append(
            (
                "auth_unsupported",
                f"uses authentication method '{auth.method}', which cannot authenticate a git fetch "
                f"(supported: {', '.join(FETCH_METHODS)})",
            )
        )
    return problems


def _check_deployment_fetch_credentials(
    index: DocumentIndex, deployment: DeploymentModel, solution: SolutionModel | None
) -> Diagnostics:
    """Every credential key of an integration this deployment clones with is declared in its environments.

    A build clones only the assets its workspace's execution steps select, bound through the deployment
    (`effective_assets()`), and a clone reads the integration's `spec.authentication` keys from the
    deployment's environments. A key declared nowhere fails the build of that one deployment, so for
    hundreds of per-customer deployments `fetch_credential_key_undeclared` is reported here instead.

    Skips what the build skips: a `partial` deployment, an asset with no clone to make (`fetch: external`,
    the solution's own repository, a `local` remote), and a deployment with no resolvable environment
    (nothing to check against). Whether a key's store is readable without `--resolve` is a build-time
    question and is not checked here.
    """
    diagnostics = Diagnostics()
    if deployment.spec.partial:
        return diagnostics
    workspace = deployment_workspace(index, deployment)
    declared_by_kind = _merged_declared_keys(index, deployment)
    if workspace is None or declared_by_kind is None:
        return diagnostics
    declared = set().union(*declared_by_kind.values())
    remotes = {remote.name: remote for remote in (solution.spec.remotes or [])} if solution is not None else {}
    bound = effective_assets(workspace, deployment)
    selected = sorted({slot for step in workspace.spec.execution or [] for slot in step.assets or []})

    reported: set[tuple[str, str]] = set()
    for slot in selected:
        asset_entry = index.get(PlatformKind.ASSET, bound.get(slot, ""))
        if asset_entry is None:
            continue
        asset = cast(AssetModel, asset_entry.model)
        integration_name: str | None = None
        if asset.spec.location is not None:
            if asset.spec.location.fetch is not RemoteFetch.EXTERNAL:
                integration_name = asset.spec.location.integration
        elif asset.spec.remote is not None:
            remote = remotes.get(asset.spec.remote)
            if remote is not None and remote.type is RemoteType.GIT and remote.fetch is not RemoteFetch.EXTERNAL:
                integration_name = remote.integration
        integration_entry = index.get(PlatformKind.INTEGRATION, integration_name) if integration_name else None
        if integration_name is None or integration_entry is None:
            continue
        auth = cast(IntegrationModel, integration_entry.model).spec.authentication
        for key in credential_keys(auth):
            if key in declared or (integration_name, key) in reported:
                continue
            reported.add((integration_name, key))
            diagnostics.error(
                f"Deployment '{deployment.meta.name}': asset '{asset.meta.name}' (slot '{slot}') is cloned with "
                f"integration '{integration_name}', whose credential key '{key}' is not declared in any "
                "environment this deployment reaches.",
                location="spec.environments",
                code="fetch_credential_key_undeclared",
            )
    return diagnostics


def _check_deployment_provider_bindings(
    index: DocumentIndex, deployment: DeploymentModel, *, uses_extends: bool
) -> Diagnostics:
    """Check a deployment's `spec.providers` slot bindings against its workspace
    (docs/design/provider-slots.md).

    - `provider_slot_unknown` (error) — the slot is not declared by the workspace;
      `effective_providers()` ignores it, so without this it would silently do nothing.
    - `provider_type_mismatch` (error) — the bound Provider's `spec.type` differs from
      the slot's default; rebinding is for another region/account of the same
      platform, and IaC addressed through the slot expects that platform.
    - `provider_binding_redundant` (warning) — the binding names the slot's own default.

    The first and last come from `_check_slot_bindings()`, shared with assets.
    """

    def type_mismatch(slot: str, default_name: str, bound_name: str, inherited: str) -> Diagnostics:
        found = Diagnostics()
        bound_entry = index.get(PlatformKind.PROVIDER, bound_name)
        default_entry = index.get(PlatformKind.PROVIDER, default_name)
        if bound_entry is None or default_entry is None:
            return found  # reference existence already reports this
        bound_type = cast(ProviderModel, bound_entry.model).spec.type
        default_type = cast(ProviderModel, default_entry.model).spec.type
        if bound_type != default_type:
            found.error(
                f"Deployment '{deployment.meta.name}': slot '{slot}' defaults to '{default_name}' "
                f"(type '{default_type}'), but is bound to '{bound_name}' (type '{bound_type}') — a "
                "binding must keep the provider type." + inherited,
                location="spec.providers",
                code="provider_type_mismatch",
            )
        return found

    return _check_slot_bindings(
        index,
        deployment,
        noun="provider",
        field="providers",
        bindings=[(b.slot, b.provider) for b in deployment.spec.providers or []],
        defaults_of=lambda workspace: {s.slot: s.provider for s in workspace.spec.providers},
        uses_extends=uses_extends,
        on_rebound=type_mismatch,
    )


# ---------------------------------------------------------------------------
# Deployment/Tenant -> a partial environment or tenant: a base is never used
# (docs/design/parameter-sets.md, "Bases cannot be used")
# ---------------------------------------------------------------------------


def _is_partial_base(index: DocumentIndex, kind: PlatformKind, name: str) -> bool:
    entry = index.get(kind, name)
    return entry is not None and bool(getattr(getattr(entry.model, "spec", None), "partial", False))


def _check_base_usage(index: DocumentIndex, resolved: dict[str, DeploymentModel]) -> Diagnostics:
    """No deployment or tenant lists a `partial: true` environment, and no deployment names a partial tenant.

    A partial environment or tenant exists only for `extends`. Checked where a list is in use: on each deployable
    deployment, resolved (so a base's list counts), and on each tenant that is not itself partial (after its own
    `extends`). A partial deployment or tenant is not checked itself, so a base that lists one is reported once per
    document built on it.
    """
    diagnostics = Diagnostics()
    listers: list[tuple[IndexEntry, Any]] = []
    for entry in index.all_of(PlatformKind.DEPLOYMENT):
        deployment = deployment_of(entry, resolved)
        if deployment is None or deployment.spec.partial:
            continue
        listers.append((entry, deployment))
        tenant = deployment.spec.tenant
        if tenant and _is_partial_base(index, PlatformKind.TENANT, tenant):
            diagnostics.error(
                f"Deployment '{entry.ref.name}' names tenant '{tenant}', which is 'partial: true': a base for "
                "other tenants' extends, not a tenant of its own. Name a tenant built on it.",
                source=str(entry.source),
                document=str(entry.ref),
                location="spec.tenant",
                code="tenant_not_selectable",
            )
    for entry in index.all_of(PlatformKind.TENANT):
        if isinstance(entry.model, TenantModel) and not entry.model.spec.partial:
            listers.append((entry, entry.model))
    for entry, document in listers:
        for position, name in enumerate(document.spec.environments or []):
            if _is_partial_base(index, PlatformKind.ENVIRONMENT, name):
                diagnostics.error(
                    f"{entry.ref.kind.value.capitalize()} '{entry.ref.name}' lists environment '{name}', which is "
                    "'partial: true': a base for other environments' extends, not an environment of its own. "
                    "List an environment built on it.",
                    source=str(entry.source),
                    document=str(entry.ref),
                    location=f"spec.environments.{position}",
                    code="environment_not_listable",
                )
    return diagnostics


# ---------------------------------------------------------------------------
# Tenant -> ProviderConfig: declared geographies are real
# ---------------------------------------------------------------------------


def _check_tenants(index: DocumentIndex) -> Diagnostics:
    diagnostics = Diagnostics()
    provider_configs: dict[str, ProviderConfigModel] = {
        entry.ref.name: cast(ProviderConfigModel, entry.model) for entry in index.all_of(PlatformKind.PROVIDERCONFIG)
    }
    for entry in index.all_of(PlatformKind.TENANT):
        tenant = entry.model
        if not isinstance(tenant, TenantModel):
            continue  # a partial template: checked in the tenants that resolve through it
        service = TenantService.from_model(tenant)
        diagnostics.extend(
            service.validate_geographies_against_provider_configs(provider_configs),
            source=str(entry.source),
            document=str(entry.ref),
        )
    return diagnostics


# ---------------------------------------------------------------------------
# Provider / Resource -> ProviderConfig: region and resource-type/schema fit
# ---------------------------------------------------------------------------


def _check_providers(index: DocumentIndex) -> Diagnostics:
    diagnostics = Diagnostics()
    for entry in index.all_of(PlatformKind.PROVIDER):
        provider = cast(ProviderModel, entry.model)
        config_entry = index.get(PlatformKind.PROVIDERCONFIG, provider.spec.type)
        if config_entry is None:
            continue  # unregistered type is a schema-registry policy question, not existence
        service = ProviderService.from_model(provider)
        config = cast(ProviderConfigModel, config_entry.model)
        diagnostics.extend(
            service.validate_against_provider_config(config), source=str(entry.source), document=str(entry.ref)
        )
    return diagnostics


# ---------------------------------------------------------------------------
# attributeconfig -> target kind: JSON Schema validation of properties/
# custom/configuration blocks (docs/design/dynamic-configuration-validation.md)
# ---------------------------------------------------------------------------


def _check_attributeconfigs(index: DocumentIndex, resolved: dict[str, DeploymentModel]) -> Diagnostics:
    """Apply every `attributeconfig` document's schema to its matching
    documents (D7: conjunctive, no merge — every match is checked
    independently and all must pass).

    `target.view` (required) picks which data a schema is checked
    against: `document` evaluates each matching document's own block in
    isolation (`_check_attributeconfig_document_view()`, unchanged since
    Phase 1); `effective` evaluates the merged blob of each deployable
    deployment instead (`_check_attributeconfig_effective_view()`,
    docs/archive/environment-value-metadata.md) — the fix for a
    `required` schema misfiring on a layered environment whose blanks are
    filled in by a tenant/workspace default (`properties`/`custom`) or
    another environment in the same merge (`variables`/`features`) further
    up the chain.

    D8's visibility: every `(document, schema)` pair actually evaluated is
    traced via `log.info()` (stderr, `--verbose` only); a schema matching
    zero documents gets `diagnostics.warning()` instead — a guardrail that
    silently never runs is indistinguishable from one that always passes.
    """
    diagnostics = Diagnostics()
    for entry in index.all_of(PlatformKind.ATTRIBUTECONFIG):
        # jsonschema imports in about 1.5 s (rfc3987_syntax builds a grammar), so it is imported where it is used,
        # only when a solution has attributeconfig documents.
        from jsonschema.exceptions import SchemaError

        attributeconfig = cast(AttributeConfigModel, entry.model)

        try:
            validator = build_validator(attributeconfig.spec.schema_)
        except SchemaError as exc:
            diagnostics.error(
                f"attributeconfig '{entry.ref.name}': invalid schema: {exc.message}",
                source=str(entry.source),
                document=str(entry.ref),
                location="spec.schema",
                code=ATTRIBUTECONFIG_INVALID_CODE,
            )
            continue

        if attributeconfig.spec.target.view == "effective":
            diagnostics.extend(
                _check_attributeconfig_effective_view(index, resolved, entry, attributeconfig, validator)
            )
        else:
            diagnostics.extend(_check_attributeconfig_document_view(index, entry, attributeconfig, validator))
    return diagnostics


def _check_attributeconfig_document_view(
    index: DocumentIndex, entry: IndexEntry, attributeconfig: AttributeConfigModel, validator: Any
) -> Diagnostics:
    """`target.view: document`: every matching document of
    `target.kind` is checked against its own `target.block`, in isolation —
    the original (and only, pre-Phase-4) evaluation path.
    """
    diagnostics = Diagnostics()
    target = attributeconfig.spec.target
    selector = target.selector or {}
    # A template is checked in the documents that resolve through it: its blocks hold `${param:}` as written.
    matches = [
        candidate
        for candidate in index.all_of(target.kind)
        if not isinstance(candidate.model, DocumentTemplateModel) and evaluate_selector(candidate.model, selector)
    ]
    if not matches:
        diagnostics.warning(
            f"attributeconfig '{entry.ref.name}': selector matched no '{target.kind.value}' document — "
            "this schema is not guarding anything.",
            source=str(entry.source),
            document=str(entry.ref),
            location="spec.target.selector",
            code="attributeconfig_unused",
        )
        return diagnostics

    for candidate in matches:
        log.info("attributeconfig applied", document=str(candidate.ref), schema=str(entry.ref))
        spec = getattr(candidate.model, "spec", None)
        value = reshape_block_value(getattr(spec, target.block, None), target.block)
        try:
            errors = list(validator.iter_errors(value))
        except Unresolvable as exc:
            diagnostics.error(
                f"attributeconfig '{entry.ref.name}': schema references an external resource, which is "
                f"not allowed: {exc}",
                source=str(candidate.source),
                document=str(candidate.ref),
                location=f"spec.{target.block}",
                code=ATTRIBUTECONFIG_INVALID_CODE,
            )
            continue

        for error in errors:
            code, message, relative_location = translate_validation_error(error)
            location = f"spec.{target.block}.{relative_location}" if relative_location else f"spec.{target.block}"
            diagnostics.error(
                message, source=str(candidate.source), document=str(candidate.ref), location=location, code=code
            )
    return diagnostics


def _check_attributeconfig_effective_view(
    index: DocumentIndex,
    resolved: dict[str, DeploymentModel],
    entry: IndexEntry,
    attributeconfig: AttributeConfigModel,
    validator: Any,
) -> Diagnostics:
    """`target.view: effective` (the model restricts this to `target.kind: deployment`, and `target.block`
    one of `properties`/`custom`/`variables`/`features`/`composite`): checked against the merged blob of every
    *deployable* deployment (a `partial: true` base is skipped — it is not deployable and may lack required
    fields by design), instead of the deployment document's own fragment. `properties`/`custom` merge
    `workspace -> environments -> deployment`; `variables`/`features` merge only the reachable environments;
    `composite` nests all four (`_merged_effective_value()`).

    Findings attribute to the deployment's own source, and the message names
    the deployment so an `effective`-view finding is never mistaken for a
    `document`-view one on the same document.
    """
    if attributeconfig.spec.target.block == "params":
        return _check_attributeconfig_params_view(index, resolved, entry, attributeconfig, validator)

    diagnostics = Diagnostics()
    target = attributeconfig.spec.target
    selector = target.selector or {}
    matched_any = False

    for deployment_entry in index.all_of(PlatformKind.DEPLOYMENT):
        deployment = deployment_of(deployment_entry, resolved)
        if deployment is None or deployment.spec.partial or deployment.spec.workspace is None:
            continue
        if not evaluate_selector(deployment, selector):
            continue
        matched_any = True

        merged = _merged_effective_value(index, deployment, target.block)
        if merged is None:
            continue  # unresolved workspace reference already reported by validate_references

        # composite's absolute_path already starts with the sub-block name.
        base = "spec" if target.block == "composite" else f"spec.{target.block}"
        log.info("attributeconfig applied", document=str(deployment_entry.ref), schema=str(entry.ref))
        try:
            errors = list(validator.iter_errors(merged))
        except Unresolvable as exc:
            diagnostics.error(
                f"attributeconfig '{entry.ref.name}': schema references an external resource, which is "
                f"not allowed: {exc}",
                source=str(deployment_entry.source),
                document=str(deployment_entry.ref),
                location=base,
                code=ATTRIBUTECONFIG_INVALID_CODE,
            )
            continue

        for error in errors:
            code, message, relative_location = translate_validation_error(error)
            location = f"{base}.{relative_location}" if relative_location else base
            diagnostics.error(
                f"merged blob of deployment '{deployment_entry.ref.name}': {message}",
                source=str(deployment_entry.source),
                document=str(deployment_entry.ref),
                location=location,
                code=code,
            )

    if not matched_any:
        diagnostics.warning(
            f"attributeconfig '{entry.ref.name}': selector matched no deployable '{target.kind.value}' document — "
            "this schema is not guarding anything.",
            source=str(entry.source),
            document=str(entry.ref),
            location="spec.target.selector",
            code="attributeconfig_unused",
        )
    return diagnostics


def _check_attributeconfig_params_view(
    index: DocumentIndex,
    resolved: dict[str, DeploymentModel],
    entry: IndexEntry,
    attributeconfig: AttributeConfigModel,
    validator: Any,
) -> Diagnostics:
    """`view: effective, block: params` (docs/design/parameter-sets.md, "Constraints: attributeconfig").

    Checks the parameter-set values each matching document receives, merged per role along its chain (root first,
    leaf last), with the roles as top-level keys: "everything a base needs is there", which no single set can say.
    A document is matched when it can be used: a deployable deployment (its selector evaluated on the resolved
    deployment), or an environment or tenant that is not `partial: true` (resolved when the solution loaded). One
    whose chain or sets do not resolve is skipped: that is reported elsewhere.
    """
    diagnostics = Diagnostics()
    target = attributeconfig.spec.target
    selector = target.selector or {}
    matched_any = False

    for candidate in index.all_of(target.kind):
        if target.kind is PlatformKind.DEPLOYMENT:
            document: Any = deployment_of(candidate, resolved)
        else:
            document = None if isinstance(candidate.model, DocumentTemplateModel) else candidate.model
        if document is None or document.spec.partial or not evaluate_selector(document, selector):
            continue
        params = chain_params(candidate, index)
        if params is None:
            continue
        matched_any = True
        log.info("attributeconfig applied", document=str(candidate.ref), schema=str(entry.ref))
        try:
            errors = list(validator.iter_errors(params))
        except Unresolvable as exc:
            diagnostics.error(
                f"attributeconfig '{entry.ref.name}': schema references an external resource, which is "
                f"not allowed: {exc}",
                source=str(candidate.source),
                document=str(candidate.ref),
                location="meta.params",
                code=ATTRIBUTECONFIG_INVALID_CODE,
            )
            continue
        for error in errors:
            code, message, relative_location = translate_validation_error(error)
            diagnostics.error(
                f"merged parameter values of {target.kind.value} '{candidate.ref.name}' "
                f"(attributeconfig '{entry.ref.name}'): {message}",
                source=str(candidate.source),
                document=str(candidate.ref),
                location=f"meta.params.{relative_location}" if relative_location else "meta.params",
                code=code,
            )

    if not matched_any:
        diagnostics.warning(
            f"attributeconfig '{entry.ref.name}': selector matched no {target.kind.value} that receives "
            "parameter values (deployable, not partial) — this schema is not guarding anything.",
            source=str(entry.source),
            document=str(entry.ref),
            location="spec.target.selector",
            code="attributeconfig_unused",
        )
    return diagnostics


def _merged_effective_value(index: DocumentIndex, deployment: DeploymentModel, block: str) -> dict[str, Any] | None:
    """The reshaped, schema-ready merged blob for `view: effective` + `block`, scoped to `deployment`.

    `variables`/`features` have no workspace- or deployment-level field to merge in (only `Environment`
    declares them, confirmed via `environment_model.py` — docs/archive/environment-value-metadata.md's
    `variables`/`features` design) — just the reachable environments, via the same `merge_environment_
    models()` `_merged_declared_keys()` already uses, reshaped the same way `document` view's keys are
    (`reshape_block_value()`, Phase 2). `properties`/`custom` keep the existing three-layer merge. `composite`
    is the four results above nested under their block names, for cross-block rules.

    Returns `None` when an unresolved `deployment.spec.workspace` reference blocks the `properties`/
    `custom` merge (and therefore `composite`) — already reported by `validate_references`, not re-reported here.
    """
    if block == "composite":
        parts: dict[str, Any] = {}
        for sub_block in ("properties", "custom", "variables", "features"):
            sub_value = _merged_effective_value(index, deployment, sub_block)
            if sub_value is None:
                return None
            parts[sub_block] = sub_value
        return parts

    environments: list[EnvironmentModel] = []
    for name in reachable_environment_names(index, deployment):
        env_entry = index.get(PlatformKind.ENVIRONMENT, name)
        if env_entry is not None:
            environments.append(cast(EnvironmentModel, env_entry.model))

    if block in ("variables", "features"):
        variables, _secrets, features = merge_environment_models(environments)
        stores = variables.values() if block == "variables" else features.values()
        return reshape_block_value(list(stores), block)

    workspace = deployment_workspace(index, deployment)
    if workspace is None:
        return None
    return merge_workspace_environment_deployment_properties(workspace, environments, deployment, block)


def _check_attributeconfig_conflicts(index: DocumentIndex) -> Diagnostics:
    """Load-time duplicate-attribute check (Q12/Q16).

    Two `attributeconfig` documents targeting the same `(kind, block, view)`
    and declaring a schema for the same top-level `schema.properties` key are
    almost certainly an authoring mistake if their selectors can ever match
    the same document — D7 means both would apply in full, independently,
    with no merge to resolve a disagreement between them. Scoped to
    top-level `properties` keys only, never recursive: D7's own reasoning
    already settled that closure (`additionalProperties`) applies within an
    attribute's own subtree, where exactly one document was ever meant to
    own it. `view` is part of the group key (Phase 4): a `document`-view and
    an `effective`-view schema on the same block check different data (one
    document's own fragment vs. a deployment's merged blob) and can never
    conflict. For `block: composite` the compared attributes are `(sub_block,
    key)` pairs one level down (`_schema_attribute_keys()`).

    Runs once per `validate`, pairwise over every `(kind, block, view)` group
    — not per target document — since this is purely a property of the
    `attributeconfig` documents themselves, nothing else needs to be loaded.
    """
    diagnostics = Diagnostics()
    by_target: dict[tuple[PlatformKind, str, str], list[IndexEntry]] = {}
    for entry in index.all_of(PlatformKind.ATTRIBUTECONFIG):
        target = cast(AttributeConfigModel, entry.model).spec.target
        by_target.setdefault((target.kind, target.block, target.view), []).append(entry)

    for group in by_target.values():
        for first, second in combinations(group, 2):
            diagnostics.extend(_check_attributeconfig_pair_conflict(first, second))
    return diagnostics


def _check_attributeconfig_pair_conflict(first: IndexEntry, second: IndexEntry) -> Diagnostics:
    """One pair's half of `_check_attributeconfig_conflicts()` — split out so
    the per-shared-key loop stays a single, readable branch.
    """
    diagnostics = Diagnostics()
    first_model = cast(AttributeConfigModel, first.model)
    second_model = cast(AttributeConfigModel, second.model)
    target = first_model.spec.target

    first_keys = _schema_attribute_keys(first_model.spec.schema_, target.block)
    second_keys = _schema_attribute_keys(second_model.spec.schema_, target.block)
    shared_keys = first_keys & second_keys
    if not shared_keys:
        return diagnostics

    if not selectors_compatible(first_model.spec.target.selector or {}, second_model.spec.target.selector or {}):
        return diagnostics

    # composite keys already start with the sub-block, so the block name is not part of the attribute path.
    block_prefix = [] if target.block == "composite" else [target.block]
    for key in sorted(shared_keys):
        attribute = ".".join([*block_prefix, *key])
        diagnostics.error(
            f"attributeconfig '{first.ref.name}' and '{second.ref.name}' both declare a schema for "
            f"'{target.kind.value}.spec.{attribute}', and their selectors can match the same "
            "document — pick one schema, or narrow the selectors so they can never both apply.",
            source=str(first.source),
            document=str(first.ref),
            location="spec.schema." + ".".join(f"properties.{part}" for part in key),
            code="attributeconfig_conflict",
        )
    return diagnostics


def _schema_attribute_keys(schema: dict[str, Any], block: str) -> set[tuple[str, ...]]:
    """The attributes a schema declares, as key paths: top-level `properties` keys for every block, and
    `(sub_block, key)` pairs one level down for `composite` — whose top-level keys are the four sub-block
    names every composite schema shares, so comparing them would flag unrelated schemas.

    Returns an empty set for anything not shaped like an object: `attributeconfig.spec.schema` is an
    unvalidated `dict[str, Any]` here (`_check_attributeconfigs()`'s own `build_validator()` call is what
    would reject a malformed schema as `attributeconfig_invalid`, but that's a separate, independent pass —
    this check must not assume it already ran, or crash if it hasn't).
    """
    top = schema.get("properties")
    if not isinstance(top, dict):
        return set()
    if block != "composite":
        return {(key,) for key in top}
    keys: set[tuple[str, ...]] = set()
    for sub_block, sub_schema in top.items():
        nested = sub_schema.get("properties") if isinstance(sub_schema, dict) else None
        if isinstance(nested, dict):
            keys.update((sub_block, key) for key in nested)
    return keys


def _check_resources(index: DocumentIndex) -> Diagnostics:
    diagnostics = Diagnostics()
    for entry in index.all_of(PlatformKind.RESOURCE):
        resource = cast(ResourceModel, entry.model)
        config_entry = index.get(PlatformKind.PROVIDERCONFIG, resource.spec.provider_type)
        if config_entry is None:
            continue
        service = ResourceService.from_model(resource)
        config = cast(ProviderConfigModel, config_entry.model)
        diagnostics.extend(
            service.validate_against_provider_config(config), source=str(entry.source), document=str(entry.ref)
        )
    return diagnostics


# ---------------------------------------------------------------------------
# Workspace -> Topology (+ TopologyConfig): internal refs and component roles
# ---------------------------------------------------------------------------


def _check_workspaces(index: DocumentIndex, root: Path | None = None) -> Diagnostics:
    diagnostics = Diagnostics()

    security: ConfigurationSecurityModel | None = None
    configuration_entries = index.all_of(PlatformKind.CONFIGURATION)
    if len(configuration_entries) == 1:
        configuration = cast(ConfigurationModel, configuration_entries[0].model)
        security = configuration.spec.security

    for entry in index.all_of(PlatformKind.WORKSPACE):
        workspace = cast(WorkspaceModel, entry.model)
        if workspace.spec.topology:
            diagnostics.extend(
                _check_workspace_topology_components(index, workspace),
                source=str(entry.source),
                document=str(entry.ref),
            )

        diagnostics.extend(
            _check_workspace_subnets(index, workspace), source=str(entry.source), document=str(entry.ref)
        )

        diagnostics.extend(
            _check_workspace_key_value_store_supports_cas(index, workspace),
            source=str(entry.source),
            document=str(entry.ref),
        )
        diagnostics.extend(
            _check_workspace_security_gates(index, workspace), source=str(entry.source), document=str(entry.ref)
        )
        diagnostics.extend(
            _check_provisioner_integrations(index, workspace), source=str(entry.source), document=str(entry.ref)
        )
        diagnostics.extend(
            _check_provisioner_tool_types(index, workspace), source=str(entry.source), document=str(entry.ref)
        )
        diagnostics.extend(_check_ansible_provisioners(workspace), source=str(entry.source), document=str(entry.ref))
        diagnostics.extend(_check_var_files(workspace), source=str(entry.source), document=str(entry.ref))
        diagnostics.extend(
            _check_workspace_helm_releases(index, workspace), source=str(entry.source), document=str(entry.ref)
        )
        diagnostics.extend(
            _check_workspace_review_instructions(workspace, root), source=str(entry.source), document=str(entry.ref)
        )
        if security is not None:
            diagnostics.extend(
                _check_workspace_key_value_store_allowed(index, workspace, security),
                source=str(entry.source),
                document=str(entry.ref),
            )

    return diagnostics


def _check_workspace_review_instructions(workspace: WorkspaceModel, root: Path | None) -> Diagnostics:
    """Every `review.instructions` file is usable, as the review reads it (`review_instructions.read_instructions()`):
    inside the solution, readable, UTF-8 text, and the joined text at most `INSTRUCTIONS_LIMIT` bytes. Found at deploy
    time instead, the AI review would be skipped with a warning. Checked whether or not `review.integration` is set: a
    wrong path is wrong either way. A secret value in the text can only be found during a run, which knows them."""
    diagnostics = Diagnostics()
    review = workspace.spec.review
    if root is None or review is None or not review.instruction_paths:
        return diagnostics
    try:
        read_instructions(root, review.instruction_paths)
    except InstructionsError as exc:
        listed = not isinstance(review.instructions, str)
        for problem in exc.problems:
            location = "spec.review.instructions"
            if listed and problem.index is not None:
                location += f".{problem.index}"
            diagnostics.error(
                f"Workspace '{workspace.meta.name}': {problem.message}. The AI review would be skipped at deploy time.",
                location=location,
                code="review_instructions_unusable",
                hint="Each path is relative to the solution root and names a plain UTF-8 text file committed with "
                f"the solution; together the files hold at most {INSTRUCTIONS_LIMIT} bytes.",
            )
    return diagnostics


def _resolve_workspace_output_store_backend_type(index: DocumentIndex, workspace: WorkspaceModel) -> str | None:
    """`output_store`/`output_store_integration`'s real backend type (a named
    Integration document's own `spec.type`, for the latter) — shared by
    both checks below.

    `output_store_integration` wins outright when set, exactly mirroring
    `resolve_output_store_integration()`'s own precedence — a workspace
    may declare both (`output_store` as the informational/auto-bind type,
    `.output_store_integration` naming the specific document), and the
    named document's own `spec.type` is what actually runs at deploy time
    regardless of what `output_store` separately says. Checking
    `output_store` first (a real bug this fixed) would validate the wrong
    type whenever the two disagree, silently passing a disallowed/
    incompatible backend.

    A dangling `output_store_integration` name is not re-reported here —
    `validate_references` already catches it; this silently has nothing to
    check in that case (same 'skip rather than guess' rule the rest of
    this module already follows).
    """
    if workspace.spec.output_store_integration:
        integration_entry = index.get(PlatformKind.INTEGRATION, workspace.spec.output_store_integration)
        return cast(IntegrationModel, integration_entry.model).spec.type if integration_entry is not None else None
    return workspace.spec.output_store


def _check_workspace_key_value_store_allowed(
    index: DocumentIndex, workspace: WorkspaceModel, security: ConfigurationSecurityModel
) -> Diagnostics:
    """Check the resolved output-store backend type against
    `security.allowed_key_value_stores` — the controller's job
    (cross-document resolution), not the service's (docs/archive/
    cross-run-step-output-delivery.md's Implementation Plan step 1,
    'Governance').
    """
    backend_type = _resolve_workspace_output_store_backend_type(index, workspace)
    service = WorkspaceService.from_model(workspace)
    return service.validate_allowed_key_value_store(security, backend_type)


def _check_workspace_key_value_store_supports_cas(index: DocumentIndex, workspace: WorkspaceModel) -> Diagnostics:
    """Catch a structurally incompatible output-store backend (one that
    cannot honor `put(if_version=...)` at all, e.g. `azure-keyvault` —
    docs/design/key-value-store-integration.md's Backend 7) at validate
    time, before `deploy run` ever gets far enough to discover it as a
    buried warning on every single step's durable write
    (`DeploymentOutputStore.record()`'s own "never fail the run" design,
    which would otherwise make this failure mode nearly invisible).

    Class-only lookup (`registry.get_class()`), never constructs a real
    instance — no credentials/network needed to check a class attribute,
    unlike actually resolving the backend. Unknown/not-yet-ported types
    and non-`KeyValueStoreIntegration` types are silently skipped here —
    both are already reachable, louder errors elsewhere (`_construct()`'s
    `UsageError` / `_require_key_value_integration()`'s `isinstance`
    check), not this check's job to re-report.
    """
    backend_type = _resolve_workspace_output_store_backend_type(index, workspace)
    if backend_type is None:
        return Diagnostics()
    try:
        backend_class = get_integration_class(backend_type)
    except IntegrationError:
        return Diagnostics()
    if not issubclass(backend_class, KeyValueStoreIntegration) or backend_class.SUPPORTS_CAS:
        return Diagnostics()

    diagnostics = Diagnostics()
    diagnostics.error(
        f"Workspace '{workspace.meta.name}': output-store backend '{backend_type}' does not support "
        "compare-and-swap — required for cross-run step-output persistence's read-modify-write. Use a "
        "backend with real CAS support instead (e.g. 'azure-appconfig', 'azure-blob').",
        location="spec.output_store",
        code="output_store_lacks_cas",
    )
    return diagnostics


#: Workspace gate policy field -> the capability its Integration must declare and the ABC its class must
#: implement (docs/design/security-gates.md D3).
_SECURITY_GATE_POLICIES: tuple[tuple[str, Capability, type[Integration]], ...] = (
    ("release_gate_policy", Capability.RELEASE_GATE, ReleaseGateIntegration),
    ("image_gate_policy", Capability.IMAGE_FINDINGS, ImageFindingsIntegration),
)


def _check_workspace_security_gates(index: DocumentIndex, workspace: WorkspaceModel) -> Diagnostics:
    """A gate policy's Integration must be enabled, declare the capability, and be of a type that implements it.

    Follows both existing precedents (design D3): the declared-capability check of the remote/asset
    `sources` checks, and the class-only `issubclass` lookup of
    `_check_workspace_key_value_store_supports_cas` (no construction, no credentials). An unknown
    document name is the generic reference walk's finding, and an unregistered type is reported
    louder at deploy time, so neither is repeated here.
    """
    diagnostics = Diagnostics()
    for field_name, capability, capability_abc in _SECURITY_GATE_POLICIES:
        policy = getattr(workspace.spec, field_name)
        if policy is None:
            continue
        entry = index.get(PlatformKind.INTEGRATION, policy.integration)
        if entry is None:
            continue
        spec = cast(IntegrationModel, entry.model).spec
        owner = f"Workspace '{workspace.meta.name}': {field_name} integration '{policy.integration}'"
        location = f"spec.{field_name}.integration"
        if not spec.enabled:
            diagnostics.error(
                f"{owner} is disabled (spec.enabled: false), so it cannot answer the gate.",
                location=location,
                code="gate_integration_capability_missing",
            )
            continue
        if capability not in spec.capabilities:
            declared = ", ".join(sorted(spec.capabilities)) or "none"
            diagnostics.error(
                f"{owner} does not declare the '{capability}' capability (declares: {declared}).",
                location=location,
                code="gate_integration_capability_missing",
            )
            continue
        try:
            integration_class = get_integration_class(spec.type)
        except IntegrationError:
            continue
        if not issubclass(integration_class, capability_abc):
            diagnostics.error(
                f"{owner} is of type '{spec.type}', which cannot provide '{capability}' "
                f"(it does not implement {capability_abc.__name__}).",
                location=location,
                code="gate_integration_type_unsupported",
            )
    return diagnostics


def _check_provisioner_integrations(index: DocumentIndex, workspace: WorkspaceModel) -> Diagnostics:
    """A step's provisioner must not be bound to a disabled Integration (docs/design/integration-readiness.md, "Where it runs").

    Only provisioners an execution step names: deploy resolves no others, so a `depends_on`-only binding is
    never used. An unknown name is the generic reference walk's finding.
    """
    diagnostics = Diagnostics()
    stepped = {step.provisioner for step in workspace.spec.execution or []}
    for position, provisioner in enumerate(workspace.spec.provisioners):
        if provisioner.name not in stepped or provisioner.integration is None:
            continue
        entry = index.get(PlatformKind.INTEGRATION, provisioner.integration)
        if entry is None or cast(IntegrationModel, entry.model).spec.enabled:
            continue
        diagnostics.error(
            f"Workspace '{workspace.meta.name}': provisioner '{provisioner.name}' names integration "
            f"'{provisioner.integration}', which is disabled (spec.enabled: false), so its execution step "
            "cannot deploy. Enable the integration or bind another one.",
            location=f"spec.provisioners.{position}.integration",
            code="provisioner_integration_disabled",
        )
    return diagnostics


def _check_ansible_provisioners(workspace: WorkspaceModel) -> Diagnostics:
    """An Ansible provisioner can reach every resource its steps target, and does not use `properties` (ADR-0070).

    - `properties` is deprecated: nothing reads it, so a provisioner that still sets it fails at deploy.
    - With `target: hosts` and `hosts`, each resource a step of the provisioner targets (directly or through a
      topology) needs a `hosts` entry, and a step must target at least one resource. A `hosts` entry for a resource
      the workspace does not have is an error, one that no step targets a warning.
    """
    diagnostics = Diagnostics()
    resources_by_name = {r.name: r for r in (workspace.spec.resources or []) if r.enabled}
    topologies_by_name = {t.name: t for t in (workspace.spec.topology or [])}
    declared_resources = {r.name for r in (workspace.spec.resources or [])}
    for position, provisioner in enumerate(workspace.spec.provisioners):
        where = f"Workspace '{workspace.meta.name}': provisioner '{provisioner.name}'"
        if provisioner.properties is not None:
            fix = "Remove it" if provisioner.ansible is not None else "Move its settings to `ansible`"
            diagnostics.warning(
                f"{where} sets `properties`, which is deprecated and not read: an Ansible step uses `ansible` "
                f"(ADR-0070). {fix}; `properties` will be removed in a later release.",
                location=f"spec.provisioners.{position}.properties",
                code="ansible_properties_deprecated",
            )
        ansible = provisioner.ansible
        if ansible is None or ansible.target != "hosts" or ansible.hosts is None:
            continue
        for name in sorted(set(ansible.hosts) - declared_resources):
            diagnostics.error(
                f"{where}: `ansible.hosts` names '{name}', which is not a resource of this workspace.",
                location=f"spec.provisioners.{position}.ansible.hosts.{name}",
                code="ansible_host_unknown",
            )
        targeted: set[str] = set()
        for step_position, step in enumerate(workspace.spec.execution or []):
            if step.provisioner != provisioner.name:
                continue
            resources, _ = effective_resources_and_namespaces(step, resources_by_name, topologies_by_name)
            targeted |= resources
            if not resources:
                diagnostics.error(
                    f"{where}: step '{step.name}' targets no resource, so its inventory would be empty. Target the "
                    "machines through `resources` or `topologies`, or use `target: local` (a cloud API) or `target: kube` (the "
                    "deployment's cluster).",
                    location=f"spec.execution.{step_position}",
                    code="ansible_step_without_hosts",
                )
            for name in sorted(resources - set(ansible.hosts)):
                diagnostics.error(
                    f"{where}: step '{step.name}' targets resource '{name}', which has no `ansible.hosts` entry, so "
                    "Ansible has no address for it. Add one.",
                    location=f"spec.provisioners.{position}.ansible.hosts",
                    code="ansible_host_missing",
                )
        for name in sorted((set(ansible.hosts) & declared_resources) - targeted):
            diagnostics.warning(
                f"{where}: `ansible.hosts` has an entry for '{name}', which no step of this provisioner targets, so "
                "it is never used.",
                location=f"spec.provisioners.{position}.ansible.hosts.{name}",
                code="ansible_host_unused",
            )
    return diagnostics


#: The Terraform-family tools (ADR-0060): one CLI contract, two types, two binaries. Only these are compared, since
#: running one through the other's type is the one mismatch that works by accident.
_TERRAFORM_FAMILY = {ProvisionerType.TERRAFORM.value: "terraform", ProvisionerType.OPENTOFU.value: "tofu"}


def _check_var_files(workspace: WorkspaceModel) -> Diagnostics:
    """A step's `var_files` come from slots it selects, and its tool takes them
    (docs/work/central-config-repositories.md, D2 and D3).

    The entry's shape is the model's check. A step naming a provisioner the workspace lacks is reported elsewhere,
    so it is skipped here.
    """
    diagnostics = Diagnostics()
    provisioners = {provisioner.name: provisioner for provisioner in workspace.spec.provisioners}
    for position, step in enumerate(workspace.spec.execution or []):
        if not step.var_files:
            continue
        where = f"Workspace '{workspace.meta.name}': step '{step.name}'"
        provisioner = provisioners.get(step.provisioner)
        if provisioner is not None and str(provisioner.tool) not in _TERRAFORM_FAMILY:
            diagnostics.error(
                f"{where} sets `var_files`, but its provisioner '{provisioner.name}' runs '{provisioner.tool}'. "
                "Only a Terraform or OpenTofu step takes variables files: remove `var_files` from this step.",
                location=f"spec.execution.{position}.var_files",
                code="var_files_unsupported_tool",
            )
        selected = set(step.assets or [])
        for entry_position, entry in enumerate(step.var_files):
            slot = entry.split("/", 1)[0]
            if slot in selected:
                continue
            diagnostics.error(
                f"{where}: `var_files` entry '{entry}' names slot '{slot}', which this step does not select. Add "
                f"'{slot}' to the step's `assets`, so its files are copied into the build.",
                location=f"spec.execution.{position}.var_files.{entry_position}",
                code="var_files_slot_not_selected",
            )
    return diagnostics


def _check_provisioner_tool_types(index: DocumentIndex, workspace: WorkspaceModel) -> Diagnostics:
    """A Terraform or OpenTofu provisioner is bound to an integration of its own type (docs/design/opentofu.md).

    The integration's type decides the class that runs, so `tool: opentofu` bound to a `type: terraform`
    integration would run `TerraformIntegration`: its version check reads the wrong numbering, and the lock policy
    and init advice would name the wrong tool. An unknown name is the generic reference walk's finding.
    """
    diagnostics = Diagnostics()
    for position, provisioner in enumerate(workspace.spec.provisioners):
        tool = str(provisioner.tool)
        if provisioner.integration is None:
            continue
        entry = index.get(PlatformKind.INTEGRATION, provisioner.integration)
        if entry is None:
            continue
        integration_type = cast(IntegrationModel, entry.model).spec.type
        if tool == integration_type or not {tool, integration_type} & set(_TERRAFORM_FAMILY):
            continue
        diagnostics.error(
            f"Workspace '{workspace.meta.name}': provisioner '{provisioner.name}' (tool: {tool}) names integration "
            f"'{provisioner.integration}' of type '{integration_type}', so the step would run as "
            f"'{integration_type}'. Bind an integration of type '{tool}', or set the provisioner's tool to "
            f"'{integration_type}'.",
            location=f"spec.provisioners.{position}.integration",
            code="provisioner_integration_type_mismatch",
        )
    return diagnostics


def _check_terraform_family_commands(index: DocumentIndex) -> Diagnostics:
    """A `terraform` integration does not run `tofu`, nor an `opentofu` one `terraform` (ADR-0060).

    `spec.command` stays for a renamed or wrapped binary of the same tool. Pointed at the other tool, the type's
    version check, lock-file host and init advice are all the wrong tool's.
    """
    diagnostics = Diagnostics()
    for entry in index.all_of(PlatformKind.INTEGRATION):
        spec = cast(IntegrationModel, entry.model).spec
        if spec.type not in _TERRAFORM_FAMILY or not spec.command:
            continue
        binary = Path(spec.command.strip().split()[0]).name.lower().removesuffix(".exe")
        other = next((t for t, cmd in _TERRAFORM_FAMILY.items() if cmd == binary and t != spec.type), None)
        if other is None:
            continue
        diagnostics.error(
            f"Integration '{entry.ref.name}' (type: {spec.type}) runs '{spec.command}', which is {other}. "
            f"Use type '{other}' and set the provisioners that bind it to tool: {other}.",
            source=str(entry.source),
            document=str(entry.ref),
            location="spec.command",
            code="integration_command_other_tool",
        )
    return diagnostics


def _check_integration_versions(index: DocumentIndex) -> Diagnostics:
    """`spec.version` must be checkable: only a `cli` transport has an installed version to read.

    docs/design/integration-readiness.md, "Version constraints". Class-only lookup (no construction, no PATH); an unregistered
    type is skipped, as `_check_workspace_security_gates` does.
    """
    diagnostics = Diagnostics()
    for entry in index.all_of(PlatformKind.INTEGRATION):
        spec = cast(IntegrationModel, entry.model).spec
        if spec.version is None:
            continue
        try:
            integration_class = get_integration_class(spec.type)
        except IntegrationError:
            continue
        transports = integration_class.document_transports(spec)
        if "cli" in transports and spec.transport in (None, "cli"):
            continue
        transport = spec.transport or ", ".join(sorted(transports))
        diagnostics.error(
            f"Integration '{entry.ref.name}': spec.version '{spec.version}' cannot be checked - type "
            f"'{spec.type}' is reached over {transport}, not a local CLI whose version strata can read. "
            "Remove spec.version.",
            source=str(entry.source),
            document=str(entry.ref),
            location="spec.version",
            code="integration_version_unenforceable",
        )
    return diagnostics


def _check_integration_required_disabled(index: DocumentIndex) -> Diagnostics:
    """`required: true` on a disabled Integration is inert: the preflight skips disabled documents (D19, D30)."""
    diagnostics = Diagnostics()
    for entry in index.all_of(PlatformKind.INTEGRATION):
        spec = cast(IntegrationModel, entry.model).spec
        if spec.required and not spec.enabled:
            diagnostics.warning(
                f"Integration '{entry.ref.name}' is required (spec.required: true) but disabled "
                "(spec.enabled: false); a disabled integration is never checked, so 'required' has no effect. "
                "Enable it or drop 'required'.",
                source=str(entry.source),
                document=str(entry.ref),
                location="spec.required",
                code="integration_required_disabled",
            )
    return diagnostics


def _check_workspace_topology_components(index: DocumentIndex, workspace: WorkspaceModel) -> Diagnostics:
    """The registry-backed half of the workspace/topology check.

    Needs `spec.topologies` from the loaded Configuration registry —
    `validate_topology_components`'s signature requires it (no Optional
    fallback), so this is skipped entirely when no Configuration document
    exists, rather than guessing a policy that was never declared. Topology
    itself is inline on `workspace.spec.topology` now (ADR-0028) — its own
    internal reference checks already ran at Phase 1 (model validators on
    `WorkspaceSpecModel`), so this is only the registry cross-check.
    """
    configuration_entries = index.all_of(PlatformKind.CONFIGURATION)
    if len(configuration_entries) != 1:
        return Diagnostics()  # none, or ambiguous merging not implemented (ADR-0003)
    configuration = cast(ConfigurationModel, configuration_entries[0].model)

    topology_config_models: dict[str, TopologyConfigModel] = {}
    for name in configuration.spec.topologies or []:
        found = index.get(PlatformKind.TOPOLOGYCONFIG, name)
        if found is not None:
            config = cast(TopologyConfigModel, found.model)
            topology_config_models[config.meta.name] = config

    service = WorkspaceService.from_model(workspace)
    return service.validate_topology_components(configuration, topology_config_models)


# ---------------------------------------------------------------------------
# Workspace -> Network: resource subnet references name a real subnet
# ---------------------------------------------------------------------------


def _check_workspace_subnets(index: DocumentIndex, workspace: WorkspaceModel) -> Diagnostics:
    """The registry-backed half of the workspace/subnet check
    (docs/design/solution-loading-and-phase2-validation.md).

    `WorkspaceResourceSubnetModel.network` (which Network *document*) is
    already checked in Phase 1 (`validate_resource_subnet_references`)
    against this workspace's own `spec.networks`. This is only the Phase 2
    half: once that document is actually loaded, does its real
    `NetworkDefinitionModel.subnets[]` contain the named subnet? Resolves
    every network name this workspace's resources reference, so a resource
    with no `subnet` set (the common case) costs one empty-dict lookup,
    never a loaded-but-unused document.

    The workspace's own `spec.subnets[]` (docs/design/subnet-addressing.md,
    D3) are checked here too, against the same loaded documents
    (`WorkspaceService.validate_workspace_subnets()`).

    An unresolved `.network` name produces no duplicate finding here —
    `validate_references` already reported it (module docstring).
    """
    network_names = {r.subnet.network for r in (workspace.spec.resources or []) if r.subnet is not None}
    network_names |= {s.network for s in workspace.spec.subnets or []}
    if not network_names:
        return Diagnostics()

    network_models: dict[str, NetworkModel] = {}
    for name in network_names:
        found = index.get(PlatformKind.NETWORK, name)
        if found is not None:
            network_models[name] = cast(NetworkModel, found.model)

    service = WorkspaceService.from_model(workspace)
    diagnostics = service.validate_resource_subnets(network_models)
    diagnostics.extend(service.validate_workspace_subnets(network_models))
    return diagnostics


# ---------------------------------------------------------------------------
# Environment -> Artifact: store: artifact variables reference a real artifact
# ---------------------------------------------------------------------------


def _check_artifacts(index: DocumentIndex) -> Diagnostics:
    """Each artifact's `spec.registry` agrees with its `spec.image_name` (`ArtifactService.validate_registry()`,
    docs/archive/artifact-gap-analysis.md, design 5). A warning cannot come from a model validator, so it runs here,
    once per artifact document."""
    diagnostics = Diagnostics()
    for entry in index.all_of(PlatformKind.ARTIFACT):
        service = ArtifactService.from_model(cast(ArtifactModel, entry.model))
        diagnostics.extend(service.validate_registry(), source=str(entry.source), document=str(entry.ref))
    return diagnostics


def _check_environments(index: DocumentIndex) -> Diagnostics:
    """Every `store: artifact` variable's `value` names a real `ArtifactModel`
    (docs/archive/artifact-references.md's full-review finding, 2026-09-27):
    `VariableStoreModel.value: Any` is only conditionally an artifact
    reference, so `references.py`'s generic `References()` walker never
    checks it — this is that missing check, following the exact
    `WorkspaceService.validate_topology_references()` precedent for a
    conditionally-meaningful field.

    Also enforces `Configuration.spec.security`'s store allow-lists
    (docs/work/gap_fit_v1.md gap #7), when exactly one `Configuration` document
    exists and declares it — same "skip rather than guess a policy that was
    never declared" rule `_check_workspace_topology_components()` already
    uses for `spec.topologies`.

    Also rejects a non-`${value:}` token inside a store's own `value`
    (`validate_store_value_tokens()`): `validate` used to accept it and
    `deploy run` then failed to resolve it.
    """
    diagnostics = Diagnostics()
    artifact_names = set(index.names_of(PlatformKind.ARTIFACT))

    security: ConfigurationSecurityModel | None = None
    configuration_entries = index.all_of(PlatformKind.CONFIGURATION)
    if len(configuration_entries) == 1:
        configuration = cast(ConfigurationModel, configuration_entries[0].model)
        security = configuration.spec.security

    keys: set[str] = set()
    for entry in index.all_of(PlatformKind.ENVIRONMENT):
        environment = entry.model
        if not isinstance(environment, EnvironmentModel):
            continue  # a partial template: checked in the environments that resolve through it
        keys.update(variable.key for variable in environment.spec.variables or [])
        keys.update(feature.key for feature in environment.spec.features or [])
        service = EnvironmentService.from_model(environment)
        diagnostics.extend(
            service.validate_artifact_references(artifact_names), source=str(entry.source), document=str(entry.ref)
        )
        diagnostics.extend(service.validate_store_value_tokens(), source=str(entry.source), document=str(entry.ref))
        diagnostics.extend(service.validate_secret_store_values(), source=str(entry.source), document=str(entry.ref))
        if security is not None:
            diagnostics.extend(
                service.validate_allowed_stores(security), source=str(entry.source), document=str(entry.ref)
            )

    rule = security.disallowed_variable_keys if security is not None else None
    for position, exception in enumerate(rule.exceptions or [] if rule is not None else []):
        if not any(fnmatchcase(key.upper(), exception.upper()) for key in keys):
            diagnostics.info(
                f"Exception '{exception}' in spec.security.disallowed_variable_keys matches no variable or feature "
                "key in any environment document; remove it, or correct it if it has a typo.",
                location=f"spec.security.disallowed_variable_keys.exceptions[{position}]",
                code="disallowed_variable_keys_unused_exception",
                source=str(configuration_entries[0].source),
            )
    return diagnostics


# ---------------------------------------------------------------------------
# Deployment -> Environment/Tenant reachability: value tokens resolve
# ---------------------------------------------------------------------------


def _check_deployment_value_tokens(
    index: DocumentIndex,
    resolved: dict[str, DeploymentModel],
    root: Path | None = None,
    solution: SolutionModel | None = None,
) -> Diagnostics:
    """Every token in a document reachable from a deployment resolves.

    Scoped per deployment because that is the only place declared keys and
    token-bearing documents actually meet: an Environment declares keys, a
    Deployment names which Environments apply (merged with its Tenant's, per
    `TenantSpecModel.environments`'s own description — tenant merges in
    first), and *its* Workspace is what reaches the dns/network/firewall/
    module/resource/provider/topology documents that might use them.
    Checking module tokens against an unrelated environment would be either
    a false positive (flags a token satisfied by whichever environment
    actually deploys it) or a false negative (passes against an environment
    that never applies) — scoping by the real reachability graph is the
    only version that can't be wrong in either direction.

    **Also checks the deployment/tenant/environment/workspace/resource/
    provider/topology documents themselves** — docs/work/gap_fit_v1.md gap #10's
    Phase 7 finding: this function used to only check DNS/network/
    firewall/module (`documents_reachable_from_workspace()`'s original,
    narrower scope), so a `${var:}`/`${secret:}` token in, say,
    `ResourceSpecModel.configuration` or `WorkspaceSpecModel.custom` was
    never checked at all — not a "resolves at deploy time or not" question
    (gap #9/Phase 6's own concern), a "does `strata validate` even look at
    this field" one. Verified real: gap #9 Phase 6 delivers exactly these
    fields at deploy time now, but nothing validated their tokens before
    that ever ran.

    Each document's own real source path is attributed to its findings
    (docs/work/gap_fit_v1.md gap #20) — every finding used to report
    `entry.source` (this deployment's own path) regardless of which
    document actually held the token.

    `${deployment:}` tokens are judged here too, by `unresolved_deployment_tokens()`, in the same documents but
    separately: they need no environment, so they are checked even when the deployment resolves none, and a
    `partial: true` base is skipped because its tenant is only known once a deployment extends it.
    `${artifact:}` tokens follow the same rule (`unresolved_artifact_tokens()`), against the artifact entries
    `deploy run` builds for the deployment, its version's pins applied.
    """
    diagnostics = Diagnostics()
    for entry in index.all_of(PlatformKind.DEPLOYMENT):
        deployment = deployment_of(entry, resolved)
        if deployment is None:
            continue  # a template that did not resolve: its tokens are checked in the deployments that resolve it
        declared = _merged_declared_keys(index, deployment)
        # A partial base is judged once merged into a deployable deployment, where its tenant is known. A chain that
        # could not be merged is reported as such, and judging its unmerged document would add a false finding.
        unresolved_chain = entry.ref.name not in resolved and bool(deployment.spec.extends)
        check_deployment_tokens = not deployment.spec.partial and not unresolved_chain
        if declared is None and not check_deployment_tokens:
            continue  # no resolvable environment — nothing to check tokens against

        owner = "+".join(deployment.spec.environments or []) or "(none)"
        artifact_values = artifact_token_values(index, deployment) if check_deployment_tokens else {}
        own_tokens = deployment_tokens(index, deployment, root, solution) if check_deployment_tokens else {}
        for reached in documents_reached_by_deployment(index, deployment, entry.source):
            found = Diagnostics()
            if declared is not None:
                found.extend(
                    unresolved_value_tokens(
                        reached.model,
                        declared,
                        owner,
                        output_claimed=reached.claimed,
                        output_judged_elsewhere=_is_verify_check_path,
                    )
                )
            if check_deployment_tokens:
                found.extend(unresolved_deployment_tokens(reached.model, deployment.meta.name, own_tokens))
                found.extend(unresolved_artifact_tokens(reached.model, artifact_values, deployment.meta.name))
            if reached.model is deployment:
                found = _without_disabled_verify_checks(found, deployment)
            # A shared document (a module, a workspace) is judged once per deployment, against that deployment's
            # environments and values: each finding is about the deployment (docs/design/scoped-validation.md).
            subject = None if str(reached.source) == str(entry.source) else str(entry.source)
            diagnostics.extend(
                found, source=str(reached.source), document=f"{reached.kind.value}/{reached.name}", subject=subject
            )
    return diagnostics


def _disabled_verify_paths(deployment: DeploymentModel) -> tuple[str, ...]:
    """The paths, as the token findings write them, of every disabled `verify` block and check of `deployment` (the
    merged one, so a child's `enabled: false` on a base's check is seen)."""
    blocks = [
        (f"spec.stages[{index}].verify", stage.verify) for index, stage in enumerate(deployment.spec.stages or [])
    ]
    blocks.append(("spec.verify", deployment.spec.verify))
    paths: list[str] = []
    for path, block in blocks:
        if block is None:
            continue
        if not block.enabled:
            paths.append(path)
            continue
        paths.extend(f"{path}.checks[{index}]" for index, check in enumerate(block.checks) if not check.enabled)
    return tuple(paths)


def _without_disabled_verify_checks(found: Diagnostics, deployment: DeploymentModel) -> Diagnostics:
    """`found` without the token findings inside a disabled `verify` block or check (docs/design/
    post-deploy-verification.md, D12): `enabled: false` is how a child drops a base's check, and a check that never
    runs needs none of its tokens, such as `${deployment:kube_context}` on a child that sets no `kube_context`."""
    disabled = _disabled_verify_paths(deployment)
    if not disabled:
        return found
    kept = Diagnostics()
    for item in found:
        location = item.location or ""
        # `checks[1]` covers `checks[1].run[0]`, never `checks[10]`.
        if any(location.startswith(path) and location[len(path) :][:1] in ("", ".", "[") for path in disabled):
            continue
        kept.items.append(item)
    return kept


def _check_script_values(index: DocumentIndex, resolved: dict[str, DeploymentModel]) -> Diagnostics:
    """Every key a script provisioner lists in `script.values` exists for the deployments that run it.

    A key is a variable, secret or feature some resolved environment declares, or a `<step>.<key>` output of a
    step in the workspace (an output is only produced at deploy time, so only its step can be checked). Without a
    resolvable environment there is nothing to check against, the same rule `${var:}` tokens follow.
    """
    diagnostics = Diagnostics()
    for entry in index.all_of(PlatformKind.DEPLOYMENT):
        deployment = deployment_of(entry, resolved)
        if deployment is None:
            continue
        declared = _merged_declared_keys(index, deployment)
        workspace_entry = index.get(PlatformKind.WORKSPACE, deployment.spec.workspace or "")
        if declared is None or workspace_entry is None:
            continue
        workspace = cast(WorkspaceModel, workspace_entry.model)
        known = set().union(*declared.values())
        steps = {step.name for step in workspace.spec.execution or []}
        found = Diagnostics()
        for position, provisioner in enumerate(workspace.spec.provisioners):
            if provisioner.script is None or provisioner.script.values is None:
                continue
            for item, key in enumerate(provisioner.script.values):
                step, dot, _ = key.partition(".")
                if key in known or (dot and step in steps):
                    continue
                found.error(
                    f"Workspace '{workspace.meta.name}': provisioner '{provisioner.name}' lists '{key}' in "
                    f"script.values, which no environment of deployment '{deployment.meta.name}' declares "
                    f"(declared: {sorted(known)}) and no step of the workspace produces as an output "
                    f"(steps: {sorted(steps)}).",
                    location=f"spec.provisioners.{position}.script.values.{item}",
                    code="undeclared_script_value",
                )
        # Judged against this deployment's environments: about the deployment, filed on its workspace.
        diagnostics.extend(
            found, source=str(workspace_entry.source), document=str(workspace_entry.ref), subject=str(entry.source)
        )
    return diagnostics


def _merged_declared_keys(index: DocumentIndex, deployment: DeploymentModel) -> dict[str, set[str]] | None:
    """Union declared keys across every Environment this deployment resolves.

    Existence-checking only needs the union: a token is fine if *any*
    resolved environment declares it.
    """
    merged: dict[str, set[str]] = {"var": set(), "secret": set(), "feature": set()}
    found_any = False
    for name in reachable_environment_names(index, deployment):
        env_entry = index.get(PlatformKind.ENVIRONMENT, name)
        if env_entry is None:
            continue
        found_any = True
        environment = cast(EnvironmentModel, env_entry.model)
        declared = EnvironmentService.from_model(environment).declared_keys()
        for kind, keys in declared.items():
            merged[kind] |= keys

    return merged if found_any else None


# ---------------------------------------------------------------------------
# SolutionRemoteModel -> Module/Provisioner SourceModel usages: an OCI
# remote's `reference` is required only when a real (non-chart) consumer
# needs it (docs/work/gap_fit_v1.md gap #3).
# ---------------------------------------------------------------------------


def _check_remotes(index: DocumentIndex, solution: SolutionModel | None) -> Diagnostics:
    """Every `type: oci` remote with no `reference` must have no non-chart consumer.

    `SolutionRemoteModel.validate_reference_for_type()` (Phase 1) can only
    enforce this half of the rule once it knows how the remote is actually
    used, which needs the loaded solution — so Phase 1 leaves `reference`
    merely optional for every OCI remote, and this is the check that makes
    "optional unless a real consumer needs it" actually true. A chart-based
    consumer (`SourceModel.chart_name` set) never needs it — a chart index
    legitimately serves many versions, and the real pin is
    `SourceModel.chart_version` instead. A git-based consumer
    (`SourceModel.source_path` set) does — an OCI remote serving a real
    artifact IS one immutable tree, same as a git remote, and `reference`
    is how that tree is pinned.

    An OCI remote with `reference` already set, or with zero consumers at
    all, produces no finding either way — an unused remote is a separate,
    still-unbuilt gap (see docs/work/gap_fit_v1.md), not this check's concern.
    """
    diagnostics = Diagnostics()
    if solution is None:
        return diagnostics

    remotes_needing_check = {
        remote.name: remote
        for remote in (solution.spec.remotes or [])
        if remote.type is RemoteType.OCI and remote.reference is None
    }
    if not remotes_needing_check:
        return diagnostics

    sources: list[tuple[SourceModel, str]] = []
    for entry in index.all_of(PlatformKind.MODULE):
        module = cast(ModuleModel, entry.model)
        sources.append((module.spec.source, str(entry.source)))
    for entry in index.all_of(PlatformKind.WORKSPACE):
        workspace = cast(WorkspaceModel, entry.model)
        for provisioner in workspace.spec.provisioners:
            if provisioner.source is not None:
                sources.append((provisioner.source, str(entry.source)))

    for source, doc_source in sources:
        if source.remote is None or source.chart_name is not None:
            continue  # not naming a remote, or a chart-based consumer (no reference needed)
        remote = remotes_needing_check.get(source.remote)
        if remote is None:
            continue  # not one of the OCI-and-missing-reference remotes
        diagnostics.error(
            f"Remote '{remote.name}' (type oci) has no 'reference', but is used by a non-chart "
            f"source (source_path '{source.source_path}') — a real artifact needs an immutable "
            "ref/digest pinned on the remote, the same way a git remote does (chart-based consumers "
            "are the only case that can omit it, since their pin is SourceModel.chart_version instead).",
            source=doc_source,
            location="spec.source.remote",
            code="oci_remote_missing_reference",
        )
    return diagnostics


# ---------------------------------------------------------------------------
# Asset location -> Integration: credentials for cloning an asset's own repository
# (docs/design/asset-management.md C3).
# ---------------------------------------------------------------------------


def _check_remote_requires(solution: SolutionModel | None, root: Path | None) -> Diagnostics:
    """A `path` remote's `requires` against the tag its checkout is on (docs/design/remotes.md, "Which versions a
    solution accepts").

    Read at validate, so `build run` and `deploy`, which both start with `require_valid()`, refuse a checkout outside
    the range before taking a file from it. HEAD passes when any of its release tags is in the range
    (`checkout_tags()`): the same tree may carry `v1.9.0` and `v2.0.0`, and the pipeline may have named either.

    - Release tags none of which is in the range, or tags none of which is a release: `remote_requires_unmet`, an
      error.
    - A branch, a bare commit, or a folder that is not a git checkout: `remote_requires_unchecked`, an info. A
      sandbox following `dev` is a deliberate layout, and a warning would fail `validate --strict` for it.
    - A git checkout whose tags `git` could not read: `remote_requires_unchecked`, a warning naming git's error, so
      a broken read never passes quietly as "no tag".
    - A checkout that is not there is skipped: a developer may validate without every checkout, and the build
      reports a missing one where it needs its files.
    """
    diagnostics = Diagnostics()
    if solution is None or root is None:
        return diagnostics
    source = str(manifest_path(root))
    for position, remote in enumerate(solution.spec.remotes or []):
        if remote.requires is None or remote.path is None:
            continue
        checkout = path_remote_location(root, remote.path)
        if not checkout.is_dir():
            continue
        location = f"spec.remotes.{position}.requires"
        found = checkout_tags(checkout)
        tags = found.tags
        releases = [tag for tag in tags if is_release_tag(tag)]
        if found.problem is not None and (checkout / ".git").exists():
            diagnostics.warning(
                f"Remote '{remote.name}': {found.problem}, so requires '{remote.requires}' is not checked.",
                source=source,
                location=location,
                code="remote_requires_unchecked",
                hint=f"Make '{checkout}' readable to git for this user (for example "
                "'git config --global --add safe.directory <path>').",
            )
        elif releases:
            if not any(version_satisfies(tag, remote.requires) for tag in releases):
                named = f"tag '{releases[0]}'" if len(releases) == 1 else f"tags {', '.join(map(repr, releases))}"
                diagnostics.error(
                    f"Remote '{remote.name}': its checkout at '{checkout}' is on {named}, outside "
                    f"requires '{remote.requires}'.",
                    source=source,
                    location=location,
                    code="remote_requires_unmet",
                    hint="Check out a tag in the range, or change 'requires' if this version was tested with the "
                    "solution.",
                )
        elif tags:
            diagnostics.error(
                f"Remote '{remote.name}': its checkout at '{checkout}' is on tag "
                f"{', '.join(repr(tag) for tag in tags)}, which is not a release version, so it cannot meet "
                f"requires '{remote.requires}'.",
                source=source,
                location=location,
                code="remote_requires_unmet",
                hint="Check out a release tag such as 'v1.4.0'.",
            )
        else:
            branch = checkout_branch(checkout) if found.problem is None else None
            state = (
                f"is on branch '{branch}'"
                if branch
                else "is on a commit no tag names"
                if found.problem is None
                else "is not a git checkout"
            )
            diagnostics.info(
                f"Remote '{remote.name}': its checkout at '{checkout}' {state}, not a version tag, so requires "
                f"'{remote.requires}' is not checked.",
                source=source,
                location=location,
                code="remote_requires_unchecked",
            )
    return diagnostics


def _check_remote_integrations(index: DocumentIndex, solution: SolutionModel | None, root: Path | None) -> Diagnostics:
    """Every manifest remote's `integration` names a real document that declares `sources`.

    The manifest is never indexed, so the generic reference check cannot see this field. Without
    this a typo silently fell back to ambient git credentials: the read path ignored the field, and
    GitOps and audit pushes resolve it leniently (a missing document means "no credentials").
    """
    diagnostics = Diagnostics()
    if solution is None:
        return diagnostics
    source = str(manifest_path(root)) if root is not None else None
    names = sorted(index.names_of(PlatformKind.INTEGRATION))
    for position, remote in enumerate(solution.spec.remotes or []):
        if remote.integration is None:
            continue
        location = f"spec.remotes.{position}.integration"
        entry = index.get(PlatformKind.INTEGRATION, remote.integration)
        if entry is None:
            close = get_close_matches(remote.integration, names, n=1, cutoff=0.6)
            hint = f" (did you mean '{close[0]}'?)" if close else ""
            diagnostics.error(
                f"Remote '{remote.name}': integration '{remote.integration}' is not declared{hint}.",
                source=source,
                location=location,
                code="remote_integration_unknown",
                fixes=tuple(
                    Fix(
                        title=f"Replace with '{name}'",
                        action=FixAction.REPLACE,
                        location=location,
                        value=name,
                        expected=remote.integration,
                    )
                    for name in close
                ),
            )
            continue
        capabilities = cast(IntegrationModel, entry.model).spec.capabilities
        if Capability.SOURCES not in capabilities:
            declared = ", ".join(sorted(capabilities)) or "none"
            diagnostics.error(
                f"Remote '{remote.name}': integration '{remote.integration}' does not declare the 'sources' "
                f"capability (declares: {declared}), so it cannot authenticate access to this remote.",
                source=source,
                location=location,
                code="remote_integration_not_sources",
            )
        # Only warnings for a git remote: GitOps and audit pushes also use its integration and ignore `enabled`.
        # Nothing else uses a chart registry's integration, so there a problem is a definite deploy failure.
        chart_registry = remote.type in (RemoteType.HELM, RemoteType.OCI)
        for suffix, description in _fetch_integration_problems(cast(IntegrationModel, entry.model), remote.type):
            if chart_registry:
                diagnostics.error(
                    f"Remote '{remote.name}': integration '{remote.integration}' {description}, so a deploy "
                    "cannot authenticate to this registry with it.",
                    source=source,
                    location=location,
                    code=f"remote_integration_{suffix}",
                )
                continue
            diagnostics.warning(
                f"Remote '{remote.name}': integration '{remote.integration}' {description}, so a build "
                "will not use it to clone this remote.",
                source=source,
                location=location,
                code=f"remote_integration_{suffix}",
            )
    return diagnostics


def _check_gitops_template_secrets(index: DocumentIndex, root: Path | None) -> Diagnostics:
    """A GitOps step's `output.template` may not read `secrets` (`gitops_template_reads_secrets`): the rendered
    file is committed and pushed to a repository, where every reader of it, and its history, would hold the value
    (docs/design/argocd-on-aks.md, Phase 3). `outputs` already leaves sensitive step outputs out.

    Skipped without `root`, or when the template file is missing or does not parse: `build run` reports those.
    """
    diagnostics = Diagnostics()
    if root is None:
        return diagnostics
    for entry in index.all_of(PlatformKind.WORKSPACE):
        for position, provisioner in enumerate(cast(WorkspaceModel, entry.model).spec.provisioners):
            if provisioner.gitops is None or provisioner.output is None or not provisioner.output.template:
                continue
            template = root / provisioner.output.template
            if not template.is_file():
                continue
            source = template.read_text(encoding="utf-8")
            if not template_reads(source, "secrets"):
                continue
            keys = template_secret_keys(source)
            read = f"secrets {sorted(keys)}" if keys else "'secrets'"
            diagnostics.error(
                f"GitOps provisioner '{provisioner.name}': output.template '{provisioner.output.template}' reads "
                f"{read}, but the file it renders is pushed to remote '{provisioner.gitops.remote}', where the "
                "value would stay in the repository's history.",
                source=str(entry.source),
                document=str(entry.ref),
                location=f"spec.provisioners.{position}.output.template",
                code="gitops_template_reads_secrets",
                hint="Keep the secret out of the file: let the workload read it from the cluster, for example an "
                "ExternalSecret or a Secret a Terraform or script step creates, and put only its name in the file.",
            )
    return diagnostics


def _check_path_remote_pushes(index: DocumentIndex, solution: SolutionModel | None) -> Diagnostics:
    """Pushes and path remotes.

    - An audit sink or a GitOps step may write to a path remote: strata writes in the pipeline's checkout
      (docs/design/remote-commit-provenance.md, "Writing to a path remote"). `action: commit | none` needs one
      (`audit_sink_action_needs_path_remote`, `gitops_action_needs_path_remote`): with a `reference`, strata's own
      clone is read by nothing else, so anything short of a push is lost.
    - A GitOps step names its `branch` on a path remote (`gitops_branch_required`) and only there
      (`gitops_branch_needs_path_remote`): a `reference` remote pushes to its reference.
    - Writing where the build reads from the same remote warns (`audit_sink_overlaps_source`,
      `gitops_output_overlaps_source`).

    Caught here so the mistake is a `validate` finding rather than a failed or lost push mid-deploy.
    """
    diagnostics = Diagnostics()
    remotes = {remote.name: remote for remote in (solution.spec.remotes or [])} if solution else {}
    path_remotes = {name for name, remote in remotes.items() if remote.path}
    sources = _remote_source_paths(index)

    for entry in index.all_of(PlatformKind.WORKSPACE):
        for position, provisioner in enumerate(cast(WorkspaceModel, entry.model).spec.provisioners):
            gitops = provisioner.gitops
            if gitops is None or gitops.remote not in remotes:
                continue
            diagnostics.extend(
                _check_gitops_push(
                    provisioner.name,
                    gitops,
                    remotes[gitops.remote],
                    sources.get(gitops.remote, []),
                    source=str(entry.source),
                    document=str(entry.ref),
                    location=f"spec.provisioners.{position}.gitops",
                )
            )

    for entry in index.all_of(PlatformKind.CONFIGURATION):
        audit = cast(ConfigurationModel, entry.model).spec.audit
        for position, sink in enumerate((audit.sinks or []) if audit else []):
            if sink.git is None or sink.git.remote not in remotes:
                continue
            location = f"spec.audit.sinks.{position}.git"
            if sink.git.action != "push" and sink.git.remote not in path_remotes:
                diagnostics.error(
                    f"Audit sink '{sink.name}' has action '{sink.git.action}', but remote '{sink.git.remote}' has a "
                    "'reference': strata writes into its own clone, which nothing else reads, so only a push keeps "
                    "the audit files.",
                    source=str(entry.source),
                    document=str(entry.ref),
                    location=f"{location}.action",
                    code="audit_sink_action_needs_path_remote",
                    hint="Use 'action: push', or give the remote a 'path' to the checkout your pipeline makes and "
                    "commits from.",
                )
            for user, source_path in sources.get(sink.git.remote, []):
                if _paths_overlap(sink.git.path, source_path):
                    diagnostics.warning(
                        f"Audit sink '{sink.name}' writes under '{sink.git.path}' of remote '{sink.git.remote}', "
                        f"where {user} takes '{source_path}' from: the audit files would become part of the next "
                        "build.",
                        source=str(entry.source),
                        document=str(entry.ref),
                        location=f"{location}.path",
                        code="audit_sink_overlaps_source",
                        hint="Give the sink a 'path' outside every 'source_path' taken from that remote.",
                    )
    return diagnostics


def _check_gitops_push(
    name: str,
    gitops: ProvisionerGitOpsModel,
    remote: SolutionRemoteModel,
    sources: list[tuple[str, str]],
    *,
    source: str,
    document: str | None = None,
    location: str,
) -> Diagnostics:
    """`_check_path_remote_pushes()` for one GitOps step (docs/design/remote-commit-provenance.md, "Writing to a path
    remote")."""
    diagnostics = Diagnostics()
    if remote.path is not None:
        if gitops.action == "push" and gitops.branch is None:
            diagnostics.error(
                f"GitOps provisioner '{name}' pushes to remote '{remote.name}', which has a 'path' and so no "
                "'reference': name the branch to push to.",
                source=source,
                document=document,
                location=f"{location}.branch",
                code="gitops_branch_required",
                hint="Add 'branch' (for example 'main') under 'gitops', or set 'action: commit' or 'none' to leave "
                "the push to a later pipeline step.",
            )
    else:
        if gitops.branch is not None:
            diagnostics.error(
                f"GitOps provisioner '{name}' names branch '{gitops.branch}', but remote '{remote.name}' pushes to "
                f"its reference '{remote.reference}'.",
                source=source,
                document=document,
                location=f"{location}.branch",
                code="gitops_branch_needs_path_remote",
                hint="Remove 'branch', or change the remote's 'reference'. 'branch' is for a remote with a 'path'.",
            )
        if gitops.action != "push":
            diagnostics.error(
                f"GitOps provisioner '{name}' has action '{gitops.action}', but remote '{remote.name}' has a "
                "'reference': strata writes into its own clone, which nothing else reads, so only a push keeps "
                "the file.",
                source=source,
                document=document,
                location=f"{location}.action",
                code="gitops_action_needs_path_remote",
                hint="Use 'action: push', or give the remote a 'path' to the checkout your pipeline makes and "
                "commits from.",
            )
    other = sorted(
        {f"${{{kind}:{key}}}" for kind, key in extract_value_tokens(gitops.output_file) if kind != "deployment"}
    )
    if other:
        diagnostics.error(
            f"GitOps provisioner '{name}' writes to '{gitops.output_file}', but 'output_file' takes only "
            f"${{deployment:KEY}} tokens, resolved when 'build run' prepares the step: {other} would be written as "
            "they are.",
            source=source,
            document=document,
            location=f"{location}.output_file",
            code="gitops_output_file_token_unsupported",
            hint="Use ${deployment:name}, ${deployment:tenant}, ${deployment:file} or "
            "${deployment:layers.SEGMENT} to give each deployment its own file.",
        )
    if not extract_value_tokens(gitops.output_file):
        # With tokens the path is only known per deployment: `_check_gitops_output_files()` compares it there.
        diagnostics.extend(
            _gitops_overlaps(
                name, gitops.output_file, remote.name, sources, source=source, document=document, location=location
            )
        )
    return diagnostics


def _gitops_overlaps(
    name: str,
    output_file: str,
    remote: str,
    sources: list[tuple[str, str]],
    *,
    source: str,
    document: str | None = None,
    location: str,
    deployment: str | None = None,
) -> Diagnostics:
    """`gitops_output_overlaps_source`: GitOps provisioner `name` writes `output_file` where a build reads."""
    diagnostics = Diagnostics()
    resolved_for = f" for deployment '{deployment}'" if deployment else ""
    for user, source_path in sources:
        if _paths_overlap(output_file, source_path):
            diagnostics.warning(
                f"GitOps provisioner '{name}' writes '{output_file}'{resolved_for} of remote '{remote}', where "
                f"{user} takes '{source_path}' from: the file would become part of the next build.",
                source=source,
                document=document,
                location=f"{location}.output_file",
                code="gitops_output_overlaps_source",
                hint="Write 'output_file' outside every 'source_path' taken from that remote.",
            )
    return diagnostics


def _check_gitops_output_files(
    index: DocumentIndex,
    resolved: Mapping[str, DeploymentModel],
    root: Path | None,
    solution: SolutionModel | None,
) -> Diagnostics:
    """Each deployment's GitOps file, with `output_file`'s `${deployment:KEY}` tokens resolved as `build run`
    resolves them (docs/design/argocd-on-aks.md, D4):

    - two deployments, or two steps, that write the same file of the same remote are an error
      (`gitops_output_file_shared`): each push replaces the other's file, and a destroy of one removes it. A
      literal `output_file` in a workspace two deployments use, or `${deployment:file}` for two deployments
      whose files share a name, does that;
    - a resolved path inside a `source_path` the build reads from that remote warns
      (`gitops_output_overlaps_source`; a literal path is compared once, in `_check_gitops_push()`).

    A token that does not resolve is reported by the token check, and a resolved path that is not relative by
    `build run`; both are skipped here. A `partial: true` base writes nothing.
    """
    diagnostics = Diagnostics()
    remotes = {remote.name for remote in (solution.spec.remotes or [])} if solution else set()
    sources = _remote_source_paths(index)
    workspaces = {entry.ref.name: entry for entry in index.all_of(PlatformKind.WORKSPACE)}
    writers: dict[tuple[str, str], list[tuple[str, str, str, str]]] = {}
    for name, deployment in sorted(resolved.items()):
        if deployment.spec.partial or deployment.spec.workspace not in workspaces:
            continue
        workspace_entry = workspaces[deployment.spec.workspace]
        provisioners = cast(WorkspaceModel, workspace_entry.model).spec.provisioners
        tokens: dict[str, str] | None = None
        for position, provisioner in enumerate(provisioners):
            gitops = provisioner.gitops
            if gitops is None or gitops.remote not in remotes:
                continue
            if tokens is None:
                tokens = deployment_tokens(index, deployment, root, solution)
            try:
                path = resolve_value_tokens(gitops.output_file, tokens)
            except ValueError:
                continue
            location = f"spec.provisioners.{position}.gitops"
            source = str(workspace_entry.source)
            writers.setdefault((gitops.remote, path), []).append((name, provisioner.name, source, location))
            if extract_value_tokens(gitops.output_file):
                diagnostics.extend(
                    _gitops_overlaps(
                        provisioner.name,
                        path,
                        gitops.remote,
                        sources.get(gitops.remote, []),
                        source=source,
                        location=location,
                        deployment=name,
                    )
                )
    for (remote, path), found in sorted(writers.items()):
        if len(found) < 2:
            continue
        who = ", ".join(f"'{deployment}' (step '{step}')" for deployment, step, _, _ in found)
        _, _, source, location = found[0]
        diagnostics.error(
            f"{who} all write '{path}' of remote '{remote}': each push replaces the others' file, and a destroy "
            "of one removes it.",
            source=source,
            location=f"{location}.output_file",
            code="gitops_output_file_shared",
            hint="Give each deployment its own file with ${deployment:name}, ${deployment:layers.SEGMENT} or "
            "${deployment:file} (the file's name only: two deployments' files may share it).",
        )
    return diagnostics


def _remote_source_paths(index: DocumentIndex) -> dict[str, list[tuple[str, str]]]:
    """`{remote: [(who, source_path)]}` for every provisioner, module and asset that takes files from a remote."""
    found: dict[str, list[tuple[str, str]]] = {}

    def add(remote: str | None, source_path: str | None, user: str) -> None:
        if remote is not None and source_path is not None:
            found.setdefault(remote, []).append((user, source_path))

    for entry in index.all_of(PlatformKind.WORKSPACE):
        for provisioner in cast(WorkspaceModel, entry.model).spec.provisioners:
            if provisioner.source is not None:
                add(provisioner.source.remote, provisioner.source.source_path, f"provisioner '{provisioner.name}'")
    for entry in index.all_of(PlatformKind.MODULE):
        module = cast(ModuleModel, entry.model)
        add(module.spec.source.remote, module.spec.source.source_path, f"module '{module.meta.name}'")
    for entry in index.all_of(PlatformKind.ASSET):
        asset = cast(AssetModel, entry.model)
        add(asset.spec.remote, asset.spec.source_path, f"asset '{asset.meta.name}'")
    return found


def _paths_overlap(first: str, second: str) -> bool:
    """Whether one repository path is inside the other. A pattern counts from its fixed folders (`a/*.yaml` is `a`)."""

    def fixed(path: str) -> list[str]:
        parts: list[str] = []
        for part in path.replace("\\", "/").split("/"):
            if any(char in part for char in "*?[{"):
                break
            if part not in ("", "."):
                parts.append(part)
        return parts

    a, b = fixed(first), fixed(second)
    shorter = min(len(a), len(b))
    return a[:shorter] == b[:shorter]


def _check_asset_locations(index: DocumentIndex) -> Diagnostics:
    """`location.integration` must declare the `sources` capability, and is pointless with `fetch: external`.

    Existence is already reported by the generic reference check, so an unknown name produces no
    finding here. Only an asset location is warned about for `fetch: external`: a manifest remote
    may also be pushed to by GitOps or audit, which does use its integration.
    """
    diagnostics = Diagnostics()
    for entry in index.all_of(PlatformKind.ASSET):
        location = cast(AssetModel, entry.model).spec.location
        if location is None or location.integration is None:
            continue
        integration = index.get(PlatformKind.INTEGRATION, location.integration)
        if integration is not None:
            capabilities = cast(IntegrationModel, integration.model).spec.capabilities
            if Capability.SOURCES not in capabilities:
                declared = ", ".join(sorted(capabilities)) or "none"
                diagnostics.error(
                    f"Integration '{location.integration}' does not declare the 'sources' capability "
                    f"(declares: {declared}), so it cannot authenticate cloning this asset's repository.",
                    source=str(entry.source),
                    document=str(entry.ref),
                    location="spec.location.integration",
                    code="asset_integration_not_sources",
                )
            if location.fetch is RemoteFetch.STRATA:
                for suffix, description in _fetch_integration_problems(cast(IntegrationModel, integration.model)):
                    diagnostics.error(
                        f"Integration '{location.integration}' {description}, so this asset's repository "
                        "cannot be cloned with it.",
                        source=str(entry.source),
                        document=str(entry.ref),
                        location="spec.location.integration",
                        code=f"asset_integration_{suffix}",
                    )
        if location.fetch is RemoteFetch.EXTERNAL:
            diagnostics.warning(
                "'integration' is ignored with fetch: external: CI checks the repository out, so strata "
                "clones nothing and needs no credentials.",
                source=str(entry.source),
                document=str(entry.ref),
                location="spec.location.integration",
                code="remote_integration_ignored",
            )
    return diagnostics


# ---------------------------------------------------------------------------
# ${value:kind.name.path} cross-document references (docs/design/
# cross-document-value-references.md's Phase 5).
# ---------------------------------------------------------------------------


def _check_value_references(index: DocumentIndex) -> Diagnostics:
    """Every `${value:kind.name.path}` token anywhere in the solution
    resolves to a real, literal, scalar field.

    Solution-wide, like `_check_remotes()` above — not deployment-scoped
    like most other checks in this module, since a `${value:...}` token
    names its own target directly via `(kind, name)` document identity
    (ADR-0015), not through an Environment a deployment happens to reach.

    Deliberately just discards `resolve_document_value_references()`'s
    resolved values and returns only its `Diagnostics` — `strata validate`
    has no use for the actual resolved strings, only whether every
    reference in the solution *would* resolve. Reusing that function
    directly (rather than a second, parallel implementation) is the whole
    point of this check: `strata validate` and real deploy-time resolution
    (`value_controller.py`'s `resolve_values()`, Phase 4) share one
    implementation, so they can never silently disagree about whether a
    given token is valid.
    """
    _values, diagnostics = resolve_document_value_references(index)
    return diagnostics


# ---------------------------------------------------------------------------
# Configuration.spec.paths -> every document's real file location
# (docs/design/path-conventions.md, docs/work/gap_fit_v1.md gap #7)
# ---------------------------------------------------------------------------


def _check_paths(index: DocumentIndex, root: Path | None, solution: SolutionModel | None = None) -> Diagnostics:
    """Every document's real, on-disk location matches whichever declared
    `PathConventionModel` covers it (structural shape only — the generic
    `validate:` sub-block v1 also had is deliberately not ported, see the
    design doc's "What's already solved differently").

    A document's path is taken relative to the root it was discovered in:
    the solution root, or the `spec.discovery.remotes` checkout it came from
    (`_discovered_relative_path()`), as `discovery.exclude` already is. So a
    convention written as `deploy/hubs/{hub}/...` judges a leaf whether the
    pipeline checked its repository out beside the solution or inside it.

    Skips entirely without a single `Configuration` document declaring
    `spec.paths`, or without `root` (needed to compute each document's path
    relative to the solution) — same "nothing declared, nothing to check"
    rule every other Configuration-backed check here already uses.
    """
    diagnostics = Diagnostics()
    if root is None:
        return diagnostics
    configuration = _single_configuration(index)
    if configuration is None or not configuration.spec.paths:
        return diagnostics

    roots = _discovery_roots(root, solution)
    for entry in index.all():
        relative = _discovered_relative_path(entry.source, roots)
        if relative is None:
            continue
        in_scope_conventions = [c for c in configuration.spec.paths if in_scope(relative, c.scope)]
        if not in_scope_conventions:
            continue
        convention = _matching_convention(relative, in_scope_conventions) or _fallback_convention(
            entry, in_scope_conventions
        )
        diagnostics.extend(
            _check_document_against_path_convention(entry, relative, convention),
            source=str(entry.source),
            document=str(entry.ref),
        )
    return diagnostics


def document_layers(
    index: DocumentIndex,
    root: Path,
    solution: SolutionModel | None,
    resolved: Mapping[str, DeploymentModel] | None = None,
) -> dict[tuple[str, str], tuple[str, dict[str, str]]]:
    """`(kind, name)` -> `(convention, {segment: value})`: the convention under the one `Configuration`'s
    `spec.paths` each document follows, and the values its directory gives that convention's segments, in pattern
    order.

    The convention is the one the path checks hold the document to, by their rules: its path taken as
    `_check_paths()` takes it; for a deployment, the convention its `layers.follows` names when its directory
    matches that convention's pattern, read from the resolved deployment (`resolved`, so a `follows` inherited
    through `extends` counts) as `_check_deployment_layers()` reads it; else the first declared in-scope
    convention whose directory and filename patterns match (`_matching_convention()`).
    A document outside every convention, or matching none, is left out; so is every document without a single
    configuration. Derived for display (`strata graph nodes`, docs/design/graph-command.md, Nodes); no check reads
    it.
    """
    configuration = _single_configuration(index)
    if configuration is None or not configuration.spec.paths:
        return {}
    roots = _discovery_roots(root, solution)
    found: dict[tuple[str, str], tuple[str, dict[str, str]]] = {}
    for entry in index.all():
        layers = _entry_layers(entry, configuration.spec.paths, roots, resolved or {})
        if layers is not None:
            found[(entry.ref.kind.value, entry.ref.name)] = layers
    return found


def _entry_layers(
    entry: IndexEntry,
    conventions: list[PathConventionModel],
    roots: list[Path],
    resolved: Mapping[str, DeploymentModel],
) -> tuple[str, dict[str, str]] | None:
    """One document's `(convention, {segment: value})` by `document_layers()`'s rule, or `None`."""
    relative = _discovered_relative_path(entry.source, roots)
    if relative is None:
        return None
    candidates = [c for c in conventions if in_scope(relative, c.scope)]
    convention = _followed_convention(entry, relative, candidates, resolved)
    if convention is None:
        convention = _matching_convention(relative, candidates)
    match = match_directory(relative, convention.pattern) if convention is not None else None
    if convention is None or match is None:
        return None
    return convention.name, {segment: value for segment, value in match.groupdict().items() if value}


def deployment_tokens(
    index: DocumentIndex, deployment: DeploymentModel, root: Path | None, solution: SolutionModel | None
) -> dict[str, str]:
    """The `${deployment:KEY}` entries of the flat token map for `deployment` (resolved): its name, tenant and
    contexts, the name of its file (`file`), and the segments of the path convention it follows
    (`layers.SEGMENT`, by `document_layers()`'s rule). `strata validate`, `build run` and `deploy run` all build
    their entries here (docs/design/deployment-tokens.md), so a token one accepts the others resolve.

    `file` and `layers` need the deployment's own file: none without an index entry for it, and no layers
    without `root` or a single `Configuration` with `spec.paths`.
    """
    name = deployment.meta.name
    entry = next((e for e in index.all_of(PlatformKind.DEPLOYMENT) if e.ref.name == name), None)
    file = entry.source.name if entry is not None else None
    layers: dict[str, str] | None = None
    configuration = _single_configuration(index)
    if entry is not None and root is not None and configuration is not None and configuration.spec.paths:
        found = _entry_layers(entry, configuration.spec.paths, _discovery_roots(root, solution), {name: deployment})
        layers = found[1] if found is not None else None
    return deployment_token_values(
        name,
        deployment.spec.tenant,
        kube_context=deployment.spec.kube_context,
        docker_context=deployment.spec.docker_context,
        file=file,
        layers=layers,
    )


def _followed_convention(
    entry: IndexEntry,
    relative: str,
    candidates: list[PathConventionModel],
    resolved: Mapping[str, DeploymentModel],
) -> PathConventionModel | None:
    """The in-scope convention a deployment's `layers.follows` names, when its directory matches that convention's
    pattern: what `_check_deployment_layers()` checks its segments against (the filename is not part of it).
    `None` for any other document, a deployment that follows none, or one whose file the convention does not
    match (that check reports it)."""
    if entry.ref.kind is not PlatformKind.DEPLOYMENT:
        return None
    deployment = deployment_of(entry, resolved)
    model = deployment if deployment is not None else entry.model
    follows = getattr(getattr(getattr(model, "spec", None), "layers", None), "follows", None)
    for candidate in candidates:
        if candidate.name == follows and match_directory(relative, candidate.pattern) is not None:
            return candidate
    return None


def path_convention_levels(index: DocumentIndex) -> list[dict[str, Any]]:
    """Each `spec.paths` convention once, `{"name", "segments": [{"name", "description"}]}`, its segments the
    directory pattern's captures in order, each with the description its `segments` entry gives (`None` without
    one): the level names and tooltips of a grouping by layers. `[]` without a single configuration."""
    configuration = _single_configuration(index)
    if configuration is None:
        return []
    levels = []
    for convention in configuration.spec.paths or []:
        described = {segment.name: segment.description for segment in convention.segments or []}
        levels.append(
            {
                "name": convention.name,
                "segments": [
                    {"name": token, "description": described.get(token)} for token in segment_tokens(convention.pattern)
                ],
            }
        )
    return levels


def _discovery_roots(root: Path, solution: SolutionModel | None) -> list[Path]:
    """The folders documents are discovered in, each resolved: every `spec.discovery.remotes` checkout, then the
    solution root.

    Checkouts come first because one may sit inside the solution root (`repos/<name>`), and its documents belong to
    it, as the walk in `SolutionController.load()` already decides. Listed checkouts never overlap each other
    (`document_remote_overlaps`), so the order among them does not matter.
    """
    remotes = {remote.name: remote for remote in ((solution.spec.remotes or []) if solution else [])}
    listed = (solution.spec.discovery.remotes or []) if solution and solution.spec.discovery else []
    checkouts = [
        path_remote_location(root, remote.path)
        for name in listed
        if (remote := remotes.get(name)) is not None and remote.path is not None
    ]
    return [*checkouts, root.resolve()]


def _discovered_relative_path(source: Path, roots: list[Path]) -> str | None:
    """`source` relative to the first of `roots` that holds it, POSIX style; `None` when none does."""
    located = source.resolve()
    for candidate in roots:
        if located.is_relative_to(candidate):
            return located.relative_to(candidate).as_posix()
    return None


def _fallback_convention(entry: IndexEntry, candidates: list[PathConventionModel]) -> PathConventionModel:
    """The convention to report a mismatch against when none of `candidates` matches: the one the document declares
    in `layers.follows`, when it is among them, else the first.

    So a deployment that follows a `deny` convention is held to that convention's pattern and enforcement, not to
    whichever `warn` convention happens to be declared first in the same scope.
    """
    layers = getattr(getattr(entry.model, "spec", None), "layers", None)
    follows = getattr(layers, "follows", None)
    return next((c for c in candidates if c.name == follows), candidates[0])


def _matching_convention(relative: str, candidates: list[PathConventionModel]) -> PathConventionModel | None:
    """The first of `candidates` whose directory (and filename, when set) pattern matches `relative`.

    Scope alone does not pick a winner: several conventions can
    legitimately share the same scope prefix to describe different depths of
    the same hierarchy (e.g. a `deploy/hubs/**` scope with one convention per
    depth — spoke-wide, customer-wide, ring-wide, instance-wide — each a
    real, intentional file location, not a mismatch). So every in-scope
    convention's own directory/filename pattern is tried, in declaration
    order. When none matches, `_check_paths()` falls back to the first
    in-scope convention so `_check_document_against_path_convention()` still
    has a concrete convention to report the mismatch against.
    """
    for candidate in candidates:
        directory_match = match_directory(relative, candidate.pattern)
        filename_match = match_filename(relative, candidate.filename_pattern) if candidate.filename_pattern else None
        if directory_match is not None and (not candidate.filename_pattern or filename_match is not None):
            return candidate
    return None


def _check_document_against_path_convention(
    entry: IndexEntry, relative: str, convention: PathConventionModel
) -> Diagnostics:
    """The per-document half of `_check_paths()` — one document, one already
    in-scope convention. Split out so each of the three findings this can
    produce (structural mismatch, tenant code mismatch, segment pattern
    mismatch) stays a single, readable branch.

    `pattern` (directory) and `filename_pattern` (filename, optional) are
    two independent matches against different substrings of `relative` —
    both must match (a set `filename_pattern` that doesn't is the same
    `path_convention_mismatch` as a directory mismatch); captures from
    both merge into one dict for the `resolves` checks below.
    """
    diagnostics = Diagnostics()
    severity = diagnostics.error if convention.enforcement == "deny" else diagnostics.warning
    directory_match = match_directory(relative, convention.pattern)
    filename_match = match_filename(relative, convention.filename_pattern) if convention.filename_pattern else None
    if directory_match is None or (convention.filename_pattern and filename_match is None):
        severity(
            f"'{relative}' does not match path convention '{convention.name}' (pattern "
            f"'{convention.pattern}'"
            + (f", filename_pattern '{convention.filename_pattern}'" if convention.filename_pattern else "")
            + ").",
            code="path_convention_mismatch",
        )
        return diagnostics

    captures = {**directory_match.groupdict(), **(filename_match.groupdict() if filename_match else {})}
    if convention.resolves == "tenant" and entry.ref.kind is PlatformKind.TENANT and len(captures) == 1:
        tenant = cast(TenantModel, entry.model)
        (code_value,) = captures.values()
        if tenant.meta.name != code_value:
            severity(
                f"Tenant filed at '{relative}' has meta.name '{tenant.meta.name}', but path convention "
                f"'{convention.name}' expects '{code_value}'.",
                code="path_convention_tenant_mismatch",
            )
    elif convention.resolves == "layers":
        for segment in convention.segments or []:
            captured_value = captures.get(segment.name)
            if captured_value is not None and not matches_segment_pattern(segment.pattern, captured_value):
                severity(
                    f"'{relative}': segment '{segment.name}' value '{captured_value}' does not match path "
                    f"convention '{convention.name}''s declared pattern '{segment.pattern}'.",
                    code="path_convention_segment_mismatch",
                )
    return diagnostics


# ---------------------------------------------------------------------------
# DnsZoneModel.name -> same domain declared by more than one document
# (docs/config/dns.md's cross-tenant zone-collision validation)
# ---------------------------------------------------------------------------


def _check_dns_records(index: DocumentIndex) -> Diagnostics:
    """Warn when the same DNS zone domain is declared in two or more documents.

    `DnsZoneModel.validate_unique_records()` (Phase 1) already rejects
    duplicate/conflicting records *within* one document's zones — this is
    the one case that needs the whole-solution index: the same domain
    (`DnsZoneModel.name`) declared again by a second `Dns` document (e.g.
    two different tenants' zone files both claiming `example.com`), which
    Phase 1 can't see on its own.
    """
    diagnostics = Diagnostics()
    zone_sources: dict[str, list[str]] = {}
    zone_names: dict[str, str] = {}
    for entry in index.all_of(PlatformKind.DNS):
        dns = cast(DnsModel, entry.model)
        for zone in dns.spec.zones:
            key = dns_domain_key(zone.name)
            zone_names.setdefault(key, zone.name)
            zone_sources.setdefault(key, []).append(str(entry.source))

    for key, sources in zone_sources.items():
        zone_name = zone_names[key]
        if len(sources) > 1:
            diagnostics.warning(
                f"DNS zone '{zone_name}' is declared in {len(sources)} documents: "
                f"{', '.join(sorted(sources))} — provisioning both will likely conflict or silently "
                "overwrite records depending on provider/apply order.",
                source=sources[0],
                location="spec.zones",
                code="dns_zone_declared_twice",
                related=tuple(sources[1:]),
            )
    return diagnostics


# ---------------------------------------------------------------------------
# Helm module references -> the release name and Kubernetes namespace Helm
# receives (docs/design/helm-chart-deployment.md)
# ---------------------------------------------------------------------------


def _helm_references(
    index: DocumentIndex, namespace_entries: list[IndexEntry]
) -> list[tuple[IndexEntry, ModuleReferenceModel, IndexEntry]]:
    """`(namespace entry, reference, module entry)` for every enabled reference to a `type: helm` module."""
    found = []
    for namespace_entry in namespace_entries:
        namespace = cast(NamespaceModel, namespace_entry.model)
        for reference in namespace.spec.modules or []:
            module_entry = index.get(PlatformKind.MODULE, reference.module)
            if not reference.enabled or module_entry is None:
                continue
            if cast(ModuleModel, module_entry.model).spec.type == "helm":
                found.append((namespace_entry, reference, module_entry))
    return found


def _token_note(value: str) -> str:
    return " Value tokens are not resolved in this field." if "${" in value else ""


def _check_helm_artifact_delivery(index: DocumentIndex) -> Diagnostics:
    """A Helm module service that names an `artifact` delivers it to the chart (docs/archive/artifact-gap-analysis.md,
    design 2).

    The Helm integration writes no image into a chart's values (`helm.py`'s `_render_values()`): a service's
    `artifact` resolves into its `image`, which `deploy images`, the SBOM and `image_tag_policy` read, but the chart
    decides which image runs. The artifact reaches the chart only through an `${artifact:NAME.FIELD}` token in the
    module's `spec.configuration` or a service's `configuration`, the parts of the values written in the chart's
    own keys (`artifact_tokens.helm_delivered_artifacts()`, the rule `effective_images()` shares, design 11). A
    token in a service's `environment` becomes an environment variable, so it does not count.
    A warning, once per module document: the artifact is still useful as a declaration, and a module may set the
    image some other way strata cannot see.
    """
    diagnostics = Diagnostics()
    for entry in index.all_of(PlatformKind.MODULE):
        module = cast(ModuleModel, entry.model)
        if module.spec.type != "helm":
            continue
        delivered = helm_delivered_artifacts(module)
        for position, service in enumerate(module.spec.services or []):
            if service.artifact is None or str(service.artifact) in delivered:
                continue
            artifact = str(service.artifact)
            diagnostics.warning(
                f"Module '{module.meta.name}' (type helm): service '{service.name}' names artifact '{artifact}', but "
                "strata writes no image into a chart's values, so the chart decides which image runs; deploy images, "
                "the SBOM and image_tag_policy judge the declared one. Deliver it in the chart's own keys, for "
                f'example configuration: {{image: {{repository: "${{artifact:{artifact}.image_name}}", '
                f'tag: "${{artifact:{artifact}.image_tag}}"}}}}.',
                source=str(entry.source),
                document=str(entry.ref),
                location=f"spec.services[{position}].artifact",
                code="artifact_not_delivered",
            )
    return diagnostics


def _check_helm_release_names(index: DocumentIndex) -> Diagnostics:
    """Every Helm module reference deploys under a release name Helm accepts, into a namespace Kubernetes accepts.

    Checks the names `meta.yaml` will carry (`release_identity()`), defaults included: the defaults are strata
    names, which allow `_` and up to 64 characters. Helm would reject the release at `helm upgrade`, and the API
    server the namespace, so both are errors here. A name set in a module's own field is reported once on that
    module; a default once on the namespace (one reference name, or the namespace name for all its references).
    """
    diagnostics = Diagnostics()
    reported_fields: set[tuple[str, str]] = set()
    namespace_defaults: dict[str, tuple[IndexEntry, list[str], list[str]]] = {}

    for namespace_entry, reference, module_entry in _helm_references(index, index.all_of(PlatformKind.NAMESPACE)):
        namespace_name = namespace_entry.ref.name
        module_name = module_entry.ref.name
        identity = release_identity(namespace_name, reference.name, cast(ModuleModel, module_entry.model))

        release_problem = release_name_problem(identity.release)
        if release_problem is not None and identity.release_from_field:
            if (module_name, "release_name") not in reported_fields:
                reported_fields.add((module_name, "release_name"))
                diagnostics.error(
                    f"Module '{module_name}' (type helm): spec.release_name '{identity.release}' is not a valid "
                    f"Helm release name: {release_problem}.{_token_note(identity.release)}",
                    source=str(module_entry.source),
                    document=str(module_entry.ref),
                    location="spec.release_name",
                    code="helm_release_name_invalid",
                )
        elif release_problem is not None:
            diagnostics.error(
                f"Namespace '{namespace_name}', module reference '{reference.name}' (module '{module_name}', type "
                f"helm): release name '{identity.release}' is not a valid Helm release name: {release_problem}. "
                f"It is the reference name; rename the reference or set spec.release_name on module "
                f"'{module_name}'.",
                source=str(namespace_entry.source),
                document=str(namespace_entry.ref),
                location="spec.modules",
                code="helm_release_name_invalid",
            )

        namespace_problem = kubernetes_namespace_problem(identity.kubernetes_namespace)
        if namespace_problem is not None and identity.namespace_from_field:
            if (module_name, "kubernetes_namespace") not in reported_fields:
                reported_fields.add((module_name, "kubernetes_namespace"))
                diagnostics.error(
                    f"Module '{module_name}' (type helm): spec.kubernetes_namespace "
                    f"'{identity.kubernetes_namespace}' is not a valid Kubernetes namespace: {namespace_problem}."
                    f"{_token_note(identity.kubernetes_namespace)}",
                    source=str(module_entry.source),
                    document=str(module_entry.ref),
                    location="spec.kubernetes_namespace",
                    code="helm_kubernetes_namespace_invalid",
                )
        elif namespace_problem is not None:
            _, references, modules = namespace_defaults.setdefault(namespace_name, (namespace_entry, [], []))
            references.append(reference.name)
            if module_name not in modules:
                modules.append(module_name)

    for namespace_name, (namespace_entry, references, modules) in namespace_defaults.items():
        diagnostics.error(
            f"Namespace '{namespace_name}': it is the Kubernetes namespace of its Helm module references "
            f"{_quoted(references)}, and '{namespace_name}' is not a valid Kubernetes namespace: "
            f"{kubernetes_namespace_problem(namespace_name)}. Rename the namespace, or set "
            f"spec.kubernetes_namespace on module {_quoted(modules)}.",
            source=str(namespace_entry.source),
            document=str(namespace_entry.ref),
            location="meta.name",
            code="helm_kubernetes_namespace_invalid",
        )
    return diagnostics


def _check_workspace_helm_releases(index: DocumentIndex, workspace: WorkspaceModel) -> Diagnostics:
    """No two Helm module references in `workspace` install the same release into the same Kubernetes namespace.

    The second deploy would upgrade the first one's release with another chart. The workspace is the scope because
    it is what one deployment deploys; two deployments of it reuse the names by design. A pair with an invalid name
    is skipped, since `_check_helm_release_names()` already reports it.
    """
    diagnostics = Diagnostics()
    namespace_entries = [
        entry for name in workspace.spec.namespaces or [] if (entry := index.get(PlatformKind.NAMESPACE, name))
    ]
    installers: dict[tuple[str, str], list[str]] = {}
    for namespace_entry, reference, module_entry in _helm_references(index, namespace_entries):
        identity = release_identity(namespace_entry.ref.name, reference.name, cast(ModuleModel, module_entry.model))
        if release_name_problem(identity.release) or kubernetes_namespace_problem(identity.kubernetes_namespace):
            continue
        installers.setdefault((identity.kubernetes_namespace, identity.release), []).append(
            f"namespace '{namespace_entry.ref.name}', reference '{reference.name}' (module '{module_entry.ref.name}')"
        )

    for (kubernetes_namespace, release), names in installers.items():
        if len(names) > 1:
            diagnostics.error(
                f"Workspace '{workspace.meta.name}': release '{release}' in Kubernetes namespace "
                f"'{kubernetes_namespace}' is installed by {' and '.join(names)}. Each deploy would upgrade the "
                "same release with another chart. Set spec.release_name or spec.kubernetes_namespace on all but "
                "one of the modules.",
                location="spec.namespaces",
                code="helm_release_conflict",
            )
    return diagnostics


def _quoted(names: list[str]) -> str:
    return ", ".join(f"'{name}'" for name in names)
