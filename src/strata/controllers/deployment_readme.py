#!/usr/bin/env python3
"""The deployment README a git audit sink keeps beside a deployment's records (docs/design/audit-trail.md,
"The deployment README"; docs/work/ai-output-review.md, P7).

`<sink path>/<prefix>/<deployment>/README.md`, rewritten with every record pushed when the sink sets `readme: true`.
A repository host shows it when the folder is opened, so it answers without strata what runs there, what the last
deploy was, what changed since the deploy before it, what its plan review asked, and how the last attempt ended.

Facts only, all read from the records beside it: nothing is in the README that the repository does not already hold.
It names the step a run failed at, never its error text. Which record decides is `deploy status`'s rule
(`deployment_records.decide()`), so the README and `strata deploy status` agree on what runs.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from pydantic import ValidationError as PydanticValidationError

from strata.controllers.deployment_records import (
    MANIFEST_FILENAME,
    RECORD_FOLDER,
    counts,
    decide,
    deployed_pins,
    failed_step,
    pin_differences,
)
from strata.controllers.plan_review import REVIEW_MARKDOWN
from strata.models.audit_manifest_model import DeploymentChangesModel, DeploymentManifestModel, ManifestReviewModel

README_FILENAME = "README.md"
#: A deploy's AI paragraph on what changed since the deploy before it, beside its manifest (P7b).
CHANGES_FILENAME = "_changes.json"
#: The history table's length; older records stay reachable through their folders.
HISTORY_ROWS = 10

_MANIFEST, _REVIEW = MANIFEST_FILENAME, REVIEW_MARKDOWN  # the links to a record and to its review
_ESCAPED = set("\\`*_[]<>|#")


@dataclass(frozen=True)
class Record:
    """One run's record: its folder's name (`yyyymmdd-hhmmss`), its manifest, and its AI paragraph on what changed
    (`_changes.json`, P7b) when it has a readable one."""

    folder: str
    manifest: DeploymentManifestModel
    changes: DeploymentChangesModel | None = None


def previous_deploy(records: Sequence[Record], deciding: DeploymentManifestModel) -> tuple[Record | None, int]:
    """The record that decided before `deciding` (one of `records`, newest first), and how many deploys or destroys
    were attempted between the two without deciding (failed, partial or restricted)."""
    index = next(i for i, record in enumerate(records) if record.manifest is deciding)
    between = 0
    for record in records[index + 1 :]:
        if record.manifest.action not in ("deploy", "destroy"):
            continue
        if counts(record.manifest):
            return record, between
        between += 1
    return None, between


def read_records(deployment_dir: Path, deployment: str) -> tuple[list[Record], int]:
    """The records in `deployment_dir`'s timestamp folders that belong to `deployment`, newest first, and how many
    could not be read. A folder whose name is not a timestamp, or a manifest of another deployment, is not one of
    them. An unreadable `_changes.json` only leaves the record without its paragraph."""
    records: list[Record] = []
    unreadable = 0
    folders = (
        sorted((p for p in deployment_dir.iterdir() if p.is_dir() and RECORD_FOLDER.match(p.name)), reverse=True)
        if deployment_dir.is_dir()
        else []
    )
    for folder in folders:
        path = folder / _MANIFEST
        if not path.is_file():
            continue
        try:
            manifest = DeploymentManifestModel.model_validate_json(path.read_text(encoding="utf-8"))
        except (OSError, PydanticValidationError, ValueError):
            unreadable += 1
            continue
        if manifest.deployment == deployment:
            records.append(Record(folder.name, manifest, _read_changes(folder / CHANGES_FILENAME)))
    return records, unreadable


def _read_changes(path: Path) -> DeploymentChangesModel | None:
    if not path.is_file():
        return None
    try:
        return DeploymentChangesModel.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, PydanticValidationError, ValueError):
        return None


def write_deployment_readme(deployment_dir: Path, deployment: str) -> Path:
    """Render `deployment`'s README from the records in `deployment_dir` and write it there; return its path.

    Raises whatever reading or writing raises: the caller turns it into a warning (`audit_readme_failed`).
    """
    records, unreadable = read_records(deployment_dir, deployment)
    path = deployment_dir / README_FILENAME
    path.write_text(render_deployment_readme(deployment, records, unreadable=unreadable), encoding="utf-8")
    return path


def render_deployment_readme(deployment: str, records: Sequence[Record], *, unreadable: int = 0) -> str:
    """The README for `deployment`, from its `records`, newest first."""
    lines = [f"# {_text(deployment)}", ""]
    lines += [
        "<!-- Written by strata with every audit record of this deployment; edits are overwritten. "
        "The records in the folders beside this file are the source. -->",
        "",
    ]
    if records:
        newest = records[0].manifest
        about = [f"Workspace `{_code(newest.workspace)}`"]
        if newest.environment:
            about.append(f"environment `{_code(newest.environment)}`")
        lines += [" · ".join(about), ""]

    deciding, latest = decide(record.manifest for record in records)
    folder_of = {id(record.manifest): record.folder for record in records}
    lines += _deployed_section(records, deciding, folder_of)
    if latest is not None and latest is not deciding:
        lines += _last_attempt_section(latest, folder_of[id(latest)])
    lines += _history_section(records, unreadable)
    return "\n".join(lines).rstrip("\n") + "\n"


def _deployed_section(
    records: Sequence[Record], deciding: DeploymentManifestModel | None, folder_of: dict[int, str]
) -> list[str]:
    lines = ["## Deployed", ""]
    if deciding is None:
        return [*lines, "Nothing: no complete, successful deploy is recorded.", ""]
    folder = folder_of[id(deciding)]
    when = _when(deciding.completed_at or deciding.started_at)
    if deciding.action == "destroy":
        return [*lines, f"**Destroyed** {when} by {_actor(deciding)}. [Record]({folder}/{_MANIFEST})", ""]

    what = ", ".join(f"`{_code(name)}`" for name in deciding.versions) if deciding.versions else "No version document"
    if deciding.versions and deciding.pinned_by == "--pin":
        what += " (given with `--pin`)"
    facts = [f"deployed {when} by {_actor(deciding)}"]
    if deciding.pipeline is not None:
        facts.append(_run(deciding))
    if deciding.commit_sha:
        dirty = " (uncommitted changes)" if deciding.commit_dirty else ""
        facts.append(f"commit `{_code(deciding.commit_sha[:12])}`{dirty}")
    if deciding.verified is not None:
        facts.append("verified" if deciding.verified else "**verification failed**")
    lines += [f"**{what}**, {', '.join(facts)}. [Record]({folder}/{_MANIFEST})", ""]

    pins = deployed_pins(deciding)
    if isinstance(pins, str):
        lines += [f"The pins are not known: {_text(pins)}.", ""]
    elif pins:
        lines += ["| Pin | Value |", "| --- | --- |"]
        lines += [f"| `{_code(key)}` | `{_code(value)}` |" for key, value in sorted(pins.items())]
        lines.append("")
    else:
        lines += ["No pins: this deploy used none.", ""]

    lines += _changes_section(records, deciding, pins)
    if deciding.review is not None:
        lines += _review_section(deciding.review, folder)
    return lines


def _changes_section(
    records: Sequence[Record], deciding: DeploymentManifestModel, pins: dict[str, str] | str
) -> list[str]:
    previous_record, _ = previous_deploy(records, deciding)
    if previous_record is None:
        return ["### Changes since the previous deploy", "", "None: this is the first recorded deploy.", ""]
    previous = previous_record.manifest
    when = _when(previous.completed_at or previous.started_at)
    heading = f"### Changes since the previous deploy ({when})"
    if previous.action == "destroy":
        return [heading, "", "The deployment was destroyed before this deploy: every pin above is new.", ""]
    before = deployed_pins(previous)
    if isinstance(before, str):
        return [heading, "", f"Not known: the previous deploy's pins are not recorded ({_text(before)}).", ""]
    if isinstance(pins, str):
        return [heading, "", "Not known: this deploy's pins are not recorded.", ""]
    differences = pin_differences(before, pins)
    if not differences:
        return [heading, "", "No pin changed.", ""]
    lines = [heading, ""]
    for difference in differences:
        if difference.mark == "+":
            lines.append(f"- `+` `{_code(difference.key)}`: `{_code(difference.pinned or '')}`")
        elif difference.mark == "-":
            lines.append(f"- `-` `{_code(difference.key)}`: was `{_code(difference.deployed or '')}`")
        else:
            lines.append(
                f"- `~` `{_code(difference.key)}`: `{_code(difference.deployed or '')}` → "
                f"`{_code(difference.pinned or '')}`"
            )
    lines.append("")
    deciding_record = next(record for record in records if record.manifest is deciding)
    narrative = deciding_record.changes
    if narrative is not None and narrative.previous == previous_record.folder:
        lines += _narrative(narrative, {difference.key for difference in differences})
    return lines


def _narrative(changes: DeploymentChangesModel, keys: set[str]) -> list[str]:
    """The AI paragraph (P7b), labelled with who wrote it; a note about a pin that did not change is not shown."""
    label = f"*AI-written* (`{_code(changes.provider)}`, `{_code(changes.model)}`)"
    lines = [f"{label}: {_text(changes.summary)}", ""]
    notes = [f"- `{_code(note.key)}`: {_text(note.note)}" for note in changes.notes if note.key in keys]
    if notes:
        lines += [*notes, ""]
    return lines


def _review_section(review: ManifestReviewModel, folder: str) -> list[str]:
    link = f"[The review]({folder}/{_REVIEW})"
    if review.withheld:
        first = f"The review was withheld: it held a value that must not be shown, so a person was asked. {link}"
    elif review.required:
        count = len(review.reasons or [])
        first = f"A person was asked to approve ({count} reason{'' if count == 1 else 's'}). {link}"
    else:
        first = f"No approval was asked for. {link}"
    lines = ["### Plan review", "", first, ""]
    if review.reasons and not review.withheld:
        lines += [f"- {_text(reason)}" for reason in review.reasons]
        lines.append("")
    notes: list[str] = []
    if review.ai is not None:
        notes.append(f"AI risk: **{review.ai.risk}** (`{_code(review.ai.provider)}`, `{_code(review.ai.model)}`).")
    elif review.ai_skipped:
        notes.append(f"No AI section: {_text(review.ai_skipped)}.")
    if review.plan_matches is True:
        notes.append("The plan applied is the plan reviewed.")
    elif review.plan_matches is False:
        notes.append("**The plan applied is not the plan reviewed.**")
    if notes:
        lines += [" ".join(notes), ""]
    return lines


def _last_attempt_section(latest: DeploymentManifestModel, folder: str) -> list[str]:
    what = f"{latest.action.capitalize()} **{_result(latest)}**, {_when(latest.started_at)} by {_actor(latest)}"
    return ["## Last attempt", "", f"{what}. [Record]({folder}/{_MANIFEST})", ""]


def _history_section(records: Sequence[Record], unreadable: int) -> list[str]:
    lines = [f"## History (last {HISTORY_ROWS})", ""]
    if not records:
        lines += ["No record could be read.", ""]
    else:
        lines += ["| When | Action | Result | By | Review | Record |", "| --- | --- | --- | --- | --- | --- |"]
        for record in records[:HISTORY_ROWS]:
            manifest = record.manifest
            lines.append(
                f"| {_when(manifest.started_at)} | {manifest.action} | {_result(manifest)} | {_actor(manifest)} | "
                f"{_review_cell(manifest.review, record.folder)} | [{record.folder}]({record.folder}/{_MANIFEST}) |"
            )
        lines.append("")
        older = len(records) - HISTORY_ROWS
        if older > 0:
            lines += [f"{older} older record{'' if older == 1 else 's'} in the folders beside this file.", ""]
    if unreadable == 1:
        lines += ["1 record could not be read and is left out.", ""]
    elif unreadable:
        lines += [f"{unreadable} records could not be read and are left out.", ""]
    return lines


def _result(manifest: DeploymentManifestModel) -> str:
    """`success`, `failed at `apply_apps``, `partial at ...`, with a restriction when the run had one."""
    result: str = manifest.status
    step = failed_step(manifest)
    if step is not None and manifest.status != "success":
        result += f" at `{_code(step)}`"
    restricted = manifest.restricted
    if restricted is not None:
        parts = [
            f"{kind} {', '.join(names)}"
            for kind, names in (("stage", restricted.stages), ("scope", restricted.scopes))
            if names
        ]
        result += f" (restricted to {_text('; '.join(parts))})"
    if manifest.dry_run:
        result += " (dry run)"
    return result


def _review_cell(review: ManifestReviewModel | None, folder: str) -> str:
    if review is None:
        return "-"
    word = "withheld" if review.withheld else "asked" if review.required else "not asked"
    return f"[{word}]({folder}/{_REVIEW})"


def _run(manifest: DeploymentManifestModel) -> str:
    """The pipeline run, linked when its URL is a plain https URL."""
    pipeline = manifest.pipeline
    assert pipeline is not None
    label = f"run {_text(pipeline.run_number or pipeline.run_id)}"
    url = pipeline.url or ""
    if url.startswith("https://") and not any(character in url for character in " ()<>\n"):
        return f"[{label}]({url})"
    return label


def _actor(manifest: DeploymentManifestModel) -> str:
    return _text(manifest.deployed_by) if manifest.deployed_by else "an unknown actor"


def _when(value: str) -> str:
    """`2026-12-02 09:12 UTC` for a timestamp with an offset, the text itself when it does not parse."""
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return _text(value)
    if moment.tzinfo is None:
        return moment.strftime("%Y-%m-%d %H:%M")
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _text(value: str) -> str:
    """`value` as literal Markdown on one line: punctuation that Markdown or a table reads is escaped."""
    flat = " ".join(value.split())
    return "".join(f"\\{character}" if character in _ESCAPED else character for character in flat)


def _code(value: str) -> str:
    """`value` for a code span on one line: a backtick or a table's `|` cannot end it."""
    return " ".join(value.split()).replace("`", "'").replace("|", "\\|")
