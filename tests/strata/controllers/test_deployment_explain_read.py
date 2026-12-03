#!/usr/bin/env python3
"""P5b of docs/design/ai-output-review.md: `strata deploy explain`, the explanation of a failed deploy on demand.

Records are written into `test_deployed_state`'s sink; the model is a fake `review` integration; the command runs
through the CLI. Each test names the decision (H2-H7) it holds.
"""

import json
from pathlib import Path

import pytest
from click.testing import CliRunner
from test_deployed_state import QAS_CONTOSO, _context, _record, shop, sink, sink_reads  # noqa: F401
from test_deployment_explain import DENIED, STAGES, _answer
from test_deployment_overview import _explain
from test_review_engine import CLAUDE, _FakeReview

import strata.controllers.deployment_explain_read as explain_read_module
import strata.controllers.review_engine as engine
from strata.commands.cli import cli
from strata.commands.exit_codes import EXIT_FAILURE, EXIT_SUCCESS, EXIT_USAGE
from strata.controllers.deployment_explain import FRAME, explain_failure
from strata.controllers.deployment_records import EXPLAIN_JSON, EXPLAIN_MARKDOWN, METRICS_FILENAME
from strata.controllers.review_engine import system_prompt
from strata.integrations.errors import ReviewUnavailableError
from strata.models.audit_manifest_model import DeploymentManifestModel
from strata.models.review_model import ReviewModel
from strata.utils.secret_values import SecretValues

FAILED_AT = "20261202-140301"
ERRORS = {"stages": STAGES}


@pytest.fixture
def fake(monkeypatch):
    provider = _FakeReview()
    provider.result = _answer()
    monkeypatch.setattr(engine, "get_integration", lambda type_, config=None: provider)
    return provider


@pytest.fixture
def explain_shop(shop, sink, monkeypatch, sink_reads):  # noqa: F811
    """`shop`, with the `claude` integration, and this command reading the same sink as `deploy status`."""
    (shop / "integration.yaml").write_text(CLAUDE, encoding="utf-8")
    (shop / "integration-reasoning.yaml").write_text(
        CLAUDE.replace("name: claude\n", "name: claude-reasoning\n"), encoding="utf-8"
    )

    def fake_read(context, sink_target, deployment, diagnostics):
        sink_reads.append(deployment)
        return sink

    monkeypatch.setattr(explain_read_module, "read_sink_checkout", fake_read)
    return shop


def _review(root: Path, block: str) -> None:
    """Give the `shop` workspace a `review` block."""
    path = root / "workspaces" / "shop.yaml"
    path.write_text(path.read_text(encoding="utf-8") + block, encoding="utf-8")


def _failed(sink_path: Path, stamp: str = FAILED_AT, **fields) -> Path:  # noqa: F811
    _record(sink_path, "qas-contoso", stamp, pins=QAS_CONTOSO, status="failed", stages=STAGES, **fields)
    return sink_path / "records" / "shop" / "qas-contoso" / stamp


def _metrics(folder: Path, category: str) -> None:
    metrics = {
        "execution_id": "x",
        "deployment": "qas-contoso",
        "workspace": "shop",
        "timestamp": "2026-12-02T14:03:01+00:00",
        "dimensions": {"outcome": "failed", "action": "deploy"},
        "measures": {"duration_seconds": 12.0, "stages_total": 1, "stages_failed": 1},
        "error_category": category,
    }
    (folder / METRICS_FILENAME).write_text(json.dumps(metrics), encoding="utf-8")


def _explain_cli(root: Path, *extra: str):
    return CliRunner().invoke(cli, ["deploy", "explain", "--path", str(root), *extra])


def _codes(result) -> list[str | None]:
    return [item.get("code") for item in json.loads(result.stdout)["diagnostics"]]


@pytest.fixture(autouse=True)
def _outside_ci(monkeypatch):
    for name in ("TF_BUILD", "GITHUB_ACTIONS"):
        monkeypatch.delenv(name, raising=False)


# ---------------------------------------------------------------------------
# Which record (H2)
# ---------------------------------------------------------------------------


def test_the_newest_failed_deploy_is_explained_with_one_call(explain_shop, sink, fake):  # noqa: F811
    _record(sink, "qas-contoso", "20261128-091240", pins=QAS_CONTOSO)
    _metrics(_failed(sink), "auth")

    result = _explain_cli(explain_shop, "qas-contoso", "--integration", "claude")

    assert result.exit_code == EXIT_SUCCESS, result.output
    (request,) = fake.requests
    assert request.system == system_prompt(None, FRAME)
    content = json.loads(request.content)
    assert content["error_category"] == "auth"  # from the record's _metrics.json
    assert content["stages"][0]["name"] == "apply_infra"
    assert "## Why the deploy of qas-contoso failed" in result.output
    assert DENIED in result.output


def test_a_newer_success_leaves_nothing_to_explain(explain_shop, sink, fake):  # noqa: F811
    _failed(sink)
    _record(sink, "qas-contoso", "20261203-080000", pins=QAS_CONTOSO)

    result = _explain_cli(explain_shop, "qas-contoso", "--integration", "claude", "--output", "json")

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert fake.requests == []
    assert "deploy_explain_nothing_to_explain" in _codes(result)
    data = json.loads(result.stdout)["data"]
    assert (data["record"], data["explanation"]) == (None, None)
    assert "succeeded (2026-12-03T08:00:00+00:00)" in data["note"]


def test_no_record_leaves_nothing_to_explain(explain_shop, sink, fake):  # noqa: F811
    result = _explain_cli(explain_shop, "qas-contoso", "--integration", "claude")

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert fake.requests == []
    assert "records no deploy or destroy" in result.output


def test_execution_id_picks_an_earlier_failure(explain_shop, sink, fake):  # noqa: F811
    _failed(sink, "20261201-100000")
    _record(sink, "qas-contoso", "20261203-080000", pins=QAS_CONTOSO)

    result = _explain_cli(
        explain_shop,
        "qas-contoso",
        "--execution-id",
        "exec-qas-contoso-20261201-100000",
        "--integration",
        "claude",
        "--output",
        "json",
    )

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert len(fake.requests) == 1
    record = json.loads(result.stdout)["data"]["record"]
    assert (record["execution_id"], record["status"]) == ("exec-qas-contoso-20261201-100000", "failed")


@pytest.mark.parametrize(
    ("execution_id", "message"),
    [
        pytest.param("exec-unknown", "holds no record", id="unknown"),
        pytest.param("exec-qas-contoso-20261203-080000", "ended 'success': nothing to explain", id="a success"),
    ],
)
def test_an_execution_id_that_cannot_be_explained_is_a_usage_error(explain_shop, sink, fake, execution_id, message):  # noqa: F811
    _failed(sink)
    _record(sink, "qas-contoso", "20261203-080000", pins=QAS_CONTOSO)

    result = _explain_cli(explain_shop, "qas-contoso", "--execution-id", execution_id, "--integration", "claude")

    assert result.exit_code == EXIT_USAGE, result.output
    assert message in result.output
    assert fake.requests == []


def test_an_unreliable_layout_falls_back_to_reading_every_record(explain_shop, sink, fake):  # noqa: F811
    folder = _failed(sink)
    folder.rename(folder.parent / "latest-run")  # not <yyyymmdd-hhmmss>

    result = _explain_cli(explain_shop, "qas-contoso", "--integration", "claude", "--output", "json")

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert len(fake.requests) == 1
    assert "deploy_explain_full_read" in _codes(result)


# ---------------------------------------------------------------------------
# Already explained (H3); nothing written back (H4)
# ---------------------------------------------------------------------------


def test_a_stored_explanation_is_shown_without_a_call(explain_shop, sink, fake):  # noqa: F811
    _failed(sink)
    _explain(sink, "qas-contoso", FAILED_AT, "A role assignment is missing.")

    result = _explain_cli(explain_shop, "qas-contoso", "--output", "json")

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert fake.requests == []  # no integration needed either
    data = json.loads(result.stdout)["data"]
    assert data["stored"] is True
    assert data["explanation"]["cause"] == "A role assignment is missing."
    assert "deploy_explain_stored" in _codes(result)


def test_again_asks_the_model_anew(explain_shop, sink, fake):  # noqa: F811
    _failed(sink)
    _explain(sink, "qas-contoso", FAILED_AT, "A role assignment is missing.")

    result = _explain_cli(explain_shop, "qas-contoso", "--again", "--integration", "claude", "--output", "json")

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert len(fake.requests) == 1
    data = json.loads(result.stdout)["data"]
    assert data["stored"] is False
    assert data["explanation"]["cause"] == "The pipeline's identity may not create role assignments."


def test_nothing_is_written_back_to_the_record(explain_shop, sink, fake):  # noqa: F811
    folder = _failed(sink)
    before = (folder / "_manifest.json").read_bytes()

    result = _explain_cli(explain_shop, "qas-contoso", "--integration", "claude")

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert (folder / "_manifest.json").read_bytes() == before
    assert sorted(path.name for path in folder.iterdir()) == ["_manifest.json"]
    assert not (folder / EXPLAIN_JSON).exists() and not (folder / EXPLAIN_MARKDOWN).exists()


# ---------------------------------------------------------------------------
# Which model (H5)
# ---------------------------------------------------------------------------


def _integration_names(fake: _FakeReview, monkeypatch) -> list[str]:
    names: list[str] = []
    real = engine._integration

    def spy(context, name):
        names.append(name)
        return real(context, name)

    monkeypatch.setattr(engine, "_integration", spy)
    return names


def test_the_workspace_s_explain_integration_is_used_without_explain_failures(explain_shop, sink, fake, monkeypatch):  # noqa: F811
    _review(explain_shop, "  review:\n    integration: claude\n    explain_integration: claude-reasoning\n")
    _failed(sink)
    names = _integration_names(fake, monkeypatch)

    result = _explain_cli(explain_shop, "qas-contoso")

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert names == ["claude-reasoning"]


def test_integration_overrides_the_workspace(explain_shop, sink, fake, monkeypatch):  # noqa: F811
    _review(explain_shop, "  review:\n    integration: claude-reasoning\n")
    _failed(sink)
    names = _integration_names(fake, monkeypatch)

    result = _explain_cli(explain_shop, "qas-contoso", "--integration", "claude")

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert names == ["claude"]


def test_no_integration_to_ask_is_a_usage_error(explain_shop, sink, fake):  # noqa: F811
    _failed(sink)

    result = _explain_cli(explain_shop, "qas-contoso")

    assert result.exit_code == EXIT_USAGE, result.output
    assert "No integration to explain the failure with" in result.output


@pytest.mark.parametrize(
    "arguments",
    [
        pytest.param(["qas-contoso", "--integration", "nowhere"], id="unknown integration"),
        pytest.param(["nowhere", "--integration", "claude"], id="unknown deployment"),
    ],
)
def test_unknown_names_are_usage_errors_before_the_sink_is_read(explain_shop, sink, fake, sink_reads, arguments):  # noqa: F811
    result = _explain_cli(explain_shop, *arguments)

    assert result.exit_code == EXIT_USAGE, result.output
    assert sink_reads == []


def test_an_on_demand_integration_ignores_explain_failures(explain_shop, fake):
    manifest = DeploymentManifestModel.model_validate(
        {
            "execution_id": "x",
            "action": "deploy",
            "version": "2.15.0",
            "deployment": "qas-contoso",
            "workspace": "shop",
            "started_at": "2026-12-02T14:03:01+00:00",
            "status": "failed",
            "artifacts": {"platform": {"hash": "sha256:abc", "path": "resolved.yaml"}},
            "stages": STAGES,
        }
    )
    context = _context(explain_shop)

    off, _ = explain_failure(context, "qas-contoso", ReviewModel(integration="claude"), manifest, None, SecretValues())
    asked, _ = explain_failure(
        context, "qas-contoso", ReviewModel(), manifest, None, SecretValues(), integration="claude"
    )

    assert off is None
    assert asked is not None and len(fake.requests) == 1


# ---------------------------------------------------------------------------
# Masking (H6)
# ---------------------------------------------------------------------------


def test_the_input_is_masked_with_the_deployment_s_secret_values(explain_shop, sink, fake, monkeypatch):  # noqa: F811
    secret = "tenant-key-0123456789"
    stages = [{**STAGES[0], "errors": [f"Step 'apply_infra': login failed for {secret}"]}, *STAGES[1:]]
    _record(sink, "qas-contoso", FAILED_AT, pins=QAS_CONTOSO, status="failed", stages=stages)
    asked_for: list[str] = []

    def resolve(context, deployment, *, version_pin=None):
        asked_for.append(deployment)
        return SecretValues([secret]), 1

    monkeypatch.setattr(explain_read_module, "resolve_secret_values", resolve)

    result = _explain_cli(explain_shop, "qas-contoso", "--integration", "claude", "--output", "json")

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert asked_for == ["qas-contoso"]
    (request,) = fake.requests
    assert secret not in request.content and "login failed for ***" in request.content
    assert "deploy_explain_secrets_unresolved" in _codes(result)


def test_every_secret_value_resolved_adds_no_finding(explain_shop, sink, fake):  # noqa: F811
    _failed(sink)

    result = _explain_cli(explain_shop, "qas-contoso", "--integration", "claude", "--output", "json")

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert "deploy_explain_secrets_unresolved" not in _codes(result)


def test_a_stored_explanation_resolves_no_secret(explain_shop, sink, fake, monkeypatch):  # noqa: F811
    _failed(sink)
    _explain(sink, "qas-contoso", FAILED_AT, "A role assignment is missing.")
    monkeypatch.setattr(explain_read_module, "resolve_secret_values", lambda *a, **k: pytest.fail("resolved"))

    assert _explain_cli(explain_shop, "qas-contoso").exit_code == EXIT_SUCCESS


# ---------------------------------------------------------------------------
# Delivery and exit codes (H7)
# ---------------------------------------------------------------------------


def test_no_answer_exits_one_with_the_warning(explain_shop, sink, fake):  # noqa: F811
    _failed(sink)
    fake.result = ReviewUnavailableError("network", "no route")

    result = _explain_cli(explain_shop, "qas-contoso", "--integration", "claude", "--output", "json")

    assert result.exit_code == EXIT_FAILURE, result.output
    assert "deploy_explain_unavailable" in _codes(result)
    data = json.loads(result.stdout)["data"]
    assert data["record"]["status"] == "failed" and data["explanation"] is None


def test_out_writes_the_file_instead_of_printing(explain_shop, sink, fake, tmp_path):  # noqa: F811
    _failed(sink)
    out = tmp_path / "pages" / "why.md"

    result = _explain_cli(explain_shop, "qas-contoso", "--integration", "claude", "--out", str(out))

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert out.read_text(encoding="utf-8").startswith("## Why the deploy of qas-contoso failed\n")
    assert "## Why the deploy" not in result.output


def test_summary_goes_to_the_github_job_summary(explain_shop, sink, fake, tmp_path, monkeypatch):  # noqa: F811
    _failed(sink)
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_RUN_ID", "9")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))

    result = _explain_cli(explain_shop, "qas-contoso", "--integration", "claude", "--summary")

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert "## Why the deploy of qas-contoso failed" in summary.read_text(encoding="utf-8")
    assert (explain_shop / ".strata" / "deploy-explain.md").is_file()


def test_json_carries_the_record_the_explanation_and_the_markdown(explain_shop, sink, fake):  # noqa: F811
    _failed(sink)

    result = _explain_cli(explain_shop, "qas-contoso", "--integration", "claude", "--output", "json")

    data = json.loads(result.stdout)["data"]
    assert data["record"]["execution_id"] == f"exec-qas-contoso-{FAILED_AT}"
    assert data["explanation"]["model"] == "claude-opus-5-5"
    assert data["markdown"].startswith("## Why the deploy of qas-contoso failed\n")
    assert data["stored"] is False and data["note"] is None
