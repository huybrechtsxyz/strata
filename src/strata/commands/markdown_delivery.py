#!/usr/bin/env python3
"""Hand a Markdown page to whoever asked: printed, written to `--out FILE`, or shown on the pipeline run with
`--summary`. Shared by `deploy status --format markdown`, `deploy explain`, and the plan review and the failure
explanation of the deploy commands (docs/design/ai-output-review.md); strata never commits the page.
"""

from collections.abc import Callable, Mapping
from pathlib import Path

import click

from strata.utils import layout
from strata.utils.ci_output import PipelineSystem, publish_to_pipeline
from strata.utils.diagnostics import Diagnostics


def pipeline_emitter(output: str) -> Callable[[str], None]:
    """Where Azure Pipelines' logging commands go: stdout, or stderr under `--output json`, whose stdout holds one
    JSON document."""

    def emit(line: str) -> None:
        click.echo(line, err=output == "json")

    return emit


def publish(
    outputs: Mapping[str, str],
    summary: Path | None,
    *,
    output: str,
    findings: Diagnostics,
    what: str,
    code: str,
) -> PipelineSystem | None:
    """`publish_to_pipeline()`: step outputs and the job summary read from `summary`. A failure is one warning
    (`code`) naming `what`, never a failed command: the page itself was delivered."""
    try:
        return publish_to_pipeline(outputs, summary, emit=pipeline_emitter(output))
    except OSError as exc:
        findings.warning(f"The {what} could not be handed to the pipeline: {exc}", code=code)
        return None


def deliver_markdown(
    page: str,
    root: Path,
    *,
    out: Path | None,
    summary: bool,
    output: str,
    findings: Diagnostics,
    summary_filename: str,
    what: str,
    code_prefix: str,
) -> bool:
    """Print `page` (console output, no `out`), write it to `out`, and hand it to the run's summary, which reads it
    from `out` or `.strata/<summary_filename>`. `what` names the page in a finding; its codes start `code_prefix`.

    False only when `out` could not be written: the command then fails, since the file it was asked for is missing.
    The summary's own file is strata's: when it cannot be written, the summary is skipped with a warning.
    """
    target = out if out is not None else (layout.strata_dir(root) / summary_filename if summary else None)
    written = True
    if target is not None:
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(page, encoding="utf-8")
        except OSError as exc:
            message = f"The {what} could not be written to '{target}': {exc}"
            if out is not None:
                findings.error(message, code=f"{code_prefix}_not_written")
                written = False
            else:
                findings.warning(f"{message}; it is not on the run's summary.", code=f"{code_prefix}_not_written")
            target = None
    if summary and target is not None:
        publish({}, target, output=output, findings=findings, what=what, code=f"{code_prefix}_not_published")
    if out is None and output == "console":
        click.echo(page)
    return written
