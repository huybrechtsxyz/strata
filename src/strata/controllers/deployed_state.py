#!/usr/bin/env python3
"""`strata deploy status`: which deployments do not run the pins they are pinned to (docs/design/deployed-state.md).

Reads the git audit sink, as `strata audit status` does, and compares each deployment's last complete, successful
deploy (its manifest's `pins`, recorded since strata 2.15) with the pins it has now.

- **Which record counts** (D1): the newest manifest that is a deploy, a success and not restricted by `--stage` or
  `--scope`. A newer successful, complete destroy makes the deployment `destroyed`. Anything newer than the record
  that decides is the last attempt (D6), shown and never counted.
- **The layout is the index** (D3): a record sits at `<prefix>/<deployment>/<yyyymmdd-hhmmss>/_manifest.json`, so
  the folders are listed and each deployment's records are parsed newest first, only until the deciding one. A
  folder name that is not a timestamp, or a manifest whose `deployment` is not its folder's, means the layout cannot
  be trusted: the read falls back to parsing every manifest, as `audit status` does.
- **What "pinned now" means** (D4): for a deploy that took its documents from `--pin`, those documents as they are
  now, since the pipeline passes the same `--pin` again; otherwise what the deployment lists now, which its next
  deploy uses. Either way limited to the targets the deployment uses, the set `version.yaml` holds.
"""

from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from strata.controllers.audit_read import read_sink_checkout, readable_sink
from strata.controllers.deployment_records import (
    LastAttempt,
    PinDifference,
    decide,
    deployed_pins,
    last_attempt,
    pin_differences,
)
from strata.controllers.deployment_resolution import deployment_of, list_deployments, resolve_deployment_chains
from strata.controllers.pinnable_targets import TargetCache, pinnable_targets
from strata.controllers.promotion_controller import check_key_patterns, select_keys
from strata.controllers.sink_records import SinkRecords
from strata.controllers.solution_context import SolutionContext
from strata.controllers.version_composition import compose_versions, deployment_version
from strata.models.audit_manifest_model import DeploymentManifestModel
from strata.models.common_models import PlatformKind
from strata.models.deployment_model import DeploymentModel
from strata.models.version_model import pin_key
from strata.utils.diagnostics import Diagnostics
from strata.utils.errors import UsageError

State = Literal["current", "behind", "never", "destroyed", "unknown"]


@dataclass(frozen=True)
class DeployedStateRow:
    """One deployment's state (D4)."""

    deployment: str
    workspace: str | None
    ring: str | None
    state: State
    reason: str | None = None
    deployed_at: str | None = None
    deployed_by: str | None = None
    execution_id: str | None = None
    differences: tuple[PinDifference, ...] = ()
    last_attempt: LastAttempt | None = None
    #: The pins the deciding deploy recorded, `category/target -> value`; `None` when there is none to compare.
    deployed: dict[str, str] | None = None
    #: The `category/target` keys the deployment uses (`pinnable_targets()`).
    used: frozenset[str] = frozenset()
    #: Deploys or destroys newer than the deciding record that did not succeed (P8 of ai-output-review.md).
    failed_since: int = 0
    #: The newest of those: the last attempt, or older than it when a restricted run succeeded after it.
    last_failure: LastAttempt | None = None
    #: The AI's probable cause of `last_failure`, when its record kept an explanation (`_explain.json`, P5).
    explanation_cause: str | None = None


@dataclass(frozen=True)
class DeployedCount:
    """How many of the deployments that use a pin run its value (`promote status --deployed`, D7).

    `others` names each deployment that does not, with what it runs instead (its deployed value, or "not pinned") or
    its state when there is nothing to compare (`never`, `unknown`, `destroyed`).
    """

    running: int
    total: int
    others: tuple[tuple[str, str], ...] = ()

    def text(self) -> str:
        """`3/3`, or `2/3 (qas-wingtip: never)`."""
        named = ", ".join(f"{deployment}: {what}" for deployment, what in self.others)
        return f"{self.running}/{self.total}" + (f" ({named})" if named else "")


def count_deployed(
    key: str, value: str, deployments: Iterable[str], states: Mapping[str, DeployedStateRow]
) -> DeployedCount:
    """Of `deployments` (a promotion row's), those that use `key` and run `value` according to `states`.

    A deployment that does not use `key`, or is not in `states`, is not counted: the promotion view lists every pin of
    a slot's own document against every deployment of the slot, but only some use each target.
    """
    running = 0
    total = 0
    others: list[tuple[str, str]] = []
    for deployment in deployments:
        row = states.get(deployment)
        if row is None or key not in row.used:
            continue
        total += 1
        if row.deployed is None:
            others.append((deployment, row.state))
        elif row.deployed.get(key) == value:
            running += 1
        else:
            others.append((deployment, row.deployed.get(key, "not pinned")))
    return DeployedCount(running=running, total=total, others=tuple(others))


@dataclass
class DeployedState:
    """`deploy status`'s result. `parsed` counts the manifests read, for the cost the layout index saves."""

    rows: list[DeployedStateRow]
    diagnostics: Diagnostics = field(default_factory=Diagnostics)
    parsed: int = 0
    #: The sink read, as `<remote> (<branch>)`, for the overview's header (P8).
    sink: str = ""

    @property
    def behind(self) -> list[str]:
        """The deployments to redeploy: `behind` or `never`."""
        return [row.deployment for row in self.rows if row.state in ("behind", "never")]


def deployed_state(
    context: SolutionContext,
    deployment: str | None = None,
    *,
    workspace: str | None = None,
    ring: str | None = None,
    keys: Sequence[str] = (),
) -> DeployedState:
    """Compare each selected deployment's last complete, successful deploy with its pins now.

    The checks that need no I/O run first: the `--key` patterns, the deployment and filters, and the readable sink.

    Raises:
        UsageError: An unknown `--key` category, an unknown deployment or filter value, or no (or several) readable
            audit sinks.
        AuditReadError: The sink's remote cannot be synced.
    """
    check_key_patterns(keys)
    index = context.controller.index
    if deployment is not None and index.get(PlatformKind.DEPLOYMENT, deployment) is None:
        raise UsageError(f"Unknown deployment '{deployment}'.")
    summaries = [
        row
        for row in list_deployments(index, workspace=workspace, ring=ring, deployable=True)
        if row.workspace is not None and (deployment is None or row.name == deployment)
    ]
    sink = readable_sink(context)

    resolved, _ = resolve_deployment_chains(index)
    cache = TargetCache()
    selected: list[tuple[str, str | None, str | None, DeploymentModel, frozenset[str]]] = []
    for summary in summaries:
        entry = index.get(PlatformKind.DEPLOYMENT, summary.name)
        model = deployment_of(entry, resolved) if entry is not None else None
        if model is None:
            continue
        used = frozenset(pin_key(category, target) for category, target in pinnable_targets(index, model, cache))
        if keys and not select_keys(keys, used).keys:
            continue  # D4: a deployment the key does not concern is not a row
        selected.append((summary.name, summary.workspace, summary.ring, model, used))

    result = DeployedState(rows=[], sink=f"{sink.remote} ({sink.branch})")
    checkout = read_sink_checkout(context, sink, deployment, result.diagnostics)
    records = SinkRecords(
        checkout / sink.path if checkout is not None else None,
        result.diagnostics,
        full_read_code="deploy_status_full_read",
    )
    indexed = not records.full_read
    result.rows = [_row(context, *item, keys, records) for item in selected]
    if indexed and records.full_read:
        # A manifest in another deployment's folder was found part-way: the rows decided before it trusted a layout
        # that does not hold, so every row is decided again from the full read.
        result.rows = [_row(context, *item, keys, records) for item in selected]
    result.parsed = records.parsed
    return result


def _row(
    context: SolutionContext,
    name: str,
    workspace: str | None,
    ring: str | None,
    model: DeploymentModel,
    used: frozenset[str],
    keys: Sequence[str],
    records: SinkRecords,
) -> DeployedStateRow:
    decision = _decide(records, name)
    deciding = decision.deciding

    def row(
        state: State,
        *,
        reason: str | None = None,
        differences: tuple[PinDifference, ...] = (),
        deployed: dict[str, str] | None = None,
    ) -> DeployedStateRow:
        return DeployedStateRow(
            deployment=name,
            workspace=workspace,
            ring=ring,
            state=state,
            reason=reason,
            deployed_at=(deciding.completed_at or deciding.started_at) if deciding is not None else None,
            deployed_by=deciding.deployed_by if deciding is not None else None,
            execution_id=deciding.execution_id if deciding is not None else None,
            differences=differences,
            last_attempt=decision.last_attempt,
            deployed=deployed,
            used=used,
            failed_since=decision.failed_since,
            last_failure=decision.last_failure,
            explanation_cause=decision.cause,
        )

    if deciding is None:
        return row("never")
    if deciding.action == "destroy":
        return row("destroyed")
    deployed = deployed_pins(deciding)
    if isinstance(deployed, str):
        return row("unknown", reason=deployed)
    pinned = _pinned_now(context, model, deciding, used)
    if isinstance(pinned, str):
        return row("unknown", reason=pinned, deployed=deployed)

    compared = set(deployed) | set(pinned)
    differences = pin_differences(deployed, pinned, select_keys(keys, compared).keys if keys else compared)
    return row("behind" if differences else "current", differences=differences, deployed=deployed)


def _pinned_now(
    context: SolutionContext, model: DeploymentModel, manifest: DeploymentManifestModel, used: frozenset[str]
) -> dict[str, str] | str:
    """The pins the deployment has now on the targets it uses, or why they cannot be known (the `unknown` reason).

    A `--pin` deploy is compared with the documents it was given, as they are now; any other with what the deployment
    lists now (D4)."""
    index = context.controller.index
    by_pin = manifest.pinned_by == "--pin"
    names = list(manifest.versions or []) if by_pin else model.spec.version_names()
    # Composition skips a missing document: comparing without it would show its pins as removed.
    missing = ", ".join(repr(document) for document in names if index.get(PlatformKind.VERSION, document) is None)
    if missing and by_pin:
        return f"version document {missing} of its last deploy no longer exists"
    if missing:
        return f"version document {missing} it lists does not exist"
    # strata validate reports the composition's findings
    version = compose_versions(index, names, label=model.meta.name)[0] if by_pin else deployment_version(index, model)
    if version is None:
        return {}
    return {
        pin_key(category, target): pin.version
        for category, target, pin in version.spec.pins.iter_pins()
        if pin_key(category, target) in used
    }


@dataclass(frozen=True)
class _Decision:
    """What a deployment's records say: the record that decides, the newer last attempt, and the failures since."""

    deciding: DeploymentManifestModel | None
    last_attempt: LastAttempt | None = None
    failed_since: int = 0
    last_failure: LastAttempt | None = None
    cause: str | None = None


def _decide(records: SinkRecords, deployment: str) -> _Decision:
    """The record that decides `deployment`'s state, the newer last attempt if any, how many deploys or destroys newer
    than the deciding record failed, the newest of those, and the AI's cause of it when its record explains it. The
    newest failure is not always the last attempt: a `--stage` run that succeeded may follow it. Only deploy and
    destroy records count: a record of another action says nothing about what runs."""
    seen: dict[int, DeploymentManifestModel] = {}

    def newest_first() -> Iterator[DeploymentManifestModel]:
        for manifest in records.newest_first(deployment):
            seen.setdefault(id(manifest), manifest)  # a fallback to the full read yields a record again
            yield manifest

    deciding, latest = decide(newest_first())
    if latest is None or latest is deciding:
        return _Decision(deciding)
    failures = [
        manifest
        for manifest in seen.values()
        if manifest is not deciding and manifest.action in ("deploy", "destroy") and manifest.status != "success"
    ]
    if not failures:
        return _Decision(deciding, last_attempt(latest))
    newest = max(failures, key=lambda manifest: datetime.fromisoformat(manifest.started_at))
    explanation = records.explanation_of(newest)
    return _Decision(
        deciding,
        last_attempt(latest),
        len(failures),
        last_attempt(newest),
        None if explanation is None else explanation.cause,
    )
