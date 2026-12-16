#!/usr/bin/env python3
"""Collect the Ansible collections and roles an Ansible provisioner installs (docs/how-to/sbom-generation.md).

The source is the `requirements` file its `ansible:` block names, read from the build output where
`build run` copied the provisioner's source. Strata runs `ansible-galaxy install -r` on that same
file before the playbook runs, so what is listed here is what the deploy installs.
"""

from pathlib import Path
from typing import Any
from urllib.parse import quote

import yaml

from strata.integrations.resolved_context import ResolvedWorkspaceGraph
from strata.integrations.sbom_collectors.base import CollectorResult, SbomCollector
from strata.models.module_model import ModuleModel
from strata.models.sbom_model import SbomComponentModel
from strata.utils.diagnostics import Diagnostic, Severity
from strata.utils.sbom_utils import exact_version

_SOURCE = "sbom:ansible"
_CONSTRAINT_PROPERTY = "strata:version-constraint"
_KIND_PROPERTY = "strata:ansible-kind"
#: Requirement types that name files of the team's own repository, not a package to list.
_LOCAL_TYPES = ("dir", "file")


def ansible_version(constraint: str | None) -> str | None:
    """The one version an Ansible Galaxy constraint allows (`1.2.3`, `==1.2.3`), or `None` for a range or `*`."""
    if not constraint:
        return None
    value = constraint.strip()
    if value.startswith("=="):
        value = value[2:]
    return exact_version(value)


def ansible_to_purl(name: str, version: str | None, kind: str, source: str | None = None) -> str:
    """A Package URL for a Galaxy collection or role, or a generic one for a role or collection taken from a URL.

    Examples:
        ("community.general", "9.0.0", "collection") -> "pkg:ansible/community/general@9.0.0"
        ("geerlingguy.docker", None, "role") -> "pkg:ansible/geerlingguy/docker?type=role"
    """
    location = source if source and "://" in source else name if "://" in name else None
    if location is not None:
        purl = f"pkg:generic/{quote(name.rstrip('/').rsplit('/', 1)[-1], safe='')}"
        if version:
            purl += f"@{quote(version, safe='')}"
        return f"{purl}?download_url={quote(location, safe=':/')}"
    namespace, _, short = name.partition(".")
    purl = f"pkg:ansible/{namespace}/{short}" if short else f"pkg:ansible/{name}"
    if version:
        purl += f"@{quote(version, safe='')}"
    if kind == "role":
        purl += "?type=role"
    return purl


def _requirement_files(graph: ResolvedWorkspaceGraph, build_path: Path) -> list[tuple[str, Path]]:
    """Each Ansible provisioner's `requirements` file in the build output, once per file.

    An Ansible provisioner always has a `source` (`ProvisionerModel` requires it). `build run` copies it to
    `target_path`, else `source_path`, under the build output (`source_destination()` in
    `strata.controllers.source_sync`, which this layer may not import).
    """
    found: dict[Path, str] = {}
    for provisioner in graph.workspace.spec.provisioners or []:
        ansible = provisioner.ansible
        if ansible is None or ansible.requirements is None or provisioner.source is None:
            continue
        source = provisioner.source
        if source.source_path is None:
            continue
        folder = build_path / (source.target_path or source.source_path)
        found.setdefault(folder / ansible.requirements, provisioner.name)
    return [(name, path) for path, name in sorted(found.items())]


def _entries(data: Any) -> list[tuple[str, Any]]:
    """(kind, entry) pairs: the old format is a list of roles, the new one a map with `collections` and `roles`."""
    if isinstance(data, list):
        return [("role", entry) for entry in data]
    if not isinstance(data, dict):
        return []
    return [
        (kind, entry)
        for key, kind in (("collections", "collection"), ("roles", "role"))
        for entry in data.get(key) or []
    ]


class AnsibleCollector(SbomCollector):
    """List the collections and roles in each Ansible provisioner's `requirements` file.

    A pinned version (`1.2.3` or `==1.2.3`) becomes the component's version; a range stays in
    `strata:version-constraint` and the component has no version. An entry taken from a URL or a Git
    repository gets a `pkg:generic` purl with its location; a local one (`type: dir` or `file`) is left out. A missing or unreadable file is a warning:
    `deploy run` would fail on it at `init`.
    """

    def collect(self, graph: ResolvedWorkspaceGraph, modules: list[ModuleModel], build_path: Path) -> CollectorResult:
        components: list[SbomComponentModel] = []
        diagnostics: list[Diagnostic] = []
        if not build_path.exists():
            return CollectorResult()

        seen: set[str] = set()
        for provisioner, path in _requirement_files(graph, build_path):
            shown = path.relative_to(build_path).as_posix() if path.is_relative_to(build_path) else str(path)
            if not path.is_file():
                diagnostics.append(
                    Diagnostic(
                        severity=Severity.WARNING,
                        message=f"provisioner '{provisioner}': requirements file {shown} is not in the build output",
                        source=_SOURCE,
                    )
                )
                continue
            try:
                data = yaml.safe_load(path.read_text(encoding="utf-8"))
            except (OSError, yaml.YAMLError) as exc:
                diagnostics.append(
                    Diagnostic(severity=Severity.WARNING, message=f"failed to parse {shown}: {exc}", source=_SOURCE)
                )
                continue
            for kind, entry in _entries(data):
                component = _component(kind, entry)
                if component is not None and component.purl not in seen:
                    seen.add(component.purl)
                    components.append(component)

        return CollectorResult(components=components, diagnostics=diagnostics)


def _component(kind: str, entry: Any) -> SbomComponentModel | None:
    """One `requirements` entry, a bare name or a map, as a component; `None` for a local or unnamed one."""
    raw: dict[str, Any]
    if isinstance(entry, str):
        raw = {"name": entry}
    elif isinstance(entry, dict):
        if entry.get("type") in _LOCAL_TYPES:
            return None
        raw = entry
    else:
        return None
    found = raw.get("name") or raw.get("src")
    if not found:
        return None
    name = str(found)
    constraint = None if raw.get("version") is None else str(raw["version"])
    location = raw.get("src") or raw.get("source")
    source = None if location is None else str(location)
    version = ansible_version(constraint)
    properties = {_KIND_PROPERTY: kind}
    if constraint and version is None and constraint.strip() != "*":
        properties[_CONSTRAINT_PROPERTY] = constraint
    return SbomComponentModel(
        component_type="library",
        name=name,
        version=version,
        purl=ansible_to_purl(name, version, kind, source),
        properties=properties,
        source_collector="ansible",
    )
