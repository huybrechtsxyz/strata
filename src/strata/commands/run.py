#!/usr/bin/env python3
"""The command lifecycle — everything true of *every* command.

Sets up logging, binds a correlation id, builds the reporter, renders whatever
failed, writes the footer, and exits with the right code. A command body is
left with only its own work.

**Why a context manager and not a base class.** v1 had the same idea and made
it `BaseCommand`, which grew to 955 lines: a five-phase template method that
also loaded deployments (`_load_deployment_service_with_extends`), resolved
build paths, emitted audit events and ran policy checks. Inheritance gave
every command everything, so anything vaguely shared landed there — `strata
version` inherited deployment loading. A context manager has no subclasses to
serve, so it cannot accumulate that way, and the command body stays an
ordinary function rather than an `_execute()` override.

**The rule that keeps it small:** this may only own what is true of *every*
command. Logging, run id, reporter, error-to-exit mapping, footer. Anything
true of only some commands belongs in those commands. That is the discipline
v1 had no way to enforce.

Note it deliberately does **not** open the solution: `validate` needs the
non-raising form while `build` and `deploy` need `require_valid()`, and that
distinction is the point of `strata.controllers.solution_context`.
"""

import logging
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import TextIO

import click

from strata.commands.exit_codes import EXIT_SUCCESS, EXIT_VALIDATION, exit_code_for
from strata.commands.options import make_reporter
from strata.commands.output import Reporter, format_summary
from strata.logging.config import configure_logging
from strata.logging.context import bind_run
from strata.utils.argv import command_line
from strata.utils.diagnostics import Diagnostic, Diagnostics, Severity
from strata.utils.errors import StrataError, ValidationError


class CommandRun:
    """One command execution, and the reporting around it.

    The header is emitted lazily, on the first `step`/`report`/footer. That
    lets a command call `describe()` *after* doing the work needed to know
    what to describe — `validate` cannot name the solution until it has
    loaded it — without the header ever appearing out of order.
    """

    def __init__(self, reporter: Reporter, run_id: str, output: str) -> None:
        self.reporter = reporter
        self.run_id = run_id
        self.output = output

        #: Set by the command. False makes the run fail with `failure_code`.
        self.ok = True

        #: Exit code used when `ok` is False. Validation is the common case;
        #: a command with a different failure mode overrides it.
        self.failure_code = EXIT_VALIDATION

        self._facts: dict[str, str] = {}
        self._summary = ""
        self._reported = Diagnostics()
        self._root: Path | None = None
        self._document_count: int | None = None
        self._header_written = False
        self._carried = Diagnostics()
        self._carried_root: Path | None = None
        self._carried_all: list[Diagnostic] = []

    # -- description ------------------------------------------------------

    def describe(self, **facts: object) -> None:
        """Add facts to the header — solution, root, anything command-specific.

        `invocation` and `started` are added automatically, since they are
        identical for every command.
        """
        self._facts.update({key: str(value) for key, value in facts.items()})

    def _ensure_header(self) -> None:
        """Emit the header once, on first use."""
        if self._header_written:
            return
        self._header_written = True
        facts: dict[str, str] = {**self._facts, "invocation": command_line()}
        if self.output == "json":
            # Correlates the result with the log stream. Kept out of the
            # console header, where it is noise on a run that passed.
            facts["run_id"] = self.run_id
        self.reporter.header(facts)

    # -- progress and findings --------------------------------------------

    def step(self, message: str) -> None:
        """Report progress while the command runs."""
        self._ensure_header()
        self.reporter.step(message)

    def carry(self, diagnostics: Diagnostics, *, root: Path | None = None) -> None:
        """Findings found before the command's own work, to report ahead of its findings.

        A scoped run's notices (`ScopeOutcome.notices()`): a build that passed must still say what its validation
        left out. Reported with the command's first `report()`, on their own when it reports nothing, and beside
        the error when it fails. They never explain a failure (`_explain_unexplained_failure()`): they are about
        other documents. `root` makes their paths relative when the command reports without a root of its own.
        """
        self._carried.extend(diagnostics)
        self._carried_all.extend(diagnostics.items)
        if root is not None:
            self._carried_root = root

    def report(
        self,
        diagnostics: Diagnostics,
        *,
        root: Path | None = None,
        document_count: int | None = None,
    ) -> None:
        """Report findings. Does not decide the outcome — the command does."""
        self._ensure_header()
        if self._carried.items:
            diagnostics = Diagnostics(items=[*self._carried.items, *diagnostics.items])
            self._carried = Diagnostics()
            root = root or self._carried_root
        self._reported = diagnostics
        self._root = root
        self._document_count = document_count
        self._summary = self.reporter.diagnostics(diagnostics, root=root, document_count=document_count)

    # -- completion -------------------------------------------------------

    def _finish(self) -> int:
        """Write the footer and return the exit code."""
        self._ensure_header()
        if self._carried.items:
            self.report(Diagnostics(), root=self._root, document_count=self._document_count)
        if not self.ok:
            self._explain_unexplained_failure()
        self.reporter.footer(self.ok, self._summary)
        return EXIT_SUCCESS if self.ok else self.failure_code

    def _explain_unexplained_failure(self) -> None:
        """A failed run must say why, or the footer reads "FAILED - no problems found".

        An error explains a failure, and so does a warning (`validate --strict` fails on
        warnings). With neither, a command set `ok` to False without recording a finding:
        add one, so the console and the JSON envelope both say the run failed for no stated
        reason. That is a strata bug, and the finding says so.
        """
        reported = self._reported
        own = Diagnostics(
            items=[item for item in reported.items if not any(item is carried for carried in self._carried_all)]
        )
        if own.of(Severity.ERROR) or own.of(Severity.WARNING):
            return
        finding = Diagnostics()
        finding.error(
            "The run failed but recorded no finding saying why. This is a strata bug; please report it.",
            code="unexplained_failure",
        )
        merged = Diagnostics(items=[*reported.items, *finding.items])
        if self.output == "json":
            # JSON holds one document: replace what it has with everything.
            self.reporter.diagnostics(merged, root=self._root, document_count=self._document_count)
        else:
            # The console already printed the earlier findings; print only the new one.
            self.reporter.diagnostics(finding, root=self._root)
            self._summary = format_summary(merged, self._document_count)

    def _fail(self, error: StrataError) -> int:
        """Render a failure that stopped the command, and return its code.

        JSON must still produce its one document, because pipelines parse
        stdout *after* a non-zero exit. Console prints the message alone,
        without a report around it — "you are in the wrong directory" does not
        need a header and a summary.

        A `ValidationError` that carries findings is the exception: "Validation
        failed" alone sends the user to `strata validate` to learn why, and a
        build scoped to one deployment must show which of its documents failed.
        Its findings are reported as `validate` reports them, then the footer.

        Carried notices (`carry()`) are reported too, whatever the error: a deploy that fails after a scoped
        validation must still say what that validation left out.
        """
        if isinstance(error, ValidationError) and error.diagnostics.items:
            self.ok = False
            self.report(error.diagnostics, root=error.root or self._root)
            self.reporter.footer(False, self._summary)
            return exit_code_for(error)
        carried = self._carried
        root = self._root or self._carried_root
        self._carried = Diagnostics()
        if self.output == "json":
            diagnostics = Diagnostics(items=list(carried.items))
            diagnostics.error(str(error), code=type(error).__name__)
            self._ensure_header()
            self.reporter.diagnostics(diagnostics, root=root)
            self.reporter.footer(False, "")
        else:
            if carried.items:
                self._ensure_header()
                self.reporter.diagnostics(carried, root=root)
            click.echo(click.style(f"error: {error}", fg="red"), err=True)
        return exit_code_for(error)


@contextmanager
def command_run(
    name: str,
    *,
    output: str,
    quiet: bool = False,
    verbose: bool = False,
    compact: bool = False,
    context: Mapping[str, str] | None = None,
    stream: TextIO | None = None,
) -> Iterator[CommandRun]:
    """Run `name`, reporting and exiting consistently.

    Always raises `click.exceptions.Exit` — success included — so a command
    body never has to remember to set an exit code.

    Args:
        name: Command name, for the header and the JSON envelope.
        output: Rendering format, from `--output`.
        quiet: Suppress decoration but never findings.
        verbose: Raise the log level from WARNING to INFO.
        compact: Force single-line JSON for the final envelope — needed
            when other newline-delimited JSON is already being written to
            stdout ahead of it (`--follow ndjson`). No effect under
            `console` or plain `json`.
        context: Facts for the header known before the command runs.
        stream: Where the report goes; stdout when omitted. A command whose stdout must carry only its result
            (`deploy output --format raw`) passes `sys.stderr`.

    Yields:
        The run, for describing, stepping and reporting.

    Raises:
        click.exceptions.Exit: Always.
    """
    # Logs go to stderr by default, so stdout stays parseable in JSON mode.
    configure_logging(level=logging.INFO if verbose else logging.WARNING)

    run_id = uuid.uuid4().hex
    bind_run(run_id)

    run = CommandRun(make_reporter(name, output, quiet=quiet, compact=compact, stream=stream), run_id, output)
    if context:
        run.describe(**context)

    try:
        yield run
    except StrataError as error:
        raise click.exceptions.Exit(run._fail(error)) from error

    raise click.exceptions.Exit(run._finish())
