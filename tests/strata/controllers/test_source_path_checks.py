#!/usr/bin/env python3
"""`strata validate`: every `source_path` a build copies is there (`source_path_checks.py`).

Built on `test_deploy_controller._terraform_solution()`: deployment `app` on workspace `main`, with provisioner
`tf_main` whose source is the solution's own `infra/` (with `infra/main.tf`).
"""

import os
import subprocess
from pathlib import Path

import pytest
from test_deploy_controller import _terraform_solution

from strata.controllers.solution_context import open_solution

_CODES = {"source_path_missing", "provisioner_script_missing"}
_SOURCE = "      source:\n        source_path: infra\n"


def _findings(root: Path) -> list[tuple[str, str, str | None, str]]:
    """`(severity, code, location, message)` of every finding this check makes."""
    context = open_solution(root)
    assert context.ok, context.diagnostics.messages()
    found = context.resolve()
    return [
        (item.severity.value, item.code, item.location, item.message) for item in found.items if item.code in _CODES
    ]


def _with_source(tmp_path: Path, source: str, remotes: str = "") -> Path:
    """The solution with `tf_main`'s source replaced by `source` (YAML at the source's indent), and `remotes`."""
    root = _terraform_solution(tmp_path)
    _edit(root / "workspace.yaml", _SOURCE, source)
    if remotes:
        (root / "strata.yaml").write_text(
            "apiVersion: strata.huybrechts.xyz/v2\nkind: solution\nmeta:\n  name: test-solution\nspec:\n"
            f"  remotes:\n{remotes}",
            encoding="utf-8",
        )
    return root


def _edit(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    assert old in text
    path.write_text(text.replace(old, new, 1), encoding="utf-8")


def _file(root: Path, relative: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("# file\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# A provisioner's source in the solution
# ---------------------------------------------------------------------------


def test_a_source_in_the_solution_passes(tmp_path):
    assert _findings(_terraform_solution(tmp_path)) == []


def test_a_source_the_solution_does_not_have_is_an_error(tmp_path):
    root = _with_source(tmp_path, "      source:\n        source_path: terraform/main\n")

    [(severity, code, location, message)] = _findings(root)

    assert (severity, code, location) == ("error", "source_path_missing", "spec.provisioners.0.source.source_path")
    assert message == (
        "Workspace 'main': provisioner 'tf_main' source_path 'terraform/main' does not exist (in the solution). "
        "The build would stop on it."
    )


def test_a_source_named_in_another_case_is_an_error(tmp_path, case_insensitive):
    root = _with_source(tmp_path, "      source:\n        source_path: Infra\n")

    [(severity, code, _, message)] = _findings(root)

    assert (severity, code) == ("error", "source_path_missing")
    if case_insensitive:
        assert "is named in another case than on disk" in message
        assert "the file is 'infra'" in message


def test_a_source_may_be_a_single_file(tmp_path):
    root = _with_source(tmp_path, "      source:\n        source_path: infra/main.tf\n")

    assert _findings(root) == []


def test_a_source_that_links_out_of_its_repository_is_an_error(tmp_path):
    root = _with_source(tmp_path, "      source:\n        source_path: linked\n")
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        os.symlink(outside, root / "linked", target_is_directory=True)
    except OSError:
        pytest.skip("this account cannot create a symbolic link")

    [(severity, code, _, message)] = _findings(root)

    assert (severity, code) == ("error", "source_path_missing")
    assert "resolves outside its repository" in message


# ---------------------------------------------------------------------------
# A provisioner's source in a remote
# ---------------------------------------------------------------------------

_LOCAL = "    - name: infra\n      type: local\n      url: vendor/infra\n"
_GIT = "    - name: infra\n      type: git\n      url: https://example.com/org/iac.git\n      reference: v1.2.0\n"
_REMOTE_SOURCE = "      source:\n        remote: infra\n        source_path: terraform/main\n"


def test_a_local_remote_is_judged_from_its_url(tmp_path):
    root = _with_source(tmp_path, _REMOTE_SOURCE, _LOCAL)

    [(_, code, location, message)] = _findings(root)
    _file(root, "vendor/infra/terraform/main/main.tf")

    assert (code, location) == ("source_path_missing", "spec.provisioners.0.source.source_path")
    assert "(in remote 'infra' at 'vendor/infra')" in message
    assert _findings(root) == []


@pytest.mark.parametrize(
    ("remote", "checkout"),
    [
        (
            "    - name: infra\n      type: git\n      url: https://example.com/org/iac.git\n      path: ../iac\n",
            "../iac",
        ),
        (_GIT, ".strata/remotes/infra/v1.2.0"),
    ],
    ids=["path", "git"],
)
def test_a_remote_checkout_is_judged_only_when_it_is_there(tmp_path, remote, checkout):
    root = _with_source(tmp_path, _REMOTE_SOURCE, remote)

    assert _findings(root) == []  # nothing checked out: the build clones it, or the pipeline places it

    (root / checkout).mkdir(parents=True)
    [(_, code, _, message)] = _findings(root)
    assert code == "source_path_missing"
    assert "(in remote 'infra''s checkout at '" in message

    _file(root, f"{checkout}/terraform/main/main.tf")
    assert _findings(root) == []


def test_a_remote_a_version_pins_is_not_judged(tmp_path):
    """The build copies from the pinned reference's checkout, not the declared one's, so the declared one's
    contents say nothing about what the build will find."""
    root = _with_source(tmp_path, _REMOTE_SOURCE, _GIT)
    (root / ".strata" / "remotes" / "infra" / "v1.2.0").mkdir(parents=True)
    (root / "version.yaml").write_text(
        "apiVersion: strata.huybrechts.xyz/v2\nkind: version\nmeta:\n  name: prd\nspec:\n"
        "  pins:\n    remotes:\n      infra: v2.0.0\n",
        encoding="utf-8",
    )

    assert _findings(root) == []


# ---------------------------------------------------------------------------
# Git submodules
# ---------------------------------------------------------------------------


def _submodule(root: Path, path: str) -> None:
    """`root` as a git repository whose `.gitmodules` declares `path`."""
    (root / ".git").mkdir()
    (root / ".gitmodules").write_text(
        f'[submodule "{path}"]\n\tpath = {path}\n\turl = https://example.com/org/modules.git\n', encoding="utf-8"
    )


def test_a_source_in_a_submodule_not_checked_out_is_not_judged(tmp_path):
    root = _with_source(tmp_path, "      source:\n        source_path: vendor/modules/vpc\n")
    _submodule(root, "vendor/modules")

    assert _findings(root) == []  # no folder yet: `git submodule update` may run before the build

    (root / "vendor" / "modules").mkdir(parents=True)
    assert _findings(root) == []  # an empty folder is a submodule not checked out


def test_a_source_in_a_checked_out_submodule_is_judged(tmp_path):
    root = _with_source(tmp_path, "      source:\n        source_path: vendor/modules/vpc\n")
    _submodule(root, "vendor/modules")
    _file(root, "vendor/modules/README.md")

    [(_, code, _, _)] = _findings(root)

    assert code == "source_path_missing"


def test_submodules_of_a_real_git_repository_are_read(tmp_path):
    """The `.gitmodules` git writes, read from the repository that holds the solution."""
    root = _with_source(tmp_path, "      source:\n        source_path: vendor/modules/vpc\n")
    try:
        subprocess.run(["git", "init", "-q", str(root)], check=True, capture_output=True)
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("git is not available")
    (root / ".gitmodules").write_text(
        '[submodule "modules"]\n\tpath = vendor/modules\n\turl = https://example.com/org/modules.git\n',
        encoding="utf-8",
    )

    assert _findings(root) == []


# ---------------------------------------------------------------------------
# A script provisioner's script.file
# ---------------------------------------------------------------------------

_SCRIPT = "      source:\n        source_path: infra\n      script:\n        file: deploy.sh\n"


def _script_solution(tmp_path: Path) -> Path:
    root = _with_source(tmp_path, _SCRIPT)
    _edit(root / "workspace.yaml", "tool: terraform", "tool: script")
    return root


def test_a_script_the_provisioner_runs_must_be_in_its_source(tmp_path):
    root = _script_solution(tmp_path)

    [(severity, code, location, message)] = _findings(root)
    _file(root, "infra/deploy.sh")

    assert (severity, code, location) == ("error", "provisioner_script_missing", "spec.provisioners.0.script.file")
    assert "runs script file 'deploy.sh', which does not exist in its source 'infra' (in the solution)" in message
    assert _findings(root) == []


def test_a_script_named_in_another_case_is_an_error(tmp_path, case_insensitive):
    root = _script_solution(tmp_path)
    _file(root, "infra/Deploy.sh")

    [(_, code, _, message)] = _findings(root)

    assert code == "provisioner_script_missing"
    if case_insensitive:
        assert "the file is 'infra/Deploy.sh'" in message


# ---------------------------------------------------------------------------
# Modules: an error when a deployment builds the module, a warning when none does
# ---------------------------------------------------------------------------


def _module(root: Path, source: str, *, attached: str | None = None) -> None:
    """Module `web` with `source`; `attached` is its namespace reference's extra YAML (`""`: enabled), or `None` for
    a module no namespace attaches."""
    (root / "module.yaml").write_text(
        "apiVersion: strata.huybrechts.xyz/v2\nkind: module\nmeta:\n  name: web\nspec:\n  type: helm\n"
        f"  source:\n{source}",
        encoding="utf-8",
    )
    if attached is None:
        return
    (root / "namespace.yaml").write_text(
        "apiVersion: strata.huybrechts.xyz/v2\nkind: namespace\nmeta:\n  name: apps\nspec:\n"
        f"  modules:\n    - name: web\n      module: web\n{attached}",
        encoding="utf-8",
    )
    _edit(root / "workspace.yaml", "  providers:\n    - p1\n", "  providers:\n    - p1\n  namespaces:\n    - apps\n")


def test_a_module_a_deployment_builds_must_have_its_source(tmp_path):
    root = _terraform_solution(tmp_path)
    _module(root, "    source_path: charts/web\n", attached="")

    [(severity, code, location, message)] = _findings(root)
    _file(root, "charts/web/Chart.yaml")

    assert (severity, code, location) == ("error", "source_path_missing", "spec.source.source_path")
    assert message.startswith("Module 'web': source_path 'charts/web' does not exist (in the solution).")
    assert _findings(root) == []


@pytest.mark.parametrize("attached", [None, "      enabled: false\n"], ids=["unattached", "disabled"])
def test_a_module_no_deployment_builds_only_warns(tmp_path, attached):
    root = _terraform_solution(tmp_path)
    _module(root, "    source_path: charts/web\n", attached=attached)

    [(severity, code, _, message)] = _findings(root)

    assert (severity, code) == ("warning", "source_path_missing")
    assert message.endswith("No deployment builds it yet.")


def test_a_chart_module_is_not_judged(tmp_path):
    root = _terraform_solution(tmp_path)
    _module(root, "    chart_repository: https://charts.example.io\n    chart_name: web\n    chart_version: 1.0.0\n")

    assert _findings(root) == []


# ---------------------------------------------------------------------------
# Assets
# ---------------------------------------------------------------------------


def _asset(root: Path, spec: str, *, slot: bool = True) -> None:
    (root / "asset.yaml").write_text(
        f"apiVersion: strata.huybrechts.xyz/v2\nkind: asset\nmeta:\n  name: api\nspec:\n{spec}", encoding="utf-8"
    )
    if slot:
        _edit(
            root / "workspace.yaml",
            "  providers:\n    - p1\n",
            "  providers:\n    - p1\n  assets:\n    - slot: api\n      asset: api\n",
        )


def test_an_asset_with_a_plain_path_must_be_there(tmp_path):
    root = _terraform_solution(tmp_path)
    _asset(root, "  source_path: assets/openapi.json\n")

    [(severity, code, location, _)] = _findings(root)
    _file(root, "assets/openapi.json")

    assert (severity, code, location) == ("error", "source_path_missing", "spec.source_path")
    assert _findings(root) == []


def test_an_asset_no_workspace_uses_only_warns(tmp_path):
    root = _terraform_solution(tmp_path)
    _asset(root, "  source_path: assets/openapi.json\n", slot=False)

    [(severity, _, _, _)] = _findings(root)

    assert severity == "warning"


@pytest.mark.parametrize("source_path", ["assets/{deploy_tier}/openapi.json", "assets/*.json", "assets/**"])
def test_an_asset_path_filled_or_matched_at_build_time_is_not_judged(tmp_path, source_path):
    root = _terraform_solution(tmp_path)
    _asset(root, f'  source_path: "{source_path}"\n')

    assert _findings(root) == []


_LOCATION = "  location:\n    url: https://example.com/org/specs.git\n    reference: v2\n  source_path: openapi.json\n"


def test_an_asset_location_is_judged_only_when_its_checkout_is_there(tmp_path):
    root = _terraform_solution(tmp_path)
    _asset(root, _LOCATION)

    assert _findings(root) == []

    (root / ".strata" / "assets" / "api" / "v2").mkdir(parents=True)
    [(_, code, _, message)] = _findings(root)
    assert code == "source_path_missing"
    assert "(in the asset's checkout at '" in message


def test_an_asset_a_version_pins_is_not_judged(tmp_path):
    root = _terraform_solution(tmp_path)
    _asset(root, _LOCATION)
    (root / ".strata" / "assets" / "api" / "v2").mkdir(parents=True)
    (root / "version.yaml").write_text(
        "apiVersion: strata.huybrechts.xyz/v2\nkind: version\nmeta:\n  name: prd\nspec:\n"
        "  pins:\n    assets:\n      api: v3\n",
        encoding="utf-8",
    )

    assert _findings(root) == []
