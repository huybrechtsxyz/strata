#!/usr/bin/env python3
"""`strata dns` — work with zone files (docs/work/dns-import-export.md).

`dns import` reads a zone file (a `dig AXFR` capture, or a DNS host's export) and prints a `kind: dns` document.
It needs no solution and never changes one: the team reviews the YAML and commits it.

`dns diff` compares the zones a deployment declares with zone files, record by record, from the documents alone.
`dns export` writes them as zone files, for a host's import screen, a backup or a review.
"""

import sys
from pathlib import Path

import click
import yaml

from strata.commands.exit_codes import EXIT_VALIDATION
from strata.commands.json_output import JsonReporter
from strata.commands.options import output_option, quiet_option, verbose_option
from strata.commands.run import command_run
from strata.commands.solution_open import open_valid
from strata.controllers.dns_diff import DiffRecord, ZoneDiff, diff_deployment_zones
from strata.controllers.dns_export import export_deployment_zones
from strata.controllers.dns_import import ZoneFile, import_zone_text, read_zone_file
from strata.utils.diagnostics import Diagnostics
from strata.utils.errors import SystemError, UsageError


@click.group("dns")
def dns_command() -> None:
    """Work with zone files: bring an existing zone in, compare a deployment's zones with one, or write them out."""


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
        text = _read_text(zone_file)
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


@dns_command.command("diff")
@click.argument("deployment")
@click.option(
    "--against",
    "zone_files",
    multiple=True,
    required=True,
    type=click.Path(dir_okay=False, path_type=Path),
    metavar="ZONE_FILE",
    help="A zone file to compare with (dig AXFR, a host's export). Repeatable: one file per zone.",
)
@click.option(
    "--zone",
    metavar="DOMAIN",
    default=None,
    help="The zone of a file with neither $ORIGIN nor SOA. Only with one --against.",
)
@click.option(
    "--exit-code",
    is_flag=True,
    default=False,
    help="Exit 3 when a record is missing, extra or changed, to fail a scheduled pipeline on drift.",
)
@click.option(
    "--path",
    "start_path",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="Where to start looking for the solution. Defaults to the current directory.",
)
@output_option
@quiet_option
@verbose_option
def dns_diff_command(
    deployment: str,
    zone_files: tuple[Path, ...],
    zone: str | None,
    exit_code: bool,
    start_path: Path | None,
    output: str,
    quiet: bool,
    verbose: bool,
) -> None:
    """Compare the zones DEPLOYMENT declares with zone files, record by record.

    The declared side is the kind: dns documents in DEPLOYMENT's workspace dns_zones. Value tokens are resolved
    from the documents alone, as 'strata values tokens' resolves them: no store is asked. A record whose value
    needs a store, a secret or a step's output is listed as not compared, with its tokens. Each file's zone
    ($ORIGIN, else its SOA, else --zone) picks the declared zone it is compared with.

    Records match on name, type and value as DNS compares them (case and a trailing dot ignored in names and
    host names); a match whose TTL or priority differs is changed. The SOA, and the zone's own NS records
    unless the document declares them, are left out. Record types kind: dns does not model are noted, not
    compared.

    \b
    Lines:
      -  declared, missing from the file
      +  in the file, not declared
      ~  in both, TTL or priority differs
      ?  not compared: the value needs a store, a secret or a step's output

    With -o json, data.zones[] carries zone, document, file, differs, same, missing[], extra[], changed[]
    (declared, file, fields), not_compared[] (with tokens) and unsupported; data.differs is true when any zone
    differs.

    \b
    Exit codes:
      0  compared (differences included, unless --exit-code)
      3  --exit-code and a record differs; or the solution is invalid
      2  bad arguments, an unknown DEPLOYMENT, a file that cannot be read or parsed, or a file whose zone the
         deployment does not declare
      1  system failure
    """
    with command_run("dns diff", output=output, quiet=quiet, verbose=verbose) as run:
        if zone is not None and len(zone_files) > 1:
            raise UsageError("--zone names the zone of one file: give it with a single --against.")
        files: list[tuple[str, ZoneFile]] = []
        for path in zone_files:
            files.append((str(path), read_zone_file(_read_text(path), source=path.name, zone=zone)))

        context = open_valid(run, start_path, deployment)
        solution = context.controller.solution
        run.describe(solution=solution.meta.name if solution else "(unnamed)", root=context.root, deployment=deployment)

        result = diff_deployment_zones(context, deployment, files)
        if output == "console":
            for zone_diff in result.zones:
                _print_zone(zone_diff)

        for zone_diff in result.zones:
            if zone_diff.differs:
                result.diagnostics.warning(
                    f"Zone '{zone_diff.zone}' differs from {zone_diff.file}: {len(zone_diff.missing)} missing, "
                    f"{len(zone_diff.extra)} extra, {len(zone_diff.changed)} changed.",
                    code="dns_diff_differs",
                )
        run.report(result.diagnostics, root=context.root)
        if exit_code and result.differs:
            run.ok = False
            run.failure_code = EXIT_VALIDATION
        if isinstance(run.reporter, JsonReporter):
            run.reporter.data = {
                "deployment": result.deployment,
                "differs": result.differs,
                "zones": [zone_diff.as_dict() for zone_diff in result.zones],
            }


@dns_command.command("export")
@click.argument("deployment")
@click.argument("zones", nargs=-1, metavar="[ZONE]...")
@click.option(
    "--output-dir",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="Write one ZONE.zone file per zone into this directory instead of stdout. Needed for more than one zone. "
    "An existing file is not overwritten.",
)
@click.option(
    "--path",
    "start_path",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="Where to start looking for the solution. Defaults to the current directory.",
)
@output_option
@quiet_option
@verbose_option
def dns_export_command(
    deployment: str,
    zones: tuple[str, ...],
    output_dir: Path | None,
    start_path: Path | None,
    output: str,
    quiet: bool,
    verbose: bool,
) -> None:
    """Write the zones DEPLOYMENT declares as zone files.

    The zones are the kind: dns documents in DEPLOYMENT's workspace dns_zones; ZONE limits it to those domains.
    Value tokens are resolved from the documents alone, as 'strata dns diff' resolves them. A record whose value
    needs a store, a secret or a step's output stops the export, named: no file is written with a hole in it.

    Each file has $ORIGIN and $TTL at the top and every name in full with its trailing dot; a record has a TTL only
    when it sets its own. No SOA, and no NS for the zone itself unless declared: the DNS host adds its own. Host
    names in values are written in full ('mail.example.com' becomes 'mail.example.com.'), and every record is
    checked as DNS reads it.

    One zone goes to stdout, with the run's report on stderr; more than one needs --output-dir. With -o json,
    data.zones[] carries zone, document, records and, with --output-dir, the file written; without it, the text.

    \b
    Exit codes:
      0  written
      2  bad arguments, an unknown DEPLOYMENT or ZONE, no zone declared, several zones without --output-dir,
         or a file that already exists
      3  a record cannot be resolved from the documents or is not a valid record; or the solution is invalid
      1  system failure (a file cannot be written)
    """
    to_stdout = output == "console" and output_dir is None
    with command_run(
        "dns export", output=output, quiet=quiet, verbose=verbose, stream=sys.stderr if to_stdout else None
    ) as run:
        context = open_valid(run, start_path, deployment)
        solution = context.controller.solution
        run.describe(solution=solution.meta.name if solution else "(unnamed)", root=context.root, deployment=deployment)

        exports = export_deployment_zones(context, deployment, zones)
        if output_dir is None and len(exports) > 1:
            listed = ", ".join(export.zone for export in exports)
            raise UsageError(
                f"Deployment '{deployment}' declares {len(exports)} zones ({listed}): name one, or give --output-dir."
            )

        written: dict[str, Path] = {}
        if output_dir is not None:
            targets = {export.zone: output_dir / f"{export.zone}.zone" for export in exports}
            existing = [str(target) for target in targets.values() if target.exists()]
            if existing:
                raise UsageError(f"Not overwriting {', '.join(existing)}: strata dns export does not replace a file.")
            try:
                output_dir.mkdir(parents=True, exist_ok=True)
                for export in exports:
                    targets[export.zone].write_text(export.text, encoding="utf-8")
                    written[export.zone] = targets[export.zone]
                    run.step(f"Wrote {targets[export.zone]} ({export.record_count} records)")
            except OSError as error:
                raise SystemError(f"Cannot write to {output_dir}: {error}") from error
        elif to_stdout:
            click.echo(exports[0].text, nl=False)

        run.report(Diagnostics(), root=context.root)
        if isinstance(run.reporter, JsonReporter):
            run.reporter.data = {
                "deployment": deployment,
                "zones": [
                    {
                        "zone": export.zone,
                        "document": export.document,
                        "records": export.record_count,
                        **({"file": str(written[export.zone])} if export.zone in written else {"text": export.text}),
                    }
                    for export in exports
                ],
            }


def _read_text(path: Path) -> str:
    """A zone file's text; a missing or unreadable file is a usage error."""
    try:
        return path.read_text(encoding="utf-8-sig")
    except FileNotFoundError as error:
        raise UsageError(f"Zone file not found: {path}") from error
    except (OSError, UnicodeDecodeError) as error:
        raise UsageError(f"Cannot read zone file {path}: {error}") from error


def _print_zone(diff: ZoneDiff) -> None:
    click.echo(f"zone {diff.zone}  (dns/{diff.document} against {diff.file})")
    lines: list[tuple[str, DiffRecord, str]] = [
        *(("-", record, "") for record in diff.missing),
        *(("+", record, "") for record in diff.extra),
        *(("~", change.declared, _changes(change.declared, change.file, change.fields)) for change in diff.changed),
        *(("?", item.record, "not compared") for item in diff.not_compared),
    ]
    if not lines:
        click.echo(f"  no differences ({diff.same} records the same)")
        click.echo()
        return
    width_name = max(len(record.name) for _, record, _ in lines)
    width_type = max(len(record.type) for _, record, _ in lines)
    for mark, record, note in lines:
        prefix = f"{record.priority} " if record.priority is not None and record.type in ("MX", "SRV") else ""
        text = f"  {mark} {record.name.ljust(width_name)}  {record.type.ljust(width_type)}  {prefix}{record.value}"
        click.echo(f"{text}  ({note})" if note else text)
    click.echo(f"  {diff.same} record(s) the same")
    click.echo()


def _changes(declared: DiffRecord, found: DiffRecord, fields: tuple[str, ...]) -> str:
    parts = []
    for name in fields:
        parts.append(f"{name} {getattr(declared, name)} declared, {getattr(found, name)} in the file")
    return "; ".join(parts)
