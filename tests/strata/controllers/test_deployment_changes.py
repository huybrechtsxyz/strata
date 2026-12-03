#!/usr/bin/env python3
"""P7b of docs/design/ai-output-review.md: the AI paragraph of the deployment README, on what changed since the previous
deploy.

The input and the answer's check are pure and tested on records built here; the call goes to a fake `review`
integration (no network, no SDK); the narrator is tested in a records folder and once through a real git push; the
wiring through `deploy run` with the push itself replaced.
"""

import base64
import json
import shutil
from pathlib import Path

import pytest
from click.testing import CliRunner
from pydantic import ValidationError
from test_audit_review import terraform  # noqa: F401  the fake terraform fixture
from test_deploy_controller import _context, _write
from test_deployment_readme import (
    _bare,
    _git,
    _manifest,
    _manifest_file,
    _on_server,
    _records,
    _section,
    _sink,
    _sink_solution,
    _store,
)
from test_deployment_readme import _solution as _remote_solution
from test_review_engine import CLAUDE, _FakeReview

import strata.commands.deploy_command as deploy_command_module
import strata.controllers.audit_run as audit_run_module
import strata.controllers.review_engine as engine
from strata.commands.cli import cli
from strata.commands.exit_codes import EXIT_SUCCESS
from strata.controllers.audit_push import PushResult, push_audit_files
from strata.controllers.deployment_changes import (
    CHANGES_SCHEMA,
    FRAME,
    PROMPT_VERSION,
    changes_input,
    changes_narrator,
    masked_content,
    narrate_changes,
    read_changes_answer,
)
from strata.controllers.deployment_readme import (
    CHANGES_FILENAME,
    Record,
    render_deployment_readme,
    write_deployment_readme,
)
from strata.controllers.review_engine import system_prompt
from strata.controllers.review_redaction import RedactionError
from strata.integrations.errors import ReviewUnavailableError
from strata.integrations.review_types import ReviewAnswer
from strata.models.audit_manifest_model import DeploymentChangesModel
from strata.models.review_model import ReviewModel
from strata.utils.diagnostics import Diagnostics
from strata.utils.secret_values import SecretValues

_git_missing = pytest.mark.skipif(shutil.which("git") is None, reason="git not on PATH")

OLD, NEW = "20261128-150311", "20261202-091240"
UPGRADE = {"assets/contoso-api": {"value": "v1.5.0", "document": "ring-qas"}, "images/worker": {"value": "1.0.0"}}
REVIEW = {
    "path": "_review.md",
    "sha256": "sha256:0",
    "required": True,
    "reasons": ["replace: apply_infra: azurerm_postgresql_flexible_server.main (cannot update in place: sku_name)"],
    "ai": {
        "integration": "claude",
        "provider": "claude",
        "model": "claude-haiku-5-5",
        "risk": "high",
        "prompt_version": "plan-review/1",
    },
}
SETTINGS = ReviewModel(integration="claude", readme=True)


def _upgrade(**fields) -> list[Record]:
    """The deploy of `OLD`'s pins, then `NEW` upgrading them; newest first."""
    return _records((OLD, _manifest(OLD)), (NEW, _manifest(NEW, pins=UPGRADE, **fields)))


def _answer(summary="A minor step of the API and a new worker image.", notes=None, model="claude-haiku-5-5"):
    if notes is None:
        notes = [{"key": "images/worker", "note": "A new image, deployed for the first time."}]
    return ReviewAnswer({"summary": summary, "notes": notes}, model, input_tokens=400, output_tokens=60)


# ---------------------------------------------------------------------------
# The input
# ---------------------------------------------------------------------------


def test_the_input_holds_the_pin_changes_the_two_deploys_and_the_plan_review():
    payload, previous = changes_input(_upgrade(review=REVIEW), NEW)

    assert previous.folder == OLD
    assert payload["deployment"] == "qas-contoso"
    assert payload["this_deploy"] == {"completed_at": "2026-12-02T09:12:40+00:00", "versions": ["ring-qas"]}
    assert payload["previous_deploy"]["completed_at"] == "2026-11-28T15:03:11+00:00"
    assert payload["changes"] == [
        {
            "key": "assets/contoso-api",
            "change": "changed",
            "before": "v1.4.2",
            "after": "v1.5.0",
            "document": "ring-qas",
        },
        {"key": "images/web", "change": "removed", "before": "2.3.1", "after": None, "document": None},
        {"key": "images/worker", "change": "added", "before": None, "after": "1.0.0", "document": None},
    ]
    assert payload["attempts_between"] == 0
    assert payload["plan_review"] == {"person_asked": True, "reasons": REVIEW["reasons"], "ai_risk": "high"}


def test_the_failed_and_restricted_attempts_between_the_two_deploys_are_counted():
    failed = _manifest("20261130-100000", status="failed")
    restricted = _manifest("20261201-100000", restricted={"stages": ["apply_apps"]})
    records = _records(
        (OLD, _manifest(OLD)),
        ("20261130-100000", failed),
        ("20261201-100000", restricted),
        (NEW, _manifest(NEW, pins=UPGRADE)),
    )

    payload, previous = changes_input(records, NEW)

    assert previous.folder == OLD
    assert payload["attempts_between"] == 2


def test_a_withheld_review_sends_none_of_its_reasons():
    withheld = {**REVIEW, "withheld": True, "reasons": ["hidden"]}

    payload, _ = changes_input(_upgrade(review=withheld), NEW)

    assert payload["plan_review"] == {"person_asked": True, "withheld": True}


@pytest.mark.parametrize(
    "records",
    [
        pytest.param(_records((NEW, _manifest(NEW))), id="the first deploy"),
        pytest.param(_records((OLD, _manifest(OLD)), (NEW, _manifest(NEW))), id="no pin changed"),
        pytest.param(_upgrade(status="failed"), id="the run failed"),
        pytest.param(_upgrade(restricted={"scopes": ["web"]}), id="the run was restricted"),
        pytest.param(
            _records((OLD, _manifest(OLD, action="destroy", pins=None)), (NEW, _manifest(NEW, pins=UPGRADE))),
            id="after a destroy",
        ),
        pytest.param(
            _records(
                (OLD, _manifest(OLD, version="2.14.0", pins=None, versions=None, pinned_by=None)),
                (NEW, _manifest(NEW, pins=UPGRADE)),
            ),
            id="the previous pins are not known",
        ),
    ],
)
def test_nothing_to_narrate(records):
    assert changes_input(records, NEW) is None


def test_only_the_run_being_pushed_is_narrated():
    records = _records(
        (OLD, _manifest(OLD)), (NEW, _manifest(NEW, pins=UPGRADE)), ("20261203-080000", _manifest("20261203-080000"))
    )

    assert changes_input(records, NEW) is None  # no longer the record that decides


# ---------------------------------------------------------------------------
# Masking and the canary
# ---------------------------------------------------------------------------


def test_a_secret_in_a_pin_value_is_masked_before_it_is_sent():
    secret = "hunter2-s3cret-value"
    records = _records((OLD, _manifest(OLD)), (NEW, _manifest(NEW, pins={"assets/contoso-api": {"value": secret}})))
    payload, _ = changes_input(records, NEW)

    content = masked_content(payload, SecretValues([secret]))

    assert secret not in content
    assert '"after": "***"' in content


def test_a_secret_that_masking_cannot_reach_stops_the_call():
    secret = "hunter2-s3cret-value"
    encoded = base64.b64encode(secret.encode()).decode()
    payload, _ = changes_input(_upgrade(review={**REVIEW, "reasons": [f"replace: {encoded}"]}), NEW)

    with pytest.raises(RedactionError, match="1 secret value"):
        masked_content(payload, SecretValues([secret]))


def test_a_secret_equal_to_strata_s_own_words_does_not_stop_every_paragraph():
    payload, _ = changes_input(_upgrade(), NEW)

    content = masked_content(payload, SecretValues(["changed", "removed"]))

    assert json.loads(content)["changes"][0]["change"] == "changed"


# ---------------------------------------------------------------------------
# The answer
# ---------------------------------------------------------------------------


def _read(answer, keys=frozenset({"assets/contoso-api", "images/worker"})):
    return read_changes_answer(
        answer, set(keys), integration="claude", provider="claude", digest=None, content="{}", previous=OLD
    )


def test_a_note_about_a_pin_that_did_not_change_is_dropped():
    section = _read(
        _answer(
            notes=[
                {"key": "images/worker", "note": "New."},
                {"key": "images/worker", "note": "Twice."},
                {"key": "assets/payments", "note": "Invented."},
            ]
        )
    )

    assert [(note.key, note.note) for note in section.notes] == [("images/worker", "New.")]
    assert section.dropped == 2
    assert section.previous == OLD
    assert section.prompt_version == PROMPT_VERSION


def test_an_answer_off_the_schema_is_unavailable():
    with pytest.raises(ReviewUnavailableError, match="at notes/0") as raised:
        _read(ReviewAnswer({"summary": "x", "notes": [{"key": "images/worker"}]}, "m"))

    assert raised.value.reason == "invalid_answer"


def test_the_answer_is_one_paragraph_and_clipped():
    section = _read(_answer(summary="## Heading\n\n" + "word " * 400))

    assert "\n" not in section.summary
    assert len(section.summary) <= 800
    assert section.summary.endswith("…")


# ---------------------------------------------------------------------------
# The call
# ---------------------------------------------------------------------------


@pytest.fixture
def fake(monkeypatch):
    provider = _FakeReview()
    provider.result = _answer()
    monkeypatch.setattr(engine, "get_integration", lambda type_, config=None: provider)
    return provider


@pytest.fixture
def review_root(tmp_path):
    root = _sink_solution(tmp_path, "https://example.invalid/audit.git")
    _write(root, "integration.yaml", CLAUDE)
    workspace = root / "workspace.yaml"
    workspace.write_text(
        workspace.read_text(encoding="utf-8") + "  review:\n    integration: claude\n    readme: true\n",
        encoding="utf-8",
    )
    return root


def test_one_call_with_the_changes_frame_the_masked_input_and_the_schema(review_root, fake):
    payload, previous = changes_input(_upgrade(review=REVIEW), NEW)

    section, diagnostics = narrate_changes(
        _context(review_root), "app", SETTINGS, payload, previous.folder, SecretValues()
    )

    assert diagnostics.ok and not diagnostics.items
    (request,) = fake.requests
    assert request.system == system_prompt(None, FRAME)
    assert "what changed since the previous deploy" in request.system
    assert request.schema == CHANGES_SCHEMA
    assert json.loads(request.content)["changes"][0]["key"] == "assets/contoso-api"
    assert section.summary == "A minor step of the API and a new worker image."
    assert (section.provider, section.model, section.integration) == ("claude", "claude-haiku-5-5", "claude")
    assert len(section.input_sha256) == 64
    assert (section.input_tokens, section.output_tokens) == (400, 60)


def test_an_unavailable_model_is_one_warning_and_no_paragraph(review_root, fake):
    fake.result = ReviewUnavailableError("refusal", "the model refused")
    payload, previous = changes_input(_upgrade(), NEW)

    section, diagnostics = narrate_changes(
        _context(review_root), "app", SETTINGS, payload, previous.folder, SecretValues()
    )

    assert section is None
    (warning,) = diagnostics.items
    assert warning.code == "audit_readme_ai_skipped"
    assert "(refusal)" in warning.message


def test_an_unexpected_error_is_a_warning_too(review_root, fake):
    fake.result = KeyError("boom")
    payload, previous = changes_input(_upgrade(), NEW)

    section, diagnostics = narrate_changes(
        _context(review_root), "app", SETTINGS, payload, previous.folder, SecretValues()
    )

    assert section is None
    assert "an unexpected KeyError" in diagnostics.items[0].message


def test_readme_needs_an_integration():
    with pytest.raises(ValidationError, match="review.readme needs review.integration"):
        ReviewModel(readme=True)


# ---------------------------------------------------------------------------
# The narrator, in a records folder
# ---------------------------------------------------------------------------


def _history(deployment_dir: Path) -> None:
    _store(deployment_dir, OLD, _manifest(OLD))
    _store(deployment_dir, NEW, _manifest(NEW, pins=UPGRADE))


def test_the_narrator_writes_changes_json_beside_the_manifest(tmp_path, review_root, fake):
    deployment_dir = tmp_path / "sink" / "qas-contoso"
    _history(deployment_dir)
    diagnostics = Diagnostics()
    narrate = changes_narrator(_context(review_root), "qas-contoso", SETTINGS, SecretValues(), diagnostics)

    path = narrate(deployment_dir / NEW)

    assert path == deployment_dir / NEW / CHANGES_FILENAME
    kept = DeploymentChangesModel.model_validate_json(path.read_text(encoding="utf-8"))
    assert kept.previous == OLD
    assert kept.notes[0].key == "images/worker"
    assert not diagnostics.items


def test_a_second_sink_with_the_same_history_reuses_the_answer(tmp_path, review_root, fake):
    for sink in ("one", "two"):
        _history(tmp_path / sink / "qas-contoso")
    narrate = changes_narrator(_context(review_root), "qas-contoso", SETTINGS, SecretValues(), Diagnostics())

    first = narrate(tmp_path / "one" / "qas-contoso" / NEW)
    second = narrate(tmp_path / "two" / "qas-contoso" / NEW)

    assert len(fake.requests) == 1
    assert first.read_text(encoding="utf-8") == second.read_text(encoding="utf-8")


def test_nothing_to_narrate_makes_no_call_and_writes_nothing(tmp_path, review_root, fake):
    deployment_dir = tmp_path / "qas-contoso"
    _store(deployment_dir, OLD, _manifest(OLD))
    _store(deployment_dir, NEW, _manifest(NEW))
    narrate = changes_narrator(_context(review_root), "qas-contoso", SETTINGS, SecretValues(), Diagnostics())

    assert narrate(deployment_dir / NEW) is None
    assert not fake.requests
    assert not (deployment_dir / NEW / CHANGES_FILENAME).exists()


# ---------------------------------------------------------------------------
# The README
# ---------------------------------------------------------------------------


def _changes(**fields) -> DeploymentChangesModel:
    data = {
        "integration": "claude",
        "provider": "claude",
        "model": "claude-haiku-5-5",
        "prompt_version": PROMPT_VERSION,
        "input_sha256": "0" * 64,
        "previous": OLD,
        "summary": "A minor step of the API.",
        "notes": [{"key": "images/worker", "note": "A new image."}],
    }
    data.update(fields)
    return DeploymentChangesModel.model_validate(data)


def _with_changes(records: list[Record], folder: str, changes: DeploymentChangesModel) -> list[Record]:
    return [Record(r.folder, r.manifest, changes) if r.folder == folder else r for r in records]


def test_the_readme_shows_the_paragraph_labelled_after_the_list():
    readme = render_deployment_readme("qas-contoso", _with_changes(_upgrade(), NEW, _changes()))

    section = _section(readme, "### Changes since the previous deploy (2026-11-28 15:03 UTC)")
    lines = [line for line in section.strip().splitlines() if line]
    assert lines[:3] == [
        "- `~` `assets/contoso-api`: `v1.4.2` → `v1.5.0`",
        "- `-` `images/web`: was `2.3.1`",
        "- `+` `images/worker`: `1.0.0`",
    ]
    assert lines[3] == "*AI-written* (`claude`, `claude-haiku-5-5`): A minor step of the API."
    assert lines[4] == "- `images/worker`: A new image."


def test_the_paragraph_stays_while_a_later_attempt_fails():
    failed = _manifest("20261203-080000", status="failed", pins={"images/web": {"value": "9.9.9"}})
    records = [Record("20261203-080000", failed), *_with_changes(_upgrade(), NEW, _changes())]

    readme = render_deployment_readme("qas-contoso", records)

    assert "*AI-written*" in _section(readme, "### Changes since the previous deploy (2026-11-28 15:03 UTC)")
    assert "## Last attempt" in readme


def test_a_paragraph_written_against_another_previous_deploy_is_not_shown():
    readme = render_deployment_readme(
        "qas-contoso", _with_changes(_upgrade(), NEW, _changes(previous="20261101-000000"))
    )

    assert "AI-written" not in readme


def test_the_model_s_words_cannot_add_markup_and_its_unknown_keys_are_not_shown():
    hostile = _changes(
        summary="Fine. [click](https://evil.example) <img> | ## not a heading",
        notes=[{"key": "assets/payments", "note": "Invented."}],
    )

    readme = render_deployment_readme("qas-contoso", _with_changes(_upgrade(), NEW, hostile))

    assert "Fine. \\[click\\](https://evil.example) \\<img\\> \\| \\#\\# not a heading" in readme
    assert "assets/payments" not in readme


def test_an_unreadable_changes_file_leaves_the_readme_without_the_paragraph(tmp_path):
    deployment_dir = tmp_path / "qas-contoso"
    _history(deployment_dir)
    (deployment_dir / NEW / CHANGES_FILENAME).write_text("{not json", encoding="utf-8")

    readme = write_deployment_readme(deployment_dir, "qas-contoso").read_text(encoding="utf-8")

    assert "- `+` `images/worker`: `1.0.0`" in readme
    assert "AI-written" not in readme


# ---------------------------------------------------------------------------
# The push and the run
# ---------------------------------------------------------------------------


@_git_missing
@pytest.mark.slow
def test_the_paragraph_is_committed_with_the_record_and_shown_in_the_readme(tmp_path, review_root, fake):
    bare = _bare(tmp_path)
    root = tmp_path / "pusher"
    root.mkdir()
    relative = Path("shop", "qas-contoso")
    diagnostics = Diagnostics()
    narrate = changes_narrator(_context(review_root), "qas-contoso", SETTINGS, SecretValues(), diagnostics)

    first = push_audit_files(
        root, _sink(), _remote_solution(bare), _manifest_file(tmp_path, OLD), relative / OLD, "ci", narrate=narrate
    )
    second = push_audit_files(
        root,
        _sink(),
        _remote_solution(bare),
        _manifest_file(tmp_path, NEW, pins=UPGRADE),
        relative / NEW,
        "ci",
        narrate=narrate,
    )

    assert first.success and second.success, (first.detail, second.detail)
    assert len(fake.requests) == 1  # the first deploy has nothing to compare with
    assert _on_server(tmp_path, bare, f"audit/shop/qas-contoso/{OLD}/{CHANGES_FILENAME}") is None
    assert _on_server(tmp_path, bare, f"audit/shop/qas-contoso/{NEW}/{CHANGES_FILENAME}") is not None
    readme = _on_server(tmp_path, bare, "audit/shop/qas-contoso/README.md")
    assert "*AI-written* (`claude`, `claude-haiku-5-5`): A minor step of the API and a new worker image." in readme
    log = _git(tmp_path / "verify", "log", "--name-only", "--format=%s", "-1")
    assert f"audit/shop/qas-contoso/{NEW}/{CHANGES_FILENAME}" in log
    assert not diagnostics.items


def _captured_narrator(monkeypatch) -> list:
    seen: list = []

    def _push(*_args, **kwargs):
        seen.append(kwargs.get("narrate"))
        return PushResult(True)

    monkeypatch.setattr(audit_run_module, "push_audit_files", _push)
    return seen


def test_a_successful_deploy_hands_the_push_a_narrator(review_root, terraform, monkeypatch):  # noqa: F811
    seen = _captured_narrator(monkeypatch)
    assert CliRunner().invoke(cli, ["build", "run", "app", "--path", str(review_root)]).exit_code == EXIT_SUCCESS

    result = CliRunner().invoke(cli, ["deploy", "run", "app", "--path", str(review_root)])

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert len(seen) == 1 and callable(seen[0])


def test_the_narrator_masks_with_every_secret_value_the_run_knew(review_root, terraform, monkeypatch):  # noqa: F811
    """Gate credentials and sensitive outputs too, as the failure explanation masks with: not only the
    environments' secrets."""
    _captured_narrator(monkeypatch)
    masked_with: list[SecretValues] = []
    real_narrator = audit_run_module.changes_narrator

    def narrator(context, deployment, settings, secrets, diagnostics):
        masked_with.append(secrets)
        return real_narrator(context, deployment, settings, secrets, diagnostics)

    real_finalize = deploy_command_module.finalize_and_distribute_deploy_audit

    def finalize(*args, **kwargs):
        kwargs["run_secrets"].add("gate-credential-0001")  # a value only the run knew
        return real_finalize(*args, **kwargs)

    monkeypatch.setattr(audit_run_module, "changes_narrator", narrator)
    monkeypatch.setattr(deploy_command_module, "finalize_and_distribute_deploy_audit", finalize)
    assert CliRunner().invoke(cli, ["build", "run", "app", "--path", str(review_root)]).exit_code == EXIT_SUCCESS

    result = CliRunner().invoke(cli, ["deploy", "run", "app", "--path", str(review_root)])

    assert result.exit_code == EXIT_SUCCESS, result.output
    (secrets,) = masked_with
    assert "gate-credential-0001" in secrets


def test_without_review_readme_the_push_gets_no_narrator(tmp_path, terraform, monkeypatch):  # noqa: F811
    root = _sink_solution(tmp_path, "https://example.invalid/audit.git")
    _write(root, "integration.yaml", CLAUDE)
    workspace = root / "workspace.yaml"
    workspace.write_text(
        workspace.read_text(encoding="utf-8") + "  review:\n    integration: claude\n", encoding="utf-8"
    )
    seen = _captured_narrator(monkeypatch)
    assert CliRunner().invoke(cli, ["build", "run", "app", "--path", str(root)]).exit_code == EXIT_SUCCESS

    result = CliRunner().invoke(cli, ["deploy", "run", "app", "--path", str(root)])

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert seen == [None]
