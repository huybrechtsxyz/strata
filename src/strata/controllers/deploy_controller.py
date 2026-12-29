#!/usr/bin/env python3
"""`strata deploy run` — executes plan/apply (Terraform)/upgrade (Compose/
Helm) against a workspace's provisioners, using fully-resolved values
(secrets, integration-backed variables/features included) — unlike
`build run`'s deliberately-partial build-time resolution
(docs/design/deploy-command.md, ADR-0022 D4: "build run renders; it does
not execute... deploy run runs plan/apply").

Reuses `build_controller.py`'s `ordered_by_depends_on()`/`find_provisioner()`
unchanged (same execution graph, same lookup) and `value_controller.py`'s
`resolve_deployment()`/`reachable_environments()`/`resolve_values()`
(the last one, unlike `build_value_references()`, already resolves every
store kind including secrets/integration-backed ones — ADR-0021 Phase 4).

`init()`/`validate()` are Terraform-specific extras, not part of the
`InfraIntegration` ABC (confirmed directly: `init()`'s own docstring says
so) — called via `getattr(..., None)` so the loop stays tool-agnostic
(ADR-0022's own "zero tool-specific branching" principle) without forcing
Compose/Helm to implement methods they have no use for.
"""

import contextlib
import json
import os
import re
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal, cast

import jinja2
import yaml

from strata.controllers.artifact_tokens import artifact_token_values
from strata.controllers.build_controller import (
    EFFECTIVE_VERSION_FILE,
    build_resolved_workspace_graph,
    ordered_by_depends_on,
)
from strata.controllers.deploy_stage_log import StageLog
from strata.controllers.deployment_output_store import (
    DeploymentOutputStore,
    OutputRecordNotFoundError,
    OutputRecordStaleError,
)
from strata.controllers.deployment_report_store import DeploymentReportStore, SecretUse
from strata.controllers.image_tag_policy import check_image_tag_policy
from strata.controllers.integration_readiness import IntegrationReadiness, assess_integration, integration_preflight
from strata.controllers.integration_resolution import (
    find_provisioner,
    resolve_integration,
    resolve_output_store_integration,
)
from strata.controllers.pinnable_targets import pinnable_targets
from strata.controllers.plan_review import PlannedStep, discard_review, file_sha256
from strata.controllers.policy_results import append_policy_result, image_tag_policy_result
from strata.controllers.security_gate_controller import evaluate_security_gates
from strata.controllers.semantic_checks import deployment_tokens
from strata.controllers.solution_context import SolutionContext
from strata.controllers.solution_controller import DocumentIndex
from strata.controllers.source_record import check_build_record
from strata.controllers.source_sync import SourceSyncError, resolved_asset_info
from strata.controllers.step_secrets import container_secret_keys, secret_uses, step_secret_keys
from strata.controllers.step_selection import select_steps
from strata.controllers.value_controller import (
    build_value_references,
    reachable_environments,
    resolve_deployment_workspace,
    resolve_tenant,
    resolve_values,
    secret_records,
)
from strata.controllers.var_files import check_var_files, var_file_paths
from strata.controllers.verification import (
    Action,
    VerifyReport,
    check_records,
    has_checks,
    output_steps,
    run_verify_block,
    verify_diagnostics,
    would_verify,
)
from strata.controllers.version_composition import deployment_version
from strata.controllers.workload_controller import apply_version_pins, resolve_namespace_modules
from strata.integrations.ansible import PAYLOAD_FILE as ANSIBLE_PAYLOAD_FILE
from strata.integrations.ansible import AnsibleIntegration
from strata.integrations.capabilities import InfraIntegration
from strata.integrations.compose import ComposeIntegration
from strata.integrations.errors import CheckPhaseUnsupportedError, IntegrationError, RegistryAuthError
from strata.integrations.gitops import BaseGitOpsIntegration
from strata.integrations.helm import (
    CHART_NOT_PINNED,
    HelmIntegration,
    RegistryCredentials,
    chart_cache_source,
    credentials_from_authentication,
)
from strata.integrations.helm_cache import DIGEST_CHANGED, ChartPin, ChartPullError, cached_pin
from strata.integrations.resolved_context import ResolvedModule, ResolvedWorkspaceGraph, ValueResolution
from strata.integrations.terraform import TerraformIntegration
from strata.integrations.terraform_projection import (
    build_strata_assets,
    build_strata_payload,
    rewrite_strata_payload,
)
from strata.models.auth_models import AuthenticationModel
from strata.models.common_models import PlatformKind
from strata.models.configuration_model import ConfigurationModel
from strata.models.deployment_model import (
    DeploymentModel,
    DeploymentSpecModel,
    DeploymentStageModel,
    DeploymentVerifyModel,
    VersionPins,
    version_name_list,
)
from strata.models.integration_model import Capability, IntegrationModel
from strata.models.namespace_model import NamespaceModel
from strata.models.provisioning_model import ProvisionerModel, ProvisioningStepModel
from strata.models.solution_model import RemoteType, SolutionRemoteModel
from strata.models.version_model import VersionModel, pin_key, pin_owner, version_names
from strata.models.workspace_model import (
    TopologySpecModel,
    WorkspaceResourceModel,
    claimed_names,
    effective_resources_and_namespaces,
)
from strata.services.environment_service import (
    merge_environment_models,
    merge_workspace_environment_deployment_properties,
)
from strata.services.workspace_service import effective_assets
from strata.utils.builtin_types import ProvisionerType
from strata.utils.dependency_order import upstream_of
from strata.utils.diagnostics import Diagnostics
from strata.utils.errors import SystemError, UsageError
from strata.utils.layout import helm_cache_dir
from strata.utils.secret_values import MIN_SECRET_LENGTH, SecretValues
from strata.utils.terraform_outputs import read_declared_outputs
from strata.utils.transport import CommandResult
from strata.utils.value_tokens import (
    deployment_template_values,
    extract_value_tokens,
    referenced_output_keys,
    resolve_value_tokens_in_mapping,
)

#: Minimum length a resolved secret value must have before `_redact()`
#: will replace it out of streamed subprocess output — a short secret
#: would otherwise turn redaction into a scattergun replace that corrupts
#: unrelated, innocuous output. Same accepted tradeoff tools like GitHub
#: Actions' own log masking make.
_MIN_REDACT_LENGTH = MIN_SECRET_LENGTH

#: How many trailing lines of a failed command's stdout and stderr go into its error message.
_FAILURE_TAIL_LINES = 10


def _tail(text: str, redact: Callable[[str], str]) -> str:
    """The last `_FAILURE_TAIL_LINES` lines of `text`, redacted, saying how many earlier ones were left out."""
    lines = redact(text).strip().splitlines()
    if len(lines) <= _FAILURE_TAIL_LINES:
        return "\n".join(lines)
    omitted = len(lines) - _FAILURE_TAIL_LINES
    return f"({omitted} earlier lines omitted)\n" + "\n".join(lines[-_FAILURE_TAIL_LINES:])


def _failure_detail(result: CommandResult, redact: Callable[[str], str]) -> str:
    """Why a command failed: how it ended, then the end of what it wrote.

    The exit code (or that it timed out and was killed) comes first, because a script that prints its error to
    stdout and exits non-zero would otherwise leave an error message with nothing in it. Output is redacted like
    streamed lines are.
    """
    head = "timed out and was killed" if result.timed_out else f"exit code {result.returncode}"
    err, out = _tail(result.stderr, redact), _tail(result.stdout, redact)
    if err and out:
        return f"{head}\nstderr:\n{err}\nstdout:\n{out}"
    body = err or out
    return f"{head}: {body}" if body else head


def _show_unstreamed(
    result: CommandResult, streamed: bool, show: Callable[[str], None], redact: Callable[[str], str]
) -> None:
    """Send a preview's stdout through `show` when the tool did not stream it, so it needs no `--follow`."""
    if streamed:
        return
    for line in redact(result.stdout).splitlines():
        if line.strip():
            show(line)


def _contains_output_token(node: object) -> bool:
    """True if `node` (a raw dns/networks/firewalls payload, or any nested
    piece of one) contains a well-formed `${output:...}` token anywhere.

    Used to flag a DNS/network/firewall document that needs an owning step
    (docs/work/gap_fit_v1.md gap #12) but has none — `${var:}`/`${secret:}` tokens
    don't need this check, they resolve identically for every step
    regardless of ownership.
    """
    if isinstance(node, str):
        return any(kind == "output" for kind, _ in extract_value_tokens(node))
    if isinstance(node, dict):
        return any(_contains_output_token(v) for v in node.values())
    if isinstance(node, list):
        return any(_contains_output_token(v) for v in node)
    return False


def tf_var_env(resolved: ValueResolution, prefix: str | None) -> dict[str, str]:
    """Map every resolved value to its `<prefix><key>` env-var form —
    haven's own confirmed convention for Terraform specifically: "the
    terraform deployer auto-injects each resolved secret as `TF_VAR_<key>`
    ... no manual `TF_VAR_*` wiring needed" (docs/design/deploy-command.md's
    "Real evidence").

    `prefix` is the resolved step's own `integration.ENV_VAR_PREFIX`, never
    a hardcoded literal here — this function has no opinion on which tool
    it's for, only whether that tool declares an env-var-prefix delivery
    mechanism at all (see `Integration.ENV_VAR_PREFIX`'s own docstring for
    why Helm/Compose can't just use a different, empty prefix). Returns
    `{}` when `prefix` is `None` — this whole mechanism has nothing to
    deliver for such a tool; a container-capable step's `deploy_namespace()`
    gets its own tokens/secrets through entirely separate kwargs instead.
    """
    if prefix is None:
        return {}
    return {f"{prefix}{key}": value for key, value in resolved.values.items()}


#: Written next to `<step>.tfplan` by every saved plan (docs/design/ai-output-review.md, P1): the plan as the tool's
#: own JSON, for the plan review. Holds every value in clear text, as the saved plan does: never published.
PLAN_DOCUMENT_SUFFIX = ".plan.json"


def _write_plan_document(
    integration: InfraIntegration,
    path: Path,
    step_name: str,
    env: Mapping[str, str] | None,
    *,
    timeout_kwargs: Mapping[str, int],
    on_step: Callable[[str], None],
    redact: Callable[[str], str],
    diagnostics: Diagnostics,
) -> PlannedStep:
    """Write `<step>.plan.json` from the plan just saved; a failure is a warning, never a failed deploy.

    The plan succeeded and is what `deploy apply` applies; the document is only input for the review. It is written
    to a temporary file and renamed, so a reader never sees half of one, and it is never streamed. Returns the step
    as the review sees it: its document, or why it has none.
    """
    try:
        document = integration.plan_document(path, f"{step_name}.tfplan", env=env, **timeout_kwargs)
    except IntegrationError as exc:
        problem = f"no plan document — {redact(str(exc))}"
        diagnostics.warning(f"Step '{step_name}': {problem}", location=step_name, code="plan_document_unavailable")
        return PlannedStep(step_name, integration.TYPE, problem=problem)
    if document is None:
        return PlannedStep(step_name, integration.TYPE)
    try:
        parsed = json.loads(document)
    except ValueError:
        parsed = None
    if not isinstance(parsed, dict) or "format_version" not in parsed:
        problem = "no plan document — the tool's output is not a JSON plan"
        diagnostics.warning(f"Step '{step_name}': {problem}", location=step_name, code="plan_document_unavailable")
        return PlannedStep(step_name, integration.TYPE, problem=problem)
    target = path / f"{step_name}{PLAN_DOCUMENT_SUFFIX}"
    temporary = target.with_name(f"{target.name}.tmp")
    try:
        temporary.write_text(document, encoding="utf-8")
        os.replace(temporary, target)
    except OSError as exc:
        with contextlib.suppress(OSError):
            temporary.unlink(missing_ok=True)
        problem = f"no plan document — it could not be written ({exc.strerror or type(exc).__name__})"
        diagnostics.warning(f"Step '{step_name}': {problem}", location=step_name, code="plan_document_unavailable")
        return PlannedStep(step_name, integration.TYPE, problem=problem)
    on_step(f"wrote plan document for step '{step_name}' ({target.name})")
    return PlannedStep(step_name, integration.TYPE, document=target)


def _plan_is_empty(integration: InfraIntegration, document: Path | None) -> bool:
    """Whether the plan document says the saved plan beside it changes nothing.

    Such a plan is not applied: applying it does nothing, and a remote backend refuses it (Terraform Cloud: "Saved
    plan has no changes"). No document, one that cannot be read, or a tool that cannot tell: the plan is applied.
    """
    if document is None:
        return False
    try:
        text = document.read_text(encoding="utf-8")
    except OSError:
        return False
    return integration.plan_has_changes(text) is False


def _timeout_kwargs(step: ProvisioningStepModel, stage: DeploymentStageModel | None, phase: str) -> dict[str, int]:
    """`{"timeout": N}` for this step's `phase` (`setup`/`check`/`plan`/
    `apply`/`destroy` — `DeploymentStageTimeoutsModel`'s own field names),
    or `{}` to let the integration method's own hardcoded default apply —
    never `{"timeout": None}`, which would mean "wait forever" instead of
    "use the default" (docs/design/cli-timeout.md).

    `STRATA_TIMEOUT_<STEP>_<PHASE>` (step name and phase upper-cased,
    non-alphanumerics replaced with `_`) always wins when set, for a
    one-off override with no document edit — `stage.timeouts.<phase>` is
    the fallback. `stage` is this step's `DeploymentStageModel` (matched by
    `stage.step == step.name`), not a field on the step/workspace side:
    timeouts are a deploy-time runtime knob, same as this model's sibling
    `verify`/`secrets`/`namespace` fields — a given Workspace recipe
    is reused by many Deployments/Environments, so a timeout bump for one
    slow environment must not force every other Deployment of that same
    Workspace to carry it too.
    """
    env_name = "STRATA_TIMEOUT_" + re.sub(r"[^A-Za-z0-9]", "_", f"{step.name}_{phase}").upper()
    override = os.environ.get(env_name)
    if override is not None:
        try:
            return {"timeout": int(override)}
        except ValueError:
            pass
    timeouts = stage.timeouts if stage is not None else None
    configured = getattr(timeouts, phase, None) if timeouts is not None else None
    return {"timeout": configured} if configured is not None else {}


def collect_step_outputs(
    integration: InfraIntegration,
    path: Path,
    env: Mapping[str, str],
    *,
    auth: AuthenticationModel | None = None,
    resolved_values: Mapping[str, str] | None = None,
    on_warning: Callable[[str], None] | None = None,
) -> tuple[dict[str, str], set[str]]:
    """Collect a just-deployed step's outputs (`terraform output -json`) for
    later, dependent steps to reference via `${output:step.key}` tokens
    (docs/design/deploy-command.md's "Cross-step output context").

    `output()` is a Terraform-specific extra, like `init`/`validate` —
    confirmed not part of the `InfraIntegration` ABC — so Compose/Helm
    integrations (no native "outputs" concept in either real reference repo)
    simply contribute nothing, via the same `getattr(..., None)` pattern
    already used for `init`/`validate`. Returns `({}, set())` (rather than
    raising) on any collection failure — a step already deployed
    successfully; losing its outputs should not fail the run, only leave
    later `${output:}` references for this step unresolved.

    `auth`/`resolved_values` (docs/design/gitops-integration.md
    Implementation Plan Phase 5) are **only** added to the `output()` call
    when at least one is given — never unconditionally. Found on review:
    `TerraformIntegration.output()` is the one real, currently-reachable
    `output()` implementation this function calls in production (Helm has
    none; Compose's is never reached here — `Capability.CONTAINER` steps
    `continue` earlier in the caller's loop) and it has no `**kwargs: Any`
    catch-all of its own — unconditionally passing these two kwargs for
    every step, not just GitOps ones, would raise `TypeError` on every real
    Terraform deploy, silently caught by this function's own `except
    TypeError` below and degrading `${output:...}` resolution to
    permanently empty. Callers pass both only for an actual GitOps step;
    `None`/`None` for every other tool keeps this call textually identical
    to before Phase 5.

    `on_warning`, when given, receives why a failed `output()` call lost the step's outputs (its stderr), so the
    caller can say so instead of leaving a later `${output:}` reference to fail with no explanation.

    Returns:
        `(values, sensitive_keys)` — `values` is every output's real value
        (never redacted; real Terraform returns it unredacted in `-json`
        output regardless of the output's own `sensitive` flag), keyed by
        output name; `sensitive_keys` is the subset of those names whose
        own `sensitive` flag was `true` — found as a real gap (2026-10-10):
        without this, an `${output:step.key}` reference to a Terraform
        output marked `sensitive = true` was never treated as secret-
        shaped at all, so its real value reached a plain on-disk file.
    """
    output = getattr(integration, "output", None)
    if output is None:
        return {}, set()
    extra: dict[str, Any] = {}
    if auth is not None or resolved_values is not None:
        extra["auth"] = auth
        extra["resolved_values"] = resolved_values
    try:
        result = output(path, json_format=True, env=env, **extra)
    except TypeError:
        # Some integrations expose an `output()` with an incompatible shape
        # (e.g. `ComposeIntegration.output()` is `docker stack services`,
        # v1's own `output` step for Compose — a status listing, not a
        # JSON key/value map, and requires a `namespace` kwarg this doesn't
        # pass). Only Terraform's `output(json_format=...)` shape is
        # understood here; anything else contributes nothing.
        return {}, set()
    if not result.is_successful:
        if on_warning is not None and result.stderr.strip():
            on_warning(result.stderr.strip())
        return {}, set()
    try:
        parsed = json.loads(result.stdout)
    except (json.JSONDecodeError, TypeError):
        return {}, set()
    if not isinstance(parsed, dict):
        return {}, set()
    values: dict[str, str] = {}
    sensitive_keys: set[str] = set()
    for key, entry in parsed.items():
        if isinstance(entry, dict) and "value" in entry:
            value = entry["value"]
            values[key] = value if isinstance(value, str) else json.dumps(value)
            if entry.get("sensitive") is True:
                sensitive_keys.add(key)
    return values, sensitive_keys


def _record_report(
    report_store: DeploymentReportStore,
    step_name: str,
    path: Path,
    values: dict[str, str],
    sensitive_keys: set[str],
    collected_at: datetime,
    diagnostics: Diagnostics,
    secrets: list[SecretUse],
    all_secrets: bool,
) -> None:
    """Write `step_name`'s report record: its sensitive output names, the descriptions its root module's
    `output` blocks declare (for the outputs it actually returned), and the secrets it used, by location
    (docs/design/deployment-documentation.md).

    A failed write is a warning, never a failed deploy: the step has deployed and its output record is written;
    only document metadata is missing, which the next deploy of the step fills in.
    """
    declared = read_declared_outputs(path)
    descriptions = {
        name: output.description for name, output in declared.items() if output.description and name in values
    }
    try:
        for warning in report_store.record(
            step_name,
            sensitive_keys=sensitive_keys,
            descriptions=descriptions,
            collected_at=collected_at,
            secrets=secrets,
            all_secrets=all_secrets,
        ):
            diagnostics.warning(warning, location=step_name, code="report_store_record")
    except (SystemError, IntegrationError) as exc:
        diagnostics.warning(
            f"Step '{step_name}': could not record its report data (sensitive output names, descriptions, secret "
            f"locations) — {exc}",
            location=step_name,
            code="report_store_record",
        )


def _target_context(spec: DeploymentSpecModel, integration: InfraIntegration) -> str | None:
    """The context the deployment pins `integration` to (`kube_context`, `docker_context`), or `None`."""
    field = integration.target_context_field
    return cast(str | None, getattr(spec, field)) if field else None


def _target_context_label(integration: InfraIntegration) -> str:
    """`kube context`, `docker context`: the deployment field, as the messages name it."""
    return (integration.target_context_field or "context").replace("_", " ")


def _upstream_step_names(step_name: str, steps: list[ProvisioningStepModel]) -> set[str]:
    """Every step `step_name` (transitively) `depends_on` — the set a step may
    reference via `${output:X.key}` (docs/design/deploy-command.md's
    "Cross-step output context": dependency-scoped, not v1's global pool).
    `strata validate` judges a verify check's `${output:}` by the same
    `upstream_of()`.
    """
    return upstream_of(step_name, {s.name: s.depends_on or [] for s in steps})


def _template_graph(graph: ResolvedWorkspaceGraph, version: VersionModel | None) -> ResolvedWorkspaceGraph:
    """`graph` as an output.template reads it: `modules` with `version`'s `charts` and `images` pins applied, and
    `version` set. A GitOps file names the chart version Argo CD installs, so it must be the pinned one, or a
    promotion would change the version document and not the file (docs/design/argocd-on-aks.md, D2 and D8).

    The same overlay the build gives a Helm module (`apply_version_pins()`), with `version` the deploy's own
    (`--pin` included); not logged, since the build logs the pins it applies.
    """
    if version is None:
        return graph
    modules = {name: apply_version_pins(module, version, log=False) for name, module in graph.modules.items()}
    return replace(graph, modules=modules, version=version)


def _template_outputs(visible_outputs: Mapping[str, str], sensitive: Collection[str]) -> dict[str, dict[str, str]]:
    """An output.template's `outputs`: `visible_outputs` (`{"step.key": value}`) as `{step: {key: value}}`, without
    the sensitive ones, which a rendered file would carry into a repository (docs/design/argocd-on-aks.md, D6)."""
    found: dict[str, dict[str, str]] = {}
    for name, value in visible_outputs.items():
        if name in sensitive:
            continue
        step, _, key = name.partition(".")
        found.setdefault(step, {})[key] = value
    return found


def _merge_durable_outputs(
    output_store: DeploymentOutputStore | None,
    upstream: set[str],
    step_outputs: dict[str, dict[str, str]],
    visible_outputs: dict[str, str],
    *,
    step_name: str,
    diagnostics: Diagnostics,
) -> bool:
    """Fill in `visible_outputs` for any `upstream` step not already
    produced by this same invocation (`step_outputs`), reading from the
    durable `output_store` as a fallback (docs/archive/
    cross-run-step-output-delivery.md's Implementation Plan step 4) —
    the actual cross-*run* half of `${output:...}` resolution; the
    in-memory half above is unchanged, same-run only.

    Deliberately asymmetric, not a single pass/fail: a durable record
    that was simply never written is forgiving (`OutputRecordNotFoundError`,
    silently skipped) — this step may not even reference that upstream
    step's outputs at all, and the existing per-token resolution still
    raises its own error later if it does. A durable record that DOES
    exist but is untrustworthy (stale, or the store itself is
    unreachable) is not forgiving — silently ignoring it risks exactly
    the "quiet wrong value" class of bug this feature exists to prevent,
    so those two cases fail loudly here, immediately, before this step's
    tool ever runs (the "all four stop the pipeline" decision already
    settled in that doc, for the two cases reachable at this stage —
    "sensitive" and "never recorded by any invocation" are the other two,
    both already handled elsewhere: sensitive outputs are excluded by
    `DeploymentOutputStore.record()` itself, and a reference to a key
    that was never produced anywhere still reaches the existing deep
    resolution error unchanged).

    Returns:
        `True` if no stop-the-pipeline condition was hit (the caller
        should continue); `False` once `diagnostics` already carries a
        pre-flight error for `step_name` (the caller must return
        immediately, matching every other pre-flight check in this
        function).
    """
    if output_store is None:
        return True
    for upstream_step in upstream - step_outputs.keys():
        try:
            durable_values = output_store.read(upstream_step)
        except OutputRecordNotFoundError:
            continue
        except (OutputRecordStaleError, IntegrationError, SystemError) as exc:
            diagnostics.error(
                f"Step '{step_name}': durable output for upstream step '{upstream_step}' is unusable — {exc}",
                location=step_name,
            )
            return False
        visible_outputs.update({f"{upstream_step}.{key}": value for key, value in durable_values.items()})
    return True


def _step_payload(
    payload: Mapping[str, Any], step_claimed: set[str], claimed_by_category: Mapping[str, set[str]]
) -> dict[str, Any]:
    """This step's own view of the workspace payload: dns/networks/firewalls documents filtered to what it
    claims plus whatever nobody claims (docs/work/gap_fit_v1.md gap #12); every other category broadcasts as is."""
    return {
        category: (
            {
                name: doc
                for name, doc in docs.items()
                if name in step_claimed or name not in claimed_by_category[category]
            }
            if category in claimed_by_category
            else docs
        )
        for category, docs in payload.items()
    }


def _script_output_values(provisioner: ProvisionerModel, step_names: set[str]) -> set[str]:
    """The `<step>.<key>` entries of `script.values`: a listed key is an output when its first segment names a step."""
    listed = provisioner.script.values if provisioner.script is not None else None
    return {key for key in listed or [] if "." in key and key.partition(".")[0] in step_names}


def _ansible_referenced_outputs(provisioner: ProvisionerModel, resources: Collection[str]) -> set[str]:
    """The outputs an Ansible step needs: those its targeted `resources`' hosts, its SSH settings and its `vars` name
    (ADR-0070). A host the step does not target is never resolved, so its outputs are not needed."""
    ansible = provisioner.ansible
    if ansible is None:
        return set()
    return referenced_output_keys(ansible.declared_values(resources))


def _ansible_targets(
    step: ProvisioningStepModel,
    resources_by_name: dict[str, WorkspaceResourceModel],
    topologies_by_name: dict[str, TopologySpecModel],
) -> dict[str, list[str]]:
    """The resources an Ansible step targets, each with every topology that holds it: the inventory's hosts and
    groups (ADR-0070)."""
    resources, _ = effective_resources_and_namespaces(step, resources_by_name, topologies_by_name)
    return {
        name: sorted(
            topology.name
            for topology in topologies_by_name.values()
            if any(component.resource == name for component in topology.components)
        )
        for name in sorted(resources)
    }


def _script_referenced_outputs(provisioner: ProvisionerModel, step_names: set[str], dry_run: bool) -> set[str]:
    """The outputs a script step needs to run its next phase: the arguments of that phase, and its listed values."""
    script = provisioner.script
    if script is None:
        return set()
    arguments = script.plan_args if dry_run and script.plan_args is not None else script.args
    return referenced_output_keys(arguments) | _script_output_values(provisioner, step_names)


def _destroy_preflight(
    resolved_steps: list[tuple[ProvisioningStepModel, ProvisionerModel, InfraIntegration]],
    *,
    all_steps: list[ProvisioningStepModel],
    upstream_by_step: Mapping[str, set[str]],
    payload: Mapping[str, Any],
    claimed_by_category: Mapping[str, set[str]],
    resources_by_name: dict[str, WorkspaceResourceModel],
    topologies_by_name: dict[str, TopologySpecModel],
    output_store: DeploymentOutputStore | None,
    dry_run: bool,
    smoke_test: bool,
    diagnostics: Diagnostics,
) -> dict[str, dict[str, str]]:
    """Everything a destroy can refuse or warn about, found before the first step is touched, so a run stops
    clean instead of midway with its dependents already gone (docs/design/deploy-destroy.md, D2, D5 and D6).

    A smoke test makes no contact, so it does not read the output store: it still reports every problem that can
    be found offline (an unsupported step, a reference nothing could serve).

    Returns the recorded outputs it read, keyed by producing step, for the steps' tokens.
    """
    selected = {step.name for step, _, _ in resolved_steps}

    for step, _, integration in resolved_steps:
        if not integration.supports_destroy:
            message = (
                f"Step '{step.name}': {integration.name} cannot destroy what it created. Leave the step out with "
                "--stage or --scope; skipping it silently would strand what it created."
            )
            if dry_run:
                diagnostics.warning(message, location=step.name, code="destroy_unsupported")
            else:
                diagnostics.error(message, location=step.name, code="destroy_unsupported")

    for step, _, _ in resolved_steps:
        dependents = sorted(
            other.name
            for other in all_steps
            if step.name in upstream_by_step[other.name] and other.name not in selected
        )
        if dependents:
            diagnostics.warning(
                f"Step '{step.name}' is destroyed, but {', '.join(repr(name) for name in dependents)} depend on it "
                "and are not part of this run; if they are still deployed they are left without what they need.",
                location=step.name,
                code="destroy_leaves_dependents",
            )

    recorded: dict[str, dict[str, str]] = {}
    unusable: dict[str, str] = {}

    def _read(upstream_name: str) -> tuple[dict[str, str] | None, str]:
        if upstream_name in recorded:
            return recorded[upstream_name], ""
        if upstream_name not in unusable:
            if output_store is None:
                unusable[upstream_name] = "the workspace configures no output_store"
            else:
                try:
                    recorded[upstream_name] = output_store.read(upstream_name)
                    return recorded[upstream_name], ""
                except OutputRecordNotFoundError:
                    unusable[upstream_name] = "none is recorded"
                except OutputRecordStaleError as exc:
                    unusable[upstream_name] = f"{exc} (--output-max-age accepts an older record)"
                except (IntegrationError, SystemError) as exc:
                    unusable[upstream_name] = f"the output store could not be read - {exc}"
        return None, unusable[upstream_name]

    for step, provisioner, integration in resolved_steps:
        if Capability.CONTAINER in integration.CAPABILITIES or not integration.supports_destroy:
            continue
        backend_configuration = provisioner.backend.configuration if provisioner.backend is not None else {}
        step_payload = _step_payload(
            payload, claimed_names(step, resources_by_name, topologies_by_name), claimed_by_category
        )
        referenced = sorted(
            referenced_output_keys(backend_configuration)
            | referenced_output_keys(step_payload)
            | referenced_output_keys(provisioner.script.destroy_args if provisioner.script is not None else None)
            | _script_output_values(provisioner, {s.name for s in all_steps})
            | _ansible_referenced_outputs(provisioner, _ansible_targets(step, resources_by_name, topologies_by_name))
        )
        if not referenced:
            continue

        sources = sorted({key.partition(".")[0] for key in referenced})
        where = "the output store" if output_store is not None else "an output store, but the workspace configures none"
        if smoke_test and output_store is not None:
            where += " (not read in a smoke test)"
        diagnostics.warning(
            f"Step '{step.name}' references the outputs of {', '.join(repr(name) for name in sources)}; "
            f"a destroy reads them from {where}.",
            location=step.name,
            code="destroy_uses_outputs",
        )
        for key in referenced:
            upstream_name, _, output_key = key.partition(".")
            if upstream_name not in upstream_by_step[step.name]:
                reason = f"'{upstream_name}' is not an upstream step of '{step.name}'"
            elif smoke_test and output_store is not None:
                continue  # reading the record is contact
            else:
                values, reason = _read(upstream_name)
                if values is not None:
                    if output_key in values:
                        continue
                    reason = f"its record has no output '{output_key}' (a sensitive output is never recorded)"
            diagnostics.error(
                f"Step '{step.name}': '${{output:{key}}}' cannot be resolved for a destroy - {reason}. A destroy "
                "reads a step's outputs from the output store: configure `output_store` on the workspace and run "
                "'deploy run' once so they are recorded (a no-op apply still records them).",
                location=step.name,
                code="destroy_output_unavailable",
            )
    return recorded


def _destroy_step(
    integration: InfraIntegration,
    step: ProvisioningStepModel,
    path: Path,
    env: Mapping[str, str],
    *,
    auth: AuthenticationModel | None,
    resolved_values: Mapping[str, str] | None,
    stage: DeploymentStageModel | None,
    force: bool,
    dry_run: bool,
    line_callback: Callable[[str, str], None],
    on_step: Callable[[str], None],
    redact: Callable[[str], str],
    diagnostics: Diagnostics,
    var_files: Sequence[str] = (),
) -> bool:
    """Destroy one Terraform-style step, or preview it under `--dry-run`. `False` means the run must stop.

    `var_files` reach both the preview and the destroy: a root module with required variables can't be destroyed
    without them (docs/work/central-config-repositories.md, D4). Passed only when there are some, so no other
    tool's `plan_destroy()`/`destroy()` sees the argument.

    A preview never writes `<step>.tfplan` (that file is what `deploy apply` applies) and never destroys. A
    preview the integration does not stream (GitOps) is shown through `on_step`, so it needs no `--follow`.
    """
    integration_type = type(integration).__name__
    var_file_kwargs: dict[str, Any] = {"var_files": list(var_files)} if var_files else {}
    if dry_run:
        streamed = False

        def _watching(stream: str, text: str) -> None:
            nonlocal streamed
            streamed = True
            line_callback(stream, text)

        try:
            preview = integration.plan_destroy(
                path,
                env=env,
                auth=auth,
                resolved_values=resolved_values,
                line_callback=_watching,
                **var_file_kwargs,
                **_timeout_kwargs(step, stage, "plan"),
            )
        except IntegrationError as exc:
            diagnostics.warning(
                f"Step '{step.name}': no destroy preview available for '{integration_type}' - {exc}",
                location=step.name,
                code="destroy_preview_unavailable",
            )
            return True
        if not preview.is_successful:
            diagnostics.error(
                f"Step '{step.name}': destroy plan failed - {_failure_detail(preview, redact)}", location=step.name
            )
            return False
        _show_unstreamed(preview, streamed, on_step, redact)
        on_step(f"planned destroy of step '{step.name}' via {integration_type} (dry-run, nothing destroyed)")
        return True

    result = integration.destroy(
        path,
        auto_approve=force,
        env=env,
        auth=auth,
        resolved_values=resolved_values,
        line_callback=line_callback,
        **var_file_kwargs,
        **_timeout_kwargs(step, stage, "destroy"),
    )
    if not result.is_successful:
        diagnostics.error(f"Step '{step.name}': destroy failed - {_failure_detail(result, redact)}", location=step.name)
        return False
    on_step(f"destroyed step '{step.name}' via {integration_type}")
    return True


def _verify_step(
    stage: DeploymentStageModel | None,
    step: ProvisioningStepModel,
    *,
    deployment: str,
    tokens: Mapping[str, str],
    root: Path,
    redact: Callable[[str], str],
    on_step: Callable[[str], None],
    on_line: Callable[[str, str, str], None] | None,
    log: StageLog,
    diagnostics: Diagnostics,
    environment: Mapping[str, str] | None = None,
    action: Action = "apply",
) -> bool:
    """Run the stage's `verify` checks for `action` after its step was applied or destroyed
    (docs/design/post-deploy-verification.md, D6). `False` means the run must stop: a check ended in an error (D7). A
    stage with no enabled check for `action` is left alone."""
    block = stage.verify if stage is not None else None
    if block is None or not has_checks(block, action):
        return True
    log.phase("verify")
    results = run_verify_block(
        block,
        deployment=deployment,
        step=step.name,
        tokens=tokens,
        root=root,
        redact=redact,
        phase_timeout=_timeout_kwargs(step, stage, "verify").get("timeout"),
        on_step=on_step,
        line_callback=(lambda stream, text: on_line("verify", stream, text)) if on_line is not None else None,
        action=action,
        environment=environment,
    )
    log.record_checks(step.name, check_records(results))
    findings = verify_diagnostics(block, results, step=step.name, action=action)
    diagnostics.extend(findings)
    log.end_phase()
    return findings.ok


def _verify_deployment(
    deployment: DeploymentModel,
    *,
    partial: bool,
    preview: bool,
    tokens: Mapping[str, str],
    root: Path,
    redact: Callable[[str], str],
    on_step: Callable[[str], None],
    on_line: Callable[[str, str, str], None] | None,
    log: StageLog,
    diagnostics: Diagnostics,
    environment: Mapping[str, str] | None = None,
    action: Action = "apply",
) -> None:
    """Run the deployment's `spec.verify` checks for `action` after every step was applied or destroyed (D2, D6).
    Not when `--stage`/`--scope` left steps out (`partial`): an end-to-end check needs the whole deployment.
    `preview` (`--dry-run`/`--smoke-test`) only names the checks. A finding has no location: it fails the run, not
    a stage."""
    block = deployment.spec.verify
    if block is None or not has_checks(block, action):
        return
    if partial:
        later = (
            f" Run 'strata deploy verify {deployment.meta.name}' once every step is deployed."
            if action == "apply"
            else ""
        )
        diagnostics.info(
            f"The deployment's verify checks did not run: --stage/--scope selected only some steps.{later}",
            code="verify_deployment_skipped",
        )
        return
    if preview:
        for line in would_verify(block, None, action):
            on_step(line)
        return
    results = run_verify_block(
        block,
        deployment=deployment.meta.name,
        step=None,
        tokens=tokens,
        root=root,
        redact=redact,
        on_step=on_step,
        line_callback=(lambda stream, text: on_line("verify", stream, text)) if on_line is not None else None,
        action=action,
        environment=environment,
    )
    log.record_deployment_checks(check_records(results))
    diagnostics.extend(verify_diagnostics(block, results, step=None, action=action))


def verify_environment(spec: DeploymentSpecModel) -> dict[str, str]:
    """The variables every command check gets (docs/design/post-deploy-verification.md, D5): the contexts the
    deployment's steps deploy to, so `helm test`, `helm`, `docker` and `kubectl` in a check reach the same cluster or
    engine. `HELM_KUBECONTEXT` and `DOCKER_CONTEXT` are read by those tools; `kubectl` reads no variable for its
    context: a check writes `${deployment:kube_context}` in `run`, or a script reads `STRATA_KUBE_CONTEXT`.

    Each tool's variables are the ones its integration sets for the steps (`target_context_env()`), so a check
    cannot reach another cluster than its step did. Helm and Docker are asked even when no step uses them:
    a `helm test` check may test a chart a GitOps controller installed."""
    environment: dict[str, str] = {}
    for tool in _CHECK_TOOLS:
        field = tool.TARGET_CONTEXT_FIELD
        context = cast(str | None, getattr(spec, field)) if field else None
        if field and context:
            environment.update(tool.target_context_env(context))
            environment[f"STRATA_{field.upper()}"] = context
    return environment


#: The tools whose target context every command check gets (`verify_environment()`).
_CHECK_TOOLS: tuple[type[InfraIntegration], ...] = (HelmIntegration, ComposeIntegration)


def _verify_tokens(tokens: Mapping[str, str], step_outputs: Mapping[str, Mapping[str, str]]) -> dict[str, str]:
    """What a verify check's tokens resolve from: the step's own tokens, plus the outputs of every step applied so
    far in this run, its own included, so a check can address what the step just created (`${output:STEP.KEY}`)."""
    return {
        **tokens,
        **{f"{name}.{key}": value for name, outputs in step_outputs.items() for key, value in outputs.items()},
    }


def _report_would_verify(
    stage: DeploymentStageModel | None,
    step: ProvisioningStepModel,
    on_step: Callable[[str], None],
    action: Action = "apply",
) -> None:
    """`--dry-run`/`--smoke-test`: name the checks a real run would run after this step, run none."""
    block = stage.verify if stage is not None else None
    if block is not None and block.enabled:
        for line in would_verify(block, step.name, action):
            on_step(line)


def _targeted_namespaces(
    step: ProvisioningStepModel,
    resources_by_name: dict[str, WorkspaceResourceModel],
    topologies_by_name: dict[str, TopologySpecModel],
    graph: ResolvedWorkspaceGraph,
) -> list[NamespaceModel]:
    """The namespaces a container step deploys (direct plus topology-expanded), in a stable order."""
    _, namespaces_eff = effective_resources_and_namespaces(step, resources_by_name, topologies_by_name)
    # sorted(): namespaces_eff is a set (hash order, not declaration order) — deploy order
    # must stay deterministic across runs, not vary with PYTHONHASHSEED.
    return [graph.namespaces[name] for name in sorted(namespaces_eff) if name in graph.namespaces]


def _verify_registry_charts(
    integration: HelmIntegration,
    targets: list[tuple[str, ResolvedModule]],
    *,
    index: DocumentIndex,
    remotes: Mapping[str, SolutionRemoteModel],
    values: Mapping[str, str],
    cache_root: Path,
    step_name: str,
    smoke_test: bool,
    diagnostics: Diagnostics,
    on_step: Callable[[str], None],
) -> dict[Path, ChartPin]:
    """The archive of every registry chart in `targets`, verified against the pin `build run` recorded.

    docs/design/helm-chart-deployment.md (ADR-0054, condition 5): a chart the build did not pin is refused; a
    pinned one comes from the `.strata/helm/` cache, else is pulled again at exactly its version, and either way
    its digest must match. A local chart is refused when the build left any of its dependencies unpinned
    (docs/design/helm-chart-deployment.md); its pinned dependencies are already in the build's `charts/`. Every problem is an error on `diagnostics`; the caller stops before any step runs.
    `targets` pairs each module with its namespace name. Keyed by module build directory.
    """
    verified: dict[Path, ChartPin] = {}
    pending: list[tuple[str, ResolvedModule, dict[str, Any]]] = []
    for namespace_name, item in targets:
        meta_file = item.source_path / "meta.yaml"
        if not meta_file.exists():
            continue  # deploy_namespace() reports a build that is missing
        meta = yaml.safe_load(meta_file.read_text()) or {}
        label = f"Namespace '{namespace_name}', module '{item.reference.name}'"
        if meta.get("chartName") is None:
            # A local chart: its dependencies are in the build's charts/, unless the build could not fetch them.
            for name in meta.get("chartDependenciesUnpinned") or []:
                diagnostics.error(
                    f"{label}: dependency '{name}' was not pinned by the build, so the chart cannot be deployed. "
                    "Build again where the dependency can be pulled (helm installed, its registry credentials "
                    "readable, without --offline).",
                    location=item.reference.name,
                    code=CHART_NOT_PINNED,
                )
            continue
        chart, version, digest = str(meta["chartName"]), meta.get("chartVersion"), meta.get("chartDigest")
        wanted = f"chart '{chart}'" + (f" {version}" if version else "")
        if digest is None or version is None:
            diagnostics.error(
                f"{label}: {wanted} was not pinned by the build, so it cannot be deployed. Build again where the "
                "chart can be pulled (helm installed, its registry credentials readable, without --offline).",
                location=item.reference.name,
                code=CHART_NOT_PINNED,
            )
            continue
        if smoke_test:
            on_step(f"would verify {wanted} ({digest}) for {label}")
            continue
        pin = cached_pin(cache_root, chart_cache_source(meta), chart, str(version))
        if pin is None:
            pending.append((label, item, meta))
        elif pin.digest != digest:
            diagnostics.error(
                f"{label}: {wanted} in {pin.archive.parent} is {pin.digest}, but the build pinned {digest}",
                location=item.reference.name,
                code=DIGEST_CHANGED,
            )
        else:
            verified[item.source_path] = pin
            on_step(f"verified {wanted} from the cache for {label}")

    if not pending:
        return verified
    credentials = _chart_registry_credentials(
        index, remotes, [item for _, item, _ in pending], values, step_name=step_name, diagnostics=diagnostics
    )
    if not diagnostics.ok:
        return verified
    for label, item, meta in pending:
        remote = meta.get("chartRemote")
        try:
            pin = integration.pull_registry_chart(
                meta,
                remotes,
                version=str(meta["chartVersion"]),
                cache_root=cache_root,
                credentials=credentials.get(str(remote)) if remote is not None else None,
                expected_digest=str(meta["chartDigest"]),
                diagnostics=diagnostics,
                location=item.reference.name,
            )
        except RegistryAuthError as exc:
            diagnostics.error(f"{label}: {exc}", location=item.reference.name, code="helm_registry_auth_failed")
            continue
        except ChartPullError as exc:
            diagnostics.error(f"{label}: {exc}", location=item.reference.name, code=exc.code)
            continue
        verified[item.source_path] = pin
        on_step(f"pulled and verified chart '{meta['chartName']}' {meta['chartVersion']} for {label}")
    return verified


def _chart_registry_credentials(
    index: DocumentIndex,
    remotes: Mapping[str, SolutionRemoteModel],
    modules: Iterable[ResolvedModule],
    values: Mapping[str, str],
    *,
    step_name: str,
    diagnostics: Diagnostics,
) -> dict[str, RegistryCredentials]:
    """Credentials for the helm/oci remotes `modules` pull charts from, keyed by remote name (ADR-0042).

    Only a remote some module actually pulls a chart from, and only one that names an integration: a remote
    nothing deploys from never fails the run. The password is read from the deploy's already-resolved `values`, so it
    needs no store access of its own. Every problem is an error on `diagnostics` naming the remote and integration.
    """
    used = sorted(
        {
            item.module.spec.source.remote
            for item in modules
            if item.module.spec.source.chart_name is not None and item.module.spec.source.remote is not None
        }
    )
    credentials: dict[str, RegistryCredentials] = {}
    for name in used:
        remote = remotes.get(name)
        if remote is None or remote.integration is None or remote.type not in (RemoteType.HELM, RemoteType.OCI):
            continue
        owner = f"Step '{step_name}': remote '{name}' (integration '{remote.integration}')"
        entry = index.get(PlatformKind.INTEGRATION, remote.integration)
        if entry is None:
            diagnostics.error(
                f"{owner}: integration is not declared.", location=step_name, code="helm_registry_credentials_invalid"
            )
            continue
        spec = cast(IntegrationModel, entry.model).spec
        if not spec.enabled:
            diagnostics.error(
                f"{owner}: integration is disabled (spec.enabled: false).",
                location=step_name,
                code="helm_registry_credentials_invalid",
            )
            continue
        try:
            found = credentials_from_authentication(spec.authentication, values, owner=owner)
        except IntegrationError as exc:
            diagnostics.error(str(exc), location=step_name, code="helm_registry_credentials_invalid")
            continue
        if found is not None:
            credentials[name] = found
    return credentials


#: The pin categories a Helm module's build applies: the chart version, and its `${artifact:}` values.
_HELM_BUILD_CATEGORIES = ("charts", "artifacts")


def check_build_version(
    build_path: Path,
    version: VersionModel | None,
    *,
    pinned_by_flag: bool,
    targets: set[tuple[str, str]] | None = None,
) -> Diagnostics:
    """An error when the deploy's pins differ from the build's and the build holds Helm modules
    (`build_version_mismatch`, docs/design/helm-chart-deployment.md, "Version pins at deploy").

    A Helm module's chart version and its `${artifact:}` values are written into the build (`meta.yaml`,
    `strata-values.yaml`), and the deploy installs what is there: a different `--pin`, or a version document edited
    after the build, would reach the other steps but not the charts, while the run and its audit record name the
    deploy's version.

    A build with `version.yaml` (docs/design/version-composition.md V8) is judged by value: every `charts` and
    `artifacts` pin of the build against the deploy's, so an edit to a listed document between build and deploy is
    caught even when the list of documents is the same. An older build is judged by the documents' names, as before.
    Nothing to judge when the build records no version or has no Helm module.

    Args:
        build_path: The build being deployed.
        version: The deploy's version: the `--pin` documents when given, else the deployment's, composed.
        pinned_by_flag: Whether `version` came from `--pin`, for the message.
        targets: What the deployment uses (`pinnable_targets()`), the same set the build wrote `version.yaml` for;
            `None` compares every pin.
    """
    diagnostics = Diagnostics()
    try:
        resolved = yaml.safe_load((build_path / "resolved.yaml").read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return diagnostics
    if not isinstance(resolved, dict) or "version" not in resolved:
        return diagnostics
    helm_modules = sorted(path.parent.relative_to(build_path).as_posix() for path in build_path.glob("*/*/meta.yaml"))
    if not helm_modules:
        return diagnostics
    shown = ", ".join(helm_modules[:5]) + (f" and {len(helm_modules) - 5} more" if len(helm_modules) > 5 else "")
    names = version_names(version)
    deploy_side = (
        " ".join(f"--pin {name}" for name in names)
        if pinned_by_flag
        else (f"version {', '.join(repr(name) for name in names)}" if names else "no version")
    )
    rebuild = (
        "strata build run " + " ".join(f"--pin {name}" for name in names) if names else "strata build run without --pin"
    )

    built_pins = _built_pins(build_path)
    if built_pins is not None:
        # Only pins on a target the deployment uses: the build wrote no others to `version.yaml`, so a shared
        # document's pin for another product would otherwise read as "not pinned in the build".
        deployed: dict[str, tuple[str, str]] = {}
        if version is not None:
            deployed = {
                pin_key(category, target): (pin.version, pin_owner(version, category, target))
                for category, target, pin in version.spec.pins.iter_pins()
                if category in _HELM_BUILD_CATEGORIES and (targets is None or (category, target) in targets)
            }
        for key in sorted(set(built_pins) | set(deployed)):
            built_value = built_pins.get(key)
            deployed_value, owner = deployed.get(key, (None, None))
            if built_value == deployed_value:
                continue
            now = f"'{deployed_value}' now ({owner})" if deployed_value is not None else "not pinned now"
            then = f"'{built_value}' in the build" if built_value is not None else "not pinned in the build"
            diagnostics.error(
                f"{key} is {now} but {then}. A Helm module's pins are applied by the build, so its chart would still "
                f"install the build's versions ({shown}).",
                code="build_version_mismatch",
                hint=f"Rebuild ({rebuild}), or deploy what the build holds.",
            )
        return diagnostics

    built = version_name_list(resolved["version"])
    if built == names:
        return diagnostics
    build_side = f"version {', '.join(repr(name) for name in built)}" if built else "no version"
    diagnostics.error(
        f"This deploy uses {deploy_side}, but the build was made with {build_side}. A Helm module's pins are applied "
        f"by the build, so its chart would still install the build's versions ({shown}). Rebuild with the same "
        f"version ({rebuild}), or deploy with the build's.",
        code="build_version_mismatch",
    )
    return diagnostics


def _built_pins(build_path: Path) -> dict[str, str] | None:
    """The `charts` and `artifacts` pins of the build's `version.yaml` (`category/target -> value`), or `None` for a
    build without one (made before 2.8) or one that does not parse."""
    try:
        data = yaml.safe_load((build_path / EFFECTIVE_VERSION_FILE).read_text(encoding="utf-8"))
        built = VersionModel.model_validate(data)
    except (OSError, yaml.YAMLError, ValueError):
        return None
    return {
        pin_key(category, target): pin.version
        for category, target, pin in built.spec.pins.iter_pins()
        if category in _HELM_BUILD_CATEGORIES
    }


def _require_remote_commits(index: DocumentIndex) -> bool:
    """`spec.audit.require_remote_commits` of the solution's one configuration; `False` without exactly one."""
    configurations = index.all_of(PlatformKind.CONFIGURATION)
    if len(configurations) != 1:
        return False
    audit = cast(ConfigurationModel, configurations[0].model).spec.audit
    return audit is not None and audit.require_remote_commits


def deploy_run(
    context: SolutionContext,
    deployment_name: str,
    build_path: Path,
    *,
    force: bool = False,
    dry_run: bool = False,
    smoke_test: bool = False,
    stop_after: Literal["setup", "check"] | None = None,
    use_saved_plan: bool = False,
    stages: Sequence[str] = (),
    scopes: Sequence[str] = (),
    on_step: Callable[[str], None] | None = None,
    on_line: Callable[[str, str, str], None] | None = None,
    pin: VersionPins = None,
    output_max_age: int | None = None,
    destroy: bool = False,
    on_tool: Callable[[str, IntegrationReadiness], None] | None = None,
    stage_log: StageLog | None = None,
    verify: bool = True,
    on_plan: Callable[[PlannedStep], None] | None = None,
    secret_values_out: SecretValues | None = None,
) -> Diagnostics:
    """Execute `deployment_name`'s workspace provisioners against `build_path`
    (already rendered by a prior `build run` — this never re-renders it).

    Per filtered step: `init` (backend config, tokens resolved) ->
    `validate` -> `plan` (saved to `<step>.tfplan`) -> `deploy` (applies
    that saved plan file) — v1's real, confirmed `setup -> check -> plan
    -> apply` sequence (docs/design/deploy-command.md's "Orchestrator
    shape"). Applying a *saved* plan file needs no `-auto-approve` —
    Terraform never prompts for one regardless of any flag (confirmed
    directly in v1's own `TerraformDeployer.apply()`, which never reads
    `force` at all) — so `force` plays no role in the normal apply path.

    Args:
        context: An already-`require_valid()`-ed solution.
        deployment_name: `meta.name` of the deployment to deploy.
        build_path: Where `build run` already rendered artifacts — never
            re-rendered here.
        force: Currently inert (docs/design/deploy-command.md's
            Remaining Work item 7) — v1 uses it to bypass *advisory*
            approval gates (AI plan review, promotion-override guards),
            neither of which v2 has built yet. Kept in the signature so
            a future gate can consume it without changing the call shape.
        dry_run: Runs `init`/`validate`/`plan` for real (saved to
            `<step>.tfplan`, same as a normal run) and stops — `deploy()`
            is never called. Matches v1's own `setup -> check -> plan`
            dry-run sequence — **not** a zero-contact "would run" report;
            that's `smoke_test` now. A step whose tool doesn't
            meaningfully support a preview gets a warning instead of a
            hard failure (`InfraIntegration.plan_or_warn()`), and the
            run continues to the next step. A container-capable
            (Helm/Compose) step's `deploy_namespace()` gets the
            equivalent real-preview treatment (phase 3). Mutually
            exclusive with `smoke_test` (enforced by `deploy_command.py`,
            not here).
        smoke_test: Report which steps would run without calling
            `init`/`validate`/`plan`/`deploy` at all — zero tool contact,
            no auth needed. Mutually exclusive with `dry_run` (enforced by
            `deploy_command.py`, not here).
        stop_after: Stops every resolved step right after `init()`
            (`"setup"`) or right after `validate()` (`"check"`) succeeds —
            backs `deploy setup`/`deploy check`
            (docs/design/deploy-pipeline-stage-commands.md). `None`
            (default) does not stop early here; `dry_run`/`smoke_test`
            already cover the other two real stopping points ("plan" and
            zero-contact respectively) and are unaffected by this
            parameter. A container-capable (Helm/Compose) step has no
            init/validate phase to begin with and is reported as a
            graceful skip, never an error, for either value. Mutually
            exclusive with `dry_run`/`smoke_test` (enforced by
            `deploy_command.py`, not here).
        use_saved_plan: Skips `validate()`/`plan_or_warn()` entirely after
            `init()` and applies the `<step>.tfplan` already on disk at
            `build_path` — backs `deploy apply`
            (docs/design/deploy-pipeline-stage-commands.md). Hard-errors
            (a `Diagnostic`, not a crash) if that file does not exist —
            never silently falls back to computing a fresh plan, since
            the entire point is to apply *exactly* a previously reviewed
            plan. A container-capable (Helm/Compose) step has no
            saved-plan-file concept at all — `deploy_namespace()` just
            does a real (`dry_run=False`) deploy, with no guarantee it
            matches whatever an earlier `deploy plan` showed (an
            acknowledged tool limitation, not something this flag papers
            over). Mutually exclusive with `dry_run`/`smoke_test`/
            `stop_after` (enforced by `deploy_command.py`, not here,
            matching every other mutual-exclusivity rule above).
        stages: Restrict to the steps with one of these names.
        scopes: Restrict to steps whose `ProvisioningStepModel.scope` is
            one of these labels (docs/design/deploy-command.md's resolved
            `scope` placement — workspace-owned, not deployment-owned).
            Both through `select_steps()`
            (docs/design/deploy-steps-command.md): OR within one, AND across
            the two, empty keeps all.
        on_step: Called with a one-line progress message per step.
        on_line: Called as `(tool, stream, text)` for every subprocess
            output line as it arrives — `tool` is the resolved
            integration's own `TYPE`
            (`"terraform"`/`"helm"`/`"compose"`), `stream` is
            `"stdout"`/`"stderr"`, `text` the raw line. `None` (default)
            keeps today's buffered-until-exit behaviour. This function
            itself only enriches a lower-level `Callable[[str, str],
            None]` (what every `Integration.run()`/`InfraIntegration.
            plan()`/`.deploy()` call actually expects) with the current
            step's `tool` name before forwarding — the orchestrator is
            what knows which tool is running at any given point in the
            loop, not the caller.
        pin: `--pin` (docs/archive/version-lifecycle.md Phase 5) — overrides
            `deployment.spec.version` for this invocation only, zero
            persisted mutation. Covers the `artifacts` pin category here
            (the one category that resolves live, at deploy time, via
            `resolve_values()`'s `store: artifact` handling) —
            `images`/`charts`/`remotes` only ever take effect at build
            time, so `build run --pin` is where those three actually need
            it; passing the same pin to both commands keeps one deploy
            consistent with the build it is executing.
        output_max_age: `--output-max-age` (docs/work/cross-run-step-
            output-delivery.md) — trust window in seconds for durable
            cross-run step outputs, overriding `WorkspaceSpecModel.
            output_store_max_age` for this invocation only (same
            override precedence as `pin` over `spec.version`). `None`
            (default) falls back to the workspace's own setting, itself
            `None` by default (no staleness enforcement).
        destroy: Tear the filtered steps down instead of deploying them, last step first
            (docs/design/deploy-destroy.md): the image tag policy and the security gates are skipped, a
            Terraform-style step runs `init` then `destroy(auto_approve=force)` (or `plan_destroy()` under
            `dry_run`), a container-capable step calls `destroy_namespace()`, and after a fully successful
            real run the destroyed steps' recorded outputs are cleared. Needs `force` (destroy), `dry_run`
            (preview) or `smoke_test` (report what would be destroyed with no tool or output store contact), and
            cannot be combined with `stop_after` or `use_saved_plan`. A readiness problem marked `flags_only` is a
            warning here, and its step still runs.
        on_tool: Called as `(provisioner name, readiness)` for every step the preflight lets run, so the caller
            can record which tool, version and path deployed it (docs/design/helm-chart-deployment.md). Called before any
            step runs, also when a later step then fails.
        stage_log: Filled with what each selected step did (when it started, its phases, whether it got there), for
            the audit manifest's `stages` (docs/design/audit-trail.md, "Stages"). Read it with `stages()` after this
            returns.
        verify: Run each stage's `verify` checks right after its step is applied (docs/design/
            post-deploy-verification.md, D3); a check that ends in an error stops the run like a failed step. `False` is
            `--no-verify`. Under `destroy` the `when: [destroy]` checks run after each step's destroy, reading
            `${output:}` from the output store (D6); `dry_run`/`smoke_test` only name the checks.
        on_plan: Called once per step whose plan (or a container step's preview) succeeded, with the step as the
            plan review reads it: its `<step>.plan.json`, or why it has none (docs/design/ai-output-review.md, P2).
            Never called under `destroy`. Every run that plans removes the previous review from `build_path` first,
            whether or not it reviews (`plan_review.discard_review()`).
        secret_values_out: Filled with every secret value this run masks: the resolved secrets, the security gates'
            credentials and each sensitive step output, as they become known. The plan review masks its names with
            it and checks its payload against it (docs/design/ai-output-review.md, P3).

    Returns:
        Diagnostics accumulated while resolving values, preflight-
        checking, and executing every step — not raised, matching
        `build_run()`'s own "still useful to inspect a partial result"
        precedent.

    Raises:
        UsageError: `deployment_name` does not exist, its `workspace` is
            unset or does not resolve, `pin` does not name an indexed
            Version document, or a provisioning step names an
            integration/provisioner that cannot be resolved.
    """

    def _step(message: str) -> None:
        if on_step is not None:
            on_step(message)

    if destroy and (stop_after is not None or use_saved_plan):
        raise UsageError("destroy cannot be combined with stop_after or use_saved_plan.")
    if destroy and not (force or dry_run or smoke_test):
        raise UsageError(
            "destroy needs force=True to destroy, dry_run=True to preview or smoke_test=True to check; none was given."
        )

    # Helm runs with `cwd` set to a module directory, so a relative `--build-path` would resolve twice.
    build_path = build_path.absolute()
    index = context.controller.index

    deployment, workspace = resolve_deployment_workspace(context, deployment_name, version_pin=pin)

    # A review describes the plans beside it; plans made again (or a destroy) leave it describing nothing.
    if not (use_saved_plan or smoke_test or stop_after is not None):
        discard_review(build_path)

    # Cross-run step-output persistence (docs/work/cross-run-step-output-
    # delivery.md) — `None` when the workspace configures no
    # `output_store`/`output_store_integration` at all, matching today's
    # in-memory-only behavior exactly (no new required step for existing
    # consumers). Trust window: `--output-max-age` wins when given, else
    # the workspace's own `output_store_max_age`, else `None` (no
    # staleness enforcement — today's behavior, unchanged by default).
    output_store_backend = resolve_output_store_integration(index, workspace)
    effective_max_age = output_max_age if output_max_age is not None else workspace.spec.output_store_max_age
    output_store = (
        DeploymentOutputStore(
            output_store_backend,
            deployment_name,
            max_age=timedelta(seconds=effective_max_age) if effective_max_age is not None else None,
        )
        if output_store_backend
        else None
    )
    # The report record (docs/design/deployment-documentation.md): what `deploy output` and `deploy report` read,
    # in the same backend, under its own keys.
    report_store = DeploymentReportStore(output_store_backend, deployment_name) if output_store_backend else None

    diagnostics = Diagnostics()

    # A Helm module's pins were applied by the build; a deploy cannot change them. Offline, so it runs first.
    if not destroy:
        diagnostics.extend(
            check_build_version(
                build_path,
                deployment_version(context.controller.index, deployment),
                pinned_by_flag=pin is not None,
                targets=pinnable_targets(context.controller.index, deployment),
            )
        )
        if not diagnostics.ok:
            return diagnostics

    # spec.audit.require_remote_commits (docs/design/remote-commit-provenance.md,
    # "`spec.audit.require_remote_commits`"): the build only warns, so the
    # deploy fails here, offline and before anything changes, when the build's record has a gap.
    if not destroy and _require_remote_commits(index):
        diagnostics.extend(check_build_record(build_path))
        if not diagnostics.ok:
            return diagnostics

    # Image tag policy (docs/design/image-tag-policy.md): offline, so it runs first, ahead of any store access. The
    # tag in effect here can differ from the build's (`--pin` given only to `deploy run`), so the deploy result
    # replaces the build's entry for the same policy. It runs under `smoke_test` too (nothing is contacted), but
    # a smoke test records nothing. The images the build's rendered charts run are judged from its `sbom.json`
    # (docs/design/helm-image-delivery.md, "Where the policy is judged"): what this deploy installs.
    if workspace.spec.image_tag_policy is not None and not destroy:
        tag_diagnostics = check_image_tag_policy(
            context, deployment, workspace, pinned_by_flag=pin is not None, build_path=build_path
        )
        diagnostics.extend(tag_diagnostics)
        result = image_tag_policy_result(workspace, tag_diagnostics, "deploy")
        if result is not None and build_path.is_dir() and not smoke_test:
            append_policy_result(build_path, result)
        if not tag_diagnostics.ok:
            return diagnostics

    environments = reachable_environments(context, deployment)
    variables, secrets, features = merge_environment_models(environments)
    all_keys = sorted({**variables, **secrets, **features})
    resolved = resolve_values(context, deployment_name, all_keys, version_pin=pin)
    # What the report record keeps per secret (store, location, description, declaring file); never a value.
    secret_info = secret_records(context, environments, secrets) if report_store is not None else {}
    diagnostics.extend(resolved.diagnostics)
    if not resolved.diagnostics.ok:
        return diagnostics

    # Secret redaction for streamed output — `resolved.values` deliberately
    # drops which store a value came from (`ValueResolution`'s own
    # docstring), but `secrets` above still has every declared secret key
    # name, so the actual resolved secret *values* can be reconstructed
    # here, once, and redacted out of every streamed line before a caller
    # (console
    # `--follow`, a future NDJSON writer) ever sees it. This one set also
    # covers Helm/Compose's own per-module secrets for
    # free — `resolve_module_values()`/`resolve_compose_values()` derive
    # those from `${secret:KEY}` tokens resolved against this exact same
    # `resolved.values` dict, so no second mechanism is needed.
    # The caller's set when it passed one: the plan review masks with it after the run (docs/design/ai-output-review.md).
    secret_values = secret_values_out if secret_values_out is not None else SecretValues()
    secret_values.update(v for k, v in resolved.values.items() if k in secrets)
    _redact = secret_values.redact

    # Security gates (docs/design/security-gates.md D5): after values resolve, before any step.
    if not destroy and (workspace.spec.release_gate_policy is not None or workspace.spec.image_gate_policy is not None):
        if smoke_test:
            _step("would run security gates (release_gate_policy / image_gate_policy)")
        else:

            def _add_secret(value: str) -> None:
                secret_values.add(value)

            gates = evaluate_security_gates(
                context,
                deployment_name,
                workspace,
                build_path,
                resolved=resolved,
                version_pin=pin,
                on_step=_step,
                on_secret=_add_secret,
            )
            gate_diagnostics = gates.diagnostics
            diagnostics.extend(gate_diagnostics)
            if build_path.is_dir():
                for result in gates.policy_results(workspace):
                    append_policy_result(build_path, result)
            if not gate_diagnostics.ok:
                return diagnostics

    # For `provisioner.output.template` rendering only (phase 8) — same
    # assembly `build_run()` uses, so a template validated at build time
    # gets the identical context shape at deploy time. `variable_refs`/
    # `feature_refs`/`secret_refs`'s own `.value` stays build-time-safe-only
    # (`build_value_references()`'s deliberate restriction) but is never read
    # here — only `.key` membership matters; the real value always comes
    # from `resolved.values` (full resolution, secrets included).
    variable_refs, feature_refs, secret_refs = build_value_references(
        environments, context=context, deployment=deployment
    )
    properties = merge_workspace_environment_deployment_properties(workspace, environments, deployment, "properties")
    custom = merge_workspace_environment_deployment_properties(workspace, environments, deployment, "custom")
    tenant = resolve_tenant(context, deployment)
    graph = build_resolved_workspace_graph(
        index,
        workspace,
        variable_refs=variable_refs,
        feature_refs=feature_refs,
        secret_refs=secret_refs,
        properties=properties,
        custom=custom,
        tenant=tenant,
        deployment=deployment,
    )
    # What an output.template reads: the modules as this deploy's version pins them.
    template_graph = _template_graph(graph, deployment_version(index, deployment))

    # Raw (unresolved) snapshot, built once per run — workspace-wide, not
    # per-step data (ADR-0035, docs/design/unified-terraform-projection.md
    # Phase 7). Re-resolved per step below using that step's own `tokens`
    # (mirrors `backend.configuration`'s existing per-step pattern). A
    # `${output:...}` token needs an owning step to scope which step's
    # outputs apply — see the ownership/claiming logic right below
    # (docs/work/gap_fit_v1.md gap #12) — `${var:}`/`${secret:}` tokens
    # need no such owner and resolve identically for every step.
    #
    # One payload now, not two (`dns_networks_firewalls`/
    # `configuration_payloads`, the pre-ADR-0035 shape) — `payload["dns"]`/
    # `["networks"]`/`["firewalls"]` are the only three categories with a
    # per-name claiming concept (gap #12); every other key is broadcast,
    # identical for every step, exactly as before.
    payload = build_strata_payload(graph)

    # Same lookup `build_workload_modules()` uses at build time (docs/work/gap_fit_v1.md
    # gap #13) — `HelmIntegration.deploy_namespace()` needs it to resolve a
    # chart-based module's `chartRemote` name into a real registry URL.
    solution = context.controller.solution
    remotes: dict[str, SolutionRemoteModel] = (
        {remote.name: remote for remote in (solution.spec.remotes or [])} if solution is not None else {}
    )

    all_steps = workspace.spec.execution or []

    # Ownership (docs/work/gap_fit_v1.md gap #12): a document is "claimed" once any
    # step's effective dns/firewall/network set (`claimed_names()`,
    # docs/design/workspace-execution-model.md — direct fields plus
    # resource-derived claiming, topology-expanded) names it
    # (`workspace_model.py`'s `validate_execution()` accepts dns/network/
    # firewall names there since 2026-09-28, reusing
    # `validate_provisioning_steps()`'s existing shared-target ordering rule
    # for two steps that both claim one). An unclaimed document still
    # broadcasts to every step for `${var:}`/`${secret:}` (unchanged, Phase 2
    # behaviour) — only `${output:...}` needs an owner, since that's the
    # only per-step-varying data a dns/network/firewall document could ever
    # reference. Preserves ADR-0035's own resolved decision (b): still
    # only these three categories, not generalised to every category.
    resources_by_name = {r.name: r for r in (workspace.spec.resources or []) if r.enabled}
    topologies_by_name = {t.name: t for t in (workspace.spec.topology or [])}
    claimed_by_category: dict[str, set[str]] = {category: set() for category in ("dns", "networks", "firewalls")}
    for step in all_steps:
        step_claimed = claimed_names(step, resources_by_name, topologies_by_name)
        for category in claimed_by_category:
            claimed_by_category[category] |= step_claimed & payload[category].keys()

    for category in claimed_by_category:
        for name, doc_payload in payload[category].items():
            if name not in claimed_by_category[category] and _contains_output_token(doc_payload):
                diagnostics.error(
                    f"'{name}' uses '${{output:...}}' but no execution step claims this document "
                    f"(directly or via its resources/topologies) — add it to the step that should apply "
                    f"it (docs/work/gap_fit_v1.md gap #12).",
                    location=name,
                )

    # None of the other twelve categories may ever contain `${output:...}`
    # — there is no per-step-varying data they could meaningfully
    # reference (no claiming mechanism exists for a workspace-wide
    # singleton or a type-grouped category, unlike dns/networks/firewalls
    # above).
    for category, category_payload in payload.items():
        if category in claimed_by_category:
            continue
        if _contains_output_token(category_payload):
            diagnostics.error(
                f"'{category}' uses '${{output:...}}', which is not supported outside dns/networks/firewalls "
                "(docs/work/gap_fit_v1.md gap #8) — remove it or move the value into a dns/network/firewall document instead.",
                location=category,
            )
    if not diagnostics.ok:
        return diagnostics

    steps = ordered_by_depends_on(all_steps)
    if destroy:
        steps = list(reversed(steps))
    steps = select_steps(steps, stages=stages, scopes=scopes).steps

    if not steps:
        if destroy:
            # Exiting 0 here would audit a successful destroy that touched nothing, e.g. after a mistyped --stage.
            diagnostics.error(
                "No step matches the given --stage/--scope filter, so there is nothing to destroy.",
                code="destroy_no_steps",
            )
            return diagnostics
        _step("no steps match the given --stage/--scope filter")
        return diagnostics
    log = stage_log if stage_log is not None else StageLog()
    log.expect([(step.name, step.provisioner) for step in steps], diagnostics)

    # Preflight — validate every filtered step's tool is available BEFORE
    # running anything (docs/design/deploy-command.md's "Structural
    # gotchas from v1": fail fast, before a later step's missing tool is
    # discovered only after an earlier one already made real changes).
    resolved_steps: list[tuple[ProvisioningStepModel, ProvisionerModel, InfraIntegration]] = []
    # Keyed by command too: a script integration's command depends on the provisioner it is bound to.
    readiness_by_tool: dict[tuple[str, str | None], IntegrationReadiness] = {}
    for step in steps:
        provisioner = find_provisioner(workspace, step.provisioner)
        integration = resolve_integration(index, provisioner)
        tool_key = (integration.name, integration.command)
        readiness = readiness_by_tool.get(tool_key)
        if readiness is None:
            readiness = assess_integration(integration, read_version=not smoke_test)
            readiness_by_tool[tool_key] = readiness
            label = f"Provisioner '{provisioner.name}' (step '{step.name}')"
            for problem in readiness.problems:
                # `uninstall`/`destroy` pass none of the flags a `flags_only` problem is about
                # (docs/design/helm-chart-deployment.md), so a teardown is not blocked by it.
                report = diagnostics.warning if destroy and problem.flags_only else diagnostics.error
                report(f"{label}: {problem.message}", location=step.name, code=problem.code)
            for notice in readiness.warnings:
                diagnostics.warning(f"{label}: {notice.message}", location=step.name, code=notice.code)
            if readiness.reported_version is not None:
                where = f" ({readiness.tool_path})" if readiness.tool_path else ""
                _step(f"{integration.TYPE} {readiness.reported_version}{where}")
            if smoke_test and readiness.required_version is not None and readiness.available:
                _step(f"would check {integration.TYPE} '{integration.name}' version '{readiness.required_version}'")
        if readiness.ok or (destroy and all(problem.flags_only for problem in readiness.problems)):
            resolved_steps.append((step, provisioner, integration))
            if on_tool is not None:
                on_tool(provisioner.name, readiness)
    # Every other enabled integration (docs/design/integration-readiness.md, "Where it runs"): required ones must be ready too.
    diagnostics.extend(
        integration_preflight(
            index,
            exclude=frozenset(name for name, _ in readiness_by_tool),
            read_version=not smoke_test,
            flags_only_as_warning=destroy,
        )
    )
    if not diagnostics.ok:
        return diagnostics

    # `deploy apply` applies a saved `<step>.tfplan`. A tool whose `plan()` writes none can never be applied that way,
    # so say so before anything runs instead of failing with advice ("run 'deploy plan' first") that cannot work.
    if use_saved_plan:
        for step, _, integration in resolved_steps:
            if Capability.CONTAINER not in integration.CAPABILITIES and not integration.SUPPORTS_SAVED_PLAN:
                diagnostics.error(
                    f"Step '{step.name}': {integration.name} writes no saved plan, so 'deploy apply' cannot apply it. "
                    "Use 'deploy run' for it, or leave it out with --stage or --scope.",
                    location=step.name,
                    code="saved_plan_unsupported",
                )
        if not diagnostics.ok:
            return diagnostics

    # A tool with a target context (Helm's `kube_context`, Compose's `docker_context`) runs against the one the
    # deployment names (docs/design/deploy-command.md). Checked once per tool, before any step, so a wrong
    # environment stops the run before anything has changed.
    checked_tools: set[tuple[str, str | None]] = set()
    for context_step, context_provisioner, integration in resolved_steps:
        if isinstance(integration, AnsibleIntegration) and context_provisioner.ansible is None:
            # The deprecated `properties` still validates (with a warning), but nothing runs from it. Checked here,
            # before any step, so the run stops before an earlier step has changed anything.
            diagnostics.error(
                f"Step '{context_step.name}': provisioner '{context_provisioner.name}' sets only the deprecated "
                "`properties`, which strata does not run; move its settings to an `ansible:` block "
                "(docs/config/workspace.md).",
                location=context_step.name,
                code="ansible_block_missing",
            )
            return diagnostics
        target_context = _target_context(deployment.spec, integration)
        if target_context is None and integration.target_context_required:
            # Ansible's `target: kube` must never act on whichever cluster is current on the agent.
            field = integration.target_context_field or "context"
            diagnostics.error(
                f"Deployment '{deployment.meta.name}' runs {integration.TYPE.capitalize()} step '{context_step.name}' against "
                f"its cluster, but sets no spec.{field}. Set spec.{field} to the cluster's context.",
                location=f"spec.{field}",
                code=f"{integration.TYPE}_{field}_unset",
            )
            return diagnostics
        tool_key = (integration.name, integration.command)
        if target_context is None or tool_key in checked_tools:
            continue
        checked_tools.add(tool_key)
        label = _target_context_label(integration)
        if smoke_test:
            _step(f"would check {label} '{target_context}'")
            continue
        context_problem = integration.target_context_problem(target_context, os.environ)
        if context_problem is not None:
            code, reason = context_problem
            diagnostics.error(
                f"Deployment '{deployment.meta.name}' deploys {integration.TYPE.capitalize()} to {label} "
                f"'{target_context}', but {reason}",
                code=code,
            )
            return diagnostics

    # Registry charts are installed from the archive the build pinned (docs/design/helm-chart-deployment.md).
    # Each is verified once, before any step, so an unpinned or changed chart stops the run before anything changes.
    chart_archives: dict[Path, ChartPin] = {}
    if not destroy and stop_after != "setup":
        for step, _, integration in resolved_steps:
            if not isinstance(integration, HelmIntegration):
                continue
            targets = [
                (str(namespace.meta.name), item)
                for namespace in _targeted_namespaces(step, resources_by_name, topologies_by_name, graph)
                for item in resolve_namespace_modules(index, namespace, build_path).get(integration.TYPE, [])
            ]
            chart_archives.update(
                _verify_registry_charts(
                    integration,
                    targets,
                    index=index,
                    remotes=remotes,
                    values=resolved.values,
                    cache_root=helm_cache_dir(context.root),
                    step_name=step.name,
                    smoke_test=smoke_test,
                    diagnostics=diagnostics,
                    on_step=_step,
                )
            )
        if not diagnostics.ok:
            return diagnostics

    upstream_by_step = {s.name: _upstream_step_names(s.name, all_steps) for s in all_steps}
    step_outputs: dict[str, dict[str, str]] = {}
    step_sensitive_outputs: dict[str, set[str]] = {}
    stage_by_step = {s.step: s for s in (deployment.spec.stages or [])}

    destroyed: list[str] = []
    recorded_outputs: dict[str, dict[str, str]] = {}
    if destroy:
        recorded_outputs = _destroy_preflight(
            resolved_steps,
            all_steps=all_steps,
            upstream_by_step=upstream_by_step,
            payload=payload,
            claimed_by_category=claimed_by_category,
            resources_by_name=resources_by_name,
            topologies_by_name=topologies_by_name,
            output_store=output_store,
            dry_run=dry_run,
            smoke_test=smoke_test,
            diagnostics=diagnostics,
        )
        if not diagnostics.ok:
            return diagnostics

    # `${artifact:NAME.FIELD}` (docs/archive/artifact-gap-analysis.md, design 1): once per run, so each pin that wins
    # is logged once, not once per step.
    artifact_tokens = artifact_token_values(index, deployment, log=True)
    # The deployment's own entries depend on the deployment alone: built once, for the checks and every step.
    own_tokens = deployment_tokens(context.controller.index, deployment, context.root, context.controller.solution)
    check_tokens = {**resolved.values, **own_tokens, **artifact_tokens}
    check_environment = verify_environment(deployment.spec)

    # A destroy's checks (docs/design/post-deploy-verification.md, D6) run when what they address is gone, so the
    # outputs they read (the destroyed app's host name) come from the output store, read before anything is touched.
    action: Action = "destroy" if destroy else "apply"
    destroy_check_outputs: dict[str, dict[str, str]] = {}
    if destroy and verify and not (dry_run or smoke_test):
        destroy_blocks = [
            stage.verify
            for step, _, _ in resolved_steps
            if (stage := stage_by_step.get(step.name)) is not None and stage.verify is not None
        ]
        if deployment.spec.verify is not None and len(steps) == len(all_steps):
            destroy_blocks.append(deployment.spec.verify)
        # The preflight's records are not read again, and a record a check cannot use does not stop the destroy:
        # the check answers unknown, and its `on_unknown` decides.
        destroy_check_outputs = _read_check_outputs(
            output_store,
            workspace.meta.name,
            output_steps(destroy_blocks, "destroy"),
            diagnostics=diagnostics,
            already_read=recorded_outputs,
            unusable_blocks=False,
        )

    def _verify_destroyed(step: ProvisioningStepModel, stage: DeploymentStageModel | None) -> bool:
        """The stage's `when: [destroy]` checks, after its step was destroyed; named only under `--dry-run`."""
        if not verify:
            return True
        if dry_run:
            _report_would_verify(stage, step, _step, "destroy")
            return True
        return _verify_step(
            stage,
            step,
            deployment=deployment.meta.name,
            tokens=_verify_tokens(check_tokens, destroy_check_outputs),
            root=context.root,
            redact=_redact,
            on_step=_step,
            on_line=on_line,
            log=log,
            diagnostics=diagnostics,
            environment=check_environment,
            action="destroy",
        )

    for step, provisioner, integration in resolved_steps:
        # Matches `build_run()`'s own `source_path` resolution exactly
        # (`source_sync.sync_source()`'s `destination = build_path /
        # (source.target_path or source.source_path)`) — a provisioner with
        # a `source` is materialised once, keyed by its *source* location,
        # not by whichever step happens to reference it (two steps can
        # share one provisioner/source, matching a real Terraform root
        # module used by more than one execution step). Only a source-less
        # (sync/GitOps) provisioner uses the step's own name, mirroring
        # build_run()'s identical branch.
        if provisioner.source is None:
            path = build_path / step.name
        else:
            # `source_path` is guaranteed set for any git-based source that
            # `sync_source()` successfully materialised (chart-based sources
            # fail there instead, before `deploy run` ever gets called) —
            # the fallback below only matters to satisfy the type checker.
            relative = provisioner.source.target_path or provisioner.source.source_path or step.name
            path = build_path / relative
        integration_type = type(integration).__name__
        deployment_stage = stage_by_step.get(step.name)
        if destroy and not integration.supports_destroy:
            log.skip(step.name, f"{integration.TYPE} cannot destroy")
            continue  # already reported by the pre-flight
        log.begin(step.name)

        # `_tool` is bound as a default argument, not read from the
        # enclosing scope at call time (ruff B023) — `integration` is a
        # loop variable, and this closure must capture *this* iteration's
        # value, not whatever `integration` happens to be by the time
        # `_line` is actually called (always within the same iteration in
        # practice, but the default-argument binding is correct regardless).
        def _line(stream: str, text: str, _tool: str = integration.TYPE) -> None:
            if on_line is not None:
                on_line(_tool, stream, _redact(text))

        # `smoke_test` is the only flag that short-circuits here — zero
        # tool contact at all. `dry_run` flows all the way through
        # init/validate/plan and only stops before `deploy()` below, after
        # a successful plan — it is intentionally absent from this
        # condition.
        if smoke_test:
            _step(f"would {'destroy' if destroy else 'deploy'} step '{step.name}' via {integration_type}")
            if verify:
                _report_would_verify(deployment_stage, step, _step, action)
            continue

        env = tf_var_env(resolved, integration.ENV_VAR_PREFIX)
        target_context = _target_context(deployment.spec, integration)
        if target_context is not None:
            env.update(integration.target_context_env(target_context))

        upstream = upstream_by_step.get(step.name, set())
        visible_outputs = {
            f"{upstream_step}.{key}": value
            for upstream_step, outputs in step_outputs.items()
            if upstream_step in upstream
            for key, value in outputs.items()
        }
        visible_sensitive_outputs = {
            f"{upstream_step}.{key}"
            for upstream_step, keys in step_sensitive_outputs.items()
            if upstream_step in upstream
            for key in keys
        }
        if destroy:
            visible_outputs.update(
                {
                    f"{upstream_step}.{key}": value
                    for upstream_step, outputs in recorded_outputs.items()
                    if upstream_step in upstream
                    for key, value in outputs.items()
                }
            )
        elif not _merge_durable_outputs(
            output_store, upstream, step_outputs, visible_outputs, step_name=step.name, diagnostics=diagnostics
        ):
            return diagnostics
        # The deployment's and the artifacts' entries go last and cannot collide: their keys hold a colon
        # (value_tokens.py).
        tokens = {**resolved.values, **visible_outputs, **own_tokens, **artifact_tokens}

        # Helm/Compose dispatch (docs/work/gap_fit_v1.md gap #13): a
        # container-capable step never goes through Terraform's
        # init/validate/plan/deploy sequence at all — it deploys every
        # namespace its effective namespace set names instead (direct
        # `namespaces` plus topology-expanded, point 7), one
        # `deploy_namespace()` call per namespace, filtered to this
        # integration's own module `TYPE` (mirrors v1's real
        # `DeployerFactory.resolve_type()`: the step's own provisioner picks
        # the tool, never inferred from
        # namespace linkage — see docs/design/deploy-command.md's
        # "Superseded" section for the two earlier, wrong drafts).
        if Capability.CONTAINER in integration.CAPABILITIES:
            if stop_after == "setup":
                _step(f"step '{step.name}' via {integration_type} has no setup phase (container-capable) — skipped")
                continue
            namespaces_targeted = _targeted_namespaces(step, resources_by_name, topologies_by_name, graph)
            if not namespaces_targeted:
                diagnostics.error(
                    f"Step '{step.name}': provisioner '{provisioner.name}' ({integration_type}) is "
                    "container-capable but names no namespace (directly or via topologies).",
                    location=step.name,
                )
                return diagnostics
            container_targets = [
                (namespace, modules)
                for namespace in namespaces_targeted
                if (modules := resolve_namespace_modules(index, namespace, build_path).get(integration.TYPE, []))
            ]
            _step(f"running step '{step.name}' via {integration_type}")
            if target_context is not None:
                _step(
                    f"step '{step.name}' via {integration_type}: {_target_context_label(integration)} '{target_context}'"
                )
            if destroy:
                log.phase("destroy")
                for namespace, modules in reversed(container_targets):
                    diagnostics.extend(
                        integration.destroy_namespace(
                            namespace,
                            modules,
                            dry_run=dry_run,
                            env=env,
                            line_callback=_line,
                            on_step=_step,
                            **_timeout_kwargs(step, deployment_stage, "destroy"),
                        )
                    )
                if not diagnostics.ok:
                    return diagnostics
                destroyed.append(step.name)
                if not _verify_destroyed(step, deployment_stage):
                    return diagnostics
                continue
            if not use_saved_plan:
                # The container counterpart to Terraform's `validate()` (ADR-0043);
                # `deploy apply` skips it, as it skips `validate()`.
                has_check_phase = True
                log.phase("check")
                for namespace, modules in container_targets:
                    try:
                        check_diagnostics = integration.check_namespace(
                            namespace,
                            modules,
                            tokens=tokens,
                            env=env,
                            line_callback=_line,
                            chart_archives=chart_archives,
                            **_timeout_kwargs(step, deployment_stage, "check"),
                        )
                    except CheckPhaseUnsupportedError:
                        has_check_phase = False
                        break
                    except IntegrationError as exc:
                        diagnostics.error(
                            f"Step '{step.name}': check failed — {exc}", location=step.name, code="check_failed"
                        )
                        return diagnostics
                    diagnostics.extend(check_diagnostics)
                if not diagnostics.ok:
                    return diagnostics
                if stop_after == "check":
                    if not has_check_phase:
                        _step(
                            f"step '{step.name}' via {integration_type} has no check phase (container-capable) — skipped"
                        )
                    elif container_targets:
                        _step(f"check complete for step '{step.name}' via {integration_type} (stop-after-check)")
                    else:
                        _step(f"step '{step.name}' via {integration_type} has no modules to check — skipped")
                    continue
            # From the built modules, which `deploy_namespace()` leaves as they are.
            container_used, container_all = (
                container_secret_keys(integration, container_targets, set(secrets))
                if report_store is not None and not dry_run
                else (set(), False)
            )
            log.phase("plan" if dry_run else "apply")
            for namespace, modules in container_targets:
                diagnostics.extend(
                    integration.deploy_namespace(
                        namespace,
                        modules,
                        tokens=tokens,
                        dry_run=dry_run,
                        env=env,
                        line_callback=_line,
                        chart_archives=chart_archives,
                        on_step=_step,
                        **_timeout_kwargs(step, deployment_stage, "plan" if dry_run else "apply"),
                    )
                )
            if not diagnostics.ok:
                return diagnostics
            log.end_phase()
            if on_plan is not None and dry_run:
                on_plan(PlannedStep(step.name, integration.TYPE))
            if report_store is not None and not dry_run:
                # A container step has no outputs, only a report record: the secrets its modules used.
                try:
                    for warning in report_store.record(
                        step.name,
                        sensitive_keys=(),
                        descriptions={},
                        collected_at=datetime.now(timezone.utc),
                        secrets=secret_uses(container_used, secret_info),
                        all_secrets=container_all,
                    ):
                        diagnostics.warning(warning, location=step.name, code="report_store_record")
                except (SystemError, IntegrationError) as exc:
                    diagnostics.warning(
                        f"Step '{step.name}': could not record its report data (secret locations) — {exc}",
                        location=step.name,
                        code="report_store_record",
                    )
            _step(f"deployed step '{step.name}' via {integration_type}")
            if verify and dry_run:
                _report_would_verify(deployment_stage, step, _step)
            elif verify and not _verify_step(
                deployment_stage,
                step,
                deployment=deployment.meta.name,
                tokens=_verify_tokens(tokens, step_outputs),
                root=context.root,
                redact=_redact,
                on_step=_step,
                on_line=on_line,
                log=log,
                diagnostics=diagnostics,
                environment=check_environment,
            ):
                return diagnostics
            continue

        # This step's own view: dns/networks/firewalls filtered to
        # what it claims plus whatever nobody claims (gap #12,
        # unchanged); every other category broadcasts as-is — no
        # per-category file-existence filtering needed any more
        # (Phase 2: `build_strata_payload()` always emits every key).
        # Computed unconditionally (not just when `integration.ENV_VAR_
        # PREFIX is not None`, below) so the output pre-flight check right
        # after it can scan this step's real payload regardless of which
        # delivery mechanism the tool uses.
        step_claimed = claimed_names(step, resources_by_name, topologies_by_name)
        step_payload = _step_payload(payload, step_claimed, claimed_by_category)

        # Output pre-flight (docs/design/output-declarations.md) — every
        # '${output:STEP.KEY}' this step's own payload references must
        # already be in `tokens` (this invocation's outputs, merged with
        # any durable record above) before any resolution/file-write is
        # attempted below. Reports every missing key in one pass, not
        # just the first `resolve_value_tokens()` happens to hit.
        backend_configuration = provisioner.backend.configuration if provisioner.backend is not None else {}
        referenced = (
            referenced_output_keys(backend_configuration)
            | referenced_output_keys(step_payload)
            | _script_referenced_outputs(provisioner, {s.name for s in all_steps}, dry_run)
            | _ansible_referenced_outputs(provisioner, _ansible_targets(step, resources_by_name, topologies_by_name))
        )
        missing = sorted(key for key in referenced if key not in tokens)
        if missing:
            for key in missing:
                upstream_step, _, output_key = key.partition(".")
                available = sorted(k.split(".", 1)[1] for k in tokens if k.startswith(f"{upstream_step}."))
                preview_hint = (
                    f" A preview does not apply '{upstream_step}', so its outputs exist only if an earlier real run "
                    "recorded them in the workspace's `output_store`."
                    if dry_run
                    else ""
                )
                diagnostics.error(
                    f"Step '{step.name}': '${{output:{key}}}' references step '{upstream_step}', but "
                    f"'{output_key}' was not produced by it (or any durable record). "
                    f"Available from '{upstream_step}': {available}.{preview_hint}",
                    location=step.name,
                )
            return diagnostics

        backend_config: dict[str, str] = {}
        if provisioner.backend is not None:
            try:
                resolved_config = resolve_value_tokens_in_mapping(provisioner.backend.configuration, tokens)
            except ValueError as exc:
                diagnostics.error(f"Step '{step.name}': {exc}", location=step.name)
                return diagnostics
            backend_config = {k: str(v) for k, v in resolved_config.items()}

        # Terraform delivery (ADR-0035, docs/design/
        # unified-terraform-projection.md) — one `strata.auto.
        # tfvars.json` rewrite plus one `TF_VAR_strata_secrets` env var,
        # replacing the old per-category file rewrite + one-env-var-per-
        # category/per-flat-key delivery entirely. There's only one object
        # now, and `rewrite_strata_payload()` blanks exactly the
        # secret-shaped leaves, never a whole category — the old
        # `resx_<type>` collision workaround's reason for existing is gone
        # too (`resources` is one flat map, Phase 2).
        # `None` for a tool with no such mechanism (see that attribute's
        # own docstring); this whole block is then correctly a no-op for
        # it, rather than injecting a meaningless `"NoneD ns"`-shaped env
        # var.
        # Ansible takes the same payload as a file of its own, `-e @strata.auto.json`, its secrets left as
        # sentinels: a secret reaches a playbook only as a declared `ansible.vars` value (ADR-0070).
        takes_payload_file = isinstance(integration, AnsibleIntegration)
        if integration.ENV_VAR_PREFIX is not None or takes_payload_file:
            # `graph` was built here without the build's `resolved_assets`, so `payload["assets"]`
            # is empty; rebuild it from the directories `build run` materialised. Lazy and
            # inside this block on purpose: only a step that writes the tfvars file needs them.
            asset_names = sorted({name for s in all_steps for name in (s.assets or [])})
            if asset_names:
                bound_assets = effective_assets(workspace, deployment)
                try:
                    resolved_assets = {
                        slot: resolved_asset_info(build_path, slot, bound_assets[slot]) for slot in asset_names
                    }
                except SourceSyncError as exc:
                    diagnostics.error(f"Step '{step.name}': {exc}", location=step.name)
                    return diagnostics
                step_graph = replace(
                    graph,
                    resolved_assets=resolved_assets,
                    step_root=path.relative_to(build_path).as_posix(),
                )
                step_payload = {**step_payload, "assets": build_strata_assets(step_graph)}
            try:
                resolved_payload, strata_secrets = rewrite_strata_payload(
                    step_payload, tokens, sensitive_output_keys=visible_sensitive_outputs
                )
            except ValueError as exc:
                diagnostics.error(f"Step '{step.name}': {exc}", location=step.name)
                return diagnostics
            if integration.ENV_VAR_PREFIX is not None:
                (path / "strata.auto.tfvars.json").write_text(json.dumps({"strata": resolved_payload}))
                env[f"{integration.ENV_VAR_PREFIX}strata_secrets"] = json.dumps(strata_secrets)
            else:
                (path / ANSIBLE_PAYLOAD_FILE).write_text(json.dumps({"strata": resolved_payload}))

        if provisioner.output and provisioner.output.template and not destroy:
            template_path = context.root / provisioner.output.template
            try:
                rendered_output_path = integration.render_output_template(
                    path,
                    resolved=resolved,
                    provisioner=provisioner,
                    graph=template_graph,
                    template_path=template_path,
                    deployment=deployment_template_values(own_tokens),
                    outputs=_template_outputs(visible_outputs, visible_sensitive_outputs),
                )
            except jinja2.TemplateError as exc:
                diagnostics.error(
                    f"Step '{step.name}': output.template '{provisioner.output.template}' failed to render — {exc}",
                    location=step.name,
                )
                return diagnostics
        else:
            rendered_output_path = None

        # A step's variables files (docs/work/central-config-repositories.md): checked to be there before anything
        # runs, since the build may be old or copied. Not needed to apply a saved plan, which already holds them.
        var_files: list[str] = []
        if step.var_files and (destroy or not use_saved_plan):
            if not isinstance(integration, TerraformIntegration):
                diagnostics.error(
                    f"Step '{step.name}' sets `var_files`, but it runs '{integration_type}'. Only a Terraform or "
                    "OpenTofu step takes variables files: remove `var_files` from this step.",
                    location=step.name,
                    code="var_files_unsupported_tool",
                )
                return diagnostics
            step_var_files = var_file_paths(step, build_path, path)
            var_file_findings = check_var_files(
                step.name, step_var_files, assets=effective_assets(workspace, deployment), contents=False
            )
            diagnostics.extend(var_file_findings)
            if not var_file_findings.ok:
                return diagnostics
            var_files = [file.from_root for file in step_var_files]

        if step.var_files:
            log.record_var_files(step.name, step.var_files)

        _step(f"running step '{step.name}' via {integration_type}")
        init = getattr(integration, "init", None)
        if init is not None:
            log.phase("setup")
            init_result = init(
                path,
                backend_config=backend_config,
                env=env,
                line_callback=_line,
                **_timeout_kwargs(step, deployment_stage, "setup"),
            )
            if not init_result.is_successful:
                diagnostics.error(
                    f"Step '{step.name}': init failed — {_failure_detail(init_result, _redact)}", location=step.name
                )
                return diagnostics
        if stop_after == "setup":
            _step(f"setup complete for step '{step.name}' via {integration_type} (stop-after-setup)")
            continue
        plan_is_empty = False
        if use_saved_plan:
            # Deliberately skips `validate()` AND `plan_or_warn()` below —
            # `deploy apply` must apply *exactly* the plan a human or
            # automated gate already reviewed, never a freshly recomputed
            # one (docs/design/deploy-pipeline-stage-commands.md).
            saved_plan_path = path / f"{step.name}.tfplan"
            if not saved_plan_path.exists():
                diagnostics.error(
                    f"Step '{step.name}': no saved plan found at '{saved_plan_path}' — run 'deploy plan' first.",
                    location=step.name,
                )
                return diagnostics
            # `deploy plan` wrote the document beside the plan, or removed any older one before planning.
            saved_document = path / f"{step.name}{PLAN_DOCUMENT_SUFFIX}"
            plan_is_empty = _plan_is_empty(integration, saved_document if saved_document.is_file() else None)
        elif not destroy:
            validate = getattr(integration, "validate", None)
            if validate is not None:
                log.phase("check")
                validate_result = validate(
                    path, env=env, line_callback=_line, **_timeout_kwargs(step, deployment_stage, "check")
                )
                if not validate_result.is_successful:
                    diagnostics.error(
                        f"Step '{step.name}': validate failed — {_failure_detail(validate_result, _redact)}",
                        location=step.name,
                    )
                    return diagnostics
            if stop_after == "check":
                _step(f"check complete for step '{step.name}' via {integration_type} (stop-after-check)")
                continue

        # Real credentials for a GitOps remote (docs/design/
        # gitops-integration.md Implementation Plan Phase 5) — resolved
        # fresh, here, at actual deploy time, never at `build run` (secrets
        # are deploy-time-only, ADR-0022 D4). `auth`/`step_resolved_values`
        # stay `None` for every non-GitOps step — not merely harmless but
        # required: `collect_step_outputs()`'s own docstring explains why
        # unconditionally passing them would silently break Terraform's
        # real output collection. `remote.integration` is schema-declared
        # but never existence-validated (unlike `provisioner.integration`,
        # which Phase 1 validation guarantees resolves) — a missing/typo'd
        # name here must resolve to `auth = None` (today's ambient
        # behaviour), never raise.
        auth: AuthenticationModel | None = None
        step_resolved_values: Mapping[str, str] | None = None
        if provisioner.gitops is not None:
            if isinstance(integration, BaseGitOpsIntegration):
                # This deploy's root, not the build's: the build output may have been made on another agent.
                integration.solution_root = context.root
            step_resolved_values = resolved.values
            gitops_remote = remotes.get(provisioner.gitops.remote)
            if gitops_remote is not None and gitops_remote.integration:
                integration_entry = index.get(PlatformKind.INTEGRATION, gitops_remote.integration)
                if integration_entry is not None:
                    auth = cast(IntegrationModel, integration_entry.model).spec.authentication
        elif isinstance(integration, AnsibleIntegration):
            # Its declared `vars`, hosts and SSH settings resolve against everything this step can see, upstream
            # outputs included; the inventory follows the step's targets (ADR-0070).
            integration.bind_targets(_ansible_targets(step, resources_by_name, topologies_by_name))
            step_resolved_values = tokens
        elif provisioner.tool == ProvisionerType.SCRIPT.value:
            # Unlike GitOps above, script wants upstream step outputs too
            # (`tokens`, not bare `resolved.values`) — its `args`/`STRATA_
            # VALUES` delivery has no reason to withhold what's already
            # visible to this step via `${output:...}` (docs/design/
            # script-provisioner.md).
            step_resolved_values = tokens

        if destroy:
            log.phase("plan" if dry_run else "destroy")
            if not _destroy_step(
                integration,
                step,
                path,
                env,
                auth=auth,
                resolved_values=step_resolved_values,
                stage=deployment_stage,
                force=force,
                dry_run=dry_run,
                line_callback=_line,
                on_step=_step,
                redact=_redact,
                diagnostics=diagnostics,
                var_files=var_files,
            ):
                return diagnostics
            destroyed.append(step.name)
            if not _verify_destroyed(step, deployment_stage):
                return diagnostics
            continue

        if not use_saved_plan:
            log.phase("plan")
            # A document that failed to refresh must never sit beside a newer saved plan.
            (path / f"{step.name}{PLAN_DOCUMENT_SUFFIX}").unlink(missing_ok=True)
            plan_seen: list[bool] = []

            def _watching_plan(
                stream: str,
                text: str,
                _forward: Callable[[str, str], None] = _line,
                _seen: list[bool] = plan_seen,
            ) -> None:
                _seen.append(True)
                _forward(stream, text)

            plan_result = integration.plan_or_warn(
                path,
                diagnostics=diagnostics,
                location=step.name,
                out_file=f"{step.name}.tfplan",
                env=env,
                auth=auth,
                resolved_values=step_resolved_values,
                output_path=rendered_output_path,
                line_callback=_watching_plan,
                dry_run=dry_run,
                **({"var_files": var_files} if var_files else {}),
                **_timeout_kwargs(step, deployment_stage, "plan"),
            )
            if plan_result is None:
                # No real plan preview available for this integration. Under
                # `--dry-run` that's a graceful skip — a warning was already
                # recorded by `plan_or_warn()`; move on to the next step
                # rather than aborting the whole run (docs/design/
                # deploy-plan-preview.md §3: "if the IaC/provisioner supports
                # it, otherwise not"). On a real apply, `plan()` is a required
                # prerequisite, not an optional preview — silently skipping
                # `deploy()` here would report the run as successful having
                # never actually deployed this step, so this is a hard error
                # instead, matching Helm/Compose's `deploy_namespace()`, which
                # only ever calls `plan_or_warn()` inside its own `dry_run`
                # branch and goes straight to `deploy()` otherwise.
                if dry_run:
                    if on_plan is not None:
                        on_plan(PlannedStep(step.name, integration.TYPE))
                    continue
                diagnostics.error(
                    f"Step '{step.name}': plan is required before apply, but no plan preview is available for "
                    f"'{integration_type}' — cannot proceed with apply.",
                    location=step.name,
                )
                return diagnostics
            if not plan_result.is_successful:
                diagnostics.error(
                    f"Step '{step.name}': plan failed — {_failure_detail(plan_result, _redact)}", location=step.name
                )
                return diagnostics
            planned = PlannedStep(step.name, integration.TYPE)
            if integration.SUPPORTS_SAVED_PLAN:
                planned = _write_plan_document(
                    integration,
                    path,
                    step.name,
                    env,
                    timeout_kwargs=_timeout_kwargs(step, deployment_stage, "plan"),
                    on_step=_step,
                    redact=_redact,
                    diagnostics=diagnostics,
                )
                plan_is_empty = _plan_is_empty(integration, planned.document)
            if on_plan is not None:
                saved_plan = path / f"{step.name}.tfplan"
                if integration.SUPPORTS_SAVED_PLAN and saved_plan.is_file():
                    # Which saved plan the review is about, so `deploy apply` can tell it applies that one (P4b).
                    planned = replace(
                        planned,
                        plan_file=os.path.relpath(saved_plan, build_path).replace(os.sep, "/"),
                        plan_sha256=file_sha256(saved_plan),
                    )
                on_plan(planned)

            if dry_run:
                # A tool that does not stream its preview (a script's `would run: ...`) would otherwise show nothing.
                _show_unstreamed(plan_result, bool(plan_seen), _step, _redact)
                _step(f"planned step '{step.name}' via {integration_type} (dry-run, no apply)")
                if verify:
                    _report_would_verify(deployment_stage, step, _step)
                continue

        if plan_is_empty:
            # Outputs are still collected below, for the steps after this one.
            _step(f"no changes in the plan for step '{step.name}', apply skipped")
        else:
            log.phase("apply")
            deploy_result = integration.deploy(
                path,
                plan_file=f"{step.name}.tfplan",
                env=env,
                auth=auth,
                resolved_values=step_resolved_values,
                output_path=rendered_output_path,
                line_callback=_line,
                **_timeout_kwargs(step, deployment_stage, "apply"),
            )
            if not deploy_result.is_successful:
                diagnostics.error(
                    f"Step '{step.name}': deploy failed — {_failure_detail(deploy_result, _redact)}",
                    location=step.name,
                )
                return diagnostics
            log.end_phase()
            if provisioner.gitops is not None and provisioner.gitops.action != "push":
                # A path remote's `commit` or `none`: a later pipeline step pushes
                # (docs/design/remote-commit-provenance.md, "Writing to a path remote").
                diagnostics.info(
                    f"Step '{step.name}': {_redact(deploy_result.stdout.strip())}",
                    location=step.name,
                    code="gitops_not_pushed",
                )

        def _outputs_lost(why: str, _name: str = step.name) -> None:
            diagnostics.warning(f"Step '{_name}': could not collect outputs — {_tail(why, _redact)}", location=_name)

        step_outputs[step.name], step_sensitive_outputs[step.name] = collect_step_outputs(
            integration, path, env, auth=auth, resolved_values=step_resolved_values, on_warning=_outputs_lost
        )
        # A sensitive output reaches later steps as an argument or env value, so it is masked like a secret from here on.
        secret_values.update(
            value for key, value in step_outputs[step.name].items() if key in step_sensitive_outputs[step.name]
        )
        collected_at = datetime.now(timezone.utc)
        if output_store is not None:
            # Per step, immediately after collection — not batched to the
            # end of the run (docs/archive/cross-run-step-output-delivery.md)
            # — so a mid-run crash still leaves every already-completed
            # step's output durably recorded. A write failure here never
            # fails the run: the step already deployed successfully,
            # matching `collect_step_outputs()`'s own stated philosophy
            # one paragraph up — losing the durable record only leaves a
            # later invocation's `${output:}` reference unresolved, same
            # as losing the in-memory collection would.
            try:
                for warning in output_store.record(
                    step.name, step_outputs[step.name], step_sensitive_outputs[step.name], collected_at=collected_at
                ):
                    diagnostics.warning(warning, location=step.name, code="output_store_record")
            except (SystemError, IntegrationError) as exc:
                diagnostics.warning(
                    f"Step '{step.name}': could not durably record output for later invocations — {exc}",
                    location=step.name,
                )
        if report_store is not None:
            used, all_secrets = step_secret_keys(
                provisioner=provisioner,
                integration=integration,
                path=path,
                declared=set(secrets),
                root=context.root,
                payload=step_payload,
                auth=auth,
                resources=_ansible_targets(step, resources_by_name, topologies_by_name),
            )
            _record_report(
                report_store,
                step.name,
                path,
                step_outputs[step.name],
                step_sensitive_outputs[step.name],
                collected_at,
                diagnostics,
                secret_uses(used, secret_info),
                all_secrets,
            )

        _step(f"deployed step '{step.name}' via {integration_type}")
        if verify and not _verify_step(
            deployment_stage,
            step,
            deployment=deployment.meta.name,
            tokens=_verify_tokens(tokens, step_outputs),
            root=context.root,
            redact=_redact,
            on_step=_step,
            on_line=on_line,
            log=log,
            diagnostics=diagnostics,
            environment=check_environment,
        ):
            return diagnostics
    log.finish()

    # The deployment's own checks, once every step was applied or destroyed (docs/design/post-deploy-verification.md,
    # D2, D3, D6). After an apply every step ran in this run, so their outputs are all in `step_outputs`; after a
    # destroy they were read from the output store before the first step was destroyed.
    if verify and stop_after is None:
        _verify_deployment(
            deployment,
            partial=len(steps) < len(all_steps),
            preview=dry_run or smoke_test,
            tokens=_verify_tokens(check_tokens, destroy_check_outputs if destroy else step_outputs),
            root=context.root,
            redact=_redact,
            on_step=_step,
            on_line=on_line,
            log=log,
            diagnostics=diagnostics,
            environment=check_environment,
            action=action,
        )

    # Only after the whole run succeeded: a retry re-runs the steps already destroyed, and those still need
    # their upstream steps' recorded outputs (docs/design/deploy-destroy.md, D8).
    if destroy and not dry_run and diagnostics.ok and output_store is not None and destroyed:
        try:
            output_store.clear(destroyed)
        except (SystemError, IntegrationError) as exc:
            diagnostics.warning(
                f"Could not clear the destroyed steps' recorded outputs - {exc}. Stale records may remain, and a "
                "later 'deploy run' could read them.",
                code="output_store_clear_failed",
            )
        if report_store is not None:
            try:
                report_store.clear(destroyed)
            except (SystemError, IntegrationError) as exc:
                diagnostics.warning(
                    f"Could not mark the destroyed steps' report data as destroyed - {exc}. 'deploy output' may "
                    "still show their sensitive output names.",
                    code="report_store_clear_failed",
                )

    return diagnostics


def deploy_verify(
    context: SolutionContext,
    deployment_name: str,
    *,
    stages: Sequence[str] = (),
    scopes: Sequence[str] = (),
    on_step: Callable[[str], None] | None = None,
    on_line: Callable[[str, str, str], None] | None = None,
    pin: VersionPins = None,
    output_max_age: int | None = None,
) -> tuple[Diagnostics, VerifyReport]:
    """Run DEPLOYMENT's verify checks against what is deployed now, changing nothing (`deploy verify`,
    docs/design/post-deploy-verification.md D3, ADR-0066).

    Every selected step's stage block runs, in `depends_on` order, then `spec.verify`, which needs the whole
    deployment and so is skipped (an info line) when `--stage`/`--scope` leaves a step out. Every block runs even
    after one failed: a stand-alone check reports everything it finds. The `initial_delay`s are not waited (nothing
    was just started), the retries are (`failure_threshold`, `period`), and `STRATA_ACTION` is `verify`.

    A check's tokens resolve as in a deploy, except that `${output:STEP.KEY}` comes from the workspace's
    `output_store` alone: no step ran here. A step with no record leaves its tokens unresolved, so a check that
    reads them answers unknown; a record that is stale or cannot be read is an error, as in `deploy run`.

    Args:
        context: An already-`require_valid()`-ed solution.
        deployment_name: `meta.name` of the deployment to verify.
        stages: Restrict to the steps with one of these names.
        scopes: Restrict to steps with one of these `scope` labels.
        on_step: Called with a one-line progress message per check and answer.
        on_line: Called as `("verify", stream, text)` for every line a check prints (`--follow`).
        pin: `--pin`: the `kind: version` documents `${artifact:}` tokens resolve against.
        output_max_age: `--output-max-age`: trust window in seconds for the recorded outputs.

    Returns:
        The findings (`verify_check_failed` and the rest, as in a deploy) and the checks' answers.

    Raises:
        UsageError: `deployment_name` does not exist, or its workspace does not resolve.
    """

    def _step(message: str) -> None:
        if on_step is not None:
            on_step(message)

    deployment, workspace = resolve_deployment_workspace(context, deployment_name, version_pin=pin)
    diagnostics = Diagnostics()
    report = VerifyReport()

    all_steps = workspace.spec.execution or []
    selected = select_steps(ordered_by_depends_on(all_steps), stages=stages, scopes=scopes).steps
    if not selected and (stages or scopes):
        diagnostics.error(
            "No step matches the given --stage/--scope filter, so there is nothing to verify.", code="verify_no_steps"
        )
        return diagnostics, report
    stage_by_step = {stage.step: stage for stage in (deployment.spec.stages or [])}
    blocks: list[tuple[ProvisioningStepModel, DeploymentStageModel, DeploymentVerifyModel]] = []
    for step in selected:
        stage = stage_by_step.get(step.name)
        if stage is not None and stage.verify is not None and has_checks(stage.verify, "verify"):
            blocks.append((step, stage, stage.verify))
    deployment_block = deployment.spec.verify
    if deployment_block is not None and not has_checks(deployment_block, "verify"):
        deployment_block = None
    if deployment_block is not None and len(selected) < len(all_steps):
        diagnostics.info(
            "The deployment's own verify checks (spec.verify) did not run: --stage/--scope selected only some steps.",
            code="verify_deployment_skipped",
        )
        deployment_block = None
    if not blocks and deployment_block is None:
        diagnostics.warning(
            f"Deployment '{deployment_name}' has no enabled verify checks for the selected steps, so nothing was "
            "verified.",
            code="verify_nothing_declared",
            hint="Add a `verify` block to a stage, or `spec.verify` to the deployment (docs/how-to/verify-a-deploy.md).",
        )
        return diagnostics, report

    environments = reachable_environments(context, deployment)
    variables, secrets, features = merge_environment_models(environments)
    resolved = resolve_values(context, deployment_name, sorted({**variables, **secrets, **features}), version_pin=pin)
    diagnostics.extend(resolved.diagnostics)
    if not resolved.diagnostics.ok:
        return diagnostics, report
    _redact = SecretValues(v for k, v in resolved.values.items() if k in secrets).redact

    every_block = [block for _, _, block in blocks] + ([deployment_block] if deployment_block is not None else [])
    backend = resolve_output_store_integration(context.controller.index, workspace)
    max_age = output_max_age if output_max_age is not None else workspace.spec.output_store_max_age
    store = (
        DeploymentOutputStore(
            backend, deployment_name, max_age=timedelta(seconds=max_age) if max_age is not None else None
        )
        if backend is not None
        else None
    )
    outputs = _read_check_outputs(
        store, workspace.meta.name, output_steps(every_block, "verify"), diagnostics=diagnostics
    )
    if not diagnostics.ok:
        return diagnostics, report
    tokens = _verify_tokens(
        {
            **resolved.values,
            **deployment_tokens(context.controller.index, deployment, context.root, context.controller.solution),
            **artifact_token_values(context.controller.index, deployment),
        },
        outputs,
    )

    check_environment = verify_environment(deployment.spec)
    line_callback = (lambda stream, text: on_line("verify", stream, text)) if on_line is not None else None
    for step, stage, block in blocks:
        results = run_verify_block(
            block,
            deployment=deployment.meta.name,
            step=step.name,
            tokens=tokens,
            root=context.root,
            redact=_redact,
            phase_timeout=_timeout_kwargs(step, stage, "verify").get("timeout"),
            on_step=_step,
            line_callback=line_callback,
            action="verify",
            wait=False,
            environment=check_environment,
        )
        report.stages[step.name] = check_records(results)
        diagnostics.extend(verify_diagnostics(block, results, step=step.name, action="verify"))
    if deployment_block is not None:
        results = run_verify_block(
            deployment_block,
            deployment=deployment.meta.name,
            step=None,
            tokens=tokens,
            root=context.root,
            redact=_redact,
            on_step=_step,
            line_callback=line_callback,
            action="verify",
            wait=False,
            environment=check_environment,
        )
        report.checks.extend(check_records(results))
        diagnostics.extend(verify_diagnostics(deployment_block, results, step=None, action="verify"))
    return diagnostics, report


def _read_check_outputs(
    store: DeploymentOutputStore | None,
    workspace_name: str,
    steps: set[str],
    *,
    diagnostics: Diagnostics,
    already_read: Mapping[str, Mapping[str, str]] | None = None,
    unusable_blocks: bool = True,
) -> dict[str, dict[str, str]]:
    """The outputs verify checks read (`steps`) when no step ran before them (`deploy verify`, or a destroy), from
    the workspace's `output_store`. A step with no record is left out; a stale or unreadable one is an error, or
    with `unusable_blocks=False` (a destroy, which a check must not stop before it starts) a warning, and the checks
    that read it answer unknown. No store at all is a warning too.

    `already_read` holds records the run read before (the destroy preflight's), which are not read again."""
    already_read = already_read or {}
    known = {step: dict(already_read[step]) for step in steps if step in already_read}
    steps = steps - set(known)
    if not steps:
        return known
    if store is None:
        diagnostics.warning(
            f"Verify checks read the outputs of {sorted(steps)}, but workspace '{workspace_name}' has no "
            "output_store to read them from, so those checks cannot answer.",
            code="verify_outputs_unavailable",
            hint="Configure the workspace's `output_store`, or run the apply checks as part of `deploy run`, which "
            "has the outputs it just collected.",
        )
        return known
    outputs: dict[str, dict[str, str]] = dict(known)
    report = diagnostics.error if unusable_blocks else diagnostics.warning
    for step in sorted(steps):
        try:
            outputs[step] = dict(store.read(step))
        except OutputRecordNotFoundError:
            continue
        except (OutputRecordStaleError, IntegrationError, SystemError) as exc:
            consequence = "" if unusable_blocks else "; the checks that read them cannot answer"
            report(
                f"Step '{step}': its recorded outputs, which a verify check reads, are unusable - {exc}{consequence}",
                location=step,
                code="verify_outputs_unusable",
            )
    return outputs
