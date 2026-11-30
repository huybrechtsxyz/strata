#!/usr/bin/env python3
"""What a run scoped to some deployments needs (docs/design/scoped-validation.md).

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

from strata.controllers.document_reachability import Node, entry_of, reference_edges, walk_references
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
        """Whether a finding is about the scope: no file, or a file (its own or a related one) in the scope. A finding
        computed for another document (`subject`: one leaf's values, filed on the base holding the token) is about
        that document alone."""
        if finding.subject is not None:
            return source_file(finding.subject) in self.files
        if finding.source is None:
            return True
        return any(source_file(source) in self.files for source in (finding.source, *finding.related))


class UnknownDeploymentError(LookupError):
    """A selected name is neither a deployment in the index nor one that failed to load.

    Its own type, so a `KeyError` from a bug in the walk is never taken for a mistyped name.
    """

    def __init__(self, names: Sequence[str], unread: Sequence[str]) -> None:
        super().__init__(f"unknown deployment{'s' if len(names) > 1 else ''}: {', '.join(names)}")
        self.names = tuple(names)
        self.unread = tuple(unread)
        """Files the loader could not read a kind or name from (`str(path)`, sorted): one of them may define it."""

    def describe(self, root: Path) -> str:
        """The message a user sees: the names, and the unread files relative to `root` when there are any."""
        names = ", ".join(self.names)
        message = f"Unknown deployment{'s' if len(self.names) > 1 else ''}: {names}."
        if not self.unread:
            return message
        files = ", ".join(_display(file, root) for file in self.unread)
        count = len(self.unread)
        return (
            f"{message} {count} file{'s' if count != 1 else ''} could not be read and may define "
            f"{'it' if len(self.names) == 1 else 'them'}: {files}. Run 'strata validate' to see why."
        )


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
        UnknownDeploymentError: A name is neither a deployment in the index nor one that failed to load. It names
            the files whose kind or name could not be read (unparseable YAML), since one of them may define it.
    """
    deployment = PlatformKind.DEPLOYMENT.value
    failed_deployments = {item.name for item in failed if item.kind == deployment}
    present = [name for name in deployments if index.get(PlatformKind.DEPLOYMENT, name) is not None]
    unknown = [name for name in deployments if name not in present and name not in failed_deployments]
    if unknown:
        unread = {
            str(item.source) for item in failed if item.kind is None or (item.kind == deployment and not item.name)
        }
        raise UnknownDeploymentError(unknown, sorted(unread))

    roots = [(deployment, name) for name in present]
    reached = walk_references(index, reference_edges(index, resolved, as_written=True), roots)
    reached |= {(deployment, name) for name in deployments}
    files = {str(manifest)}
    for node in reached:
        entry = entry_of(index, node)
        if entry is not None:
            files.add(str(entry.source))
    for entry in index.all():
        if entry.ref.kind.value in SOLUTION_WIDE_KINDS:
            files.add(str(entry.source))
    return ValidationScope(tuple(deployments), frozenset(reached), frozenset(files))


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

    checked: bool = True
    """Whether the cross-document checks ran: not when a document the scope needs failed to load."""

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
    """Sorts a scoped run's findings into reported and left out (docs/design/scoped-validation.md).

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
            # Judged, counted and named by the document it is about: its subject when it has one.
            about = item.subject if item.subject is not None else item.source
            if about is None or self.scope.holds(item):
                kept.items.append(item)
                continue
            file = source_file(about)
            if file in self._needed:
                kept.items.append(item)
            elif file in self._unjudged:
                downgraded = _unjudged(item)
                kept.items.append(downgraded)
                self._downgraded.append(downgraded)
            elif item.severity is not Severity.INFO:
                self._outside += 1
                self._outside_files.add(file)
        return kept

    def outcome(self, *, checked: bool = True) -> ScopeOutcome:
        """What was left out so far; `checked` says whether the cross-document checks ran."""
        return ScopeOutcome(
            scope=self.scope,
            outside=self._outside,
            outside_files=tuple(sorted(self._outside_files)),
            failed_outside=tuple(sorted(self._failed_outside & self._outside_files)),
            unjudged=tuple(self._downgraded),
            checked=checked,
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
    including = f", including {failed} file{'s' if failed != 1 else ''} that failed to load" if failed else ""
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
