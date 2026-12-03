#!/usr/bin/env python3
"""Hand a Markdown page to whoever asked: printed, written to `--out FILE`, or shown on the pipeline run with
`--summary`. Shared by `deploy status --format markdown` and `deploy explain` (docs/work/ai-output-review.md, P8 and
P5b); strata never commits the page.
"""

from pathlib import Path

import click

from strata.utils import layout
from strata.utils.ci_output import publish_to_pipeline
from strata.utils.diagnostics import Diagnostics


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
    from `out` or `.strata/<summary_filename>`. False when the page could not be written: the command then fails,
    since the file it was asked for is missing. `what` names the page in a finding; its codes start `code_prefix`."""
    target = out if out is not None else (layout.strata_dir(root) / summary_filename if summary else None)
    written = True
    if target is not None:
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(page, encoding="utf-8")
        except OSError as exc:
            findings.error(f"The {what} could not be written to '{target}': {exc}", code=f"{code_prefix}_not_written")
            target, written = None, False
    if summary and target is not None:
        # Under --output json stdout holds one JSON document, so Azure Pipelines' logging commands go to stderr.
        def emit(line: str) -> None:
            click.echo(line, err=output == "json")

        try:
            publish_to_pipeline({}, target, emit=emit)
        except OSError as exc:
            findings.warning(
                f"The {what} could not be handed to the pipeline: {exc}", code=f"{code_prefix}_not_published"
            )
    if out is None and output == "console":
        click.echo(page)
    return written
