#!/usr/bin/env python3
"""Hand values and a summary to the CI run executing this process (docs/design/ai-output-review.md, P2).

Azure Pipelines reads logging commands from the job's output: `##vso[task.setvariable ...;isOutput=true]` and
`##vso[task.uploadsummary]`. GitHub Actions reads files it names in `$GITHUB_OUTPUT` and `$GITHUB_STEP_SUMMARY`.
Outside either, nothing is published. The run is recognised as `ci_run.resolve_pipeline_run()` recognises it.
"""

import os
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Literal

from strata.utils.ci_run import resolve_pipeline_run

PipelineSystem = Literal["azure_devops", "github_actions"]


#: Inserted to break a pipeline command written by someone else (a model, a resource name) into plain text.
_BREAK = "​"


def neutralise(text: str) -> str:
    """`text` with every Azure Pipelines logging command (`##vso[`, `##[`) and GitHub Actions workflow command (`::`
    at a line's start) broken, so printing it can never set a variable, mask a value or end a group.

    Only text strata did not write needs it: a model's answer, a resource address, a tool's error line.
    """
    text = text.replace("##vso[", f"##vso{_BREAK}[").replace("##[", f"##{_BREAK}[")
    return "\n".join(f"{_BREAK}{line}" if line.lstrip().startswith("::") else line for line in text.split("\n"))


def _azure_value(value: str) -> str:
    """One line: an Azure Pipelines variable set by a logging command cannot hold a line break."""
    return "; ".join(line.strip() for line in value.splitlines() if line.strip())


def _github_output(name: str, value: str) -> str:
    """`name<<DELIMITER` form, which holds any value, line breaks included."""
    delimiter = f"ghadelimiter_{uuid.uuid4().hex}"
    return f"{name}<<{delimiter}\n{value}\n{delimiter}\n"


def publish_to_pipeline(
    outputs: Mapping[str, str],
    summary: Path | None,
    *,
    emit: Callable[[str], None],
    env: Mapping[str, str] | None = None,
) -> PipelineSystem | None:
    """Set `outputs` as the step's output variables and attach `summary` (a Markdown file) to the run.

    Args:
        outputs: Name to value. Azure Pipelines gets each value on one line, its lines joined by `; `.
        summary: The Markdown file to show on the run's summary page, or `None` for none.
        emit: Writes one line where Azure Pipelines reads logging commands (the job's output).
        env: The environment; `os.environ` when omitted.

    Returns:
        The CI system published to, or `None` outside CI.

    Raises:
        OSError: A GitHub Actions file cannot be written.
    """
    env = os.environ if env is None else env
    run = resolve_pipeline_run(env)
    if run is None:
        return None
    if run.system == "azure_devops":
        for name, value in outputs.items():
            emit(f"##vso[task.setvariable variable={name};isOutput=true]{_azure_value(value)}")
        if summary is not None:
            emit(f"##vso[task.uploadsummary]{summary.absolute()}")
        return run.system
    output_file = env.get("GITHUB_OUTPUT")
    if output_file and outputs:
        with open(output_file, "a", encoding="utf-8") as handle:
            handle.write("".join(_github_output(name, value) for name, value in outputs.items()))
    summary_file = env.get("GITHUB_STEP_SUMMARY")
    if summary_file and summary is not None:
        with open(summary_file, "a", encoding="utf-8") as handle:
            handle.write(summary.read_text(encoding="utf-8").rstrip("\n") + "\n")
    return run.system
