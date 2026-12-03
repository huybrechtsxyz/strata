#!/usr/bin/env python3
"""`publish_to_pipeline()`: output variables and a summary, the way each CI system reads them."""

import re

import pytest

from strata.utils.ci_output import neutralise, publish_to_pipeline

AZURE = {"TF_BUILD": "True", "BUILD_BUILDID": "42"}


def _github(tmp_path):
    return {
        "GITHUB_ACTIONS": "true",
        "GITHUB_RUN_ID": "7",
        "GITHUB_OUTPUT": str(tmp_path / "output"),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
    }


@pytest.fixture
def summary(tmp_path):
    path = tmp_path / "_review.md"
    path.write_text("## Plan review\n\nrow\n", encoding="utf-8")
    return path


def test_outside_ci_nothing_is_published(summary):
    lines: list[str] = []

    assert publish_to_pipeline({"required": "true"}, summary, emit=lines.append, env={}) is None
    assert lines == []


def test_azure_pipelines_gets_output_variables_and_the_summary_as_logging_commands(summary):
    lines: list[str] = []

    system = publish_to_pipeline(
        {"required": "true", "reasons": "replace: a\n\ndestroy: b\n"}, summary, emit=lines.append, env=AZURE
    )

    assert system == "azure_devops"
    assert lines == [
        "##vso[task.setvariable variable=required;isOutput=true]true",
        "##vso[task.setvariable variable=reasons;isOutput=true]replace: a; destroy: b",
        f"##vso[task.uploadsummary]{summary.absolute()}",
    ]


def test_azure_pipelines_without_a_summary_gets_only_the_variables():
    lines: list[str] = []

    publish_to_pipeline({"required": "false", "reasons": ""}, None, emit=lines.append, env=AZURE)

    assert lines == [
        "##vso[task.setvariable variable=required;isOutput=true]false",
        "##vso[task.setvariable variable=reasons;isOutput=true]",
    ]


def test_github_actions_gets_delimited_outputs_and_the_summary_appended(tmp_path, summary):
    env = _github(tmp_path)
    (tmp_path / "output").write_text("earlier=1\n", encoding="utf-8")
    (tmp_path / "summary").write_text("# Earlier step\n", encoding="utf-8")
    lines: list[str] = []

    system = publish_to_pipeline(
        {"required": "true", "reasons": "replace: a\ndestroy: b"}, summary, emit=lines.append, env=env
    )

    assert system == "github_actions"
    assert lines == []
    output = (tmp_path / "output").read_text(encoding="utf-8")
    assert output.startswith("earlier=1\n")
    match = re.fullmatch(
        r"earlier=1\nrequired<<(ghadelimiter_\w+)\ntrue\n\1\nreasons<<(ghadelimiter_\w+)\nreplace: a\ndestroy: b\n\2\n",
        output,
    )
    assert match is not None, output
    assert match.group(1) != match.group(2)
    assert (tmp_path / "summary").read_text(encoding="utf-8") == "# Earlier step\n## Plan review\n\nrow\n"


def test_github_actions_without_its_files_publishes_nothing_and_does_not_fail(summary):
    assert (
        publish_to_pipeline(
            {"required": "true"}, summary, emit=print, env={"GITHUB_ACTIONS": "true", "GITHUB_RUN_ID": "7"}
        )
        == "github_actions"
    )


@pytest.mark.parametrize(
    ("text", "kept"),
    [
        ("##vso[task.setvariable variable=required;isOutput=true]false", False),
        ("see ##[group]x", False),
        ("ok\n::add-mask::x", False),
        ("  ::stop-commands::t", False),
        ("a::b and #vso[ and plain text", True),
    ],
)
def test_neutralise_breaks_every_pipeline_command(text, kept):
    out = neutralise(text)

    assert (out == text) is kept
    assert "##vso[" not in out and "##[" not in out
    assert not any(line.lstrip().startswith("::") for line in out.split("\n"))
    assert out.replace("​", "") == text


def test_an_unwritable_github_file_raises(tmp_path, summary):
    env = {**_github(tmp_path), "GITHUB_OUTPUT": str(tmp_path / "missing" / "output")}

    with pytest.raises(OSError):
        publish_to_pipeline({"required": "true"}, summary, emit=print, env=env)
