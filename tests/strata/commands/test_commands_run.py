#!/usr/bin/env python3
"""Tests for the command lifecycle."""

import io
import json

import click
import pytest

from strata.commands.exit_codes import EXIT_FAILURE, EXIT_SUCCESS, EXIT_USAGE, EXIT_VALIDATION
from strata.commands.run import command_run
from strata.utils.diagnostics import Diagnostics
from strata.utils.errors import StrataError, UsageError, ValidationError


def _capture(output="console", **kwargs):
    """Run a lifecycle, returning (exit_code, text) without exiting the test."""
    stream = io.StringIO()
    kwargs.setdefault("quiet", False)

    def run_it(body):
        try:
            with command_run("demo", output=output, **kwargs) as run:
                run.reporter.stream = stream  # type: ignore[attr-defined]
                body(run)
        except click.exceptions.Exit as exit_signal:
            return exit_signal.exit_code, stream.getvalue()
        raise AssertionError("command_run must always raise Exit")

    return run_it


# ---------------------------------------------------------------------------
# Always exits
# ---------------------------------------------------------------------------


def test_success_exits_zero():
    """A command body never has to remember to set an exit code."""
    code, _ = _capture()(lambda run: None)
    assert code == EXIT_SUCCESS


def test_not_ok_exits_with_the_failure_code():
    """The command states the outcome; the lifecycle renders it."""
    code, _ = _capture()(lambda run: setattr(run, "ok", False))
    assert code == EXIT_VALIDATION


def test_failure_code_is_overridable():
    """A command whose failure is not a validation failure can say so."""

    def body(run):
        run.ok = False
        run.failure_code = EXIT_FAILURE

    code, _ = _capture()(body)
    assert code == EXIT_FAILURE


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (UsageError("wrong place"), EXIT_USAGE),
        (ValidationError(Diagnostics()), EXIT_VALIDATION),
        (StrataError("boom"), EXIT_FAILURE),
    ],
)
def test_raised_failures_map_to_their_code(error, expected):
    """Classification comes from the error type, in one place."""

    def body(run):
        raise error

    code, _ = _capture()(body)
    assert code == expected


def test_unexpected_exceptions_are_not_swallowed():
    """A real bug must surface as a traceback, not a tidy exit code."""

    def body(run):
        raise RuntimeError("genuine bug")

    with pytest.raises(RuntimeError, match="genuine bug"):
        _capture()(body)


def _invalid(tmp_path=None):
    found = Diagnostics()
    source = str(tmp_path / "spoke" / "deployment.yaml") if tmp_path else "deployment.yaml"
    found.error("unknown environment 'premium'", source=source, code="unknown_reference")
    return ValidationError(found, root=tmp_path)


def test_a_validation_failure_reports_its_findings_on_the_console(tmp_path):
    """`build run` or `deploy` refused by validation says why, as `validate` would."""

    def body(run):
        raise _invalid(tmp_path)

    code, text = _capture()(body)
    assert code == EXIT_VALIDATION
    assert "unknown environment 'premium'" in text and "[unknown_reference]" in text
    assert "spoke/deployment.yaml" in text and str(tmp_path) not in text  # relative to the solution root
    assert "FAILED" in text


def test_a_validation_failure_reports_its_findings_in_json():
    def body(run):
        raise _invalid()

    code, text = _capture(output="json")(body)
    payload = json.loads(text)
    assert code == EXIT_VALIDATION
    assert payload["ok"] is False
    assert [item["code"] for item in payload["diagnostics"]] == ["unknown_reference"]


def test_a_validation_failure_without_findings_keeps_its_message():
    def body(run):
        raise ValidationError(Diagnostics(), "nothing specific")

    code, text = _capture(output="json")(body)
    assert code == EXIT_VALIDATION
    assert json.loads(text)["diagnostics"][0]["message"] == "nothing specific"


# ---------------------------------------------------------------------------
# Header
# ---------------------------------------------------------------------------


def test_invocation_and_timestamp_are_automatic():
    """Identical for every command, so no command should have to add them."""
    _, text = _capture()(lambda run: run.step("working"))
    assert "invocation" in text
    assert "started" in text


def test_describe_can_be_called_after_doing_the_work():
    """validate cannot name the solution until it has loaded it."""

    def body(run):
        run.describe(solution="example")
        run.step("discovered 14 documents")

    _, text = _capture()(body)
    assert text.index("example") < text.index("discovered 14 documents")


def test_header_is_written_once():
    """Lazy emission must not repeat on every step."""

    def body(run):
        run.describe(solution="example")
        run.step("one")
        run.step("two")

    _, text = _capture()(body)
    assert text.count("solution") == 1


def test_header_appears_even_without_describe():
    """A command that describes nothing still reports what ran."""
    _, text = _capture()(lambda run: None)
    assert "demo" in text


# ---------------------------------------------------------------------------
# Run correlation
# ---------------------------------------------------------------------------


def test_run_id_is_in_the_json_envelope():
    """The correlation key a support request needs."""
    _, text = _capture(output="json")(lambda run: None)
    assert len(json.loads(text)["context"]["run_id"]) == 32


def test_run_id_is_not_in_the_console_header():
    """Noise for a human reading a run that passed; logs carry it."""
    _, text = _capture()(lambda run: run.describe(solution="example"))
    assert "run_id" not in text


def test_each_run_gets_a_distinct_id():
    """Two runs must be distinguishable in a shared log stream."""
    _, first = _capture(output="json")(lambda run: None)
    _, second = _capture(output="json")(lambda run: None)
    assert json.loads(first)["context"]["run_id"] != json.loads(second)["context"]["run_id"]


# ---------------------------------------------------------------------------
# Failure rendering
# ---------------------------------------------------------------------------


def test_json_failure_is_still_one_parseable_document():
    """Pipelines parse stdout after a non-zero exit."""

    def body(run):
        raise UsageError("not inside a solution")

    code, text = _capture(output="json")(body)
    payload = json.loads(text)
    assert code == EXIT_USAGE
    assert payload["ok"] is False
    assert payload["diagnostics"][0]["code"] == "UsageError"


def test_console_failure_has_no_report_around_it(capsys):
    """'You are in the wrong directory' needs no header and summary."""

    def body(run):
        raise UsageError("not inside a solution")

    code, text = _capture()(body)
    assert code == EXIT_USAGE
    assert "PASSED" not in text and "FAILED" not in text
    assert "not inside a solution" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------


def test_findings_are_reported_with_a_summary():
    """report() hands the summary to the footer without the command relaying it."""

    def body(run):
        diagnostics = Diagnostics()
        diagnostics.error("broken", source="a.yaml")
        run.report(diagnostics, document_count=2)
        run.ok = False

    code, text = _capture()(body)
    assert code == EXIT_VALIDATION
    assert "broken" in text
    assert "2 documents checked" in text
    assert "FAILED" in text


def test_quiet_suppresses_chrome_on_success():
    """Nothing to say when there is nothing wrong."""
    _, text = _capture(quiet=True)(lambda run: run.step("working"))
    assert text.strip() == ""


# ---------------------------------------------------------------------------
# A failed run always says why
# ---------------------------------------------------------------------------


def _fail_with(*findings):
    """A body that reports `findings` (possibly none) and then fails."""

    def body(run):
        if findings:
            diagnostics = Diagnostics()
            for severity, message, code in findings:
                getattr(diagnostics, severity)(message, code=code)
            run.report(diagnostics)
        run.ok = False

    return body


def test_a_failure_with_no_finding_gets_one_and_the_footer_says_so():
    code, text = _capture()(_fail_with())
    assert code == EXIT_VALIDATION
    assert "unexplained_failure" in text
    assert "1 error" in text
    assert "no problems found" not in text


def test_a_failure_after_an_empty_report_gets_one_too():
    def body(run):
        run.report(Diagnostics())
        run.ok = False

    _, text = _capture()(body)
    assert "unexplained_failure" in text
    assert "no problems found" not in text


def test_the_json_envelope_of_an_unexplained_failure_carries_the_finding():
    code, text = _capture(output="json")(_fail_with())
    envelope = json.loads(text)
    assert code == EXIT_VALIDATION
    assert envelope["ok"] is False
    assert [d["code"] for d in envelope["diagnostics"]] == ["unexplained_failure"]
    assert envelope["summary"]["errors"] == 1


def test_earlier_findings_are_kept_and_counted_beside_the_added_one():
    body = _fail_with(("info", "could be pinned", "pin_candidate"))

    _, text = _capture()(body)
    assert text.count("could be pinned") == 1  # not printed a second time
    assert "unexplained_failure" in text
    assert "1 error, 1 info" in text

    _, json_text = _capture(output="json")(body)
    codes = [d["code"] for d in json.loads(json_text)["diagnostics"]]
    assert codes == ["pin_candidate", "unexplained_failure"]


def test_a_failure_that_has_an_error_is_left_alone():
    _, text = _capture()(_fail_with(("error", "the real reason", "real")))
    assert "the real reason" in text
    assert "unexplained_failure" not in text


def test_a_failure_explained_by_a_warning_is_left_alone():
    """`validate --strict` fails on warnings, and the warning says why."""
    _, text = _capture()(_fail_with(("warning", "stale pin", "stale_pin")))
    assert "unexplained_failure" not in text


def test_a_passing_run_is_never_given_a_finding():
    def body(run):
        diagnostics = Diagnostics()
        diagnostics.info("fyi", code="note")
        run.report(diagnostics)

    code, text = _capture()(body)
    assert code == EXIT_SUCCESS
    assert "unexplained_failure" not in text


# ---------------------------------------------------------------------------
# Carried findings (a scoped run's notices, docs/design/scoped-validation.md)
# ---------------------------------------------------------------------------


def _carried(run):
    notice = Diagnostics()
    notice.info("left out", code="outside_scope")
    run.carry(notice)


def test_carried_findings_come_first_in_the_report():
    def body(run):
        _carried(run)
        own = Diagnostics()
        own.warning("own finding", code="own")
        run.report(own)

    code, text = _capture(output="json")(body)
    assert code == EXIT_SUCCESS
    assert [item["code"] for item in json.loads(text)["diagnostics"]] == ["outside_scope", "own"]


def test_carried_findings_are_reported_when_the_command_reports_nothing():
    code, text = _capture(output="json")(_carried)
    assert code == EXIT_SUCCESS
    assert [item["code"] for item in json.loads(text)["diagnostics"]] == ["outside_scope"]


def test_carried_findings_are_reported_once():
    def body(run):
        _carried(run)
        run.report(Diagnostics())

    _, text = _capture()(body)
    assert text.count("left out") == 1


def _carried_then(error):
    def body(run):
        _carried(run)
        raise error

    return body


def test_carried_findings_are_kept_in_json_when_the_command_fails_for_another_reason():
    code, text = _capture(output="json")(_carried_then(StrataError("remote unreachable")))
    assert code == EXIT_FAILURE
    assert [item["code"] for item in json.loads(text)["diagnostics"]] == ["outside_scope", "StrataError"]


def test_carried_findings_are_printed_on_the_console_when_the_command_fails_for_another_reason(capsys):
    code, text = _capture()(_carried_then(StrataError("remote unreachable")))
    assert code == EXIT_FAILURE
    assert "left out" in text
    assert "remote unreachable" in capsys.readouterr().err


def test_a_carried_warning_does_not_explain_a_failure(tmp_path):
    """A warning about another document says nothing about why this run failed."""

    def body(run):
        notice = Diagnostics()
        notice.warning("sibling did not parse", source=str(tmp_path / "b.yaml"), code="unparseable")
        run.carry(notice, root=tmp_path)
        run.ok = False

    _, text = _capture()(body)
    assert "sibling did not parse" in text
    assert "unexplained_failure" in text


def test_carried_findings_are_relative_to_the_root_they_were_carried_with(tmp_path):
    def body(run):
        notice = Diagnostics()
        notice.warning("sibling did not parse", source=str(tmp_path / "spoke" / "b.yaml"), code="unparseable")
        run.carry(notice, root=tmp_path)

    _, text = _capture()(body)
    assert "spoke/b.yaml" in text and str(tmp_path) not in text
