#!/usr/bin/env python3
"""Opening a solution for a command that acts on one deployment (docs/design/scoped-validation.md).

A command that names a deployment fails only on what that deployment needs: `require_valid(deployments=[...])`.
What the scope left out is still reported, ahead of the command's own findings, so a build that passed says what
its validation did not look at.
"""

from collections.abc import Sequence
from pathlib import Path

from strata.commands.options import resolve_work_path
from strata.commands.run import CommandRun
from strata.controllers.solution_context import SolutionContext, open_solution


def open_valid(run: CommandRun, path: Path | None, deployment: str | Sequence[str] | None) -> SolutionContext:
    """The solution containing `path` (or the current directory), valid for `deployment`.

    Args:
        run: The command run, which reports the scope's notices.
        path: Where to start looking for the solution, as the command's `--path` gave it.
        deployment: The deployment the command acts on, or the deployments. `None` (or none) validates the whole
            solution, for a command whose deployment is optional and was not given.

    Raises:
        ValidationError: Something the deployment needs is invalid.
        UsageError: Not inside a solution, or `deployment` is not a deployment.
    """
    scope = [deployment] if isinstance(deployment, str) else list(deployment or [])
    context = open_solution(resolve_work_path(path)).require_valid(deployments=scope or None)
    if context.scope_outcome is not None:
        run.carry(context.scope_outcome.notices(context.root), root=context.root)
    return context
