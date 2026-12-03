#!/usr/bin/env python3
"""P7 of docs/design/ai-output-review.md: the deployment README a git audit sink keeps beside a deployment's records.

The renderer is pure and tested on manifests built here; the push is tested with real `git`, on both sink paths
(strata's own clone of a `reference` remote, and a pipeline's checkout of a `path` remote), and once end to end
through `deploy plan --summary` and `deploy apply` into a bare repository.
"""

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from test_audit_review import terraform  # noqa: F401  the fake terraform fixture
from test_deploy_controller import _terraform_solution, _write

import strata.controllers.audit_push as audit_push_module
import strata.controllers.audit_run as audit_run_module
from strata.commands.cli import cli
from strata.commands.exit_codes import EXIT_SUCCESS
from strata.controllers.audit_push import PushResult, push_audit_files
from strata.controllers.deployment_readme import (
    HISTORY_ROWS,
    README_FILENAME,
    Record,
    read_records,
    render_deployment_readme,
)
from strata.models.audit_manifest_model import DeploymentManifestModel
from strata.models.audit_model import AuditGitSinkTargetModel
from strata.models.solution_model import SolutionModel

_git_missing = pytest.mark.skipif(shutil.which("git") is None, reason="git not on PATH")
_REAL_WHICH = shutil.which


@pytest.fixture(autouse=True)
def _outside_ci(monkeypatch):
    for name in ("TF_BUILD", "GITHUB_ACTIONS"):
        monkeypatch.delenv(name, raising=False)


def _manifest(folder: str, **fields: Any) -> DeploymentManifestModel:
    """A record of `qas-contoso` started at `folder`'s time; `fields` override any of its fields."""
    started = f"{folder[:4]}-{folder[4:6]}-{folder[6:8]}T{folder[9:11]}:{folder[11:13]}:{folder[13:15]}+00:00"
    data: dict[str, Any] = {
        "execution_id": f"run-{folder}",
        "action": "deploy",
        "version": "2.15.0",
        "deployment": "qas-contoso",
        "workspace": "shop",
        "environment": "qas",
        "started_at": started,
        "completed_at": started,
        "status": "success",
        "deployed_by": "build-agent",
        "artifacts": {"platform": {"hash": "sha256:0", "path": "resolved.yaml"}},
        "versions": ["ring-qas"],
        "pinned_by": "spec.version",
        "pins": {"assets/contoso-api": {"value": "v1.4.2"}, "images/web": {"value": "2.3.1"}},
    }
    data.update(fields)
    return DeploymentManifestModel.model_validate(data)


def _records(*manifests: tuple[str, DeploymentManifestModel]) -> list[Record]:
    """Newest first, as `read_records()` returns them."""
    return sorted((Record(folder, manifest) for folder, manifest in manifests), key=lambda r: r.folder, reverse=True)


def _section(readme: str, heading: str) -> str:
    """The text under `heading` up to the next heading of any level."""
    start = readme.index(heading + "\n")
    rest = readme[start + len(heading) + 1 :]
    following = [rest.index(mark) for mark in ("\n## ", "\n### ") if mark in rest]
    return rest[: min(following)] if following else rest


# ---------------------------------------------------------------------------
# The renderer
# ---------------------------------------------------------------------------


def test_a_first_deploy_names_what_runs_and_says_it_is_the_first():
    readme = render_deployment_readme("qas-contoso", _records(("20261128-150311", _manifest("20261128-150311"))))

    assert readme.startswith("# qas-contoso\n")
    assert "Workspace `shop` · environment `qas`" in readme
    deployed = _section(readme, "## Deployed")
    assert "**`ring-qas`**, deployed 2026-11-28 15:03 UTC by build-agent." in deployed
    assert "[Record](20261128-150311/_manifest.json)" in deployed
    assert "| `assets/contoso-api` | `v1.4.2` |" in deployed
    assert "| `images/web` | `2.3.1` |" in deployed
    assert "None: this is the first recorded deploy." in readme
    assert "## Last attempt" not in readme
    assert "## History (last 10)" in readme


def test_an_upgrade_lists_the_pins_that_changed_since_the_previous_deploy():
    newer_pins = {"assets/contoso-api": {"value": "v1.5.0"}, "images/worker": {"value": "1.0.0"}}
    readme = render_deployment_readme(
        "qas-contoso",
        _records(
            ("20261128-150311", _manifest("20261128-150311")),
            ("20261202-091240", _manifest("20261202-091240", pins=newer_pins)),
        ),
    )

    changes = _section(readme, "### Changes since the previous deploy (2026-11-28 15:03 UTC)")
    assert changes.strip().splitlines() == [
        "- `~` `assets/contoso-api`: `v1.4.2` → `v1.5.0`",
        "- `-` `images/web`: was `2.3.1`",
        "- `+` `images/worker`: `1.0.0`",
    ]


def test_a_redeploy_of_the_same_pins_says_nothing_changed():
    readme = render_deployment_readme(
        "qas-contoso",
        _records(("20261128-150311", _manifest("20261128-150311")), ("20261202-091240", _manifest("20261202-091240"))),
    )

    assert "No pin changed." in readme


def test_a_failed_last_attempt_is_shown_apart_from_what_runs():
    failed = _manifest(
        "20261202-140301",
        status="failed",
        stages=[{"name": "apply_infra", "status": "success"}, {"name": "apply_apps", "status": "failed"}],
    )
    readme = render_deployment_readme(
        "qas-contoso", _records(("20261202-091240", _manifest("20261202-091240")), ("20261202-140301", failed))
    )

    assert "deployed 2026-12-02 09:12 UTC" in _section(readme, "## Deployed")
    attempt = _section(readme, "## Last attempt")
    assert "Deploy **failed at `apply_apps`**, 2026-12-02 14:03 UTC by build-agent." in attempt
    assert "[Record](20261202-140301/_manifest.json)" in attempt
    assert "| 2026-12-02 14:03 UTC | deploy | failed at `apply_apps` |" in readme


def test_a_restricted_run_is_a_last_attempt_and_says_how_it_was_restricted():
    restricted = _manifest("20261202-140301", restricted={"stages": ["apply_apps"], "scopes": ["web"]})
    readme = render_deployment_readme(
        "qas-contoso", _records(("20261202-091240", _manifest("20261202-091240")), ("20261202-140301", restricted))
    )

    assert "success (restricted to stage apply\\_apps; scope web)" in _section(readme, "## Last attempt")


def test_a_partial_run_names_its_step():
    partial = _manifest(
        "20261202-140301",
        status="partial",
        stages=[{"name": "apply_infra", "status": "success"}, {"name": "apply_apps", "status": "failed"}],
    )
    readme = render_deployment_readme("qas-contoso", _records(("20261202-140301", partial)))

    assert "Nothing: no complete, successful deploy is recorded." in readme
    assert "Deploy **partial at `apply_apps`**" in readme


def test_a_destroy_decides_and_the_next_deploy_starts_over():
    destroyed = _manifest("20261201-080000", action="destroy", pins=None)
    readme = render_deployment_readme(
        "qas-contoso", _records(("20261128-150311", _manifest("20261128-150311")), ("20261201-080000", destroyed))
    )
    assert "**Destroyed** 2026-12-01 08:00 UTC by build-agent." in readme

    redeployed = render_deployment_readme(
        "qas-contoso",
        _records(
            ("20261128-150311", _manifest("20261128-150311")),
            ("20261201-080000", destroyed),
            ("20261202-091240", _manifest("20261202-091240")),
        ),
    )
    assert "The deployment was destroyed before this deploy: every pin above is new." in redeployed


def test_a_record_from_before_pins_were_recorded_says_why_they_are_not_known():
    old = _manifest("20261128-150311", version="2.14.0", pins=None, versions=None, pinned_by=None)
    readme = render_deployment_readme(
        "qas-contoso", _records(("20261128-150311", old), ("20261202-091240", _manifest("20261202-091240")))
    )

    assert "Not known: the previous deploy's pins are not recorded (its last deploy was recorded by strata 2.14.0" in (
        readme
    )


def test_the_run_commit_and_verification_are_named():
    readme = render_deployment_readme(
        "qas-contoso",
        _records(
            (
                "20261202-091240",
                _manifest(
                    "20261202-091240",
                    pipeline={
                        "system": "azure_devops",
                        "run_id": "4711",
                        "run_number": "20261202.3",
                        "url": "https://dev.example.com/_build/results?buildId=4711",
                    },
                    commit_sha="a1b2c3d4e5f6a7b8c9d0",
                    commit_dirty=True,
                    verified=False,
                ),
            )
        ),
    )

    assert (
        "[run 20261202.3](https://dev.example.com/_build/results?buildId=4711), commit `a1b2c3d4e5f6` (uncommitted "
        "changes), **verification failed**." in readme
    )


def test_a_pipeline_url_that_is_not_plain_https_is_not_linked():
    readme = render_deployment_readme(
        "qas-contoso",
        _records(
            (
                "20261202-091240",
                _manifest(
                    "20261202-091240",
                    pipeline={"system": "github_actions", "run_id": "9", "url": "javascript:alert(1)"},
                ),
            )
        ),
    )

    assert "run 9" in readme
    assert "javascript" not in readme


@pytest.mark.parametrize(
    ("review", "expected"),
    [
        (
            {
                "path": "_review.md",
                "sha256": "sha256:0",
                "required": True,
                "reasons": ["replace: apply_infra: azurerm_postgresql_flexible_server.main (cannot update in place)"],
                "plan_matches": True,
                "ai": {
                    "integration": "claude",
                    "provider": "claude",
                    "model": "claude-haiku-5-5",
                    "risk": "high",
                    "prompt_version": "plan-review/1",
                },
            },
            [
                "A person was asked to approve (1 reason). [The review](20261202-091240/_review.md)",
                "- replace: apply\\_infra: azurerm\\_postgresql\\_flexible\\_server.main (cannot update in place)",
                "AI risk: **high** (`claude`, `claude-haiku-5-5`). The plan applied is the plan reviewed.",
            ],
        ),
        (
            {"path": "_review.md", "sha256": "sha256:0", "required": False, "ai_skipped": "not configured"},
            ["No approval was asked for. [The review](20261202-091240/_review.md)", "No AI section: not configured."],
        ),
        (
            {"path": "_review.md", "sha256": "sha256:0", "required": True, "withheld": True, "reasons": ["hidden"]},
            ["The review was withheld: it held a value that must not be shown, so a person was asked."],
        ),
        (
            {"path": "_review.md", "sha256": "sha256:0", "required": False, "plan_matches": False},
            ["**The plan applied is not the plan reviewed.**"],
        ),
    ],
)
def test_the_plan_review_of_the_deploy_that_runs(review, expected):
    readme = render_deployment_readme(
        "qas-contoso", _records(("20261202-091240", _manifest("20261202-091240", review=review)))
    )

    section = _section(readme, "### Plan review")
    for line in expected:
        assert line in section
    if review.get("withheld"):
        assert "hidden" not in section


def test_the_history_keeps_the_last_ten_and_counts_the_rest():
    records = _records(*((f"202612{day:02d}-090000", _manifest(f"202612{day:02d}-090000")) for day in range(1, 13)))

    readme = render_deployment_readme("qas-contoso", records)

    history = _section(readme, f"## History (last {HISTORY_ROWS})")
    rows = [line for line in history.splitlines() if line.startswith("| 2026")]
    assert len(rows) == HISTORY_ROWS
    assert rows[0].startswith("| 2026-12-12 09:00 UTC | deploy | success | build-agent | - |")
    assert "2 older records in the folders beside this file." in history


def test_the_history_links_each_record_and_review():
    review = {"path": "_review.md", "sha256": "sha256:0", "required": True}
    readme = render_deployment_readme(
        "qas-contoso", _records(("20261202-091240", _manifest("20261202-091240", review=review)))
    )

    assert "| [asked](20261202-091240/_review.md) | [20261202-091240](20261202-091240/_manifest.json) |" in readme


def test_markdown_in_recorded_text_cannot_break_a_table_or_add_a_link():
    hostile = _manifest(
        "20261202-091240",
        deployed_by="eve | [click](https://evil.example) <b>\nnext",
        pins={"assets/a|b": {"value": "v`1|2"}},
    )
    readme = render_deployment_readme("qas-contoso", _records(("20261202-091240", hostile)))

    assert "eve \\| \\[click\\](https://evil.example) \\<b\\> next" in readme
    assert "| `assets/a\\|b` | `v'1\\|2` |" in readme
    rows = [line for line in readme.splitlines() if line.startswith("| 2026")]
    assert len(re.findall(r"(?<!\\)\|", rows[0])) == 7  # six cells, whatever the actor's name holds


def test_an_unreadable_count_is_reported():
    readme = render_deployment_readme("qas-contoso", [], unreadable=2)

    assert "Nothing: no complete, successful deploy is recorded." in readme
    assert "No record could be read." in readme
    assert "2 records could not be read and are left out." in readme


# ---------------------------------------------------------------------------
# Reading the records
# ---------------------------------------------------------------------------


def _store(deployment_dir: Path, folder: str, manifest: DeploymentManifestModel | str) -> None:
    (deployment_dir / folder).mkdir(parents=True, exist_ok=True)
    text = manifest if isinstance(manifest, str) else manifest.model_dump_json(exclude_none=True)
    (deployment_dir / folder / "_manifest.json").write_text(text, encoding="utf-8")


def test_read_records_takes_the_timestamp_folders_of_this_deployment_newest_first(tmp_path: Path):
    deployment_dir = tmp_path / "qas-contoso"
    _store(deployment_dir, "20261128-150311", _manifest("20261128-150311"))
    _store(deployment_dir, "20261202-091240", _manifest("20261202-091240"))
    _store(deployment_dir, "20261203-000000", "{not json")
    _store(deployment_dir, "20261204-000000", _manifest("20261204-000000", deployment="qas-fabrikam"))
    _store(deployment_dir, "notes", _manifest("20261205-000000"))
    (deployment_dir / README_FILENAME).write_text("old", encoding="utf-8")

    records, unreadable = read_records(deployment_dir, "qas-contoso")

    assert [record.folder for record in records] == ["20261202-091240", "20261128-150311"]
    assert unreadable == 1


def test_read_records_of_a_missing_folder_is_empty(tmp_path: Path):
    assert read_records(tmp_path / "nowhere", "qas-contoso") == ([], 0)


# ---------------------------------------------------------------------------
# The push
# ---------------------------------------------------------------------------

_GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com"]


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run([*_GIT, *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def _bare(tmp_path: Path) -> Path:
    bare = tmp_path / "audit.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(bare))
    return bare


def _sink(readme: bool = True, action: str = "push") -> AuditGitSinkTargetModel:
    return AuditGitSinkTargetModel(remote="audit-repo", branch="main", path="audit", readme=readme, action=action)


def _solution(bare: Path, *, path: str | None = None) -> SolutionModel:
    remote: dict[str, Any] = {"name": "audit-repo", "type": "git", "url": str(bare)}
    remote.update({"path": path} if path else {"reference": "main"})
    return SolutionModel.model_validate({"meta": {"name": "s"}, "spec": {"remotes": [remote]}})


def _manifest_file(tmp_path: Path, folder: str, **fields: Any) -> dict[str, Path]:
    source = tmp_path / "out" / folder / "_manifest.json"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text(_manifest(folder, **fields).model_dump_json(exclude_none=True), encoding="utf-8")
    return {"_manifest.json": source}


def _on_server(tmp_path: Path, bare: Path, relative: str) -> str | None:
    verify = tmp_path / "verify"
    if verify.exists():
        _git(verify, "pull", "--quiet")
    else:
        _git(tmp_path, "clone", str(bare), str(verify))
    path = verify / relative
    return path.read_text(encoding="utf-8") if path.exists() else None


@_git_missing
@pytest.mark.slow
def test_the_readme_is_pushed_with_each_record_and_reads_the_earlier_ones(tmp_path: Path):
    bare = _bare(tmp_path)
    root = tmp_path / "solution"
    root.mkdir()
    relative = Path("shop", "qas-contoso")

    first = push_audit_files(
        root, _sink(), _solution(bare), _manifest_file(tmp_path, "20261128-150311"), relative / "20261128-150311", "ci"
    )
    assert first.success, first.detail
    assert first.readme_problem is None
    newer = {"assets/contoso-api": {"value": "v1.5.0"}, "images/web": {"value": "2.3.1"}}
    second = push_audit_files(
        root,
        _sink(),
        _solution(bare),
        _manifest_file(tmp_path, "20261202-091240", pins=newer),
        relative / "20261202-091240",
        "ci",
    )
    assert second.success, second.detail

    readme = _on_server(tmp_path, bare, "audit/shop/qas-contoso/README.md")
    assert readme is not None
    assert "- `~` `assets/contoso-api`: `v1.4.2` → `v1.5.0`" in readme
    assert "[20261128-150311](20261128-150311/_manifest.json)" in readme
    log = _git(tmp_path / "verify", "log", "--name-only", "--format=%s", "-1")
    assert "audit/shop/qas-contoso/README.md" in log
    assert "audit/shop/qas-contoso/20261202-091240/_manifest.json" in log


@_git_missing
@pytest.mark.slow
def test_without_readme_no_readme_is_written(tmp_path: Path):
    bare = _bare(tmp_path)
    root = tmp_path / "solution"
    root.mkdir()

    result = push_audit_files(
        root,
        _sink(readme=False),
        _solution(bare),
        _manifest_file(tmp_path, "20261128-150311"),
        Path("shop", "qas-contoso", "20261128-150311"),
        "ci",
    )

    assert result.success, result.detail
    assert _on_server(tmp_path, bare, "audit/shop/qas-contoso/20261128-150311/_manifest.json") is not None
    assert _on_server(tmp_path, bare, "audit/shop/qas-contoso/README.md") is None


@_git_missing
@pytest.mark.slow
def test_a_readme_that_cannot_be_written_leaves_the_record_to_be_pushed(tmp_path: Path, monkeypatch):
    def _fail(*_args):
        raise RuntimeError("boom")

    monkeypatch.setattr(audit_push_module, "write_deployment_readme", _fail)
    bare = _bare(tmp_path)
    root = tmp_path / "solution"
    root.mkdir()

    result = push_audit_files(
        root,
        _sink(),
        _solution(bare),
        _manifest_file(tmp_path, "20261128-150311"),
        Path("shop", "qas-contoso", "20261128-150311"),
        "ci",
    )

    assert result.success, result.detail
    assert result.readme_problem == "RuntimeError: boom"
    assert _on_server(tmp_path, bare, "audit/shop/qas-contoso/20261128-150311/_manifest.json") is not None


@_git_missing
@pytest.mark.slow
@pytest.mark.parametrize("action", ["push", "commit"])
def test_in_a_pipeline_checkout_the_readme_is_committed_with_the_record(tmp_path: Path, action: str):
    bare = _bare(tmp_path)
    seed = tmp_path / "seed"
    _git(tmp_path, "clone", str(bare), str(seed))
    (seed / "notes.md").write_text("seed\n", encoding="utf-8")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-m", "seed")
    _git(seed, "push", "origin", "HEAD:main")
    checkout = tmp_path / "solution" / "repos" / "audit"
    checkout.parent.mkdir(parents=True)
    _git(tmp_path, "clone", f"file://{bare.as_posix()}", str(checkout))
    _git(checkout, "checkout", "--detach")

    result = push_audit_files(
        tmp_path / "solution",
        _sink(action=action),
        _solution(bare, path="repos/audit"),
        _manifest_file(tmp_path, "20261128-150311"),
        Path("shop", "qas-contoso", "20261128-150311"),
        "ci",
    )

    assert result.success, result.detail
    committed = _git(checkout, "show", "--name-only", "--format=", "HEAD").splitlines()
    assert sorted(committed) == [
        "audit/shop/qas-contoso/20261128-150311/_manifest.json",
        "audit/shop/qas-contoso/README.md",
    ]
    assert _git(checkout, "status", "--porcelain") == ""


# ---------------------------------------------------------------------------
# Through the CLI
# ---------------------------------------------------------------------------


def _sink_solution(tmp_path: Path, url: str, readme: bool = True) -> Path:
    root = _terraform_solution(tmp_path)
    _write(
        root,
        "strata.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: solution\nmeta:\n  name: s\nspec:\n"
        f"  remotes:\n    - name: audit-repo\n      type: git\n      url: {json.dumps(url)}\n      reference: main\n",
    )
    _write(
        root,
        "configuration.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: configuration\nmeta:\n  name: cfg\nspec:\n"
        "  audit:\n    sinks:\n      - name: audit-repo\n        git:\n          remote: audit-repo\n"
        f"          branch: main\n          path: audit\n          readme: {str(readme).lower()}\n",
    )
    return root


def _cli(root: Path, *args: str):
    return CliRunner().invoke(cli, [*args[:2], "app", "--path", str(root), *args[2:]])


@_git_missing
@pytest.mark.slow
def test_a_reviewed_deploy_lands_in_the_readme(tmp_path: Path, terraform, monkeypatch):  # noqa: F811
    # The fake terraform answers `which` for every tool; the push needs the real git.
    monkeypatch.setattr(shutil, "which", lambda cmd, *a, **k: _REAL_WHICH(cmd, *a, **k) if cmd == "git" else cmd)
    bare = _bare(tmp_path)
    root = _sink_solution(tmp_path, str(bare))
    assert CliRunner().invoke(cli, ["build", "run", "app", "--path", str(root)]).exit_code == EXIT_SUCCESS
    assert _cli(root, "deploy", "plan", "--summary").exit_code == EXIT_SUCCESS

    result = _cli(root, "deploy", "apply", "--output", "json")

    assert result.exit_code == EXIT_SUCCESS, result.output
    codes = [item["code"] for item in json.loads(result.stdout)["diagnostics"]]
    assert not [code for code in codes if code.startswith("audit_")], result.stdout
    verify = tmp_path / "verify"
    _git(tmp_path, "clone", str(bare), str(verify))
    (readme_path,) = verify.rglob(README_FILENAME)
    readme = readme_path.read_text(encoding="utf-8")
    assert readme.startswith("# app\n")
    assert "A person was asked to approve (1 reason)." in readme
    assert "The plan applied is the plan reviewed." in readme
    (folder,) = [path for path in readme_path.parent.iterdir() if path.is_dir()]
    assert f"[Record]({folder.name}/_manifest.json)" in readme


def test_a_readme_problem_is_a_warning(tmp_path: Path, terraform, monkeypatch):  # noqa: F811
    root = _sink_solution(tmp_path, "https://example.invalid/audit.git")
    monkeypatch.setattr(
        audit_run_module, "push_audit_files", lambda *a, **k: PushResult(True, readme_problem="OSError: disk full")
    )
    assert CliRunner().invoke(cli, ["build", "run", "app", "--path", str(root)]).exit_code == EXIT_SUCCESS

    result = _cli(root, "deploy", "run", "--output", "json")

    assert result.exit_code == EXIT_SUCCESS, result.output
    (warning,) = [item for item in json.loads(result.stdout)["diagnostics"] if item["code"] == "audit_readme_failed"]
    assert "OSError: disk full" in warning["message"]
