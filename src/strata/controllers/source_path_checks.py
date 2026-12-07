#!/usr/bin/env python3
"""`strata validate`: every `source_path` a build copies is there (docs/design/remotes.md, "Checked at validate").

`build run` copies a provisioner's and a module's `source.source_path`, and an asset's `spec.source_path`, from the
repository they name, and fails on one that is not there, after the build has started. This finds the same mistake
at validate, offline: it never clones, so it judges only a repository already on disk.

Where the files are looked for, as `remote_resolution.resolve_remote()` would find them:

- no `remote`: the solution itself;
- a `type: local` remote: its `url`, relative to the solution root;
- a `path` remote, or a git remote (its checkout under `.strata/remotes/`), and an asset's `location` (under
  `.strata/assets/`): the checkout, only when it is there. A checkout that is not there is skipped: the build clones
  it, and a developer may validate without every checkout (as `_check_remote_requires()` does).

A path that is not there, or only in another case (`path_safety.case_mismatch()`: Windows and macOS would find it,
the Linux pipeline and git would not), is an error. An asset's `source_path` with a `{name}` token or a glob wildcard
is filled or matched at build time, so it is not judged. A `script` provisioner's `script.file` must be in its
source directory, where the build looks for it.
"""

from pathlib import Path
from typing import cast

from strata.controllers.solution_controller import DocumentIndex
from strata.models.asset_model import AssetModel
from strata.models.common_models import PlatformKind, SourceModel
from strata.models.module_model import ModuleModel
from strata.models.solution_model import RemoteType, SolutionModel, SolutionRemoteModel
from strata.models.workspace_model import WorkspaceModel
from strata.utils.diagnostics import Diagnostics
from strata.utils.layout import asset_checkout_path, path_remote_location, remote_checkout_path
from strata.utils.path_safety import CASE_MISMATCH, case_mismatch

#: Characters that make an asset's `source_path` a pattern, filled or matched at build time.
_PATTERN_CHARACTERS = frozenset("{}*?[]")

_HINT = (
    "A source_path is relative to the root of the repository its source names: this solution's when it names no "
    "remote. Fix the path, or commit the files with that repository."
)


class _Repository:
    """Where a source's files are looked for, and how a finding names it."""

    def __init__(self, path: Path, label: str) -> None:
        self.path = path
        self.label = label


def check_source_paths(index: DocumentIndex, solution: SolutionModel | None, root: Path | None) -> Diagnostics:
    """Every provisioner's, module's and asset's `source_path` the build will copy, and every `script.file`."""
    diagnostics = Diagnostics()
    if root is None:
        return diagnostics
    remotes = {remote.name: remote for remote in (solution.spec.remotes or [])} if solution is not None else {}
    for entry in index.all_of(PlatformKind.WORKSPACE):
        workspace = cast(WorkspaceModel, entry.model)
        found = _check_workspace(root, workspace, remotes)
        diagnostics.extend(found, source=str(entry.source))
    for entry in index.all_of(PlatformKind.MODULE):
        module = cast(ModuleModel, entry.model)
        found = Diagnostics()
        repository = _source_repository(root, module.spec.source, remotes)
        if repository is not None and module.spec.source.source_path is not None:
            _judge(
                found,
                repository,
                module.spec.source.source_path,
                what=f"Module '{module.meta.name}': source_path",
                location="spec.source.source_path",
            )
        diagnostics.extend(found, source=str(entry.source))
    for entry in index.all_of(PlatformKind.ASSET):
        asset = cast(AssetModel, entry.model)
        found = Diagnostics()
        if not _PATTERN_CHARACTERS.intersection(asset.spec.source_path):
            repository = _asset_repository(root, asset, remotes)
            if repository is not None:
                _judge(
                    found,
                    repository,
                    asset.spec.source_path,
                    what=f"Asset '{asset.meta.name}': source_path",
                    location="spec.source_path",
                )
        diagnostics.extend(found, source=str(entry.source))
    return diagnostics


def _check_workspace(root: Path, workspace: WorkspaceModel, remotes: dict[str, SolutionRemoteModel]) -> Diagnostics:
    diagnostics = Diagnostics()
    for position, provisioner in enumerate(workspace.spec.provisioners or []):
        source = provisioner.source
        if source is None or source.source_path is None:
            continue
        repository = _source_repository(root, source, remotes)
        if repository is None:
            continue
        base = f"spec.provisioners.{position}"
        what = f"Workspace '{workspace.meta.name}': provisioner '{provisioner.name}' source_path"
        if not _judge(diagnostics, repository, source.source_path, what=what, location=f"{base}.source.source_path"):
            continue
        origin = repository.path / source.source_path
        if provisioner.script is None or not origin.is_dir():
            continue
        script = f"{source.source_path.rstrip('/')}/{provisioner.script.file}"
        problem = _problem(repository.path, script, files_only=True)
        if problem is not None:
            diagnostics.error(
                f"Workspace '{workspace.meta.name}': provisioner '{provisioner.name}' runs script file "
                f"'{provisioner.script.file}', which {problem} in its source '{source.source_path}' "
                f"({repository.label}). The build would stop on it.",
                location=f"{base}.script.file",
                code="provisioner_script_missing",
                hint="script.file is relative to the provisioner's source directory.",
            )
    return diagnostics


def _judge(diagnostics: Diagnostics, repository: _Repository, relative: str, *, what: str, location: str) -> bool:
    """Whether `relative` is in `repository`; an error at `location` when it is not."""
    problem = _problem(repository.path, relative)
    if problem is None:
        return True
    diagnostics.error(
        f"{what} '{relative}' {problem} ({repository.label}). The build would stop on it.",
        location=location,
        code="source_path_missing",
        hint=_HINT,
    )
    return False


def _problem(repository: Path, relative: str, *, files_only: bool = False) -> str | None:
    """Why `relative` names nothing in `repository` as Linux and git see it, or `None`."""
    path = repository / relative
    if not (path.is_file() if files_only else path.exists()):
        return "does not exist"
    on_disk = case_mismatch(repository, relative)
    return None if on_disk is None else f"{CASE_MISMATCH} '{on_disk}'"


def _source_repository(root: Path, source: SourceModel, remotes: dict[str, SolutionRemoteModel]) -> _Repository | None:
    """Where a git-based `source`'s files are, or `None` when that cannot be known offline (a chart, an undeclared
    remote, a checkout not there yet)."""
    if source.chart_name is not None:
        return None
    if source.remote is None:
        return _Repository(root, "in the solution")
    remote = remotes.get(source.remote)
    if remote is None:
        return None  # reported by the reference checks
    return _remote_repository(root, remote)


def _remote_repository(root: Path, remote: SolutionRemoteModel) -> _Repository | None:
    if remote.type == RemoteType.LOCAL:
        return _Repository((root / remote.url).resolve(), f"in remote '{remote.name}' at '{remote.url}'")
    if remote.path is not None:
        located = path_remote_location(root, remote.path)
    else:
        located = remote_checkout_path(root, remote.name, remote.reference)
    if not located.is_dir():
        return None
    return _Repository(located, f"in remote '{remote.name}''s checkout at '{located}'")


def _asset_repository(root: Path, asset: AssetModel, remotes: dict[str, SolutionRemoteModel]) -> _Repository | None:
    if asset.spec.location is not None:
        located = asset_checkout_path(root, asset.meta.name, asset.spec.location.reference)
        if not located.is_dir():
            return None
        return _Repository(located, f"in the asset's checkout at '{located}'")
    if asset.spec.remote is None:
        return _Repository(root, "in the solution")
    remote = remotes.get(asset.spec.remote)
    return None if remote is None else _remote_repository(root, remote)
