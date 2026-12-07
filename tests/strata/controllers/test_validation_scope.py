#!/usr/bin/env python3
"""Tests for the scope of a run that names deployments (docs/design/scoped-validation.md)."""

import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from click.testing import CliRunner
from solution_files import create_declared_sources

from strata.commands.cli import cli
from strata.commands.exit_codes import EXIT_SUCCESS, EXIT_USAGE, EXIT_VALIDATION
from strata.controllers.deployment_resolution import resolve_deployment_chains
from strata.controllers.solution_context import SolutionContext, open_solution
from strata.controllers.solution_controller import FailedDocument
from strata.controllers.validation_scope import (
    UnknownDeploymentError,
    ValidationScope,
    source_file,
    validation_scope,
)
from strata.utils.diagnostics import Diagnostic, Diagnostics, Severity
from strata.utils.errors import UsageError, ValidationError
from strata.utils.layout import manifest_path

_HEADER = "apiVersion: strata.huybrechts.xyz/v2\nkind: {kind}\nmeta:\n  name: {name}\nspec:\n"


def _write(root: Path, relative: str, kind: str, name: str, spec: str) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_HEADER.format(kind=kind, name=name) + spec, encoding="utf-8")
    create_declared_sources(root, spec)
    return path


def _hub(tmp_path: Path) -> Path:
    """A hub workspace shared by two spokes, each with its own environment; spoke-a extends a partial base and its
    environment extends a partial environment."""
    root = tmp_path / "sln"
    root.mkdir()
    (root / "strata.yaml").write_text(_HEADER.format(kind="solution", name="s") + "  {}\n", encoding="utf-8")
    _write(root, "platform/provider.yaml", "provider", "p1", "  type: local\n  region: local\n")
    _write(
        root,
        "platform/workspace.yaml",
        "workspace",
        "main",
        "  providers:\n    - p1\n  namespaces:\n    - apps\n"
        "  provisioners:\n    - name: tf\n      tool: terraform\n      source:\n        source_path: infra\n",
    )
    _write(root, "platform/namespace.yaml", "namespace", "apps", "  modules:\n    - name: web\n      module: web\n")
    _write(
        root,
        "platform/module.yaml",
        "module",
        "web",
        "  type: compose\n  source:\n    source_path: web\n  services:\n    - name: web\n      image: nginx:1.27\n",
    )
    _write(root, "deploy/hub/base.yaml", "deployment", "spoke-base", "  partial: true\n  workspace: main\n")
    _write(root, "deploy/hub/environment.yaml", "environment", "env-base", "  partial: true\n")
    _write(root, "deploy/hub/spoke-a/environment.yaml", "environment", "prd-a", "  extends: env-base\n")
    _write(
        root,
        "deploy/hub/spoke-a/deployment.yaml",
        "deployment",
        "spoke-a",
        "  extends: spoke-base\n  environments:\n    - prd-a\n",
    )
    _write(root, "deploy/hub/spoke-b/environment.yaml", "environment", "prd-b", "  {}\n")
    _write(
        root,
        "deploy/hub/spoke-b/deployment.yaml",
        "deployment",
        "spoke-b",
        "  workspace: main\n  environments:\n    - prd-b\n",
    )
    return root


def _scope(context: SolutionContext, *deployments: str) -> ValidationScope:
    resolved, _ = resolve_deployment_chains(context.controller.index)
    return validation_scope(context.controller.index, resolved, list(deployments), manifest_path(context.root))


def _relative(scope: ValidationScope, root: Path) -> set[str]:
    return {Path(file).relative_to(root).as_posix() for file in scope.files}


def test_the_scope_holds_what_the_deployment_reaches_and_not_its_sibling(tmp_path: Path):
    root = _hub(tmp_path)
    context = open_solution(root)
    assert context.ok, context.diagnostics.messages()

    scope = _scope(context, "spoke-a")

    assert scope.deployments == ("spoke-a",)
    assert scope.documents >= {
        ("deployment", "spoke-a"),
        ("deployment", "spoke-base"),
        ("workspace", "main"),
        ("namespace", "apps"),
        ("module", "web"),
        ("provider", "p1"),
        ("environment", "prd-a"),
        ("environment", "env-base"),
    }
    assert ("deployment", "spoke-b") not in scope.documents
    assert ("environment", "prd-b") not in scope.documents
    assert _relative(scope, root) == {
        "strata.yaml",
        "platform/provider.yaml",
        "platform/workspace.yaml",
        "platform/namespace.yaml",
        "platform/module.yaml",
        "deploy/hub/base.yaml",
        "deploy/hub/environment.yaml",
        "deploy/hub/spoke-a/environment.yaml",
        "deploy/hub/spoke-a/deployment.yaml",
    }


def test_two_deployments_scope_both(tmp_path: Path):
    root = _hub(tmp_path)
    scope = _scope(open_solution(root), "spoke-a", "spoke-b")

    assert {"deploy/hub/spoke-a/deployment.yaml", "deploy/hub/spoke-b/deployment.yaml"} <= _relative(scope, root)


def test_an_unknown_deployment_is_refused(tmp_path: Path):
    context = open_solution(_hub(tmp_path))

    with pytest.raises(UnknownDeploymentError, match="unknown deployment: spoke-c") as refused:
        _scope(context, "spoke-c")
    assert refused.value.unread == ()


def test_a_bug_in_the_walk_is_not_taken_for_an_unknown_deployment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """`KeyError` is a `LookupError` too; only `UnknownDeploymentError` becomes a usage error."""

    def broken(*args: object, **kwargs: object) -> None:
        raise KeyError("spoke-a")

    monkeypatch.setattr("strata.controllers.validation_scope.reference_edges", broken)

    with pytest.raises(KeyError):
        open_solution(_hub(tmp_path)).require_valid(deployments=["spoke-a"])


def test_a_solution_wide_document_is_in_every_scope(tmp_path: Path):
    root = _hub(tmp_path)
    _write(root, "deploy/hub/spoke-b/integration.yaml", "integration", "tf", "  type: terraform\n")
    context = open_solution(root)
    assert context.ok, context.diagnostics.messages()

    scope = _scope(context, "spoke-a")

    assert "deploy/hub/spoke-b/integration.yaml" in _relative(scope, root)
    assert scope.needs("configuration", "anything") is True
    assert scope.needs("solution", None) is True


def test_a_name_nothing_indexes_is_needed_when_the_scope_names_it(tmp_path: Path):
    root = _hub(tmp_path)
    _write(
        root,
        "deploy/hub/spoke-a/deployment.yaml",
        "deployment",
        "spoke-a",
        "  extends: spoke-base\n  environments:\n    - prd-a\n    - ghost\n",
    )
    scope = _scope(open_solution(root), "spoke-a")

    assert scope.needs("environment", "ghost") is True
    assert scope.needs("environment", "prd-b") is False
    assert scope.needs("environment", None) is None
    assert scope.needs(None, None) is None


def _finding(source: str | None, related: tuple[str, ...] = ()) -> Diagnostic:
    return Diagnostic(severity=Severity.ERROR, message="m", source=source, related=related)


def test_a_finding_is_held_by_its_file_or_a_related_one(tmp_path: Path):
    root = _hub(tmp_path)
    scope = _scope(open_solution(root), "spoke-a")
    inside = str(root / "deploy/hub/spoke-a/deployment.yaml")
    outside = str(root / "deploy/hub/spoke-b/deployment.yaml")

    assert scope.holds(_finding(inside))
    assert scope.holds(_finding(f"{inside} (document 2)"))
    assert scope.holds(_finding(None))
    assert scope.holds(_finding(outside, related=(inside,)))
    assert not scope.holds(_finding(outside))
    assert not scope.holds(_finding(f"{outside} (document 3)"))


def test_source_file_drops_only_the_loaders_document_suffix():
    assert source_file("a/b.yaml (document 2)") == "a/b.yaml"
    assert source_file("a/b.yaml") == "a/b.yaml"
    assert source_file("a/(document 2)/b.yaml") == "a/(document 2)/b.yaml"


def test_diagnostics_add_keeps_related_files():
    found = Diagnostics()
    found.warning("twice", source="a.yaml", related=("b.yaml",))

    assert found.items[0].related == ("b.yaml",)
    assert "related" not in found.items[0].to_dict()


# -- the loader's record of what it could not index -------------------------------------------------------------


def _failed(context: SolutionContext, root: Path) -> list[tuple[str, str | None, str | None, str]]:
    return [
        (Path(item.source).relative_to(root).as_posix(), item.kind, item.name, item.reason)
        for item in context.controller.failed
    ]


def test_the_loader_records_each_document_it_could_not_index(tmp_path: Path):
    root = _hub(tmp_path)
    (root / "deploy/hub/spoke-b/broken.yaml").write_text("kind: [unclosed\n", encoding="utf-8")
    _write(root, "deploy/hub/spoke-b/future.yaml", "sku", "premium", "  tier: 3\n")
    _write(root, "deploy/hub/spoke-b/invalid.yaml", "environment", "prd-c", "  partial: maybe\n")
    _write(root, "deploy/hub/spoke-b/again.yaml", "environment", "prd-a", "  {}\n")
    _write(root, "deploy/hub/spoke-b/nested.yaml", "solution", "other", "  {}\n")

    context = open_solution(root)

    failed = _failed(context, root)
    # Which copy of a duplicate is indexed follows the walk order; the other one is recorded.
    copies = {"deploy/hub/spoke-a/environment.yaml", "deploy/hub/spoke-b/again.yaml"}
    duplicates = [item for item in failed if item[3] == "duplicate_document"]
    assert len(duplicates) == 1 and duplicates[0][0] in copies and duplicates[0][1:3] == ("environment", "prd-a")
    assert sorted(item for item in failed if item[3] != "duplicate_document") == [
        ("deploy/hub/spoke-b/broken.yaml", None, None, "unparseable"),
        ("deploy/hub/spoke-b/future.yaml", "sku", "premium", "unknown_kind"),
        ("deploy/hub/spoke-b/invalid.yaml", "environment", "prd-c", "invalid"),
        ("deploy/hub/spoke-b/nested.yaml", "solution", "other", "nested_solution"),
    ]
    finding = next(item for item in context.diagnostics.items if item.code == "duplicate_document")
    (kept,) = copies - {duplicates[0][0]}
    assert finding.related == (str(root / kept),)


def test_a_clean_load_records_nothing(tmp_path: Path):
    assert open_solution(_hub(tmp_path)).controller.failed == []


def test_a_failed_document_is_needed_only_when_the_scope_names_it(tmp_path: Path):
    root = _hub(tmp_path)
    scope = _scope(open_solution(root), "spoke-a")
    where = root / "x.yaml"

    assert scope.needs_failure(FailedDocument(where, "environment", "prd-a", "duplicate_document")) is True
    assert scope.needs_failure(FailedDocument(where, "environment", "prd-b", "invalid")) is False
    assert scope.needs_failure(FailedDocument(where, "sku", "premium", "unknown_kind")) is False
    assert scope.needs_failure(FailedDocument(where, "configuration", "c", "invalid")) is True
    assert scope.needs_failure(FailedDocument(where, None, None, "unparseable")) is None


# -- a scoped run: resolve() and require_valid() with deployments ----------------------------------------------


def _spoke_b_names(root: Path, *environments: str) -> None:
    _write(
        root,
        "deploy/hub/spoke-b/deployment.yaml",
        "deployment",
        "spoke-b",
        "  workspace: main\n  environments:\n" + "".join(f"    - {name}\n" for name in environments),
    )


def _codes(context: SolutionContext) -> set[str | None]:
    return {item.code for item in context.diagnostics.items}


def _outside(context: SolutionContext) -> Diagnostic:
    [summary] = [item for item in context.diagnostics.items if item.code == "outside_scope"]
    assert summary.severity is Severity.INFO and summary.hint
    return summary


def test_a_clean_scoped_run_reports_nothing_left_out(tmp_path: Path):
    context = open_solution(_hub(tmp_path)).require_valid(deployments=["spoke-a"])

    assert "outside_scope" not in _codes(context)
    assert context.scope_outcome is not None and context.scope_outcome.outside == 0


def test_information_outside_the_scope_is_dropped_uncounted(tmp_path: Path):
    """An unreferenced sibling document is an info: it never fails a run, so a scoped run neither reports nor counts
    it."""
    root = _hub(tmp_path)
    _write(root, "deploy/hub/spoke-b/spare.yaml", "environment", "spare", "  {}\n")
    assert "document_unreferenced" in _codes(open_solution(root).require_valid())

    context = open_solution(root).require_valid(deployments=["spoke-a"])

    assert "document_unreferenced" not in _codes(context)
    assert "outside_scope" not in _codes(context)
    assert context.scope_outcome is not None and context.scope_outcome.outside == 0


def test_a_siblings_semantic_error_does_not_fail_the_scope(tmp_path: Path):
    """The team's case: spoke-b names a value the platform no longer has."""
    root = _hub(tmp_path)
    _spoke_b_names(root, "prd-b", "premium")

    with pytest.raises(ValidationError):
        open_solution(root).require_valid()
    with pytest.raises(ValidationError) as failed:
        open_solution(root).require_valid(deployments=["spoke-b"])
    assert any(item.code == "unknown_reference" for item in failed.value.diagnostics.errors)

    context = open_solution(root).require_valid(deployments=["spoke-a"])
    summary = _outside(context)
    assert "deploy/hub/spoke-b/deployment.yaml" in summary.message
    assert "outside the scope of deployment 'spoke-a'" in summary.message
    assert "failed to load" not in summary.message
    assert context.scope_outcome is not None and context.scope_outcome.outside >= 1


def test_the_scope_fails_when_it_includes_the_broken_sibling(tmp_path: Path):
    root = _hub(tmp_path)
    _spoke_b_names(root, "prd-b", "premium")

    with pytest.raises(ValidationError):
        open_solution(root).require_valid(deployments=["spoke-a", "spoke-b"])


def test_a_siblings_schema_failure_does_not_fail_the_scope(tmp_path: Path):
    root = _hub(tmp_path)
    _write(root, "deploy/hub/spoke-b/environment.yaml", "environment", "prd-b", "  partial: maybe\n")

    context = open_solution(root).require_valid(deployments=["spoke-a"])

    summary = _outside(context)
    assert "including 1 file that failed to load" in summary.message
    assert context.scope_outcome is not None
    assert context.scope_outcome.failed_outside == (str(root / "deploy/hub/spoke-b/environment.yaml"),)


def test_a_needed_schema_failure_stops_the_run_with_its_own_error(tmp_path: Path):
    root = _hub(tmp_path)
    _write(root, "deploy/hub/spoke-b/environment.yaml", "environment", "prd-b", "  partial: maybe\n")

    with pytest.raises(ValidationError) as failed:
        open_solution(root).require_valid(deployments=["spoke-b"])

    errors = failed.value.diagnostics.errors
    assert errors and all(Path(source_file(item.source or "")).name == "environment.yaml" for item in errors)
    assert "unknown_reference" not in {item.code for item in errors}


def test_a_selected_deployment_that_failed_to_load_reports_its_own_error(tmp_path: Path):
    root = _hub(tmp_path)
    _write(root, "deploy/hub/spoke-b/deployment.yaml", "deployment", "spoke-b", "  workspace: [main]\n")

    with pytest.raises(ValidationError) as failed:
        open_solution(root).require_valid(deployments=["spoke-b"])
    assert all(
        source_file(item.source or "") == str(root / "deploy/hub/spoke-b/deployment.yaml")
        for item in failed.value.diagnostics.errors
    )

    open_solution(root).require_valid(deployments=["spoke-a"])


def test_an_unknown_kind_in_a_sibling_does_not_fail_the_scope(tmp_path: Path):
    root = _hub(tmp_path)
    _write(root, "deploy/hub/spoke-b/future.yaml", "sku", "premium", "  tier: 3\n")

    context = open_solution(root).require_valid(deployments=["spoke-a"])

    assert "unknown_kind" not in _codes(context)
    assert "including 1 file that failed to load" in _outside(context).message


def test_an_unparseable_file_is_a_warning_in_a_scoped_run(tmp_path: Path):
    root = _hub(tmp_path)
    (root / "deploy/hub/spoke-b/broken.yaml").write_text("kind: [unclosed\n", encoding="utf-8")

    with pytest.raises(ValidationError):
        open_solution(root).require_valid()
    context = open_solution(root).require_valid(deployments=["spoke-a"])

    [warning] = [item for item in context.diagnostics.items if item.code == "unparseable"]
    assert warning.severity is Severity.WARNING and warning.hint and "--deployment" in warning.hint


def test_a_duplicate_of_a_needed_name_fails_the_scope(tmp_path: Path):
    root = _hub(tmp_path)
    _write(root, "deploy/hub/spoke-b/again.yaml", "environment", "prd-a", "  {}\n")

    with pytest.raises(ValidationError) as failed:
        open_solution(root).require_valid(deployments=["spoke-a"])
    assert "duplicate_document" in {item.code for item in failed.value.diagnostics.errors}


def test_a_duplicate_of_a_name_the_scope_does_not_need_is_left_out(tmp_path: Path):
    root = _hub(tmp_path)
    _write(root, "deploy/hub/spoke-b/again.yaml", "environment", "prd-b", "  {}\n")

    context = open_solution(root).require_valid(deployments=["spoke-a"])

    assert "duplicate_document" not in _codes(context)


def test_a_broken_solution_wide_document_fails_every_scope(tmp_path: Path):
    root = _hub(tmp_path)
    _write(root, "deploy/hub/spoke-b/configuration.yaml", "configuration", "platform", "  providers: 3\n")

    with pytest.raises(ValidationError):
        open_solution(root).require_valid(deployments=["spoke-a"])


def test_an_unknown_deployment_is_a_usage_error(tmp_path: Path):
    with pytest.raises(UsageError, match="Unknown deployment: spoke-c") as refused:
        open_solution(_hub(tmp_path)).require_valid(deployments=["spoke-c"])
    assert "could not be read" not in str(refused.value)


def test_an_unparseable_selected_deployment_names_the_file_it_may_be_in(tmp_path: Path):
    """The loader cannot read a name from YAML that does not parse, so the deployment is unknown; the message says
    which file may define it instead of hiding the parse error."""
    root = _hub(tmp_path)
    (root / "deploy/hub/spoke-b/deployment.yaml").write_text("kind: deployment\nmeta: [unclosed\n", encoding="utf-8")

    with pytest.raises(UsageError) as refused:
        open_solution(root).require_valid(deployments=["spoke-b"])

    message = str(refused.value)
    assert message.startswith("Unknown deployment: spoke-b. 1 file could not be read and may define it:")
    assert "deploy/hub/spoke-b/deployment.yaml" in message and str(root) not in message
    assert "strata validate" in message
    open_solution(root).require_valid(deployments=["spoke-a"])  # a warning there, not a failure


def test_a_needed_load_failure_records_that_the_checks_did_not_run(tmp_path: Path):
    root = _hub(tmp_path)
    _write(root, "deploy/hub/spoke-b/environment.yaml", "environment", "prd-b", "  partial: maybe\n")

    context = open_solution(root)
    context.resolve(deployments=["spoke-b"])
    assert context.scope_outcome is not None and not context.scope_outcome.checked

    context = open_solution(root)
    context.resolve(deployments=["spoke-a"])
    assert context.scope_outcome is not None and context.scope_outcome.checked


def test_the_summary_names_at_most_five_files(tmp_path: Path):
    root = _hub(tmp_path)
    for position in range(7):
        _write(root, f"deploy/hub/spoke-b/future-{position}.yaml", "sku", f"s{position}", "  {}\n")

    summary = _outside(open_solution(root).require_valid(deployments=["spoke-a"]))

    assert summary.message.startswith("7 findings in 7 files outside the scope of deployment 'spoke-a' were")
    assert "and 2 more" in summary.message


# -- commands: validate --deployment, and the commands that name a deployment (the team's acceptance test) -------


def _cli(*args: str | Path) -> tuple[int, dict[str, Any]]:
    result = CliRunner().invoke(cli, [str(arg) for arg in args])
    return result.exit_code, json.loads(result.output) if result.output.lstrip().startswith("{") else {}


def _broken_sibling(tmp_path: Path) -> Path:
    root = _hub(tmp_path)
    _spoke_b_names(root, "prd-b", "premium")
    return root


def _diagnostic_codes(payload: dict[str, Any]) -> list[str | None]:
    return [item.get("code") for item in payload.get("diagnostics", [])]


def test_validate_scoped_to_a_deployment_passes_beside_a_broken_sibling(tmp_path: Path):
    root = _broken_sibling(tmp_path)

    assert _cli("validate", root, "-o", "json")[0] == EXIT_VALIDATION
    code, payload = _cli("validate", root, "--deployment", "spoke-a", "-o", "json")

    assert code == EXIT_SUCCESS
    assert payload["context"]["scope"] == "spoke-a"
    assert _diagnostic_codes(payload) == ["outside_scope"]


def test_validate_scoped_to_the_broken_sibling_fails(tmp_path: Path):
    root = _broken_sibling(tmp_path)

    code, payload = _cli("validate", root, "--deployment", "spoke-a", "--deployment", "spoke-b", "-o", "json")

    assert code == EXIT_VALIDATION
    assert "unknown_reference" in _diagnostic_codes(payload)
    assert "outside_scope" not in _diagnostic_codes(payload)


def test_validate_with_an_unknown_deployment_is_a_usage_error(tmp_path: Path):
    assert _cli("validate", _hub(tmp_path), "--deployment", "spoke-c")[0] == EXIT_USAGE


def test_validate_strict_fails_on_an_unparseable_file_in_a_scoped_run(tmp_path: Path):
    root = _hub(tmp_path)
    (root / "deploy/hub/spoke-b/broken.yaml").write_text("kind: [unclosed\n", encoding="utf-8")

    assert _cli("validate", root, "--deployment", "spoke-a")[0] == EXIT_SUCCESS
    assert _cli("validate", root, "--deployment", "spoke-a", "--strict")[0] == EXIT_VALIDATION


def test_validate_says_when_a_needed_load_failure_skipped_the_checks(tmp_path: Path):
    root = _hub(tmp_path)
    _write(root, "deploy/hub/spoke-b/environment.yaml", "environment", "prd-b", "  partial: maybe\n")

    failed = CliRunner().invoke(cli, ["validate", str(root), "--deployment", "spoke-b"])
    passed = CliRunner().invoke(cli, ["validate", str(root), "--deployment", "spoke-a"])

    assert failed.exit_code == EXIT_VALIDATION
    assert "cross-document checks skipped" in failed.output and "checked what the scope needs" not in failed.output
    assert passed.exit_code == EXIT_SUCCESS
    assert "checked what the scope needs" in passed.output


def test_build_run_is_scoped_to_its_deployment_and_says_what_it_left_out(tmp_path: Path):
    root = _broken_sibling(tmp_path)

    code, payload = _cli("build", "run", "spoke-a", "--path", root, "--dry-run", "-o", "json")

    assert code == EXIT_SUCCESS
    [summary] = [item for item in payload["diagnostics"] if item.get("code") == "outside_scope"]
    assert "deploy/hub/spoke-b/deployment.yaml" in summary["message"]

    code, payload = _cli("build", "run", "spoke-b", "--path", root, "--dry-run", "-o", "json")
    assert code == EXIT_VALIDATION
    assert _diagnostic_codes(payload) == ["unknown_reference"]  # what failed, not just "Validation failed"


def test_a_deploy_command_is_scoped_to_its_deployment(tmp_path: Path):
    root = _broken_sibling(tmp_path)

    code, payload = _cli("deploy", "steps", "spoke-a", "--path", root, "-o", "json")

    assert code == EXIT_SUCCESS
    assert "outside_scope" in _diagnostic_codes(payload)
    assert _cli("deploy", "steps", "spoke-b", "--path", root, "-o", "json")[0] == EXIT_VALIDATION


def _built_validation(root: Path, deployment: str) -> Any:
    for folder in ("web", "infra"):
        (root / folder).mkdir(exist_ok=True)
        (root / folder / "main.tf").write_text("# empty\n", encoding="utf-8")
    code, payload = _cli("build", "run", deployment, "--path", root, "-o", "json")
    assert code == EXIT_SUCCESS, payload
    resolved = yaml.safe_load((root / "build" / deployment / "resolved.yaml").read_text(encoding="utf-8"))
    return resolved.get("validation")


def test_the_build_records_its_scope_and_what_it_left_out(tmp_path: Path):
    root = _hub(tmp_path)
    _spoke_b_names(root, "prd-b", "premium")
    _write(root, "deploy/hub/spoke-b/environment.yaml", "environment", "prd-b", "  partial: maybe\n")

    # prd-b's load error, and spoke-b's two unknown environments: 'premium', and 'prd-b', which did not load.
    assert _built_validation(root, "spoke-a") == {
        "scope": ["spoke-a"],
        "outside_scope": 3,
        "failed_outside_scope": ["deploy/hub/spoke-b/environment.yaml"],
    }


def test_a_clean_scoped_build_records_its_scope(tmp_path: Path):
    assert _built_validation(_hub(tmp_path), "spoke-a") == {"scope": ["spoke-a"], "outside_scope": 0}


def test_a_clean_scoped_build_reports_no_scope_notice(tmp_path: Path):
    code, payload = _cli("build", "run", "spoke-a", "--path", _hub(tmp_path), "--dry-run", "-o", "json")

    assert code == EXIT_SUCCESS
    assert "outside_scope" not in _diagnostic_codes(payload)


# -- a finding computed for another document: one leaf's values, filed on a shared base ------------------------------


def _document(root: Path, relative: str, text: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("apiVersion: strata.huybrechts.xyz/v2\n" + text, encoding="utf-8")


def _profiles(tmp_path: Path, *, profile_b: str = "premium", base_environment: str | None = None) -> Path:
    """The team's case: a partial ring base picks its environment by parameter; ring-a's set says `standard`, ring-b's
    says `premium`, and only `profile-standard-env` exists (the platform version both spokes are on)."""
    root = _hub(tmp_path)
    environment = base_environment or "profile-${param:ring.profile}-env"
    _document(
        root,
        "deploy/rings/base.yaml",
        "kind: deployment\nmeta:\n  name: ring-base\nspec:\n  partial: true\n  workspace: main\n"
        f'  environments:\n    - "{environment}"\n',
    )
    _write(root, "deploy/rings/profile.yaml", "environment", "profile-standard-env", "  {}\n")
    for ring, profile in (("a", "standard"), ("b", profile_b)):
        _document(
            root,
            f"deploy/rings/{ring}/parameters.yaml",
            f"kind: parameterset\nmeta:\n  name: ring-{ring}-values\nspec:\n  values:\n    profile: {profile}\n",
        )
        _document(
            root,
            f"deploy/rings/{ring}/deployment.yaml",
            f"kind: deployment\nmeta:\n  name: ring-{ring}\n  params:\n    ring: ring-{ring}-values\n"
            "spec:\n  extends: ring-base\n",
        )
    return root


def test_a_leafs_value_filed_on_the_shared_base_is_about_that_leaf(tmp_path: Path):
    root = _profiles(tmp_path)

    with pytest.raises(ValidationError) as whole:
        open_solution(root).require_valid()
    [finding] = [item for item in whole.value.diagnostics.errors if "profile-premium-env" in item.message]
    assert finding.source == str(root / "deploy/rings/base.yaml")  # where the token is
    assert finding.subject == str(root / "deploy/rings/b/deployment.yaml")  # whose value made it wrong

    context = open_solution(root).require_valid(deployments=["ring-a"])
    summary = _outside(context)
    assert "deploy/rings/b/deployment.yaml" in summary.message
    assert "deploy/rings/base.yaml" not in summary.message

    with pytest.raises(ValidationError) as own:
        open_solution(root).require_valid(deployments=["ring-b"])
    assert any("profile-premium-env" in item.message for item in own.value.diagnostics.errors)


def test_the_teams_shared_base_case_from_the_command_line(tmp_path: Path):
    root = _profiles(tmp_path)

    code, payload = _cli("build", "run", "ring-a", "--path", root, "--dry-run", "-o", "json")
    assert code == EXIT_SUCCESS, payload
    [summary] = [item for item in payload["diagnostics"] if item.get("code") == "outside_scope"]
    assert summary["message"].startswith("1 finding in 1 file outside the scope of deployment 'ring-a' was")
    assert _cli("validate", root, "--deployment", "ring-a", "--strict")[0] == EXIT_SUCCESS

    code, payload = _cli("build", "run", "ring-b", "--path", root, "--dry-run", "-o", "json")
    assert code == EXIT_VALIDATION
    assert _diagnostic_codes(payload) == ["unknown_reference"]
    assert _cli("validate", root)[0] == EXIT_VALIDATION


def test_a_literal_error_in_the_shared_base_fails_every_leaf(tmp_path: Path):
    """The same for every leaf, so it is the base's own problem: no subject, and every scope keeps it."""
    root = _profiles(tmp_path, profile_b="standard", base_environment="profile-missing-env")

    for ring in ("ring-a", "ring-b"):
        with pytest.raises(ValidationError) as failed:
            open_solution(root).require_valid(deployments=[ring])
        assert all(item.subject is None for item in failed.value.diagnostics.errors)
        assert any("profile-missing-env" in item.message for item in failed.value.diagnostics.errors)


def test_an_environments_value_filed_on_its_shared_base_is_about_that_environment(tmp_path: Path):
    """The same rule for an environment chain, resolved at load time: prd-b's set lacks the key the base reads."""
    root = _hub(tmp_path)
    _document(
        root,
        "deploy/hub/environment.yaml",
        "kind: environment\nmeta:\n  name: env-base\nspec:\n  partial: true\n"
        '  custom:\n    size: "${param:size.value}"\n',
    )
    for spoke, values in (("a", "    value: s\n"), ("b", "    other: m\n")):
        _document(
            root,
            f"deploy/hub/spoke-{spoke}/size.yaml",
            f"kind: parameterset\nmeta:\n  name: size-{spoke}\nspec:\n  values:\n{values}",
        )
        _document(
            root,
            f"deploy/hub/spoke-{spoke}/environment.yaml",
            f"kind: environment\nmeta:\n  name: prd-{spoke}\n  params:\n    size: size-{spoke}\n"
            "spec:\n  extends: env-base\n",
        )

    with pytest.raises(ValidationError) as whole:
        open_solution(root).require_valid()
    [finding] = [item for item in whole.value.diagnostics.errors if "(for prd-b)" in item.message]
    assert finding.source == str(root / "deploy/hub/environment.yaml")
    assert finding.subject == str(root / "deploy/hub/spoke-b/environment.yaml")

    context = open_solution(root).require_valid(deployments=["spoke-a"])
    assert "deploy/hub/spoke-b/environment.yaml" in _outside(context).message
    with pytest.raises(ValidationError):
        open_solution(root).require_valid(deployments=["spoke-b"])


def test_a_finding_with_a_subject_is_judged_by_it(tmp_path: Path):
    root = _hub(tmp_path)
    scope = _scope(open_solution(root), "spoke-a")
    base = str(root / "deploy/hub/base.yaml")
    spoke_a = str(root / "deploy/hub/spoke-a/deployment.yaml")
    spoke_b = str(root / "deploy/hub/spoke-b/deployment.yaml")

    def finding(subject: str) -> Diagnostic:
        return Diagnostic(severity=Severity.ERROR, message="m", source=base, subject=subject)

    assert scope.holds(finding(spoke_a))
    assert not scope.holds(finding(spoke_b))


def test_a_shared_module_judged_against_one_deployments_environment_is_about_that_deployment(tmp_path: Path):
    """`${var:}` in a module both spokes use, declared only by spoke-a's environment: the error is spoke-b's."""
    root = _hub(tmp_path)
    _write(
        root,
        "platform/module.yaml",
        "module",
        "web",
        "  type: compose\n  source:\n    source_path: web\n  services:\n    - name: web\n      image: nginx:1.27\n"
        '  configuration:\n    ip: "${var:PUBLIC_IP}"\n',
    )
    _write(
        root,
        "deploy/hub/spoke-a/environment.yaml",
        "environment",
        "prd-a",
        "  extends: env-base\n  variables:\n    - key: PUBLIC_IP\n      store: constant\n      value: 1.2.3.4\n",
    )

    with pytest.raises(ValidationError) as whole:
        open_solution(root).require_valid()
    [finding] = [item for item in whole.value.diagnostics.errors if item.code == "undeclared_value_token"]
    assert finding.source == str(root / "platform/module.yaml")
    assert finding.subject == str(root / "deploy/hub/spoke-b/deployment.yaml")

    context = open_solution(root).require_valid(deployments=["spoke-a"])
    assert "deploy/hub/spoke-b/deployment.yaml" in _outside(context).message
    with pytest.raises(ValidationError):
        open_solution(root).require_valid(deployments=["spoke-b"])


def test_extend_attributes_a_subject_to_findings_without_one():
    found = Diagnostics()
    found.error("computed for a", code="x")
    found.error("already about b", code="y", subject="b.yaml")

    merged = Diagnostics()
    merged.extend(found, source="shared.yaml", subject="a.yaml")

    assert [(item.source, item.subject) for item in merged.items] == [
        ("shared.yaml", "a.yaml"),
        ("shared.yaml", "b.yaml"),
    ]
