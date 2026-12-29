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

Not judged, because validate cannot know what the build will find:

- a git remote or an asset a `version` document pins: the build copies from the pinned reference's checkout
  (`build_controller.apply_remote_version_pins()`), which is another folder than the declared reference's;
- a path inside a git submodule that is not checked out: the pipeline may initialise it before the build;
- an asset's `source_path` with a `{name}` token or a glob wildcard, filled or matched at build time.

A Terraform step's `var_files` (docs/work/central-config-repositories.md, D7) are judged in every asset their slot
can hold, the workspace's default and each deployment's rebinding, when that asset's path is plain and its
repository is on disk: each file must be there, parse, and not set `strata`. The overlap with an environment's
values needs a deployment's build, so `build run` reports it.

A path that is not there, only there in another case (`path_safety.case_mismatch()`: Windows and macOS would find
it, the Linux pipeline and git would not), or that resolves outside its repository (`resolve_within()`, which the
build applies) is an error for a document a deployment builds, and a warning for one none does (no deployment
reaches it, or every namespace that attaches the module disables it). A `script` provisioner's `script.file` must be
in its source directory, where the build looks for it.
"""

import configparser
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from strata.controllers.document_reachability import reached_documents
from strata.controllers.solution_controller import DocumentIndex
from strata.controllers.var_files import VarFile, check_var_files
from strata.models.asset_model import AssetModel
from strata.models.common_models import PlatformKind, SourceModel
from strata.models.deployment_model import DeploymentModel
from strata.models.module_model import ModuleModel
from strata.models.namespace_model import NamespaceModel
from strata.models.solution_model import RemoteType, SolutionModel, SolutionRemoteModel
from strata.models.version_model import VersionModel
from strata.models.workspace_model import WorkspaceModel
from strata.utils.diagnostics import Diagnostics
from strata.utils.layout import asset_checkout_path, path_remote_location, remote_checkout_path
from strata.utils.path_safety import CASE_MISMATCH, case_mismatch, resolve_within

#: Characters that make an asset's `source_path` a pattern, filled or matched at build time.
_PATTERN_CHARACTERS = frozenset("{}*?[]")

_HINT = (
    "A source_path is relative to the root of the repository its source names: this solution's when it names no "
    "remote. Fix the path, or commit the files with that repository."
)
_UNBUILT_HINT = (
    "No deployment builds this document, so the path only warns. Fix it before a deployment uses the document, or "
    "delete what nothing uses."
)


@dataclass(frozen=True)
class _Repository:
    """Where a source's files are looked for, and how a finding names it."""

    path: Path
    label: str


@dataclass(frozen=True)
class _Context:
    """What every judgement needs, read once per validate."""

    root: Path
    remotes: dict[str, SolutionRemoteModel]
    pinned_remotes: frozenset[str]
    pinned_assets: frozenset[str]
    submodules: tuple[Path, ...]
    built: frozenset[tuple[str, str]]
    assets: dict[str, AssetModel]
    slot_bindings: dict[str, dict[str, frozenset[str]]]
    """Workspace name to slot to the asset documents deployments bind it to."""

    def is_built(self, kind: PlatformKind, name: str) -> bool:
        return (kind.value, name) in self.built


def check_source_paths(
    index: DocumentIndex,
    solution: SolutionModel | None,
    root: Path | None,
    resolved: dict[str, DeploymentModel] | None = None,
) -> Diagnostics:
    """Every provisioner's, module's and asset's `source_path` the build will copy, and every `script.file`.

    `resolved` holds the deployments with their `extends` folded in, for which documents a deployment builds.
    """
    diagnostics = Diagnostics()
    if root is None:
        return diagnostics
    context = _Context(
        root=root,
        remotes={remote.name: remote for remote in (solution.spec.remotes or [])} if solution is not None else {},
        pinned_remotes=_pinned(index, "remotes"),
        pinned_assets=_pinned(index, "assets"),
        submodules=_unchecked_submodules(root),
        built=_built_documents(index, resolved or {}),
        assets={
            cast(AssetModel, e.model).meta.name: cast(AssetModel, e.model) for e in index.all_of(PlatformKind.ASSET)
        },
        slot_bindings=_slot_bindings(resolved or {}),
    )
    for entry in index.all_of(PlatformKind.WORKSPACE):
        workspace = cast(WorkspaceModel, entry.model)
        built = context.is_built(PlatformKind.WORKSPACE, workspace.meta.name)
        diagnostics.extend(
            _check_workspace(context, workspace, built), source=str(entry.source), document=str(entry.ref)
        )
    for entry in index.all_of(PlatformKind.MODULE):
        module = cast(ModuleModel, entry.model)
        found = Diagnostics()
        repository = _source_repository(context, module.spec.source)
        if repository is not None and module.spec.source.source_path is not None:
            _judge(
                context,
                found,
                repository,
                module.spec.source.source_path,
                what=f"Module '{module.meta.name}': source_path",
                location="spec.source.source_path",
                built=context.is_built(PlatformKind.MODULE, module.meta.name),
            )
        diagnostics.extend(found, source=str(entry.source), document=str(entry.ref))
    for entry in index.all_of(PlatformKind.ASSET):
        asset = cast(AssetModel, entry.model)
        found = Diagnostics()
        if not _PATTERN_CHARACTERS.intersection(asset.spec.source_path):
            repository = _asset_repository(context, asset)
            if repository is not None:
                _judge(
                    context,
                    found,
                    repository,
                    asset.spec.source_path,
                    what=f"Asset '{asset.meta.name}': source_path",
                    location="spec.source_path",
                    built=context.is_built(PlatformKind.ASSET, asset.meta.name),
                )
        diagnostics.extend(found, source=str(entry.source), document=str(entry.ref))
    return diagnostics


def _check_workspace(context: _Context, workspace: WorkspaceModel, built: bool) -> Diagnostics:
    diagnostics = Diagnostics()
    for position, provisioner in enumerate(workspace.spec.provisioners or []):
        source = provisioner.source
        if source is None or source.source_path is None:
            continue
        repository = _source_repository(context, source)
        if repository is None:
            continue
        base = f"spec.provisioners.{position}"
        what = f"Workspace '{workspace.meta.name}': provisioner '{provisioner.name}' source_path"
        location = f"{base}.source.source_path"
        if not _judge(context, diagnostics, repository, source.source_path, what=what, location=location, built=built):
            continue
        origin = repository.path / source.source_path
        if provisioner.script is None or not origin.is_dir():
            continue
        script = f"{source.source_path.rstrip('/')}/{provisioner.script.file}"
        problem = _problem(repository.path, script, files_only=True)
        if problem is not None:
            _report(
                diagnostics,
                f"Workspace '{workspace.meta.name}': provisioner '{provisioner.name}' runs script file "
                f"'{provisioner.script.file}', which {problem} in its source '{source.source_path}' "
                f"({repository.label}).",
                location=f"{base}.script.file",
                code="provisioner_script_missing",
                hint="script.file is relative to the provisioner's source directory.",
                built=built,
            )
    _check_var_files_on_disk(context, workspace, built, diagnostics)
    return diagnostics


def _slot_bindings(resolved: dict[str, DeploymentModel]) -> dict[str, dict[str, frozenset[str]]]:
    """For each workspace, the asset documents its deployments bind each slot to."""
    bindings: dict[str, dict[str, set[str]]] = {}
    for deployment in resolved.values():
        if deployment.spec.workspace is None:
            continue
        slots = bindings.setdefault(deployment.spec.workspace, {})
        for binding in deployment.spec.assets or []:
            slots.setdefault(binding.slot, set()).add(binding.asset)
    return {name: {slot: frozenset(assets) for slot, assets in slots.items()} for name, slots in bindings.items()}


def _check_var_files_on_disk(
    context: _Context, workspace: WorkspaceModel, built: bool, diagnostics: Diagnostics
) -> None:
    """Each `var_files` entry, in every asset its slot can hold whose files validate can see (module docstring)."""
    defaults = {slot.slot: slot.asset for slot in workspace.spec.assets or []}
    bound = context.slot_bindings.get(workspace.meta.name, {})
    for step_position, step in enumerate(workspace.spec.execution or []):
        for entry_position, entry in enumerate(step.var_files or []):
            slot, inside = entry.split("/", 1)
            if slot not in (step.assets or []) or slot not in defaults:
                continue  # `_check_var_files()` / the asset slot checks report it
            for asset_name in sorted({defaults[slot], *bound.get(slot, frozenset())}):
                asset = context.assets.get(asset_name)
                if asset is None or _PATTERN_CHARACTERS.intersection(asset.spec.source_path):
                    continue
                repository = _asset_repository(context, asset)
                if repository is None or not (repository.path / asset.spec.source_path).is_dir():
                    continue
                folder = repository.path / asset.spec.source_path
                found = check_var_files(
                    step.name,
                    [VarFile(entry=entry, slot=slot, path=folder / inside, from_root=inside)],
                    assets={slot: asset_name},
                )
                for finding in found.errors:
                    _report(
                        diagnostics,
                        f"Workspace '{workspace.meta.name}': {finding.message}",
                        location=f"spec.execution.{step_position}.var_files.{entry_position}",
                        code=finding.code or "var_file_missing",
                        hint="A var_files entry is <slot>/<path inside the asset>, the asset's source_path folder.",
                        built=built,
                    )


def _judge(
    context: _Context,
    diagnostics: Diagnostics,
    repository: _Repository,
    relative: str,
    *,
    what: str,
    location: str,
    built: bool,
) -> bool:
    """Whether `relative` is usable in `repository` (or cannot be judged); a finding at `location` when it is not."""
    if _in_unchecked_submodule(context, repository.path / relative):
        return False
    problem = _problem(repository.path, relative)
    if problem is None:
        return True
    _report(
        diagnostics,
        f"{what} '{relative}' {problem} ({repository.label}).",
        location=location,
        code="source_path_missing",
        hint=_HINT,
        built=built,
    )
    return False


def _report(diagnostics: Diagnostics, message: str, *, location: str, code: str, hint: str, built: bool) -> None:
    """An error when a deployment builds the document, a warning when none does."""
    if built:
        diagnostics.error(f"{message} The build would stop on it.", location=location, code=code, hint=hint)
    else:
        diagnostics.warning(
            f"{message} No deployment builds it yet.", location=location, code=code, hint=f"{hint} {_UNBUILT_HINT}"
        )


def _problem(repository: Path, relative: str, *, files_only: bool = False) -> str | None:
    """Why `relative` names nothing usable in `repository`, as the build and Linux see it, or `None`."""
    path = repository / relative
    if not (path.is_file() if files_only else path.exists()):
        return "does not exist"
    try:
        resolve_within(repository, path)
    except ValueError:
        return "resolves outside its repository (a link out of it), which the build refuses"
    on_disk = case_mismatch(repository, relative)
    return None if on_disk is None else f"{CASE_MISMATCH} '{on_disk}'"


def _source_repository(context: _Context, source: SourceModel) -> _Repository | None:
    """Where a git-based `source`'s files are, or `None` when that cannot be known offline (a chart, an undeclared
    remote, a checkout not there yet or not the one the build uses)."""
    if source.chart_name is not None:
        return None
    if source.remote is None:
        return _Repository(context.root, "in the solution")
    remote = context.remotes.get(source.remote)
    if remote is None:
        return None  # reported by the reference checks
    return _remote_repository(context, remote)


def _remote_repository(context: _Context, remote: SolutionRemoteModel) -> _Repository | None:
    root = context.root
    if remote.type == RemoteType.LOCAL:
        return _Repository((root / remote.url).resolve(), f"in remote '{remote.name}' at '{remote.url}'")
    if remote.path is not None:
        located = path_remote_location(root, remote.path)
    elif remote.name in context.pinned_remotes:
        return None  # the build takes the pinned reference's checkout, which a version names, not this one
    else:
        located = remote_checkout_path(root, remote.name, remote.reference)
    if not located.is_dir():
        return None
    return _Repository(located, f"in remote '{remote.name}''s checkout at '{located}'")


def _asset_repository(context: _Context, asset: AssetModel) -> _Repository | None:
    if asset.spec.location is not None:
        if asset.meta.name in context.pinned_assets:
            return None
        located = asset_checkout_path(context.root, asset.meta.name, asset.spec.location.reference)
        if not located.is_dir():
            return None
        return _Repository(located, f"in the asset's checkout at '{located}'")
    if asset.spec.remote is None:
        return _Repository(context.root, "in the solution")
    remote = context.remotes.get(asset.spec.remote)
    return None if remote is None else _remote_repository(context, remote)


def _pinned(index: DocumentIndex, category: str) -> frozenset[str]:
    """Every name a `version` document pins in `category` (`remotes` or `assets`)."""
    names: set[str] = set()
    for entry in index.all_of(PlatformKind.VERSION):
        pins = getattr(cast(VersionModel, entry.model).spec.pins, category) or {}
        names.update(pins)
    return frozenset(names)


def _built_documents(index: DocumentIndex, resolved: dict[str, DeploymentModel]) -> frozenset[tuple[str, str]]:
    """`(kind, name)` of every document a deployable deployment reaches, less a module every namespace that attaches
    it disables (`enabled: false`): the build skips that one."""
    reached = reached_documents(index, resolved) or set()
    attached: set[str] = set()
    enabled: set[str] = set()
    for entry in index.all_of(PlatformKind.NAMESPACE):
        for module_ref in cast(NamespaceModel, entry.model).spec.modules or []:
            attached.add(module_ref.module)
            if module_ref.enabled:
                enabled.add(module_ref.module)
    disabled = {(PlatformKind.MODULE.value, name) for name in attached - enabled}
    return frozenset(reached - disabled)


def _unchecked_submodules(root: Path) -> tuple[Path, ...]:
    """The git submodules of the repository holding `root` that are not checked out (their folder missing or empty):
    a pipeline may initialise them before the build, so their paths are not judged."""
    top = next((folder for folder in (root, *root.parents) if (folder / ".git").exists()), None)
    if top is None or not (top / ".gitmodules").is_file():
        return ()
    parser = configparser.ConfigParser()
    try:
        parser.read(top / ".gitmodules", encoding="utf-8")
    except (configparser.Error, UnicodeDecodeError):
        return ()
    found: list[Path] = []
    for section in parser.sections():
        relative = parser.get(section, "path", fallback=None)
        if not relative:
            continue
        folder = (top / relative).resolve()
        if not folder.is_dir() or not any(folder.iterdir()):
            found.append(folder)
    return tuple(found)


def _in_unchecked_submodule(context: _Context, path: Path) -> bool:
    resolved = path.resolve()
    return any(resolved.is_relative_to(submodule) for submodule in context.submodules)
