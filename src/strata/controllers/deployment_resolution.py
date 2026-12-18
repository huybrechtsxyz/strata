#!/usr/bin/env python3
"""`extends` chain resolution, plus tenant defaults (ADR-0024) — folding a
deployment's ancestry, and its tenant's base layer, into one document.

`merge_deployment_specs()` (`deployment_service.py`) already merges one base
into one child, on raw dicts, and is fully tested. Nothing called it: this
module is that caller, generalised to chains of any length.

**Why no new raw-dict plumbing is needed.** A `partial: true` base already
validates standalone (that is exactly what the flag is for), so it already
sits in the index as an ordinary, already-validated `DeploymentModel`.
`model.spec.model_dump(exclude_none=True, exclude_unset=True)` on that gives
back precisely the dict shape `merge_deployment_specs` expects — the loader
does not need to be touched. `exclude_unset` keeps it to what the document
wrote: a default dumped with a child (`locking.enabled: false`, a stage's
`enabled: true`) would overwrite what its base set. Validating the merged
dict fills the defaults in again.

**Why completeness is checked against the document's *own* declared
`partial`, not the merged result's.** `merge_deployment_specs` strips
`partial`/`extends` out of every merged result. That is correct for a leaf,
but wrong applied to an *intermediate* link — a base that is itself
`partial: true` AND is further extended by something else. Once merged with
its own ancestor, an intermediate link can look complete (it inherits
`workspace` from its parent) even though its author never intended it to be
deployable on its own; re-validating that merge would demand fields
(`environments`) only the eventual leaf is meant to supply. So completeness
is only checked for documents whose *own, unmerged* `spec.partial` is falsy —
an intermediate base is still resolved (its descendants need the dict) but is
never itself required to be complete.

**Cycles** (`A extends B extends C extends A`) are the one thing the model
genuinely cannot catch by itself — `DeploymentModel.validate_not_self_extending`
only rejects the trivial `A extends A`. Detection here is unconditional
(runs before the partial/completeness check), because a cycle is an
authoring error regardless of whether anything currently deployable extends
into it — the same reason a circular import is a bug even in dead code.
Detected via a `visiting` list threaded through the recursive resolve, and
reported against the deployment whose `extends` field closes the loop,
naming the full cycle; every other node on the same cycle gets a shorter
"reported elsewhere" pointer rather than a second full trace.

**Tenant defaults (ADR-0024) are a second, deliberately separate merge
axis, applied last.** `extends` folds deployment-to-deployment ancestry;
`_merge_tenant_defaults()` folds tenant-to-deployment defaults
(`properties`/`custom`/`environments`) — conceptually different relations,
reusing the same tested `merge_deployment_specs()` mechanics rather than
inventing a second one. Kept in this module rather than given its own
call site per consumer: every current and planned reader of this
function's output wants the same fully-resolved deployment, and a second
call site is one more place to forget to call it.

**Parameter sets (docs/design/parameter-sets.md, "Resolution") make it two
passes.** The values come from the whole chain, leaf included, and apply
to every base, so a base's merged spec is no longer one per name. Pass one
walks up and collects the chain (cycles and missing ancestors, keyed by
name as before). Pass two, for each deployable leaf, merges the chain's
parameter sets per role, substitutes `${param:}` in each document's spec
and merges the specs root first. The merged-spec cache is keyed by (name,
the sets the chain names), so leaves that name the same sets, or none,
still share their bases' work.
"""

from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, cast

from pydantic import ValidationError

from strata.controllers.document_chains import (
    CircularExtendsError,
    ParamSets,
    chain_of,
    chain_param_sets,
    check_name_rules,
    require,
    resolve_chain,
    set_values,
    value_supplier,
)
from strata.controllers.references import unresolved_references
from strata.controllers.solution_controller import DocumentIndex, IndexEntry
from strata.logging.config import get_logger
from strata.models.common_models import PlatformKind
from strata.models.deployment_model import (
    AnyDeploymentModel,
    DeploymentModel,
    DeploymentSpecModel,
    DeploymentTemplateModel,
    version_name_list,
)
from strata.models.parameterset_model import ParameterSetModel
from strata.models.tenant_model import TenantModel
from strata.models.version_model import VersionModel, VersionPromotionModel
from strata.models.workspace_model import WorkspaceModel
from strata.services.base_service import diagnostics_from_validation_error
from strata.services.deployment_service import merge_deployment_specs
from strata.utils.diagnostics import Diagnostics, Fix, FixAction
from strata.utils.errors import UsageError
from strata.utils.param_tokens import (
    ParamOrigin,
    ParamProblem,
    merge_param_values,
    param_reads_in,
    substitute_params,
)
from strata.utils.value_tokens import extract_value_tokens

log = get_logger(__name__)

#: The kinds whose documents may name parameter sets, each read through its own `extends` chain.
_PARAM_KINDS = (PlatformKind.DEPLOYMENT, PlatformKind.ENVIRONMENT, PlatformKind.TENANT)


@dataclass(frozen=True)
class ResolvedDeployment:
    """One deployable deployment, resolved.

    `model` is the merged document. `params` is the merged values per role its `${param:}` tokens read, from
    `param_sets` (role -> the sets named, root first). `chain` is the deployment and its bases, leaf first.
    """

    model: DeploymentModel
    params: dict[str, dict[str, Any]]
    param_sets: ParamSets
    chain: tuple[str, ...]


#: `(document, its file, problem)`: a problem found in one document of a chain.
_Located = tuple[str, str, ParamProblem]


@dataclass(frozen=True)
class _MergedSpec:
    """A chain's merged spec under one choice of parameter sets.

    `problems` stop the deployment resolving (a token that could not be filled, a value the model rejects).
    `findings` do not (a reference that names no document), as for a document loaded as written.
    """

    spec: dict[str, Any]
    problems: tuple[_Located, ...]
    findings: tuple[_Located, ...]


@dataclass(frozen=True)
class DeploymentSummary:
    """One `strata deploy list` row.

    `workspace`, `tenant`, `versions` and `environments` are as resolved through `extends`; `extends` is the
    declared parent. `versions` lists every version document the deployment uses (docs/design/version-composition.md
    V16). `ring`, `order` and `wave` are the `spec.promotion` of its tagged version documents (V9), `None` when
    none is tagged.
    """

    name: str
    workspace: str | None
    extends: str | None
    tenant: str | None
    versions: tuple[str, ...]
    ring: str | None
    order: int | None
    wave: str | None
    environments: tuple[str, ...]
    partial: bool
    source: str


def _version_rings(index: DocumentIndex) -> set[str]:
    """Every ring some version document declares."""
    rings: set[str] = set()
    for entry in index.all_of(PlatformKind.VERSION):
        promotion = cast(VersionModel, entry.model).spec.promotion
        if promotion is not None and promotion.ring is not None:
            rings.add(promotion.ring)
    return rings


def _require_known_filters(
    index: DocumentIndex, *, workspace: str | None, tenant: str | None, version: str | None, ring: str | None
) -> None:
    """A filter naming nothing is an error, not an empty list: a typo would otherwise pass a CI matrix with nothing in it."""
    for option, kind, value in (
        ("workspace", PlatformKind.WORKSPACE, workspace),
        ("tenant", PlatformKind.TENANT, tenant),
        ("version", PlatformKind.VERSION, version),
    ):
        if value is not None and index.get(kind, value) is None:
            raise UsageError(
                f"--{option} names no {kind.value} document: '{value}'. Available: {sorted(index.names_of(kind))}"
            )
    if ring is not None and ring not in (rings := _version_rings(index)):
        raise UsageError(f"--ring names no ring a version document declares: '{ring}'. Available: {sorted(rings)}")


def list_deployments(
    index: DocumentIndex,
    *,
    workspace: str | None = None,
    tenant: str | None = None,
    version: str | None = None,
    ring: str | None = None,
    deployable: bool = False,
) -> list[DeploymentSummary]:
    """Every deployment document, partial bases included and marked (docs/design/vscode-integrations-policies-views.md V1).

    The filters compare against the resolved values and combine with AND; `deployable` drops partial bases.

    Raises:
        UsageError: `workspace`, `tenant`, `version` or `ring` names nothing that exists.
    """
    _require_known_filters(index, workspace=workspace, tenant=tenant, version=version, ring=ring)
    resolved, _ = resolve_deployment_chains(index)
    rows = []
    for entry in index.all_of(PlatformKind.DEPLOYMENT):
        raw = cast(AnyDeploymentModel, entry.model)
        deployment = deployment_of(entry, resolved)
        # A template that did not resolve (a template base) is listed as written, `${param:}` tokens and all.
        spec = deployment.spec.model_dump() if deployment is not None else raw.spec.model_dump()
        written = spec.get("version")
        versions = tuple(version_name_list(written if isinstance(written, (str, list)) else None))
        promotion = _tagged_promotion(index, versions)
        row = DeploymentSummary(
            name=entry.ref.name,
            workspace=_text(spec.get("workspace")),
            extends=raw.spec.extends,
            tenant=_text(spec.get("tenant")),
            versions=versions,
            ring=promotion.ring if promotion is not None else None,
            order=promotion.order if promotion is not None else None,
            wave=promotion.wave if promotion is not None else None,
            environments=tuple(str(item) for item in spec.get("environments") or ()),
            partial=bool(raw.spec.partial),
            source=str(entry.source),
        )
        if deployable and row.partial:
            continue
        wanted = ((workspace, row.workspace), (tenant, row.tenant), (ring, row.ring))
        if any(want is not None and want != got for want, got in wanted):
            continue
        if version is not None and version not in row.versions:
            continue
        rows.append(row)
    return rows


def first_tagged_version(index: DocumentIndex, names: Sequence[str]) -> IndexEntry | None:
    """The first version document of `names` tagged with a ring: the slot a deployment listing `names` is in
    (docs/design/version-composition.md V9; disagreeing tags are `version_ring_conflict` in `strata validate`). The one
    rule `deploy list` and the promotion view share."""
    for name in names:
        entry = index.get(PlatformKind.VERSION, name)
        promotion = cast(VersionModel, entry.model).spec.promotion if entry is not None else None
        if entry is not None and promotion is not None and promotion.ring is not None:
            return entry
    return None


def _tagged_promotion(index: DocumentIndex, names: tuple[str, ...]) -> VersionPromotionModel | None:
    """The ring of a deployment listing `names` (`first_tagged_version()`), or `None`."""
    entry = first_tagged_version(index, names)
    return cast(VersionModel, entry.model).spec.promotion if entry is not None else None


def _text(value: Any) -> str | None:
    """A summary field as text: `None` stays `None` (a template may hold anything as written)."""
    return None if value is None else str(value)


def deployment_workspace(index: DocumentIndex, deployment: DeploymentModel) -> WorkspaceModel | None:
    """The workspace `deployment` names, or `None` when it names none or one not in the index.

    Never raises: validation and the audit manifest skip a missing workspace (the reference walk reports
    it); `value_controller.resolve_deployment_workspace()` is the raising form for commands.
    """
    if not deployment.spec.workspace:
        return None
    entry = index.get(PlatformKind.WORKSPACE, deployment.spec.workspace)
    return cast(WorkspaceModel, entry.model) if entry is not None else None


def resolve_deployment_chains(index: DocumentIndex) -> tuple[dict[str, DeploymentModel], Diagnostics]:
    """`resolve_deployments()`, the merged models only: what every caller before parameter sets needed.

    Args:
        index: The loaded `DocumentIndex`.

    Returns:
        `(resolved, diagnostics)`, `resolved` mapping each deployable deployment's name to its merged model.
    """
    resolved, diagnostics = resolve_deployments(index)
    return {name: deployment.model for name, deployment in resolved.items()}, diagnostics


def resolve_deployments(
    index: DocumentIndex, names: Collection[str] | None = None
) -> tuple[dict[str, ResolvedDeployment], Diagnostics]:
    """Resolve every deployment's `extends` chain into a complete document.

    Args:
        index: The loaded `DocumentIndex`. Assumes Phase 1 already passed —
            same precondition as `run_semantic_checks`.
        names: Resolve only these deployments (`strata render`): their chains and their findings, and no
            `param_unused`, which is about the whole solution. `None` resolves every deployment.

    Returns:
        `(resolved, diagnostics)`. `resolved` maps a deployment's own name to
        its fully-merged model — present for every deployment whose own
        document is not `partial: true`, whether or not it used `extends` at
        all (a plain deployment resolves to itself). A `partial: true`
        document is deliberately **not** in `resolved`, whether it is a root
        base or an intermediate link: it is not deployable, so the other
        checks have nothing to say about it — logged at debug, not reported
        as a finding. A deployment whose `${param:}` tokens cannot all be
        substituted is not in `resolved` either; each token is reported
        (`param_missing`, `param_not_scalar`) against the document that holds
        it, naming the deployment it was resolved for.
    """
    diagnostics = Diagnostics()
    chains: dict[str, tuple[str, ...] | None] = {}
    poisoned: set[str] = set()
    specs: dict[tuple[str, tuple[tuple[str, tuple[str, ...]], ...]], _MergedSpec] = {}
    resolved: dict[str, ResolvedDeployment] = {}
    reported_once: set[tuple[str, str, str]] = set()

    for entry in index.all_of(PlatformKind.DEPLOYMENT):
        name = entry.ref.name
        if names is not None and name not in names:
            continue
        deployment = cast(AnyDeploymentModel, entry.model)

        chain = chain_of(entry, index, chains, poisoned, diagnostics)
        if chain is None:
            continue  # a cycle (reported) or a missing ancestor (validate_references reports it on spec.extends)

        if deployment.spec.partial:
            log.debug("deployment base has no consumers", name=name, source=str(entry.source))
            continue

        param_sets = chain_param_sets(PlatformKind.DEPLOYMENT, chain, index)
        if param_sets is None:
            continue  # names a parameter set that does not exist: validate_references reports it on meta.params
        params = merge_param_values(param_sets, set_values(param_sets, index))
        merged = _merged_spec(chain, param_sets, params, index, specs)
        for holder, source, problem in merged.findings + merged.problems:
            if not problem.per_leaf:
                if (holder, problem.location, problem.message) in reported_once:
                    continue
                reported_once.add((holder, problem.location, problem.message))
            diagnostics.error(
                f"{holder} {problem.location}: {problem.message}" + (f" (for {name})" if problem.per_leaf else ""),
                source=source,
                location=problem.location,
                code=problem.code,
                # Found in the holder's text but computed from this leaf's values: a scoped run judges it by the
                # leaf (docs/design/scoped-validation.md, "A finding computed for another document").
                subject=str(entry.source) if problem.per_leaf else None,
            )
        if merged.problems:
            continue

        merged_dict = _merge_tenant_defaults(merged.spec, index)

        try:
            merged_model = DeploymentModel.model_validate({"meta": deployment.meta.model_dump(), "spec": merged_dict})
        except ValidationError as exc:
            diagnostics.extend(
                diagnostics_from_validation_error(exc), source=str(entry.source), document=str(entry.ref)
            )
            continue

        diagnostics.extend(check_name_rules(index, entry, chain, params, param_sets))

        resolved[name] = ResolvedDeployment(model=merged_model, params=params, param_sets=param_sets, chain=chain)

    if names is None:
        diagnostics.extend(_unused_values(index, chains))
    return resolved, diagnostics


def _merged_spec(
    chain: tuple[str, ...],
    param_sets: ParamSets,
    params: dict[str, dict[str, Any]],
    index: DocumentIndex,
    cache: dict[tuple[str, tuple[tuple[str, tuple[str, ...]], ...]], _MergedSpec],
) -> _MergedSpec:
    """The merged spec of `chain` (leaf first), each document substituted with `params` before it is merged.

    Memoised per (name, sets named): a base shared by several leaves (a diamond) is folded once per choice of
    parameter sets, not once per descendant. The sets determine the values, so they are the whole key.
    """
    name = chain[0]
    key = (name, tuple(sorted(param_sets.items())))
    if key in cache:
        return cache[key]

    entry = require(index, PlatformKind.DEPLOYMENT, name)
    document = cast(AnyDeploymentModel, entry.model)
    origins: dict[str, ParamOrigin] = {}
    own, own_problems = substitute_params(
        document.spec.model_dump(exclude_none=True, exclude_unset=True), params, param_sets, "spec", origins
    )
    own_findings: list[ParamProblem] = []
    if isinstance(document, DeploymentTemplateModel) and not own_problems:
        describe = _OriginText(origins, param_sets, set_values(param_sets, index))
        own, own_problems, own_findings = _validate_substituted(own, index, describe)
    source = str(entry.source)
    problems = tuple((name, source, problem) for problem in own_problems)
    findings = tuple((name, source, finding) for finding in own_findings)

    if len(chain) == 1:
        result = _MergedSpec(spec=own, problems=problems, findings=findings)
    else:
        base = _merged_spec(chain[1:], param_sets, params, index, cache)
        result = _MergedSpec(
            spec=merge_deployment_specs(base.spec, own),
            problems=base.problems + problems,
            findings=base.findings + findings,
        )
    cache[key] = result
    return result


def _bracketed(location: str) -> str:
    """A model's dotted location (`environments.1`) as substitution writes one (`spec.environments[1]`)."""
    path = "spec"
    for part in location.split(".") if location else ():
        path += f"[{part}]" if part.isdigit() else f".{part}"
    return path


class _OriginText:
    """Says where a substituted value of one template document came from, for a finding at that location."""

    def __init__(
        self, origins: dict[str, ParamOrigin], param_sets: ParamSets, set_values: dict[str, dict[str, Any]]
    ) -> None:
        self.origins = origins
        self.param_sets = param_sets
        self.set_values = set_values

    def supplier(self, role: str, key: str) -> str:
        """The parameter set the value of `role.key` comes from: the last one of the role that holds it."""
        return value_supplier(self.param_sets, self.set_values, role, key)

    def of(self, location: str) -> str | None:
        """`from 'hub-${param:spoke.hub}-env': spoke.hub = 'hub9' (spoke-acme-001)`, or `None` if nothing was
        substituted at `location` (`spec.environments[1]`)."""
        origin = self.origins.get(location)
        if origin is None:
            return None
        reads = ", ".join(
            f"{read.role}{'.' + read.key if read.key else ''} = {read.value!r} ({self.supplier(read.role, read.key)})"
            for read in origin.reads
        )
        return f"from {origin.text!r}: {reads}"


def _validate_substituted(
    spec: dict[str, Any], index: DocumentIndex, describe: _OriginText
) -> tuple[dict[str, Any], list[ParamProblem], list[ParamProblem]]:
    """A template's spec, substituted: validated as the spec it now is, dumped as a loaded document's would be, and
    its references checked.

    What the loader and the reference walk do for every other deployment, done per instance
    (docs/design/parameter-sets.md, "Templates are validated per instance"): the dump normalises the spec, so it
    merges like any other. Each finding is located in the template and says which values made the field what it
    is. A reference the template writes without a token is not per leaf: it is the same for every deployment.

    Returns:
        `(spec, problems, findings)`: problems stop the deployment resolving, findings do not.
    """
    try:
        model = DeploymentSpecModel.model_validate(spec)
    except ValidationError as exc:
        problems = []
        for finding in diagnostics_from_validation_error(exc).errors:
            location = _bracketed(finding.location or "")
            origin = describe.of(location)
            problems.append(
                ParamProblem(
                    location=location,
                    message=f"invalid after ${{param:}} substitution: {finding.message}"
                    + (f", {origin}" if origin else ""),
                    code=finding.code or "invalid_value",
                )
            )
        return spec, problems, []

    findings = []
    for location, message in unresolved_references(index, model):
        bracketed = _bracketed(location)
        origin = describe.of(bracketed)
        findings.append(
            ParamProblem(
                location=bracketed,
                message=f"{message}, {origin}" if origin else message,
                code="unknown_reference",
                per_leaf=origin is not None,
            )
        )
    return model.model_dump(exclude_none=True, exclude_unset=True), [], findings


def _unused_values(index: DocumentIndex, chains: Mapping[str, tuple[str, ...] | None]) -> Diagnostics:
    """Rule 12: an `info` finding (`param_unused`) per top-level key of a parameter set that no document reads.

    A key is read when a document of some chain (of a deployment, an environment or a tenant) holds
    `${param:<role>.<key>...}` (in its spec or `meta.name_rule`) and that chain names the set under `<role>`;
    `${param:<role>}` alone reads every key. A `${value:parameterset.<name>.spec.values.<key>...}` token in any
    document reads `<key>` of that set too (`_value_token_reads()`). A set nothing names or reads gets one finding
    of its own. Info, not a warning: `validate --strict` fails on warnings, and a values file holding more than one
    deployment reads is normal (a spoke's set serves seven deployments).

    `chains` are the deployment chains; environment and tenant chains are walked here, as written.
    """
    reads_of: dict[tuple[PlatformKind, str], set[tuple[str, tuple[str, ...]]]] = {}

    def reads(kind: PlatformKind, name: str) -> set[tuple[str, tuple[str, ...]]]:
        if (kind, name) not in reads_of:
            document: Any = require(index, kind, name).as_written
            reads_of[(kind, name)] = param_reads_in(document.spec.model_dump(exclude_none=True)) | param_reads_in(
                document.meta.name_rule or ""
            )
        return reads_of[(kind, name)]

    named: set[str] = set()
    read_whole: set[str] = set()
    read_keys: dict[str, set[str]] = {}
    for kind, chain in _all_chains(index, chains):
        sets = chain_param_sets(kind, chain, index)
        if sets is None:
            continue
        for names in sets.values():
            named.update(names)
        for role, path in set().union(*(reads(kind, name) for name in chain)):
            for set_name in sets.get(role, ()):
                if path:
                    read_keys.setdefault(set_name, set()).add(path[0])
                else:
                    read_whole.add(set_name)
    value_whole, value_keys = _value_token_reads(index)
    read_whole |= value_whole
    for set_name, keys in value_keys.items():
        read_keys.setdefault(set_name, set()).update(keys)
    named |= value_whole | set(value_keys)

    diagnostics = Diagnostics()
    for entry in index.all_of(PlatformKind.PARAMETERSET):
        name = entry.ref.name
        if name not in named:
            diagnostics.info(
                f"Parameter set '{name}' is named in no document's meta.params and read by no "
                "${value:parameterset...} token, so none of its values is read.",
                source=str(entry.source),
                document=str(entry.ref),
                location="meta.name",
                code="param_unused",
            )
            continue
        if name in read_whole:
            continue
        for key in cast(ParameterSetModel, entry.model).spec.values:
            if key not in read_keys.get(name, set()):
                diagnostics.info(
                    f"Parameter set '{name}': value '{key}' is read by no document (no ${{param:<role>.{key}}} in "
                    f"a chain that names this set under that role, and no ${{value:parameterset.{name}.spec.values."
                    f"{key}}}).",
                    source=str(entry.source),
                    document=str(entry.ref),
                    location=f"spec.values.{key}",
                    code="param_unused",
                    fixes=(
                        Fix(title=f"Remove the value '{key}'", action=FixAction.REMOVE, location=f"spec.values.{key}"),
                    ),
                )
    return diagnostics


def _all_chains(
    index: DocumentIndex, deployment_chains: Mapping[str, tuple[str, ...] | None]
) -> list[tuple[PlatformKind, tuple[str, ...]]]:
    """Every resolvable chain of a kind that names parameter sets: the deployments' as given, the others walked."""
    found = [(PlatformKind.DEPLOYMENT, chain) for chain in deployment_chains.values() if chain is not None]
    for kind in _PARAM_KINDS[1:]:
        cache: dict[str, tuple[str, ...] | None] = {}
        for entry in index.all_of(kind):
            try:
                chain = resolve_chain(kind, entry.ref.name, index, cache, set(), visiting=[])
            except CircularExtendsError:
                continue  # reported when the solution loaded
            if chain is not None:
                found.append((kind, chain))
    return found


def _value_token_reads(index: DocumentIndex) -> tuple[set[str], dict[str, set[str]]]:
    """The parameter-set values `${value:parameterset.<name>.spec.values.<key>...}` tokens read, in any document.

    Returns `(sets read whole, set -> top-level keys read)`. A token that stops above a key
    (`${value:parameterset.<name>.spec.values}`) reads the set whole; `${value:}` rejects it as not a single value,
    but the author clearly uses the set, so it is not reported unused on top.
    """
    whole: set[str] = set()
    keys: dict[str, set[str]] = {}

    def strings(node: Any) -> Iterator[str]:
        if isinstance(node, str):
            yield node
        elif isinstance(node, dict):
            for child in node.values():
                yield from strings(child)
        elif isinstance(node, list):
            for child in node:
                yield from strings(child)

    for entry in index.all():
        dumped = entry.model.model_dump(by_alias=True, mode="json")
        dumped.pop("meta", None)  # as `${value:}` resolution itself: a token in meta is never resolved
        for text in strings(dumped):
            for kind, key in extract_value_tokens(text):
                segments = key.split(".")
                if kind != "value" or segments[0] != PlatformKind.PARAMETERSET.value or len(segments) < 2:
                    continue
                if len(segments) >= 5 and segments[2:4] == ["spec", "values"]:
                    keys.setdefault(segments[1], set()).add(segments[4])
                else:
                    whole.add(segments[1])
    return whole, keys


def deployment_of(entry: IndexEntry, resolved: Mapping[str, DeploymentModel]) -> DeploymentModel | None:
    """The deployment checks read for `entry`: its resolved model, else its own document, else `None`.

    `None` is a template that did not resolve: a template base no leaf completes on its own, or a leaf whose
    values are missing (already reported). Its spec is not a valid deployment as written, so a check skips it, as
    it skips what a partial base lacks; the leaves that use it are checked resolved.
    """
    found = resolved.get(entry.ref.name)
    if found is not None:
        return found
    return entry.model if isinstance(entry.model, DeploymentModel) else None


def _merge_tenant_defaults(spec_dict: dict[str, Any], index: DocumentIndex) -> dict[str, Any]:
    """Fold a tenant's `properties`/`custom`/`environments` in as a base
    layer under the deployment's own (ADR-0024) — deployment always wins on
    a key conflict, same `merge_deployment_specs()` semantics `extends`
    already uses. Applied *after* `extends` resolution, not before:
    `spec_dict["tenant"]` is already the deployment's own final value by
    this point, however many `extends` links deep it came from — tenant is
    one further outer layer, underneath the already-fully-resolved dict.

    Only `environments`/`properties`/`custom` travel from the tenant, not
    its whole spec — `display_name`/`geographies`/`onboarded` are
    tenant-identity fields with no `DeploymentSpecModel` equivalent to
    merge into.

    A missing/unresolvable `tenant` reference silently no-ops — the same
    treatment `_resolve_chain()` gives a missing `extends` ancestor;
    `validate_references` is the layer that reports a bad `spec.tenant`.
    """
    tenant_name = spec_dict.get("tenant")
    if not tenant_name:
        return spec_dict
    tenant_entry = index.get(PlatformKind.TENANT, tenant_name)
    if tenant_entry is None:
        return spec_dict
    tenant = tenant_entry.model
    if not isinstance(tenant, TenantModel):
        return spec_dict  # a tenant template that did not resolve: reported when the solution loaded
    tenant_base = {
        "environments": tenant.spec.environments or [],
        "properties": tenant.spec.properties or {},
        "custom": tenant.spec.custom or {},
    }
    return merge_deployment_specs(tenant_base, spec_dict)
