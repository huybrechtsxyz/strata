#!/usr/bin/env python3
"""`strata dns` — work with zone files (docs/work/dns-import-export.md).

`dns import` reads a zone file (a `dig AXFR` capture, or a DNS host's export) and prints a `kind: dns` document.
It needs no solution and never changes one: the team reviews the YAML and commits it.
"""

import sys
from pathlib import Path

import click
import yaml

from strata.commands.json_output import JsonReporter
from strata.commands.options import output_option, quiet_option, verbose_option
from strata.commands.run import command_run
from strata.controllers.dns_import import import_zone_text
from strata.utils.errors import SystemError, UsageError


@click.group("dns")
def dns_command() -> None:
    """Work with zone files: bring an existing zone into a kind: dns document."""


@dns_command.command("import")
@click.argument("zone_file", type=click.Path(dir_okay=False, path_type=Path))
@click.option(
    "--zone",
    "zone",
    metavar="DOMAIN",
    default=None,
    help="The zone's domain. Default: the file's $ORIGIN, else its SOA.",
)
@click.option(
    "--name", "name", default=None, help="The document's meta.name. Default: the zone, dots as dashes (example-com)."
)
@click.option(
    "--provider", default=None, help="The document's spec.provider, e.g. inwx, cloudflare, route53. Default: none."
)
@click.option(
    "--include-ns",
    is_flag=True,
    default=False,
    help="Keep the zone's own NS records. Left out by default: the DNS host owns them.",
)
@click.option(
    "--output-path",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help="Write the document to this file instead of stdout. An existing file is not overwritten.",
)
@output_option
@quiet_option
@verbose_option
def dns_import_command(
    zone_file: Path,
    zone: str | None,
    name: str | None,
    provider: str | None,
    include_ns: bool,
    output_path: Path | None,
    output: str,
    quiet: bool,
    verbose: bool,
) -> None:
    """Read ZONE_FILE and print it as a kind: dns document.

    ZONE_FILE is any zone file: 'dig AXFR example.com @ns1.example.net > example.com.zone', or a DNS host's
    export. Names become relative to the zone (@, www), the zone's TTL is the one most records use, a TXT
    record split into several strings is joined, and host names lose their trailing dot. The SOA, the zone's
    own NS records and record types kind: dns does not model (DS, TLSA, ...) are left out, each with a note.
    $INCLUDE is refused. The document is validated before it is printed.

    The document goes to stdout, with the run's report on stderr, or to --output-path. With -o json, data
    carries zone, records, document (the same mapping) and, with --output-path, the file written.

    \b
    Exit codes:
      0  imported (notes about skipped records included)
      2  bad arguments, an unreadable file, no zone found, an existing --output-path, or a file that does
         not parse (a CNAME beside another record included)
      3  the records do not make a valid kind: dns document (a record outside the zone, an invalid --name)
      1  system failure (the output file cannot be written)
    """
    to_stdout = output == "console" and output_path is None
    # The document on stdout must be the only thing there; the run's report then goes to stderr.
    with command_run(
        "dns import", output=output, quiet=quiet, verbose=verbose, stream=sys.stderr if to_stdout else None
    ) as run:
        try:
            text = zone_file.read_text(encoding="utf-8-sig")
        except FileNotFoundError as error:
            raise UsageError(f"Zone file not found: {zone_file}") from error
        except (OSError, UnicodeDecodeError) as error:
            raise UsageError(f"Cannot read zone file {zone_file}: {error}") from error
        if output_path is not None and output_path.exists():
            raise UsageError(f"{output_path} already exists; strata dns import does not overwrite a file.")

        result = import_zone_text(
            text, source=zone_file.name, zone=zone, name=name, provider=provider, include_ns=include_ns
        )
        run.describe(file=zone_file, zone=result.zone, records=result.record_count)
        rendered = yaml.safe_dump(result.document, sort_keys=False, allow_unicode=True)

        if output_path is not None:
            try:
                output_path.write_text(rendered, encoding="utf-8")
            except OSError as error:
                raise SystemError(f"Cannot write {output_path}: {error}") from error
            run.step(f"Wrote {output_path}")
        elif to_stdout:
            click.echo(rendered, nl=False)

        run.report(result.diagnostics)
        run.ok = result.diagnostics.ok
        if isinstance(run.reporter, JsonReporter):
            data: dict[str, object] = {
                "zone": result.zone,
                "records": result.record_count,
                "document": result.document,
            }
            if output_path is not None:
                data["output_path"] = str(output_path)
            run.reporter.data = data
