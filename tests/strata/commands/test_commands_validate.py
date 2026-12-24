#!/usr/bin/env python3
"""Tests for `strata validate`."""

import json
import shutil
from pathlib import Path

import pytest
from click.testing import CliRunner

from strata.commands.cli import cli
from strata.commands.exit_codes import EXIT_SUCCESS, EXIT_USAGE, EXIT_VALIDATION

MANIFEST = """apiVersion: strata.huybrechts.xyz/v2
kind: solution
meta:
  name: test-solution
spec: {}
"""

NAMESPACE_DOC = """apiVersion: strata.huybrechts.xyz/v2
kind: namespace
meta:
  name: main-ns
spec:
  lifecycle: {}
"""

BROKEN = """apiVersion: strata.huybrechts.xyz/v2
kind: workspace
meta:
  name: broken
spec:
  providers: [azure]
"""


@pytest.fixture
def runner():
    return CliRunner()


@pytest.fixture
def solution(tmp_path):
    root = tmp_path / "sln"
    root.mkdir()
    (root / "strata.yaml").write_text(MANIFEST, encoding="utf-8")
    (root / "namespace.yaml").write_text(NAMESPACE_DOC, encoding="utf-8")
    return root


def _run(runner, *args):
    return runner.invoke(cli, ["validate", *[str(a) for a in args]])


# ---------------------------------------------------------------------------
# Exit codes — what pipelines branch on
# ---------------------------------------------------------------------------


def test_valid_solution_exits_zero(runner, solution):
    """The signal a pipeline checks first."""
    assert _run(runner, solution).exit_code == EXIT_SUCCESS


def test_invalid_document_exits_three(runner, solution):
    """Validation failure is distinct from a crash or a usage mistake."""
    (solution / "broken.yaml").write_text(BROKEN, encoding="utf-8")
    assert _run(runner, solution).exit_code == EXIT_VALIDATION


def test_outside_a_solution_exits_two(runner, tmp_path):
    """'Wrong directory' is a usage error, not broken configuration."""
    assert _run(runner, tmp_path).exit_code == EXIT_USAGE


def test_nonexistent_path_exits_two(runner, tmp_path):
    """A mistyped path is an invocation mistake."""
    assert _run(runner, tmp_path / "nope").exit_code == EXIT_USAGE


def test_runs_from_inside_the_solution(runner, solution, monkeypatch):
    """PATH is optional — the common case is 'validate where I am'."""
    monkeypatch.chdir(solution)
    assert runner.invoke(cli, ["validate"]).exit_code == EXIT_SUCCESS


def test_runs_from_a_subdirectory(runner, solution, monkeypatch):
    """Discovery walks upwards, so any nested directory works."""
    nested = solution / "a" / "b"
    nested.mkdir(parents=True)
    monkeypatch.chdir(nested)
    assert runner.invoke(cli, ["validate"]).exit_code == EXIT_SUCCESS


# ---------------------------------------------------------------------------
# Console report
# ---------------------------------------------------------------------------


def test_console_reports_what_ran(runner, solution, monkeypatch):
    """The header is the record a bug report needs.

    argv is pinned because `command_line()` reads the real process argv —
    correct for a CLI run, but under CliRunner the callback is invoked
    directly and argv still belongs to pytest.
    """
    monkeypatch.setattr("sys.argv", ["strata", "validate", str(solution)])
    output = _run(runner, solution).output
    assert "test-solution" in output
    assert "strata validate" in output
    assert "UTC" in output


def test_console_redacts_secrets_in_the_invocation(runner, solution, monkeypatch):
    """Echoing the command line must never leak a secret into CI logs."""
    monkeypatch.setattr("sys.argv", ["strata", "validate", str(solution), "--token", "hunter2"])
    output = _run(runner, solution).output
    assert "hunter2" not in output
    assert "redacted" in output


def test_console_reports_the_verdict(runner, solution):
    """Pass/fail must be unmissable."""
    assert "PASSED" in _run(runner, solution).output


def test_console_reports_findings_with_location(runner, solution):
    """The structured fields are what make a finding actionable."""
    (solution / "broken.yaml").write_text(BROKEN, encoding="utf-8")
    output = _run(runner, solution).output
    assert "broken.yaml" in output
    assert "spec.provisioners" in output
    assert "FAILED" in output


def test_quiet_drops_chrome_but_keeps_findings(runner, solution):
    """--quiet must not become a way to hide problems."""
    (solution / "broken.yaml").write_text(BROKEN, encoding="utf-8")
    result = runner.invoke(cli, ["validate", str(solution), "--quiet"])
    assert "solution" not in result.output.split("broken.yaml")[0]
    assert "spec.provisioners" in result.output
    assert result.exit_code == EXIT_VALIDATION


def test_quiet_is_silent_on_success(runner, solution):
    """Nothing to say when there is nothing wrong."""
    assert runner.invoke(cli, ["validate", str(solution), "--quiet"]).output.strip() == ""


# ---------------------------------------------------------------------------
# JSON
# ---------------------------------------------------------------------------


def test_json_emits_one_parseable_document(runner, solution):
    """Pipelines capture stdout and pipe it straight to jq."""
    payload = json.loads(_run(runner, solution, "--output", "json").output)
    assert payload["ok"] is True
    assert payload["command"] == "validate"
    assert payload["summary"]["documents"] == 1


def test_json_is_parseable_on_validation_failure(runner, solution):
    """haven parses stdout *after* a non-zero exit."""
    (solution / "broken.yaml").write_text(BROKEN, encoding="utf-8")
    result = _run(runner, solution, "--output", "json")
    payload = json.loads(result.output)
    assert result.exit_code == EXIT_VALIDATION
    assert payload["ok"] is False
    assert payload["diagnostics"][0]["location"] == "spec.provisioners"


def test_strata_output_env_var_defaults_the_output_format(runner, solution):
    """Real CI sets STRATA_OUTPUT: json once in the job's env: block rather
    than passing --output json on every invocation (ADR-0020's Tier 1
    finding) — no --output flag here at all."""
    result = runner.invoke(cli, ["validate", str(solution)], env={"STRATA_OUTPUT": "json"})
    payload = json.loads(result.output)
    assert payload["ok"] is True
    assert payload["command"] == "validate"


def test_explicit_output_flag_overrides_strata_output_env_var(runner, solution):
    result = runner.invoke(cli, ["validate", str(solution), "--output", "console"], env={"STRATA_OUTPUT": "json"})
    with pytest.raises(json.JSONDecodeError):
        json.loads(result.output)


def test_strata_work_path_env_var_locates_the_solution_without_a_path_argument(runner, solution):
    """Real CI sets STRATA_WORK_PATH once, in the job's env: block, rather
    than passing a path argument to every single invocation (ADR-0020's
    Tier 1 finding) — no positional path here at all."""
    result = runner.invoke(cli, ["validate", "--output", "json"], env={"STRATA_WORK_PATH": str(solution)})
    payload = json.loads(result.output)
    assert payload["ok"] is True


def test_explicit_path_argument_overrides_strata_work_path_env_var(runner, solution, tmp_path):
    other = tmp_path / "elsewhere"
    other.mkdir()
    result = runner.invoke(cli, ["validate", str(solution), "--output", "json"], env={"STRATA_WORK_PATH": str(other)})
    payload = json.loads(result.output)
    assert payload["ok"] is True


def test_json_is_parseable_on_usage_error(runner, tmp_path):
    """The path v1 could not manage, which forced a jq fallback in workflows."""
    result = _run(runner, tmp_path, "--output", "json")
    payload = json.loads(result.output)
    assert result.exit_code == EXIT_USAGE
    assert payload["ok"] is False
    assert payload["diagnostics"][0]["code"] == "UsageError"


def test_json_sources_are_relative(runner, solution):
    """Stable between a laptop and CI."""
    (solution / "broken.yaml").write_text(BROKEN, encoding="utf-8")
    payload = json.loads(_run(runner, solution, "--output", "json").output)
    assert payload["diagnostics"][0]["source"] == "broken.yaml"


# ---------------------------------------------------------------------------
# --strict
# ---------------------------------------------------------------------------


def test_warnings_do_not_fail_by_default(runner, solution, monkeypatch):
    """A warning is reportable without breaking the build."""
    from strata.controllers import solution_context as module

    original = module.open_solution

    def with_warning(path=None):
        context = original(path)
        context.diagnostics.warning("stale pin", source="versions/prd.yaml")
        return context

    monkeypatch.setattr("strata.commands.validate_command.open_solution", with_warning)
    result = _run(runner, solution)
    assert result.exit_code == EXIT_SUCCESS
    assert "stale pin" in result.output


def test_strict_promotes_warnings_to_failure(runner, solution, monkeypatch):
    """A release pipeline should be able to refuse a stale pin."""
    from strata.controllers import solution_context as module

    original = module.open_solution

    def with_warning(path=None):
        context = original(path)
        context.diagnostics.warning("stale pin", source="versions/prd.yaml")
        return context

    monkeypatch.setattr("strata.commands.validate_command.open_solution", with_warning)
    result = runner.invoke(cli, ["validate", str(solution), "--strict"])
    assert result.exit_code == EXIT_VALIDATION
    assert "FAILED" in result.output


def test_strict_passes_with_a_path_remote_beside_the_solution(runner, tmp_path):
    """The layout a multi-checkout pipeline produces must pass `validate --strict` (2.3.1 warned and failed it)."""
    root = tmp_path / "cfg"
    root.mkdir()
    (tmp_path / "iac").mkdir()
    (root / "strata.yaml").write_text(
        "apiVersion: strata.huybrechts.xyz/v2\nkind: solution\nmeta:\n  name: test-solution\nspec:\n"
        "  remotes:\n    - name: iac\n      type: git\n      url: https://example.com/org/iac.git\n"
        "      path: ../iac\n",
        encoding="utf-8",
    )
    (root / "namespace.yaml").write_text(NAMESPACE_DOC, encoding="utf-8")

    result = runner.invoke(cli, ["validate", str(root), "--strict", "--output", "json"])

    payload = json.loads(result.output)
    assert result.exit_code == EXIT_SUCCESS, payload["diagnostics"]
    assert payload["diagnostics"] == []


def test_strict_does_not_fail_on_a_registry_a_consumer_prefixes(runner, solution):
    """A host-less image_name with a documentation-only `registry` (a Terraform root imports the path into its own
    ACR) is information, so it cannot fail `--strict` (2.6.0 and 2.6.1 warned and failed it)."""
    (solution / "artifact.yaml").write_text(
        "apiVersion: strata.huybrechts.xyz/v2\nkind: artifact\nmeta:\n  name: datahub-api\nspec:\n"
        "  image_name: src/omp.datahub.api\n  registry: cdn-feeds.example.com/int-docker-test\n",
        encoding="utf-8",
    )

    result = runner.invoke(cli, ["validate", str(solution), "--strict", "--output", "json"])

    findings = [d for d in json.loads(result.output)["diagnostics"] if d["code"] == "artifact_registry_mismatch"]
    assert [d["severity"] for d in findings] == ["info"]
    assert "cdn-feeds.example.com/int-docker-test/src/omp.datahub.api" in findings[0]["message"]


# ---------------------------------------------------------------------------
# Surface
# ---------------------------------------------------------------------------


def test_validate_is_registered(runner):
    """It appears in the top-level help."""
    assert "validate" in runner.invoke(cli, ["--help"]).output


def test_no_file_option(runner):
    """v2 validates a solution, not a file — `-f` has nothing to refer to."""
    assert "-f" not in runner.invoke(cli, ["validate", "--help"]).output


def test_no_deep_flag(runner):
    """Full validation is the default; the weak mode is not the one you get."""
    assert "--deep" not in runner.invoke(cli, ["validate", "--help"]).output


def test_help_documents_exit_codes(runner):
    """Pipelines branch on them, so they belong in the help."""
    output = runner.invoke(cli, ["validate", "--help"]).output
    assert "Exit codes" in output


@pytest.mark.skipif(not Path("config").exists(), reason="example config not present")
@pytest.mark.slow
def test_shipped_example_solution_validates(runner, tmp_path):
    """The example ships valid, and must stay that way."""
    root = tmp_path / "config"
    shutil.copytree("config", root)
    assert _run(runner, root).exit_code == EXIT_SUCCESS


@pytest.mark.skipif(not Path("config").exists(), reason="example config not present")
@pytest.mark.slow
def test_shipped_example_disallowed_variable_keys_flag_nothing(runner, tmp_path):
    """The example's `disallowed_variable_keys` is the how-to's starting list
    (docs/how-to/catch-secrets-declared-as-variables.md): it must not flag an
    ordinary key, and its exception must still match one."""
    root = tmp_path / "config"
    shutil.copytree("config", root)
    payload = json.loads(_run(runner, root, "--output", "json").output)
    codes = {diagnostic["code"] for diagnostic in payload["diagnostics"]}
    assert "variable_key_looks_secret" not in codes
    assert "disallowed_variable_keys_unused_exception" not in codes

    # The check really ran: without its exception, the Key Vault secret id is flagged.
    configuration = root / "configuration.yaml"
    text = configuration.read_text(encoding="utf-8")
    assert 'exceptions: ["*_SECRET_ID"]' in text
    configuration.write_text(text.replace('exceptions: ["*_SECRET_ID"]', "exceptions: []"), encoding="utf-8")
    payload = json.loads(_run(runner, root, "--output", "json").output)
    flagged = [d for d in payload["diagnostics"] if d["code"] == "variable_key_looks_secret"]
    assert len(flagged) == 1
    assert "APPGW_CERT_SECRET_ID" in flagged[0]["message"]


# ---------------------------------------------------------------------------
# --spans: where each finding belongs, for an editor
# ---------------------------------------------------------------------------

_WORKSPACE = """apiVersion: strata.huybrechts.xyz/v2
kind: workspace
meta:
  name: {name}
spec:
  provisioners:
    - name: tf
      tool: terraform
      source:
        source_path: terraform/main
  providers:
    - {provider}
"""

#: Two workspaces in one file; the second names a provider that does not exist, on line 25.
TWO_WORKSPACES = (
    _WORKSPACE.format(name="first", provider="azure-main")
    + "---\n"
    + _WORKSPACE.format(name="second", provider="nowhere")
)

#: Two workspaces in one file, neither with `provisioners`: a schema error per document.
TWO_INCOMPLETE = """apiVersion: strata.huybrechts.xyz/v2
kind: workspace
meta:
  name: first
spec:
  providers: [a]
---
apiVersion: strata.huybrechts.xyz/v2
kind: workspace
meta:
  name: second
spec:
  providers: [b]
"""


def _spans_run(runner, root, *args):
    return runner.invoke(cli, ["validate", str(root), "--output", "json", *args])


def test_spans_place_a_finding_in_the_second_document_of_a_file(runner, solution):
    (solution / "workspace.yaml").write_text(TWO_WORKSPACES, encoding="utf-8")
    envelope = json.loads(_spans_run(runner, solution, "--spans").output)
    # No provider exists at all: each workspace gets its own finding, in its own document.
    unknown = {item["document"]: item for item in envelope["diagnostics"] if item.get("code") == "unknown_reference"}
    assert unknown["workspace/first"]["span"] == {"line": 12, "column": 7, "end_line": 12, "end_column": 17}
    finding = unknown["workspace/second"]
    # `    - nowhere` on line 25: the name in the second document, not the first `providers:` of the file.
    assert finding["span"] == {"line": 25, "column": 7, "end_line": 25, "end_column": 14}


def test_spans_place_a_schema_error_on_the_nearest_parent_in_its_document(runner, solution):
    (solution / "workspace.yaml").write_text(TWO_INCOMPLETE, encoding="utf-8")
    envelope = json.loads(_spans_run(runner, solution, "--spans").output)
    missing = {item["document"]: item for item in envelope["diagnostics"] if item.get("code") == "missing"}
    # `provisioners` is missing: each finding lands on the `spec:` key of its own document.
    assert missing["workspace/first"]["span"] == {"line": 5, "column": 1, "end_line": 5, "end_column": 5}
    assert missing["workspace/second"]["source"] == "workspace.yaml (document 2)"
    assert missing["workspace/second"]["span"] == {"line": 12, "column": 1, "end_line": 12, "end_column": 5}


def test_without_spans_findings_have_no_span_key(runner, solution):
    (solution / "workspace.yaml").write_text(TWO_WORKSPACES, encoding="utf-8")
    envelope = json.loads(_spans_run(runner, solution).output)
    assert envelope["diagnostics"] and all("span" not in item for item in envelope["diagnostics"])


def test_spans_are_null_where_a_finding_has_no_place(runner, tmp_path):
    root = tmp_path / "sln"
    root.mkdir()
    (root / "strata.yaml").write_text(MANIFEST, encoding="utf-8")
    (root / "broken.yaml").write_text("kind: provider\nmeta: [unclosed\n", encoding="utf-8")
    envelope = json.loads(_spans_run(runner, root, "--spans").output)
    assert envelope["diagnostics"]
    assert all(item["span"] is None for item in envelope["diagnostics"])
