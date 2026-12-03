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

import os
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Literal

from strata.controllers.audit_read import read_manifest, read_sink_checkout, readable_sink
from strata.controllers.deployment_records import (
    EXPLAIN_JSON,
    MANIFEST_FILENAME,
    RECORD_FOLDER,
    RELATIVE_FILE,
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
from strata.controllers.solution_context import SolutionContext
from strata.controllers.version_composition import compose_versions, deployment_version
from strata.models.audit_manifest_model import DeploymentManifestModel, FailureExplanationModel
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
    #: The AI's probable cause of the last attempt, when its record kept an explanation (`_explain.json`, P5).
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
    records = _Records(checkout / sink.path if checkout is not None else None, result)
    indexed = not records.full_read
    result.rows = [_row(context, *item, keys, records) for item in selected]
    if indexed and records.full_read:
        # A manifest in another deployment's folder was found part-way: the rows decided before it trusted a layout
        # that does not hold, so every row is decided again from the full read.
        result.rows = [_row(context, *item, keys, records) for item in selected]
    return result


def _row(
    context: SolutionContext,
    name: str,
    workspace: str | None,
    ring: str | None,
    model: DeploymentModel,
    used: frozenset[str],
    keys: Sequence[str],
    records: "_Records",
) -> DeployedStateRow:
    deciding, last_attempt, failed_since, cause = records.decide(name)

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
            last_attempt=last_attempt,
            deployed=deployed,
            used=used,
            failed_since=failed_since,
            explanation_cause=cause,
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


class _Records:
    """The sink's records, read newest first per deployment through the folder layout (D3)."""

    def __init__(self, root: Path | None, result: DeployedState) -> None:
        self._result = result
        self._parsed: dict[Path, DeploymentManifestModel | None] = {}  # a fallback re-reads none of these
        self._folders: dict[str, list[Path]] = {}
        self._everything: dict[str, list[DeploymentManifestModel]] | None = None
        if root is None or not root.is_dir():
            self._everything = {}  # nothing pushed yet: every deployment is `never`
            return
        trusted = True
        for directory, _subdirs, files in os.walk(root):
            if MANIFEST_FILENAME not in files:
                continue
            folder = Path(directory)
            if not RECORD_FOLDER.match(folder.name):
                trusted = False
                break
            self._folders.setdefault(folder.parent.name, []).append(folder)
        if not trusted:
            self._read_everything(root, "a record's folder is not named <deployment>/<yyyymmdd-hhmmss>")
        else:
            self._root = root

    @property
    def full_read(self) -> bool:
        """Whether every manifest has been read: the layout could not be trusted, or nothing was pushed yet."""
        return self._everything is not None

    def decide(self, deployment: str) -> tuple[DeploymentManifestModel | None, LastAttempt | None, int, str | None]:
        """The record that decides `deployment`'s state, the newer last attempt if any, how many deploys or destroys
        newer than the deciding record failed, and the AI's cause of the last attempt when its record explains it.
        Only deploy and destroy records count: a record of another action says nothing about what runs."""
        seen: dict[int, DeploymentManifestModel] = {}

        def newest_first() -> Iterator[DeploymentManifestModel]:
            for manifest in self._newest_first(deployment):
                seen.setdefault(id(manifest), manifest)  # a fallback to the full read yields a record again
                yield manifest

        deciding, latest = decide(newest_first())
        if latest is None or latest is deciding:
            return deciding, None, 0, None
        failed = sum(
            1
            for manifest in seen.values()
            if manifest is not deciding and manifest.action in ("deploy", "destroy") and manifest.status != "success"
        )
        return deciding, last_attempt(latest), failed, self._cause(latest)

    def _cause(self, manifest: DeploymentManifestModel) -> str | None:
        """The `cause` of the explanation `manifest` references, read from beside it; `None` when there is none or
        it cannot be read (the overview is shown without it)."""
        if manifest.explanation is None or not RELATIVE_FILE.match(manifest.explanation.path):
            return None
        path = next((path for path, parsed in self._parsed.items() if parsed is manifest), None)
        if path is None:
            return None
        try:
            explanation = FailureExplanationModel.model_validate_json(
                (path.parent / EXPLAIN_JSON).read_text(encoding="utf-8")
            )
        except (OSError, ValueError):
            return None
        return explanation.cause

    def _newest_first(self, deployment: str) -> Iterable[DeploymentManifestModel]:
        if self._everything is not None:
            yield from self._everything.get(deployment, [])
            return
        for folder in sorted(self._folders.get(deployment, []), key=lambda path: path.name, reverse=True):
            manifest = self._parse(folder / MANIFEST_FILENAME)
            if manifest is None:
                continue
            if manifest.deployment != deployment:
                self._read_everything(
                    self._root, f"{folder / MANIFEST_FILENAME} records deployment '{manifest.deployment}'"
                )
                yield from self._everything_for(deployment)
                return
            yield manifest

    def _everything_for(self, deployment: str) -> list[DeploymentManifestModel]:
        assert self._everything is not None
        return self._everything.get(deployment, [])

    def _read_everything(self, root: Path, why: str) -> None:
        """Parse every manifest, as `audit status` does, and group them per deployment, newest first."""
        if self._everything is not None:
            return
        self._result.diagnostics.info(
            f"The audit sink's layout could not be used as an index ({why}); every record was read instead.",
            code="deploy_status_full_read",
        )
        grouped: dict[str, list[DeploymentManifestModel]] = {}
        for path in sorted(root.rglob(MANIFEST_FILENAME)):
            manifest = self._parse(path)
            if manifest is not None:
                grouped.setdefault(manifest.deployment, []).append(manifest)
        for manifests in grouped.values():
            manifests.sort(key=lambda m: datetime.fromisoformat(m.started_at), reverse=True)
        self._everything = grouped

    def _parse(self, path: Path) -> DeploymentManifestModel | None:
        """Parse `path` once, as `audit status` does: a full read after an indexed start neither parses a record again
        nor warns about an unreadable one twice."""
        if path not in self._parsed:
            self._result.parsed += 1
            self._parsed[path] = read_manifest(path, self._result.diagnostics)
        return self._parsed[path]
