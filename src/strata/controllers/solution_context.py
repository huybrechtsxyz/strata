#!/usr/bin/env python3
"""Opening a solution — the precondition every entry point shares.

Locating the root, loading it, and deciding what counts as "good enough to
proceed" must behave identically for every caller. Left to each one, those
decisions drift: different messages for the same missing `strata.yaml`,
different handling of a half-loaded index, and eventually commands that
operate on documents that never parsed.

Lives in the controller layer, not the command layer, because none of it is
CLI-specific — a server or MCP front-end needs exactly the same entry point.
What differs per front-end is only how a failure is *reported*, which is why
the errors raised here carry no exit code.

Callers differ in one way:

- `validate` renders the findings and decides from severity.
- Everything that acts on configuration calls `require_valid()` first,
  because building or deploying from a partially-loaded index is never right.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from strata.controllers.deployment_resolution import resolve_deployment_chains
from strata.controllers.document_chains import resolve_environments_and_tenants
from strata.controllers.promotion_controller import validate_promotions
from strata.controllers.references import validate_references
from strata.controllers.semantic_checks import run_semantic_checks
from strata.controllers.solution_controller import SolutionController, find_solution_root
from strata.controllers.validation_scope import (
    ScopeFilter,
    ScopeOutcome,
    UnknownDeploymentError,
    outside_scope_finding,
    validation_scope,
)
from strata.controllers.version_composition import VersionMatrix
from strata.controllers.version_pins import check_version_pins
from strata.models.deployment_model import DeploymentModel
from strata.utils.diagnostics import Diagnostics
from strata.utils.errors import UsageError, ValidationError
from strata.utils.layout import MANIFEST_FILENAME, manifest_path


@dataclass(frozen=True)
class SolutionContext:
    """A loaded solution and everything found while loading it."""

    controller: SolutionController
    diagnostics: Diagnostics
    scope_outcome: ScopeOutcome | None = field(default=None, compare=False)
    """What a scoped `resolve()` left out; `None` until one ran (docs/design/scoped-validation.md)."""

    @property
    def root(self) -> Path:
        """The solution root — the directory holding `strata.yaml`."""
        return self.controller.root

    @property
    def ok(self) -> bool:
        """True when no document recorded an error."""
        return self.diagnostics.ok

    def require_valid(self, *, deployments: Sequence[str] | None = None) -> "SolutionContext":
        """Return self, or raise if the solution is not fully valid.

        Runs `resolve()` first, so a caller that acts on configuration cannot
        skip cross-document checks: deploying a workspace that names a
        provider which does not exist fails later and less clearly.

        A document that fails schema validation never enters the index, so
        everything referencing it then reports as missing — one real error
        becomes a screenful of derived ones. `resolve()` short-circuits for
        that reason, and the first error stays the actionable one.

        Args:
            deployments: Scope the run to these deployments: fail only on what they need
                (docs/design/scoped-validation.md). `None` validates the whole solution.

        Raises:
            ValidationError: Carrying the findings, so the caller can render
                them before deciding what to do.
            UsageError: A name in `deployments` is not a deployment.
        """
        self.resolve(deployments=deployments)
        if not self.ok:
            raise ValidationError(self.diagnostics, root=self.root)
        return self

    def resolve(self, *, deployments: Sequence[str] | None = None) -> Diagnostics:
        """Run cross-document checks and merge the findings in.

        Five passes, in order:

        1. Reference *existence* (`validate_references`) — does the name
           point at something real?
        2. `extends` chain resolution (`resolve_deployment_chains`) — fold
           each deployment's ancestry into one complete document. Needs (1)
           to have already confirmed `extends` targets exist, though it
           degrades gracefully (returns None, reported separately) if one
           does not.
        3. Semantic checks (`run_semantic_checks`) — given that references
           resolve, is the pair of documents actually consistent? Takes the
           resolved deployments from (2) so a deployment that only gets
           `workspace`/`environments` through `extends` is checked against
           its complete form, not the raw partial one sitting in the index.
        4. Version pin checks (`check_version_pins`) — independent of (2)/(3):
           a pin is a fact about the Version document itself, checked once
           regardless of which (or how many) deployments reference it.
        5. Promotion checks (`validate_promotions`) — ring/order/wave
           consistency across every `Version` document sharing a workspace
           (docs/design/promotion.md "The checks across a workspace"). Takes the resolved deployments
           from (2) for its own orphan-ring warning, same reason (3) does.

        Only meaningful once every document loaded: a document that failed
        schema validation never entered the index, so reference checks would
        report "unknown workspace 'main'" when the truth is that `main` did
        not parse. One real error would become a screenful of derived ones, so
        this returns immediately when loading already failed.

        Scoped to `deployments`, only what they need counts: the load findings
        are narrowed to the scope first, so the run stops only when a document
        the scope needs failed, and the five passes' findings are narrowed the
        same way (`ScopeFilter`). What was left out is summarised in one
        `outside_scope` finding and kept in `scope_outcome`.

        Args:
            deployments: As for `require_valid()`.

        Returns:
            The findings from this pass. They are also merged into
            `self.diagnostics`, so `ok` accounts for them.

        Raises:
            UsageError: A name in `deployments` is not a deployment.
        """
        if deployments is not None:
            return self._resolve_scoped(list(deployments))

        found = Diagnostics()
        if not self.ok:
            return found
        resolved_deployments, resolution_diagnostics = resolve_deployment_chains(self.controller.index)
        return self._run_passes(found, resolved_deployments, resolution_diagnostics)

    def _resolve_scoped(self, deployments: list[str]) -> Diagnostics:
        """`resolve()` narrowed to what `deployments` need."""
        index = self.controller.index
        resolved_deployments, resolution_diagnostics = resolve_deployment_chains(index)
        try:
            scope = validation_scope(
                index, resolved_deployments, deployments, manifest_path(self.root), self.controller.failed
            )
        except UnknownDeploymentError as exc:
            raise UsageError(exc.describe(self.root)) from exc
        sorter = ScopeFilter(scope, self.controller.failed)

        load_findings = sorter.split(self.diagnostics.items)
        self.diagnostics.items[:] = load_findings.items
        found = Diagnostics()
        checked = self.ok
        if checked:
            passes = self._run_passes(Diagnostics(), resolved_deployments, resolution_diagnostics, merge=False)
            found.extend(sorter.split(passes.items))

        outcome = sorter.outcome(checked=checked)
        object.__setattr__(self, "scope_outcome", outcome)
        summary = outside_scope_finding(outcome, self.root)
        if summary is not None:
            found.items.append(summary)
        self.diagnostics.extend(found)
        return found

    def _run_passes(
        self,
        found: Diagnostics,
        resolved_deployments: dict[str, DeploymentModel],
        resolution_diagnostics: Diagnostics,
        *,
        merge: bool = True,
    ) -> Diagnostics:
        """The five passes over the whole index, into `found`; merged into `self.diagnostics` unless `merge` is off."""
        found.extend(validate_references(self.controller.index, self.controller.solution))
        found.extend(resolution_diagnostics)
        # One version picture per deployment for the whole pass: the matrix checks and the promotion checks share it,
        # so each deployment is composed and walked once (docs/design/version-composition.md, "Cost").
        version_matrix = VersionMatrix.build(self.controller.index, resolved_deployments)
        found.extend(
            run_semantic_checks(
                self.controller.index,
                resolved_deployments,
                self.controller.solution,
                self.controller.root,
                version_matrix=version_matrix,
            )
        )
        found.extend(check_version_pins(self.controller.index, self.controller.solution))
        found.extend(validate_promotions(self.controller.index, resolved_deployments, version_matrix))
        if merge:
            self.diagnostics.extend(found)
        return found


def open_solution(path: Path) -> SolutionContext:
    """Find the solution containing `path`, load it, and return the result.

    Takes a concrete, already-decided starting path — deciding *what* that
    path should be (an explicit flag, an env var, or falling back to the
    current directory) is a separate concern, resolved once by the caller
    before this is ever called. This function only walks upward from
    wherever it is told to start; it carries no defaulting logic itself.

    Args:
        path: Where to start looking. The search walks upwards, so any
            subdirectory of a solution works.

    Returns:
        The loaded solution and its findings. Findings are *not* fatal here —
        `validate` needs to render them, so the decision to stop belongs to
        the caller via `require_valid()`.

    Raises:
        UsageError: If `path` is not inside a solution at all.
    """
    start = path.resolve()

    if not start.exists():
        raise UsageError(f"Path does not exist: {start}")

    root = find_solution_root(start)
    if root is None:
        raise UsageError(
            f"Not inside a strata solution: no {MANIFEST_FILENAME} found in '{start}' or any parent directory."
        )

    controller = SolutionController(root)
    diagnostics = controller.load()
    # Environments and tenants are resolved through `extends` and `${param:}` before anything reads them, and
    # replace their documents in the index (`document_chains.py`); a problem there is a load finding.
    diagnostics.extend(resolve_environments_and_tenants(controller.index))
    return SolutionContext(controller=controller, diagnostics=diagnostics)
