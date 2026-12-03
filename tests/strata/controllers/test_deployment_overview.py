#!/usr/bin/env python3
"""P8 of docs/design/ai-output-review.md: the overview of every deployment, `deploy status --format markdown`.

The page is pure and tested on rows built here; the two new facts (failures since the last deploy, the explanation's
cause) on records in `test_deployed_state`'s sink; the AI paragraph through a fake `review` integration; the command
through the CLI.
"""

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
from click.testing import CliRunner
from test_deployed_state import QAS_CONTOSO, _context, _record, _rows, shop, sink, sink_reads  # noqa: F401
from test_review_engine import CLAUDE, _FakeReview

import strata.controllers.review_engine as engine
from strata.commands.cli import cli
from strata.commands.exit_codes import EXIT_SUCCESS, EXIT_USAGE, EXIT_VALIDATION
from strata.controllers.deployed_state import DeployedStateRow
from strata.controllers.deployment_overview import (
    FRAME,
    OVERVIEW_SCHEMA,
    OverviewAi,
    OverviewNote,
    narrate_overview,
    overview_input,
    read_overview_answer,
    render_overview,
)
from strata.controllers.deployment_records import EXPLAIN_JSON, LastAttempt, PinDifference
from strata.controllers.review_engine import system_prompt
from strata.integrations.errors import ReviewUnavailableError
from strata.integrations.review_types import ReviewAnswer

AT = datetime(2026, 12, 3, 7, 0, tzinfo=timezone.utc)
_FAILED_STAGES = [{"name": "apply_infra", "provisioner": "terraform", "status": "failed"}]
FAILED = LastAttempt("deploy", "failed", "2026-12-02T14:03:01+00:00", "apply_infra")


def _row(deployment: str, state: str = "current", **fields) -> DeployedStateRow:
    data = {
        "workspace": "shop",
        "ring": None,
        "deployed_at": "2026-11-28T15:03:11+00:00" if state not in ("never",) else None,
        "deployed_by": "build-agent" if state not in ("never",) else None,
    }
    data.update(fields)
    return DeployedStateRow(deployment=deployment, state=state, **data)


BEHIND = _row(
    "qas-contoso",
    "behind",
    ring="qas",
    differences=(PinDifference("assets/contoso-api", "v1.4.2", "v1.5.0"),),
    last_attempt=FAILED,
    failed_since=2,
    last_failure=FAILED,
    explanation_cause="The pipeline's identity may not create role assignments.",
)
ROWS = [
    BEHIND,
    _row("qas-fabrikam", ring="qas"),
    _row("prd-contoso", ring="prd"),
    _row("prd-fabrikam", "never", ring="prd"),
]


def _page(rows=ROWS, ai=None) -> str:
    return render_overview(rows, solution="shop", sink="audit-repo (main)", generated_at=AT, ai=ai)


def _section(page: str, heading: str) -> str:
    start = page.index(heading + "\n")
    rest = page[start + len(heading) + 1 :]
    following = [rest.index(mark) for mark in ("\n## ", "\n### ") if mark in rest]
    return rest[: min(following)] if following else rest


# ---------------------------------------------------------------------------
# The page
# ---------------------------------------------------------------------------


def test_the_header_counts_each_state_and_the_failing_deployments():
    page = _page()

    assert page.startswith("# Deployments of shop\n")
    assert (
        "*From the audit sink audit-repo (main), 2026-12-03 07:00 UTC. 4 deployments: 2 current, 1 behind, "
        "1 never deployed. 1 has a failed attempt since the last deploy.*"
    ) in page


def test_needs_attention_names_what_is_behind_failing_or_never_deployed():
    attention = _section(_page(), "## Needs attention").strip().splitlines()

    assert attention == [
        "- **`qas-contoso`**, behind: `~ assets/contoso-api v1.4.2 → v1.5.0`. 2 failed attempts since "
        "2026-11-28 15:03 UTC, the last one at `apply_infra` (2026-12-02 14:03 UTC). *AI: The pipeline's identity "
        "may not create role assignments.*",
        "- **`prd-fabrikam`**, never deployed.",
    ]


def test_every_deployment_is_listed_by_ring():
    page = _page()

    qas = _section(page, "### qas")
    assert (
        "| `qas-contoso` | shop | behind | 2026-11-28 15:03 UTC | build-agent | deploy failed at `apply_infra` (2×) |"
        in (qas)
    )
    assert "| `qas-fabrikam` | shop | current |" in qas
    assert "| `prd-fabrikam` | shop | never deployed | - | - | - |" in _section(page, "### prd")
    assert page.index("### prd") < page.index("### qas")


def test_without_rings_one_table():
    page = _page([_row("billing-prd")])

    assert "### " not in page
    assert "| `billing-prd` | shop | current |" in page


def test_everything_current_says_so():
    assert "Nothing: every deployment runs what it is pinned to, and none failed since." in _page([_row("a")])


def test_no_deployment():
    page = _page([])

    assert "0 deployments." in page
    assert "No deployment matches." in page


def test_unknown_names_its_reason_and_a_restricted_run_is_not_a_failure():
    restricted = LastAttempt("deploy", "success", "2026-12-02T14:03:01+00:00", None, stages=("apply_apps",))
    page = _page(
        [
            _row("a", "unknown", reason="its last deploy was recorded by strata 2.14.0"),
            _row("b", last_attempt=restricted),
        ]
    )

    assert "- **`a`**, unknown: its last deploy was recorded by strata 2.14.0." in page
    assert "**`b`**" not in page
    assert "| `b` | shop | current | 2026-11-28 15:03 UTC | build-agent | restricted |" in page


def test_recorded_text_cannot_add_markup():
    page = _page([_row("a|b", deployed_by="eve [x](https://evil.example)", workspace="<b>")])

    assert "| `a\\|b` | \\<b\\> | current | 2026-11-28 15:03 UTC | eve \\[x\\](https://evil.example) | - |" in page


def test_the_ai_paragraph_is_labelled_and_its_notes_join_the_attention_list():
    ai = OverviewAi(
        integration="claude",
        provider="claude",
        model="claude-haiku-5-5",
        summary="One qas customer is behind and failing. [x](y)",
        attention=(OverviewNote("prd-fabrikam", "Run its first deploy."),),
        input_sha256="0" * 64,
    )

    page = _page(ai=ai)

    assert "*AI-written* (`claude`, `claude-haiku-5-5`): One qas customer is behind and failing. \\[x\\](y)" in page
    assert "- **`prd-fabrikam`**, never deployed. *AI: Run its first deploy.*" in page


# ---------------------------------------------------------------------------
# The new facts, from records
# ---------------------------------------------------------------------------


def _explain(sink_path: Path, deployment: str, stamp: str, cause: str | None, *, path: str = "_explain.md") -> None:
    folder = sink_path / "records" / "shop" / deployment / stamp
    manifest = json.loads((folder / "_manifest.json").read_text(encoding="utf-8"))
    manifest["explanation"] = {
        "path": path,
        "sha256": "sha256:0",
        "integration": "claude",
        "provider": "claude",
        "model": "claude-opus-5-5",
        "prompt_version": "deploy-explain/1",
    }
    (folder / "_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    if cause is not None:
        explanation = {
            "integration": "claude",
            "provider": "claude",
            "model": "claude-opus-5-5",
            "prompt_version": "deploy-explain/1",
            "input_sha256": "0" * 64,
            "cause": cause,
        }
        (folder / EXPLAIN_JSON).write_text(json.dumps(explanation), encoding="utf-8")


def test_failures_since_the_last_deploy_are_counted_and_the_last_one_s_cause_read(shop, sink):  # noqa: F811
    _record(sink, "qas-contoso", "20261128-091240", pins=QAS_CONTOSO)
    _record(sink, "qas-contoso", "20261201-100000", pins=QAS_CONTOSO, status="failed")
    _record(sink, "qas-contoso", "20261201-120000", pins=QAS_CONTOSO, restricted={"stages": ["infra"]})
    _record(sink, "qas-contoso", "20261202-140301", pins=QAS_CONTOSO, status="partial")
    _explain(sink, "qas-contoso", "20261202-140301", "A role assignment is missing.")

    row = _rows(shop, "qas-contoso")["qas-contoso"]

    assert row.failed_since == 2  # the restricted success is not a failure
    assert row.explanation_cause == "A role assignment is missing."


def test_a_restricted_success_after_a_failure_keeps_the_failure_and_its_cause(shop, sink):  # noqa: F811
    _record(sink, "qas-contoso", "20261128-091240", pins=QAS_CONTOSO)
    _record(sink, "qas-contoso", "20261202-140301", pins=QAS_CONTOSO, status="failed", stages=_FAILED_STAGES)
    _explain(sink, "qas-contoso", "20261202-140301", "A role assignment is missing.")
    _record(sink, "qas-contoso", "20261203-080000", pins=QAS_CONTOSO, restricted={"stages": ["infra"]})

    row = _rows(shop, "qas-contoso")["qas-contoso"]
    page = _page([row])

    assert row.last_attempt.status == "success" and row.last_attempt.restricted
    assert (row.failed_since, row.last_failure.started_at) == (1, "2026-12-02T14:03:01+00:00")
    assert row.explanation_cause == "A role assignment is missing."
    assert "1 failed attempt since 2026-11-28 09:12 UTC, the last one at `apply_infra` (2026-12-02 14:03 UTC)." in page
    assert "*AI: A role assignment is missing.*" in page


def test_no_cause_without_a_readable_explanation(shop, sink):  # noqa: F811
    _record(sink, "qas-contoso", "20261128-091240", pins=QAS_CONTOSO)
    _record(sink, "qas-contoso", "20261202-140301", pins=QAS_CONTOSO, status="failed")
    _explain(sink, "qas-contoso", "20261202-140301", None)
    _record(sink, "qas-fabrikam", "20261202-140301", pins=QAS_CONTOSO, status="failed")
    _explain(sink, "qas-fabrikam", "20261202-140301", "Hidden.", path="../../elsewhere.md")

    rows = _rows(shop)

    assert (rows["qas-contoso"].failed_since, rows["qas-contoso"].explanation_cause) == (1, None)
    assert rows["qas-fabrikam"].explanation_cause is None


def test_a_deployment_whose_last_run_decides_has_no_failures_since(shop, sink):  # noqa: F811
    _record(sink, "qas-contoso", "20261201-100000", pins=QAS_CONTOSO, status="failed")
    _record(sink, "qas-contoso", "20261202-140301", pins=QAS_CONTOSO)

    row = _rows(shop, "qas-contoso")["qas-contoso"]

    assert (row.failed_since, row.last_attempt) == (0, None)


# ---------------------------------------------------------------------------
# The AI paragraph
# ---------------------------------------------------------------------------


def _answer(summary="One qas customer is behind and failing.", attention=None):
    if attention is None:
        attention = [{"deployment": "qas-contoso", "note": "Fix the role assignment, then redeploy."}]
    return ReviewAnswer({"summary": summary, "attention": attention}, "claude-haiku-5-5", 700, 90)


@pytest.fixture
def fake(monkeypatch):
    provider = _FakeReview()
    provider.result = _answer()
    monkeypatch.setattr(engine, "get_integration", lambda type_, config=None: provider)
    return provider


@pytest.fixture
def ai_shop(shop):  # noqa: F811
    (shop / "integration.yaml").write_text(CLAUDE, encoding="utf-8")
    return shop


def test_the_input_holds_each_deployment_s_facts():
    payload = overview_input(ROWS)

    assert payload["counts"] == {"current": 2, "behind": 1, "never": 1, "destroyed": 0, "unknown": 0}
    first = payload["deployments"][0]
    assert first["differences"] == [
        {"key": "assets/contoso-api", "change": "~", "running": "v1.4.2", "pinned": "v1.5.0"}
    ]
    assert first["failed_since_last_deploy"] == 2
    assert first["last_attempt"] == {
        "action": "deploy",
        "status": "failed",
        "started_at": "2026-12-02T14:03:01+00:00",
        "failed_step": "apply_infra",
    }
    assert first["explained_cause"].startswith("The pipeline's identity")


def test_a_note_about_a_deployment_not_on_the_page_is_dropped():
    answer = _answer(
        attention=[
            {"deployment": "qas-contoso", "note": "One."},
            {"deployment": "qas-contoso", "note": "Twice."},
            {"deployment": "prd-wingtip", "note": "Invented."},
        ]
    )

    section = read_overview_answer(answer, {"qas-contoso"}, integration="claude", provider="claude", content="{}")

    assert section.attention == (OverviewNote("qas-contoso", "One."),)
    assert section.dropped == 2


def test_an_answer_off_the_schema_is_unavailable():
    with pytest.raises(ReviewUnavailableError, match="at attention/0"):
        read_overview_answer(
            ReviewAnswer({"summary": "x", "attention": [{"deployment": "a"}]}, "m"),
            {"a"},
            integration="claude",
            provider="claude",
            content="{}",
        )


def test_one_call_with_the_overview_frame_and_schema(ai_shop, fake):
    section, diagnostics = narrate_overview(_context(ai_shop), "claude", ROWS)

    assert not diagnostics.items
    (request,) = fake.requests
    assert request.system == system_prompt(None, FRAME)
    assert request.schema == OVERVIEW_SCHEMA
    assert [item["deployment"] for item in json.loads(request.content)["deployments"]] == [
        row.deployment for row in ROWS
    ]
    assert section.summary == "One qas customer is behind and failing."
    assert section.attention == (OverviewNote("qas-contoso", "Fix the role assignment, then redeploy."),)


def test_an_unknown_integration_is_a_warning(ai_shop, fake):
    section, diagnostics = narrate_overview(_context(ai_shop), "nowhere", ROWS)

    assert section is None and not fake.requests
    assert diagnostics.items[0].code == "deploy_status_ai_unavailable"


def test_no_rows_no_call(ai_shop, fake):
    section, diagnostics = narrate_overview(_context(ai_shop), "claude", [])

    assert section is None and not diagnostics.items and not fake.requests


# ---------------------------------------------------------------------------
# The command
# ---------------------------------------------------------------------------


def _status(root: Path, *extra: str):
    return CliRunner().invoke(cli, ["deploy", "status", "--path", str(root), *extra])


@pytest.fixture(autouse=True)
def _outside_ci(monkeypatch):
    for name in ("TF_BUILD", "GITHUB_ACTIONS"):
        monkeypatch.delenv(name, raising=False)


def test_cli_prints_the_page(shop, sink):  # noqa: F811
    _record(sink, "qas-contoso", "20261128-091240", pins={**QAS_CONTOSO, "assets/contoso-api": "v1.3.0"})

    result = _status(shop, "--ring", "qas", "--format", "markdown")

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert "# Deployments of s" in result.output
    assert "audit-repo (main)" in result.output
    assert "- **`qas-contoso`**, behind: `~ assets/contoso-api v1.3.0 → v1.4.0`." in result.output
    assert "- **`qas-fabrikam`**, never deployed." in result.output


def test_cli_out_writes_the_file_instead(shop, sink, tmp_path):  # noqa: F811
    out = tmp_path / "pages" / "status.md"

    result = _status(shop, "--format", "markdown", "--out", str(out))

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert out.read_text(encoding="utf-8").startswith("# Deployments of s\n")
    assert "# Deployments of s" not in result.output


def test_cli_summary_goes_to_the_github_job_summary(shop, sink, tmp_path, monkeypatch):  # noqa: F811
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_RUN_ID", "9")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))

    result = _status(shop, "--format", "markdown", "--summary")

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert summary.read_text(encoding="utf-8").startswith("# Deployments of s\n")
    assert (shop / ".strata" / "deploy-status.md").is_file()


def test_cli_a_summary_file_strata_cannot_write_is_a_warning(shop, sink, monkeypatch):  # noqa: F811
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    (shop / ".strata" / "deploy-status.md").mkdir(parents=True)  # the file's place is taken: it cannot be written

    result = _status(shop, "--format", "markdown", "--summary", "--output", "json")

    assert result.exit_code == EXIT_SUCCESS, result.output
    document = json.loads(result.stdout)
    assert document["data"]["markdown"].startswith("# Deployments of s\n")
    (finding,) = [item for item in document["diagnostics"] if item.get("code") == "deploy_status_not_written"]
    assert finding["severity"] == "warning"


def test_cli_an_out_file_that_cannot_be_written_fails(shop, sink, tmp_path):  # noqa: F811
    (tmp_path / "taken").write_text("a file, not a folder", encoding="utf-8")
    out = tmp_path / "taken" / "status.md"

    result = _status(shop, "--format", "markdown", "--out", str(out))

    assert result.exit_code != EXIT_SUCCESS
    assert "deploy_status_not_written" in result.output


def test_cli_check_still_gates_with_the_page(shop, sink):  # noqa: F811
    result = _status(shop, "--ring", "qas", "--format", "markdown", "--check")

    assert result.exit_code == EXIT_VALIDATION
    assert "# Deployments of s" in result.output


def test_cli_json_carries_the_page_and_the_new_facts(shop, sink):  # noqa: F811
    _record(sink, "qas-contoso", "20261128-091240", pins=QAS_CONTOSO)
    _record(sink, "qas-contoso", "20261202-140301", pins=QAS_CONTOSO, status="failed")

    result = _status(shop, "qas-contoso", "--format", "markdown", "--output", "json")

    data = json.loads(result.stdout)["data"]
    assert data["markdown"].startswith("# Deployments of s\n")
    (row,) = data["deployments"]
    assert (row["failed_since"], row["explanation_cause"]) == (1, None)


def test_cli_ai_adds_the_paragraph(ai_shop, sink, fake):  # noqa: F811
    _record(sink, "qas-contoso", "20261128-091240", pins={**QAS_CONTOSO, "assets/contoso-api": "v1.3.0"})

    result = _status(ai_shop, "--ring", "qas", "--format", "markdown", "--ai", "claude")

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert len(fake.requests) == 1
    assert "*AI-written* (`claude`, `claude-haiku-5-5`): One qas customer is behind and failing." in result.output


def test_cli_an_unavailable_ai_still_prints_the_page(ai_shop, sink, fake):  # noqa: F811
    fake.result = ReviewUnavailableError("network", "no route")

    result = _status(ai_shop, "--format", "markdown", "--ai", "claude", "--output", "json")

    assert result.exit_code == EXIT_SUCCESS, result.output
    document = json.loads(result.stdout)
    assert document["data"]["markdown"].startswith("# Deployments of s\n")
    assert "AI-written" not in document["data"]["markdown"]
    assert "deploy_status_ai_unavailable" in [item.get("code") for item in document["diagnostics"]]


@pytest.mark.parametrize("option", [["--out", "x.md"], ["--summary"], ["--ai", "claude"]])
def test_cli_markdown_options_need_the_markdown_format(shop, sink, option):  # noqa: F811
    result = _status(shop, *option)

    assert result.exit_code == EXIT_USAGE
    assert "need --format markdown" in result.output
