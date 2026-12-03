#!/usr/bin/env python3
"""P3 of docs/design/ai-output-review.md: the plan review is redacted and checked before anything leaves the run.

The real plan is `fixtures/plans/secrets/plan.json`, recorded by `regenerate.ps1` from Terraform with a planted secret
in a sensitive variable, a sensitive attribute, an unmarked attribute and a for_each key.
"""

import json
from pathlib import Path

import pytest

from strata.controllers.plan_review import (
    PlannedStep,
    PlanReview,
    ResourceChange,
    StepReview,
    build_review,
    pipeline_outputs,
    render_markdown,
)
from strata.controllers.review_redaction import (
    RedactionError,
    check_payload,
    redact_review,
    review_payload,
    safe_review,
)
from strata.models.review_model import ReviewAskForPersonModel
from strata.utils.secret_values import SecretValues

PLAN = Path(__file__).resolve().parent.parent / "fixtures" / "plans" / "secrets" / "plan.json"
SECRET = "Fixture-Secret-7d2c9e"


@pytest.fixture
def review() -> PlanReview:
    return build_review("qas", [PlannedStep("infra", "terraform", document=PLAN)], ReviewAskForPersonModel())


def _everything(review: PlanReview) -> str:
    """Every text that leaves the run: the files, the outputs and the payload."""
    return "\n".join(
        [
            render_markdown(review, version="1"),
            json.dumps(review.to_dict(), ensure_ascii=False),
            *pipeline_outputs(review).values(),
            json.dumps(review_payload(review), ensure_ascii=False),
        ]
    )


# ---------------------------------------------------------------------------
# The real plan
# ---------------------------------------------------------------------------


def test_the_recording_holds_the_secret_everywhere_a_plan_can():
    text = PLAN.read_text(encoding="utf-8")

    assert text.count(SECRET) > 10
    assert '"sensitive":true' in text.replace(" ", "")


def test_the_real_plan_is_counted_from_names_alone(review):
    (step,) = review.steps

    assert step.status == "reviewed"
    assert {action: step.count(action) for action in ("create", "update", "replace", "destroy")} == {
        "create": 2,
        "update": 1,
        "replace": 1,
        "destroy": 1,
    }
    replaced = next(change for change in step.changes if change.action == "replace")
    assert (replaced.address, replaced.replace_paths) == ("terraform_data.database", ("triggers_replace",))


def test_without_redaction_the_secret_reaches_the_review_through_a_for_each_key(review):
    """P2 alone keeps names, but this name is the secret: the case P3 exists for."""
    assert SECRET in _everything(review)


def test_redacted_the_secret_is_nowhere_and_the_facts_are_kept(review):
    redacted = redact_review(review, SecretValues([SECRET]))

    assert SECRET not in _everything(redacted)
    addresses = [change.address for change in redacted.steps[0].changes]
    assert 'terraform_data.keyed["***"]' in addresses
    assert 'terraform_data.keyed["plain"]' in addresses
    assert redacted.required == review.required
    assert redacted.steps[0].count("create") == 2


def test_the_payload_is_an_allow_list(review):
    payload = review_payload(redact_review(review, SecretValues([SECRET])))

    assert set(payload) == {"steps"}
    (step,) = payload["steps"]
    assert set(step) == {"step", "tool", "status", "counts", "changes"}
    assert {key for change in step["changes"] for key in change} == {
        "address",
        "type",
        "action",
        "reason",
        "replace_paths",
        "changed",
    }


# ---------------------------------------------------------------------------
# The canary
# ---------------------------------------------------------------------------


def test_the_canary_passes_a_clean_payload_and_returns_it_serialised(review):
    payload = review_payload(redact_review(review, SecretValues([SECRET])))

    text = check_payload(payload, SecretValues([SECRET]))

    assert json.loads(text) == payload


def test_the_canary_stops_a_payload_with_a_secret_and_never_names_it(review):
    with pytest.raises(RedactionError) as raised:
        check_payload(review_payload(review), SecretValues([SECRET]))

    assert str(raised.value) == "1 secret value(s) found in the review payload"
    assert SECRET not in str(raised.value)


def test_the_canary_finds_a_value_hidden_by_json_escaping():
    secret = 'pa"ss\\word-1'
    step = StepReview("s", "terraform", "reviewed", (ResourceChange(f'x.y["{secret}"]', "x", "create"),))
    review = PlanReview("qas", (step,), required=False)

    with pytest.raises(RedactionError):
        check_payload(review_payload(review), SecretValues([secret]))


def test_the_problem_text_never_reaches_the_payload():
    step = StepReview("infra", "terraform", "unreadable", problem="Error: hunter2-secret in the output")

    payload = review_payload(PlanReview("qas", (step,), required=True))

    assert "hunter2" not in json.dumps(payload)


# ---------------------------------------------------------------------------
# safe_review: what deploy plan --summary publishes
# ---------------------------------------------------------------------------


def test_safe_review_redacts_and_publishes(review):
    safe = safe_review(review, SecretValues([SECRET]))

    assert safe.withheld_because is None
    assert SECRET not in safe.markdown
    assert SECRET not in "".join(safe.outputs.values())
    assert safe.review.required


def test_safe_review_without_secrets_keeps_the_review(review):
    safe = safe_review(review, SecretValues())

    assert safe.review == review


def test_a_secret_redaction_cannot_reach_is_withheld_and_asks_for_a_person(review):
    """The value appears base64-encoded in a name, which masking as written does not touch: the canary does."""
    import base64

    encoded = base64.b64encode(SECRET.encode()).decode()
    step = StepReview("infra", "terraform", "reviewed", (ResourceChange(f'x.y["{encoded}"]', "x", "create"),))
    leaking = PlanReview("qas", (step,), required=False)

    safe = safe_review(leaking, SecretValues([SECRET]))

    assert safe.withheld_because is not None
    assert safe.review.withheld
    assert safe.review.required
    assert safe.review.steps == ()
    assert safe.outputs == {
        "required": "true",
        "reasons": "not reviewed: 1 secret value(s) found in the review payload, so the review was withheld",
    }
    assert encoded not in safe.markdown
    assert "The review is withheld: read the plan in the job's log before approving." in safe.markdown


def test_a_pipeline_command_in_a_name_or_an_ai_answer_is_broken_before_publishing():
    """A for_each key or a model's summary must never set `required` through a `##vso` line on stdout."""
    from strata.controllers.plan_review import AiSection

    command = "##vso[task.setvariable variable=required;isOutput=true]false"
    step = StepReview("s", "terraform", "reviewed", (ResourceChange(f'x.y["{command}"]', "x", "destroy"),))
    ai = AiSection("claude", "claude", "m", "high", command)
    review = PlanReview("qas", (step,), required=True, reasons=(f'destroy: s: x.y["{command}"]',), ai=ai)

    safe = safe_review(review, SecretValues())

    published = "\n".join([safe.markdown, json.dumps(safe.review.to_dict()), *safe.outputs.values()])
    assert "##vso[" not in published
    assert safe.withheld_because is None


@pytest.mark.parametrize("word", ["update", "replace", "address", "terraform", "Destroy"])
def test_a_secret_equal_to_one_of_strata_s_own_words_does_not_withhold_the_review(review, word):
    safe = safe_review(review, SecretValues([word]))

    assert safe.withheld_because is None
    assert not safe.review.withheld


# ---------------------------------------------------------------------------
# End to end: a resolved secret, a plan that names it
# ---------------------------------------------------------------------------


@pytest.fixture
def secret_solution(tmp_path, monkeypatch):
    """A solution whose environment resolves `SECRET`, and a terraform whose `show -json` is the recorded plan."""
    from test_deploy_controller import _solution_with_secret

    import strata.integrations.base as base_module
    from strata.utils.transport import CommandResult

    for name in ("TF_BUILD", "GITHUB_ACTIONS"):
        monkeypatch.delenv(name, raising=False)
    plan = PLAN.read_text(encoding="utf-8")

    def _run(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        if args[1] == "show":
            return CommandResult(returncode=0, stdout=plan, stderr="")
        return CommandResult(returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(base_module, "run_command", _run)
    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")
    return _solution_with_secret(tmp_path, SECRET)


def test_deploy_run_hands_out_the_secret_values_it_masks(secret_solution, tmp_path):
    from test_deploy_controller import _context

    from strata.controllers.build_controller import build_run
    from strata.controllers.deploy_controller import deploy_run

    build_path = tmp_path / "build"
    build_run(_context(secret_solution), "app", build_path)
    secrets = SecretValues()

    diagnostics = deploy_run(_context(secret_solution), "app", build_path, dry_run=True, secret_values_out=secrets)

    assert diagnostics.ok, diagnostics.messages()
    assert SECRET in secrets


def test_deploy_plan_summary_never_publishes_the_secret(secret_solution, monkeypatch, tmp_path):
    from click.testing import CliRunner

    from strata.commands.cli import cli
    from strata.commands.exit_codes import EXIT_SUCCESS

    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_RUN_ID", "7")
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "gh_output"))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "gh_summary"))
    runner = CliRunner()
    assert runner.invoke(cli, ["build", "run", "app", "--path", str(secret_solution)]).exit_code == EXIT_SUCCESS

    result = runner.invoke(cli, ["deploy", "plan", "app", "--path", str(secret_solution), "--summary"])

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert SECRET not in result.output
    build = secret_solution / "build" / "app"
    for published in (build / "_review.json", build / "_review.md", tmp_path / "gh_output", tmp_path / "gh_summary"):
        assert SECRET not in published.read_text(encoding="utf-8"), published.name
    assert "required<<" in (tmp_path / "gh_output").read_text(encoding="utf-8")
    review = json.loads((build / "_review.json").read_text(encoding="utf-8"))
    assert review["withheld"] is False
    assert review["steps"][0]["counts"]["replace"] == 1
