#!/usr/bin/env python3
"""Tests for `AnsibleCollector`: the collections and roles in an Ansible provisioner's `requirements` file."""

from pathlib import Path
from typing import Any

import pytest

from strata.integrations.resolved_context import ResolvedWorkspaceGraph
from strata.integrations.sbom_collectors.ansible_collector import AnsibleCollector, ansible_to_purl, ansible_version
from strata.models.workspace_model import WorkspaceModel
from strata.utils.diagnostics import Severity

_REQUIREMENTS = """\
collections:
  - name: community.general
    version: "==9.0.0"
  - name: kubernetes.core
    version: ">=3.0.0,<4.0.0"
  - ansible.posix
roles:
  - name: geerlingguy.docker
    version: "7.1.0"
  - name: hardening
    src: https://github.com/example/ansible-hardening.git
    version: v2.0.0
"""


def _graph(requirements: str | None = "requirements.yml") -> ResolvedWorkspaceGraph:
    entry: dict[str, Any] = {
        "name": "config",
        "tool": "ansible",
        "source": {"source_path": "ansible"},
        "ansible": {"playbook": "site.yml", "target": "local", "requirements": requirements},
    }
    workspace = WorkspaceModel.model_validate(
        {
            "meta": {"name": "ws"},
            "spec": {
                "providers": ["p"],
                "provisioners": [entry],
                "resources": [{"name": "aks", "resource": "cluster"}],
                "execution": [{"name": "configure", "provisioner": "config", "resources": ["aks"]}],
            },
        }
    )
    return ResolvedWorkspaceGraph(workspace=workspace)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_collections_and_roles_are_listed_with_pinned_versions(tmp_path: Path):
    _write(tmp_path / "ansible" / "requirements.yml", _REQUIREMENTS)

    result = AnsibleCollector().collect(_graph(), [], tmp_path)

    assert result.diagnostics == []
    by_name = {c.name: c for c in result.components}
    assert by_name["community.general"].version == "9.0.0"
    assert by_name["community.general"].purl == "pkg:ansible/community/general@9.0.0"
    assert by_name["kubernetes.core"].version is None
    assert by_name["kubernetes.core"].properties["strata:version-constraint"] == ">=3.0.0,<4.0.0"
    assert by_name["ansible.posix"].purl == "pkg:ansible/ansible/posix"
    assert by_name["geerlingguy.docker"].purl == "pkg:ansible/geerlingguy/docker@7.1.0?type=role"
    assert by_name["geerlingguy.docker"].properties["strata:ansible-kind"] == "role"
    assert by_name["hardening"].purl == (
        "pkg:generic/hardening@v2.0.0?download_url=https://github.com/example/ansible-hardening.git"
    )
    assert {c.source_collector for c in result.components} == {"ansible"}


def test_the_old_list_format_is_read_as_roles(tmp_path: Path):
    _write(tmp_path / "ansible" / "requirements.yml", "- src: geerlingguy.java\n  version: 2.0.0\n")

    result = AnsibleCollector().collect(_graph(), [], tmp_path)

    assert [c.purl for c in result.components] == ["pkg:ansible/geerlingguy/java@2.0.0?type=role"]


def test_a_local_collection_is_left_out(tmp_path: Path):
    _write(tmp_path / "ansible" / "requirements.yml", "collections:\n  - name: ./collections/team\n    type: dir\n")

    assert AnsibleCollector().collect(_graph(), [], tmp_path).components == []


def test_without_requirements_nothing_is_collected(tmp_path: Path):
    _write(tmp_path / "ansible" / "requirements.yml", _REQUIREMENTS)

    assert AnsibleCollector().collect(_graph(None), [], tmp_path).components == []


def test_a_missing_requirements_file_is_a_warning(tmp_path: Path):
    (tmp_path / "ansible").mkdir()

    result = AnsibleCollector().collect(_graph(), [], tmp_path)

    assert result.components == []
    assert [d.severity for d in result.diagnostics] == [Severity.WARNING]
    assert "ansible/requirements.yml" in result.diagnostics[0].message


def test_an_unparseable_requirements_file_is_a_warning(tmp_path: Path):
    _write(tmp_path / "ansible" / "requirements.yml", "collections: [unclosed\n")

    result = AnsibleCollector().collect(_graph(), [], tmp_path)

    assert result.components == []
    assert [d.severity for d in result.diagnostics] == [Severity.WARNING]


def test_a_missing_build_path_collects_nothing(tmp_path: Path):
    assert AnsibleCollector().collect(_graph(), [], tmp_path / "missing").components == []


@pytest.mark.parametrize(
    ("constraint", "expected"),
    [("1.2.3", "1.2.3"), ("==1.2.3", "1.2.3"), (">=1.0.0", None), ("*", None), (None, None)],
)
def test_ansible_version(constraint, expected):
    assert ansible_version(constraint) == expected


def test_a_collection_from_a_url_gets_a_generic_purl():
    assert ansible_to_purl("https://example.com/ns-col-1.0.0.tar.gz", None, "collection") == (
        "pkg:generic/ns-col-1.0.0.tar.gz?download_url=https://example.com/ns-col-1.0.0.tar.gz"
    )
