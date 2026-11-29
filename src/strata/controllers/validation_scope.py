#!/usr/bin/env python3
"""What a run scoped to some deployments needs (docs/work/scoped-validation.md).

A command that names a deployment fails only on the documents that deployment needs. This module works out which
those are; applying the scope to a run's findings is `SolutionContext`'s job.

The scope of some deployments is:

1. the deployments themselves;
2. everything they reach, transitively: every named reference (`build_reference_graph()`), each resolved
   deployment's own references and `${value:}` tokens, and what an environment or tenant named before resolution
   (its `extends` base and parameter sets) — the walk `document_unreferenced` uses, started from the selected
   deployments, partial or not;
3. every document of a kind that applies by type, never by name (`SOLUTION_WIDE_KINDS`), and the manifest.

A finding is in the scope when it names no file (it is about the solution as a whole: the promotion and ring
checks across a workspace), or when its file, or one of its `related` files, holds a document in the scope.
Matching by file is deliberately coarse: a finding on another document in the same file is kept too.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from strata.controllers.document_reachability import Node, reference_edges, walk_references
from strata.controllers.solution_controller import DocumentIndex, FailedDocument
from strata.models.common_models import PlatformKind
from strata.models.deployment_model import DeploymentModel
from strata.utils.diagnostics import Diagnostic, Diagnostics, Severity

#: Kinds a document never names but that apply to every deployment: by type (`Configuration`, `ProviderConfig`,
#: `TopologyConfig`, `Integration`), by match (`AttributeConfig`), or as the solution itself. Every document of
#: these kinds is in every scope, so one that fails to load fails every run.
SOLUTION_WIDE_KINDS = frozenset(
    {
        PlatformKind.SOLUTION.value,
        PlatformKind.CONFIGURATION.value,
        PlatformKind.PROVIDERCONFIG.value,
        PlatformKind.TOPOLOGYCONFIG.value,
        PlatformKind.ATTRIBUTECONFIG.value,
        PlatformKind.INTEGRATION.value,
    }
)

#: The loader names the second and later documents of a file `path (document N)`.
_DOCUMENT_SUFFIX = re.compile(r" \(document \d+\)$")


def source_file(source: str) -> str:
    """The file a finding's `source` names: the loader's `(document N)` suffix removed."""
    return _DOCUMENT_SUFFIX.sub("", source)


@dataclass(frozen=True)
class ValidationScope:
    """The documents some deployments need, and the files that hold them."""

    deployments: tuple[str, ...]
    """The selected deployments, as given."""

    documents: frozenset[Node]
    """Every `(kind, name)` the deployments reach, including names nothing indexes."""

    files: frozenset[str]
    """Every file holding a document in the scope, the manifest included, as `str(path)`."""

    def needs(self, kind: str | None, name: str | None) -> bool | None:
        """Whether the scope needs the document `kind`/`name`; `None` when that cannot be told (no kind or name)."""
        if kind in SOLUTION_WIDE_KINDS:
            return True
        if kind is None or name is None:
            return None
        return (kind, name) in self.documents

    def needs_failure(self, failed: FailedDocument) -> bool | None:
        """Whether a document the loader could not index is one the scope needs; `None` when that cannot be told.

        A duplicate is needed when its name is, whichever file the index kept: the scope cannot know which one a
        reference meant.
        """
        return self.needs(failed.kind, failed.name)

    def holds(self, finding: Diagnostic) -> bool:
        """Whether a finding is about the scope: no file, or a file (its own or a related one) in the scope."""
        if finding.source is None:
            return True
        return any(source_file(source) in self.files for source in (finding.source, *finding.related))


def validation_scope(
    index: DocumentIndex,
    resolved: dict[str, DeploymentModel],
    deployments: list[str],
    manifest: Path,
    failed: Sequence[FailedDocument] = (),
) -> ValidationScope:
    """The scope of `deployments`.

    Args:
        index: The loaded documents, after resolution (environments and tenants resolved in place).
        resolved: Each deployment resolved through `extends` (`resolve_deployment_chains()`).
        deployments: The selected deployment names.
        manifest: The solution's `strata.yaml`, always in the scope.
        failed: What the loader could not index. A selected deployment that failed to load is in the scope, with
            nothing reached from it: its own load error is what the run reports.

    Raises:
        LookupError: A name is neither a deployment in the index nor one that failed to load.
    """
    failed_deployments = {item.name for item in failed if item.kind == PlatformKind.DEPLOYMENT.value}
    present = [name for name in deployments if index.get(PlatformKind.DEPLOYMENT, name) is not None]
    unknown = [name for name in deployments if name not in present and name not in failed_deployments]
    if unknown:
        raise LookupError(f"unknown deployment{'s' if len(unknown) > 1 else ''}: {', '.join(unknown)}")

    roots = [(PlatformKind.DEPLOYMENT.value, name) for name in present]
    reached = walk_references(index, reference_edges(index, resolved, as_written=True), roots)
    reached |= {(PlatformKind.DEPLOYMENT.value, name) for name in deployments}
    files = {str(manifest)}
    for kind, name in reached:
        entry = index.get(PlatformKind(kind), name) if kind in _KIND_VALUES else None
        if entry is not None:
            files.add(str(entry.source))
    for entry in index.all():
        if entry.ref.kind.value in SOLUTION_WIDE_KINDS:
            files.add(str(entry.source))
    return ValidationScope(tuple(deployments), frozenset(reached), frozenset(files))


_KIND_VALUES = frozenset(kind.value for kind in PlatformKind)

#: How many files the `outside_scope` finding names before "and N more".
_NAMED_FILES = 5


@dataclass(frozen=True)
class ScopeOutcome:
    """What a scoped run left out, for the summary finding and the build record."""

    scope: ValidationScope
    outside: int
    """Errors and warnings not reported. Information findings outside the scope are dropped uncounted."""

    outside_files: tuple[str, ...]
    """The files those findings were in, sorted."""

    failed_outside: tuple[str, ...]
    """The files of documents that failed to load and that the scope does not need, sorted."""

    unjudged: tuple[Diagnostic, ...] = ()
    """The findings reported as warnings because the run cannot tell whether it needs their file."""

    def record(self, root: Path) -> dict[str, Any]:
        """What the build and the audit manifest record as `validation`: the deployments the run was scoped to, how
        many errors and warnings it left out, and the files of documents that failed to load outside the scope
        (relative to `root` when under it). The last is left out when there are none."""
        found: dict[str, Any] = {"scope": list(self.scope.deployments), "outside_scope": self.outside}
        if self.failed_outside:
            found["failed_outside_scope"] = [_display(file, root) for file in self.failed_outside]
        return found

    def notices(self, root: Path) -> Diagnostics:
        """What a command must show even when it succeeds and reports none of its validation findings: the
        `unjudged` warnings and the `outside_scope` summary."""
        found = Diagnostics(items=list(self.unjudged))
        summary = outside_scope_finding(self, root)
        if summary is not None:
            found.items.append(summary)
        return found


class ScopeFilter:
    """Sorts a scoped run's findings into reported and left out (docs/work/scoped-validation.md).

    A finding is reported when the scope holds it (`ValidationScope.holds()`) or when it comes from the file of a
    failed document the scope needs. A finding from a file whose failure cannot be judged (YAML that did not parse,
    a document without a readable kind or name) is reported as a warning. Every other error and warning is counted;
    an information finding outside the scope is dropped, since it never fails a run and most are about documents no
    deployment in the scope uses (`document_unreferenced`, `artifact_unused`).
    """

    def __init__(self, scope: ValidationScope, failed: Sequence[FailedDocument]) -> None:
        self.scope = scope
        self._needed: set[str] = set()
        self._unjudged: set[str] = set()
        failed_outside: set[str] = set()
        for item in failed:
            needed = scope.needs_failure(item)
            target = self._needed if needed else self._unjudged if needed is None else failed_outside
            target.add(str(item.source))
        self._failed_outside = failed_outside - self._needed - self._unjudged
        self._outside = 0
        self._outside_files: set[str] = set()
        self._downgraded: list[Diagnostic] = []

    def split(self, findings: Sequence[Diagnostic]) -> Diagnostics:
        """The findings to report; the rest are counted (errors and warnings) or dropped (information)."""
        kept = Diagnostics()
        for item in findings:
            file = source_file(item.source) if item.source is not None else None
            if self.scope.holds(item) or file in self._needed:
                kept.items.append(item)
            elif file in self._unjudged:
                downgraded = _unjudged(item)
                kept.items.append(downgraded)
                self._downgraded.append(downgraded)
            elif item.severity is not Severity.INFO:
                self._outside += 1
                self._outside_files.add(file or "")
        return kept

    def outcome(self) -> ScopeOutcome:
        """What was left out so far."""
        return ScopeOutcome(
            scope=self.scope,
            outside=self._outside,
            outside_files=tuple(sorted(self._outside_files)),
            failed_outside=tuple(sorted(self._failed_outside & self._outside_files)),
            unjudged=tuple(self._downgraded),
        )


def _unjudged(item: Diagnostic) -> Diagnostic:
    """`item` as a warning: a scoped run cannot tell whether it needs the file."""
    if item.severity is not Severity.ERROR:
        return item
    return replace(
        item,
        severity=Severity.WARNING,
        hint=item.hint
        or "A run scoped to deployments cannot tell whether it needs this file, so this is a warning here; "
        "'strata validate' without --deployment reports it as an error. Fix the file, or exclude it with "
        "spec.discovery.exclude.",
    )


def outside_scope_finding(outcome: ScopeOutcome, root: Path) -> Diagnostic | None:
    """`outside_scope` (information): how many findings a scoped run left out and in which files; `None` when it
    left out nothing."""
    if not outcome.outside:
        return None
    names = outcome.scope.deployments
    label = f"deployment{'s' if len(names) > 1 else ''} {', '.join(repr(name) for name in names)}"
    files = [_display(file, root) for file in outcome.outside_files]
    listed = ", ".join(files[:_NAMED_FILES]) + (
        f" and {len(files) - _NAMED_FILES} more" if len(files) > _NAMED_FILES else ""
    )
    failed = len(outcome.failed_outside)
    including = f", including {failed} that failed to load" if failed else ""
    return Diagnostic(
        severity=Severity.INFO,
        message=f"{outcome.outside} finding{'s' if outcome.outside != 1 else ''} in {len(files)} "
        f"file{'s' if len(files) != 1 else ''} outside the scope of {label} {'was' if outcome.outside == 1 else 'were'} "
        f"not reported{including}: {listed}.",
        code="outside_scope",
        hint="Run 'strata validate' without --deployment to see them.",
    )


def _display(file: str, root: Path) -> str:
    """`file` relative to the solution root when it is under it."""
    try:
        return Path(file).relative_to(root).as_posix()
    except ValueError:
        return file
