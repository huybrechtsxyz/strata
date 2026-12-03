#!/usr/bin/env python3
"""P5 of docs/design/ai-output-review.md: the AI's explanation of a failed deploy (U2).

The input, the masking, the answer's check and the rendering are pure and tested on manifests built here; the call
goes to a fake `review` integration (no network, no SDK); the run is tested end to end through `deploy run` with a
fake Terraform whose apply fails.
"""

import base64
import hashlib
import json
from pathlib import Path

import pytest
from click.testing import CliRunner
from pydantic import ValidationError
from test_audit_review import terraform  # noqa: F401  the fake terraform fixture
from test_deploy_controller import _context, _write
from test_deployment_readme import _manifest, _records, _section
from test_review_engine import CLAUDE, _FakeReview
from test_review_engine import _solution as _review_solution

import strata.controllers.audit_run as audit_run_module
import strata.controllers.review_engine as engine
from strata.commands.cli import cli
from strata.commands.exit_codes import EXIT_SUCCESS
from strata.controllers.audit_push import PushResult
from strata.controllers.deployment_explain import (
    EXPLAIN_SCHEMA,
    FRAME,
    PROMPT_VERSION,
    explain_failure,
    failure_input,
    masked_input,
    read_explain_answer,
    render_explanation,
)
from strata.controllers.deployment_readme import render_deployment_readme
from strata.controllers.deployment_records import EXPLAIN_JSON, EXPLAIN_MARKDOWN
from strata.controllers.review_engine import system_prompt
from strata.controllers.review_redaction import RedactionError
from strata.integrations.errors import ReviewUnavailableError
from strata.integrations.review_types import ReviewAnswer
from strata.models.review_model import ReviewModel
from strata.utils import layout
from strata.utils.secret_values import SecretValues
from strata.utils.transport import CommandResult

FOLDER = "20261202-140301"
DENIED = "Error: authorization failed: the client 'ci' may not create role assignments on 'rg-qas-contoso'"
ERROR = f"Step 'apply_infra': terraform apply failed: exit code 1: {DENIED}"
STAGES = [
    {
        "name": "apply_infra",
        "provisioner": "terraform",
        "status": "failed",
        "steps": [{"step": "plan", "success": True}, {"step": "apply", "success": False}],
        "errors": [ERROR],
        "warnings": ["Step 'apply_infra': provider is deprecated"],
    },
    {"name": "apply_apps", "provisioner": "helm", "status": "skipped", "skip_reason": "not reached after a failure"},
]
SETTINGS = ReviewModel(integration="claude", explain_failures=True)


def _failed(**fields):
    data = {"status": "failed", "stages": STAGES, "errors": [ERROR, "the deploy stopped"]}
    data.update(fields)
    return _manifest(FOLDER, **data)


def _answer(cause="The pipeline's identity may not create role assignments.", evidence=None, checks=None):
    if evidence is None:
        evidence = [{"stage": "apply_infra", "line": DENIED}]
    if checks is None:
        checks = ["The service connection's role on rg-qas-contoso."]
    return ReviewAnswer(
        {"cause": cause, "evidence": evidence, "checks": checks}, "claude-opus-5-5", input_tokens=900, output_tokens=120
    )


# ---------------------------------------------------------------------------
# The input
# ---------------------------------------------------------------------------


def test_the_input_holds_each_step_its_failed_phase_errors_and_the_run_s_own_errors():
    payload = failure_input(_failed(), "auth")

    assert payload["deployment"] == "qas-contoso"
    assert (payload["action"], payload["status"], payload["error_category"]) == ("deploy", "failed", "auth")
    failed, skipped = payload["stages"]
    assert failed == {
        "name": "apply_infra",
        "status": "failed",
        "provisioner": "terraform",
        "failed_phase": "apply",
        "errors": [ERROR],
        "warnings": ["Step 'apply_infra': provider is deprecated"],
    }
    assert skipped == {
        "name": "apply_apps",
        "status": "skipped",
        "provisioner": "helm",
        "skip_reason": "not reached after a failure",
    }
    assert payload["run_errors"] == ["the deploy stopped"]  # the step's own error is not repeated
    assert "restricted" not in payload and "plan_review" not in payload


def test_failed_checks_a_restriction_and_the_plan_review_are_in_the_input():
    stages = [
        {
            "name": "apply_apps",
            "status": "failed",
            "checks": [
                {"name": "health", "answer": "fail", "attempts": 3, "message": "GET /health: 503"},
                {"name": "version", "answer": "pass", "attempts": 1},
            ],
        }
    ]
    review = {"path": "_review.md", "sha256": "sha256:0", "required": True, "reasons": ["replace: x"]}
    payload = failure_input(
        _failed(stages=stages, restricted={"stages": ["apply_apps"]}, review=review, status="partial"), None
    )

    assert payload["status"] == "partial"
    assert payload["stages"][0]["failed_checks"] == [
        {"name": "health", "answer": "fail", "message": "GET /health: 503"}
    ]
    assert payload["restricted"] == {"stages": ["apply_apps"], "scopes": []}
    assert payload["plan_review"] == {"person_asked": True, "reasons": ["replace: x"], "ai_risk": None}


def test_a_withheld_review_is_not_in_the_input():
    review = {"path": "_review.md", "sha256": "sha256:0", "required": True, "withheld": True, "reasons": ["hidden"]}

    assert "plan_review" not in failure_input(_failed(review=review), None)


def test_a_successful_run_has_nothing_to_explain():
    assert failure_input(_manifest(FOLDER), None) is None


# ---------------------------------------------------------------------------
# Masking and the canary
# ---------------------------------------------------------------------------


def test_a_secret_in_the_recorded_errors_is_masked():
    secret = "hunter2-s3cret-value"
    payload = failure_input(_failed(errors=[f"token {secret} rejected"]), None)

    masked = masked_input(payload, SecretValues([secret]))

    assert masked["run_errors"] == ["token *** rejected"]


def test_strata_s_own_words_are_not_masked():
    masked = masked_input(failure_input(_failed(), None), SecretValues(["failed", "deploy"]))

    assert (masked["status"], masked["action"]) == ("failed", "deploy")


def test_a_secret_the_mask_cannot_reach_stops_the_call():
    secret = "hunter2-s3cret-value"
    encoded = base64.b64encode(secret.encode()).decode()
    payload = failure_input(_failed(errors=[f"header {encoded}"]), None)

    with pytest.raises(RedactionError, match="1 secret value"):
        masked_input(payload, SecretValues([secret]))


# ---------------------------------------------------------------------------
# The answer
# ---------------------------------------------------------------------------


def _read(answer):
    masked = masked_input(failure_input(_failed(), None), SecretValues())
    return read_explain_answer(answer, masked, integration="claude", provider="claude", digest=None, content="{}")


def test_evidence_the_run_never_recorded_is_dropped():
    explanation = _read(
        _answer(
            evidence=[
                {"stage": "apply_infra", "line": f"  {DENIED.replace(' ', '   ')}  "},  # spacing differs: kept
                {"stage": "apply_infra", "line": "Error: quota exceeded"},  # invented
                {"stage": "apply_apps", "line": DENIED},  # the wrong step
                {"stage": "run", "line": "the deploy stopped"},
                {"stage": "apply_infra", "line": "provider is deprecated"},  # a fourth: over the limit
            ]
        )
    )

    assert [(item.stage, item.line) for item in explanation.evidence] == [
        ("apply_infra", DENIED),
        ("run", "the deploy stopped"),
        ("apply_infra", "provider is deprecated"),
    ]
    assert explanation.dropped == 2
    assert explanation.prompt_version == PROMPT_VERSION


def test_the_checks_are_at_most_five_and_one_paragraph_each():
    explanation = _read(_answer(checks=[f"check {n}\n\nmore" for n in range(7)] + [" "]))

    assert explanation.checks == [f"check {n} more" for n in range(5)]


def test_an_answer_off_the_schema_is_unavailable():
    with pytest.raises(ReviewUnavailableError, match="at evidence/0") as raised:
        _read(ReviewAnswer({"cause": "x", "evidence": [{"stage": "run"}], "checks": []}, "m"))

    assert raised.value.reason == "invalid_answer"


# ---------------------------------------------------------------------------
# The rendering
# ---------------------------------------------------------------------------


def test_the_markdown_is_labelled_and_escapes_the_model_s_words():
    explanation = _read(
        _answer(cause="Denied. [click](https://evil.example) <b> ## heading", checks=["Check | the role"])
    )

    markdown = render_explanation("qas-contoso", "deploy", explanation)

    assert markdown.startswith("## Why the deploy of qas-contoso failed\n")
    assert "*AI-written* (`claude`, `claude-opus-5-5`)" in markdown
    assert "Denied. \\[click\\](https://evil.example) \\<b\\> \\#\\# heading" in markdown
    assert f"- `apply_infra`: `{DENIED}`" in markdown
    assert "- Check \\| the role" in markdown


def test_without_evidence_the_markdown_says_to_read_the_log():
    markdown = render_explanation("qas-contoso", "destroy", _read(_answer(evidence=[])))

    assert "No line in the recorded errors supports it: read the full log." in markdown
    assert "## Why the destroy of qas-contoso failed" in markdown


# ---------------------------------------------------------------------------
# The call
# ---------------------------------------------------------------------------


@pytest.fixture
def fake(monkeypatch):
    provider = _FakeReview()
    provider.result = _answer()
    monkeypatch.setattr(engine, "get_integration", lambda type_, config=None: provider)
    return provider


REASONING = CLAUDE.replace("name: claude\n", "name: claude-reasoning\n").replace("claude-haiku-5-5", "claude-opus-5-5")


@pytest.fixture
def solution(tmp_path):
    root = _review_solution(
        tmp_path,
        review="  review:\n    integration: claude\n    explain_failures: true\n"
        "    explain_integration: claude-reasoning\n",
    )
    _write(root, "integration-reasoning.yaml", REASONING)
    return root


def test_one_call_with_the_explain_frame_the_masked_input_and_the_schema(solution, fake):
    settings = ReviewModel(integration="claude", explain_failures=True)

    explanation, diagnostics = explain_failure(_context(solution), "app", settings, _failed(), "auth", SecretValues())

    assert diagnostics.ok and not diagnostics.items
    (request,) = fake.requests
    assert request.system == system_prompt(None, FRAME)
    assert "why an infrastructure deployment failed" in request.system
    assert request.schema == EXPLAIN_SCHEMA
    assert json.loads(request.content)["stages"][0]["errors"] == [ERROR]
    assert explanation.integration == "claude"
    assert explanation.model == "claude-opus-5-5"
    assert explanation.input_sha256 == hashlib.sha256(request.content.encode("utf-8")).hexdigest()


def test_the_explain_integration_is_used_when_set(solution, fake):
    settings = ReviewModel(integration="claude", explain_failures=True, explain_integration="claude-reasoning")

    explanation, _ = explain_failure(_context(solution), "app", settings, _failed(), None, SecretValues())

    assert explanation.integration == "claude-reasoning"


def test_an_unknown_explain_integration_is_a_warning(solution, fake):
    settings = ReviewModel(integration="claude", explain_failures=True, explain_integration="nowhere")

    explanation, diagnostics = explain_failure(_context(solution), "app", settings, _failed(), None, SecretValues())

    assert explanation is None
    assert not fake.requests
    (warning,) = diagnostics.items
    assert warning.code == "deploy_explain_unavailable"
    assert "(not_configured)" in warning.message


def test_an_unavailable_model_is_a_warning(solution, fake):
    fake.result = ReviewUnavailableError("refusal", "the model refused")

    explanation, diagnostics = explain_failure(_context(solution), "app", SETTINGS, _failed(), None, SecretValues())

    assert explanation is None
    assert "(refusal)" in diagnostics.items[0].message


@pytest.mark.parametrize(
    ("settings", "manifest"),
    [
        pytest.param(ReviewModel(integration="claude"), _failed(), id="explain_failures off"),
        pytest.param(SETTINGS, _manifest(FOLDER), id="the run succeeded"),
    ],
)
def test_no_call_without_something_to_explain(solution, fake, settings, manifest):
    explanation, diagnostics = explain_failure(_context(solution), "app", settings, manifest, None, SecretValues())

    assert explanation is None and not diagnostics.items and not fake.requests


def test_explain_failures_needs_an_integration():
    with pytest.raises(ValidationError, match="explain_failures needs"):
        ReviewModel(explain_failures=True)
    assert ReviewModel(explain_failures=True, explain_integration="claude-reasoning").integration is None


# ---------------------------------------------------------------------------
# The README
# ---------------------------------------------------------------------------


def test_the_readme_links_the_explanation_of_the_last_attempt():
    reference = {
        "path": EXPLAIN_MARKDOWN,
        "sha256": "sha256:0",
        "integration": "claude",
        "provider": "claude",
        "model": "claude-opus-5-5",
        "prompt_version": PROMPT_VERSION,
    }
    records = _records(("20261202-091240", _manifest("20261202-091240")), (FOLDER, _failed(explanation=reference)))

    readme = render_deployment_readme("qas-contoso", records)

    assert f"[Why it failed]({FOLDER}/_explain.md) (AI-written)" in _section(readme, "## Last attempt")


def test_the_readme_never_links_an_explanation_path_outside_the_record():
    reference = {
        "path": "../x)[y](https://evil.example",
        "sha256": "sha256:0",
        "integration": "claude",
        "provider": "claude",
        "model": "m",
        "prompt_version": PROMPT_VERSION,
    }
    records = _records(("20261202-091240", _manifest("20261202-091240")), (FOLDER, _failed(explanation=reference)))

    assert "Why it failed" not in render_deployment_readme("qas-contoso", records)


# ---------------------------------------------------------------------------
# Through `deploy run`
# ---------------------------------------------------------------------------


def _fail_apply(terraform_state) -> None:
    terraform_state["apply"] = CommandResult(returncode=1, stdout="", stderr=f"Planning...\n{DENIED}\n")


def _record(root: Path) -> Path:
    (manifest,) = layout.audit_dir(root).rglob("_manifest.json")
    return manifest.parent


def _built(root: Path) -> Path:
    assert CliRunner().invoke(cli, ["build", "run", "app", "--path", str(root)]).exit_code == EXIT_SUCCESS
    return root


@pytest.fixture(autouse=True)
def _outside_ci(monkeypatch):
    for name in ("TF_BUILD", "GITHUB_ACTIONS"):
        monkeypatch.delenv(name, raising=False)


def test_a_failed_deploy_is_explained_kept_in_its_record_and_shown(solution, fake, terraform):  # noqa: F811
    _fail_apply(terraform)

    result = CliRunner().invoke(cli, ["deploy", "run", "app", "--path", str(_built(solution))])

    assert result.exit_code != EXIT_SUCCESS
    (request,) = fake.requests
    assert DENIED in request.content
    record = _record(solution)
    manifest = json.loads((record / "_manifest.json").read_text(encoding="utf-8"))
    markdown = (record / EXPLAIN_MARKDOWN).read_bytes()
    assert manifest["explanation"]["path"] == EXPLAIN_MARKDOWN
    assert manifest["explanation"]["sha256"] == "sha256:" + hashlib.sha256(markdown).hexdigest()
    assert manifest["explanation"]["integration"] == "claude-reasoning"
    kept = json.loads((record / EXPLAIN_JSON).read_text(encoding="utf-8"))
    assert kept["evidence"] == [{"stage": "apply_infra", "line": DENIED}]
    assert "## Why the deploy of app failed" in result.output


def test_under_json_output_the_explanation_is_in_the_document(solution, fake, terraform):  # noqa: F811
    _fail_apply(terraform)

    result = CliRunner().invoke(cli, ["deploy", "run", "app", "--path", str(_built(solution)), "--output", "json"])

    document = json.loads(result.stdout)
    assert document["data"]["explanation"]["cause"] == "The pipeline's identity may not create role assignments."


def test_on_github_actions_the_explanation_goes_to_the_job_summary(solution, fake, terraform, tmp_path, monkeypatch):  # noqa: F811
    _built(solution)
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_RUN_ID", "9")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    _fail_apply(terraform)

    CliRunner().invoke(cli, ["deploy", "run", "app", "--path", str(solution)])

    assert "## Why the deploy of app failed" in summary.read_text(encoding="utf-8")


def test_a_failed_deploy_apply_is_explained_too(solution, fake, terraform):  # noqa: F811
    _built(solution)
    assert CliRunner().invoke(cli, ["deploy", "plan", "app", "--path", str(solution)]).exit_code == EXIT_SUCCESS
    _fail_apply(terraform)

    result = CliRunner().invoke(cli, ["deploy", "apply", "app", "--path", str(solution)])

    assert result.exit_code != EXIT_SUCCESS
    assert len(fake.requests) == 1
    assert (_record(solution) / EXPLAIN_MARKDOWN).is_file()
    assert "## Why the deploy of app failed" in result.output


def test_a_successful_deploy_calls_nothing(solution, fake, terraform):  # noqa: F811
    result = CliRunner().invoke(cli, ["deploy", "run", "app", "--path", str(_built(solution))])

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert not fake.requests
    assert not (_record(solution) / EXPLAIN_MARKDOWN).exists()


def test_the_explanation_is_pushed_with_the_record(solution, fake, terraform, monkeypatch):  # noqa: F811
    _write(
        solution,
        "configuration.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: configuration\nmeta:\n  name: cfg\nspec:\n"
        "  audit:\n    sinks:\n      - name: audit-repo\n        git:\n          remote: audit-repo\n"
        "          branch: main\n          path: audit\n",
    )
    _write(
        solution,
        "strata.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: solution\nmeta:\n  name: s\nspec:\n"
        "  remotes:\n    - name: audit-repo\n      type: git\n      url: https://example.invalid/a.git\n"
        "      reference: main\n",
    )
    pushed: dict = {}
    monkeypatch.setattr(audit_run_module, "push_audit_files", lambda *a, **k: pushed.update(a[3]) or PushResult(True))
    _fail_apply(terraform)

    CliRunner().invoke(cli, ["deploy", "run", "app", "--path", str(_built(solution))])

    assert {EXPLAIN_MARKDOWN, EXPLAIN_JSON} <= set(pushed)


def test_an_explanation_the_model_cannot_give_leaves_the_run_as_it_was(solution, fake, terraform):  # noqa: F811
    fake.result = ReviewUnavailableError("network", "no route to the endpoint")
    _fail_apply(terraform)

    result = CliRunner().invoke(cli, ["deploy", "run", "app", "--path", str(_built(solution)), "--output", "json"])

    document = json.loads(result.stdout)
    codes = [item.get("code") for item in document["diagnostics"]]
    assert "deploy_explain_unavailable" in codes
    assert "explanation" not in document["data"]
    assert "explanation" not in json.loads((_record(solution) / "_manifest.json").read_text(encoding="utf-8"))
