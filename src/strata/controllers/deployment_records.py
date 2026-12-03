#!/usr/bin/env python3
"""What a deployment's audit records say, read from the manifests alone: no sink, no solution, no I/O.

Shared by `strata deploy status` (`deployed_state.py`, docs/design/deployed-state.md) and the deployment README a git
sink writes (`deployment_readme.py`, docs/design/audit-trail.md, "The deployment README"). Both decide the same way:

- **Which record counts** (D1): the newest manifest that is a deploy or a destroy, a success and not restricted by
  `--stage` or `--scope`. Records of another action say nothing about what runs.
- **The last attempt** (D6): the newest deploy or destroy, when it is not the record that decides.
- **The deployed pins** (D2): the manifest's `pins`, recorded since strata 2.15.

Kept apart from `audit_read.py`, which imports `audit_run.py`, so `audit_push.py` can use it without a cycle.
"""

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from packaging.version import InvalidVersion, Version

from strata.models.audit_manifest_model import DeploymentManifestModel

#: A run's record in a sink or `.strata/audit`: `<prefix>/<deployment>/<yyyymmdd-hhmmss>/_manifest.json`
#: (docs/design/audit-trail.md, "Path resolution"). Written by `audit_run.py`, read back by every reader of the sink.
MANIFEST_FILENAME = "_manifest.json"
#: The run's metrics beside its manifest (`audit_metrics_model.py`): its `error_category` among them.
METRICS_FILENAME = "_metrics.json"
#: The name of a record's folder, which the layout index (deployed-state.md, D3) and the deployment README list.
RECORD_FOLDER = re.compile(r"^\d{8}-\d{6}$")
#: The AI's explanation of a failed run, beside its manifest (docs/design/ai-output-review.md, P5).
EXPLAIN_MARKDOWN = "_explain.md"
EXPLAIN_JSON = "_explain.json"
#: A file name a manifest references beside itself that is safe to open or link: no folder, no Markdown or URL syntax.
RELATIVE_FILE = re.compile(r"^[A-Za-z0-9_.-]+$")
#: The first strata release whose manifests record `pins` (docs/design/deployed-state.md, D2). Written without its
#: patch number, which `Version` treats as zero, so `test_strata_version_is_not_duplicated_in_source` does not take
#: this fixed threshold for a copy of the current version while that release is current.
PINS_RECORDED_SINCE = Version("2.15")


@dataclass(frozen=True)
class PinDifference:
    """One key on which two sets of pins differ: `deployed` (the older, or what runs) and `pinned` (the newer)."""

    key: str
    deployed: str | None
    pinned: str | None

    @property
    def mark(self) -> str:
        """`~` a changed value, `+` a pin added, `-` one removed."""
        if self.deployed is None:
            return "+"
        if self.pinned is None:
            return "-"
        return "~"


@dataclass(frozen=True)
class LastAttempt:
    """A record newer than the one that decided the state: a failed, partial or restricted run (D6)."""

    action: str
    status: str
    started_at: str
    failed_step: str | None
    stages: tuple[str, ...] = ()
    scopes: tuple[str, ...] = ()

    @property
    def restricted(self) -> bool:
        return bool(self.stages or self.scopes)


def failed_step(manifest: DeploymentManifestModel) -> str | None:
    """The step a failed or partial run stopped at: its first failed stage (docs/design/audit-trail.md, "Stages").
    `None` for a run without one, including a record written before stages were."""
    return next((stage.name for stage in manifest.stages or [] if stage.status == "failed"), None)


def last_attempt(manifest: DeploymentManifestModel) -> LastAttempt:
    """`manifest` as a last attempt: what it did, how it ended, where it stopped and how it was restricted."""
    restricted = manifest.restricted
    return LastAttempt(
        action=manifest.action,
        status=manifest.status,
        started_at=manifest.started_at,
        failed_step=failed_step(manifest),
        stages=tuple(restricted.stages or ()) if restricted is not None else (),
        scopes=tuple(restricted.scopes or ()) if restricted is not None else (),
    )


def counts(manifest: DeploymentManifestModel) -> bool:
    """Whether `manifest` can decide what runs: a complete, successful deploy or destroy (D1)."""
    return manifest.action in ("deploy", "destroy") and manifest.status == "success" and manifest.restricted is None


def decide(
    newest_first: Iterable[DeploymentManifestModel],
) -> tuple[DeploymentManifestModel | None, DeploymentManifestModel | None]:
    """The record that decides what runs, and the newest deploy or destroy (D1, D6).

    Stops reading at the deciding record, so a caller that parses lazily parses only what it needs. The second value
    is the deciding record itself when nothing newer was attempted; compare by identity to tell.
    """
    latest: DeploymentManifestModel | None = None
    for manifest in newest_first:
        if manifest.action not in ("deploy", "destroy"):
            continue
        latest = latest or manifest
        if counts(manifest):
            return manifest, latest
    return None, latest


def deployed_pins(manifest: DeploymentManifestModel) -> dict[str, str] | str:
    """The pins `manifest` records, or why there are none to compare (the `unknown` reason)."""
    if manifest.pins is not None:
        return {key: pin.value for key, pin in manifest.pins.items()}
    if manifest.versions is not None:
        return "its deploy recorded its version documents but not their pins: the build's version.yaml was missing"
    try:
        recorded_by = Version(manifest.version or "")
    except InvalidVersion:
        recorded_by = None
    if recorded_by is None or recorded_by < PINS_RECORDED_SINCE:
        return (
            f"its last deploy was recorded by strata {manifest.version or 'of an unknown version'}; deploys record "
            f"their pins since strata {PINS_RECORDED_SINCE}: deploy it once to record them"
        )
    return {}  # a deploy without a version: nothing was pinned


def pin_differences(
    before: Mapping[str, str], after: Mapping[str, str], keys: Iterable[str] | None = None
) -> tuple[PinDifference, ...]:
    """The keys on which `before` and `after` differ, sorted; only `keys` when given."""
    compared = set(before) | set(after) if keys is None else set(keys)
    return tuple(
        PinDifference(key, before.get(key), after.get(key))
        for key in sorted(compared)
        if before.get(key) != after.get(key)
    )
