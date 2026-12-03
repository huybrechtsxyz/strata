#!/usr/bin/env python3
"""The AI paragraph of the deployment README: what changed since the previous deploy (docs/work/ai-output-review.md,
P7b; docs/design/audit-trail.md, "The deployment README").

The README's facts are strata's (P7). With `review.readme: true` on the workspace, a deploy that changes a pin adds
one labelled paragraph, written by the workspace's `review` integration the way the plan review's AI section is (P4):
one call, strata's versioned frame plus the team's instructions, an answer held to `CHANGES_SCHEMA` and checked again
here. What the model reads comes from the deployment's audit records only, never from a plan or a value store:

- the pins that changed between the previous deploy and this one: key, value before and after, version document;
- when the two deploys completed and the version documents each used;
- how many deploys or destroys failed or were restricted between the two;
- this deploy's plan review: whether a person was asked, strata's reasons, the AI's risk (nothing when withheld).

Pin values are sent (D4, extended for P7b): they are what the manifest and the README already show. Every text is
masked against the secret values the run knows, and the canary searches what is sent before anything leaves.

When: only at the push to a git sink with `readme: true`, in the checkout that holds the previous records, and only
when this run is the record that now decides what runs and a pin changed. The answer is kept beside the manifest as
`_changes.json`; every later rewrite of the README reads it from there, so no run calls a model for another run's
change. Quiet when unavailable: one warning (`audit_readme_ai_skipped`), and the README is written without it.
"""

import hashlib
import json
import time
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from strata.controllers.deployment_readme import CHANGES_FILENAME, Record, previous_deploy, read_records
from strata.controllers.deployment_records import decide, deployed_pins, pin_differences
from strata.controllers.review_engine import ReviewSkippedError, one_paragraph, prepare_call
from strata.controllers.review_redaction import RedactionError, check_text
from strata.controllers.solution_context import SolutionContext
from strata.integrations.errors import ReviewUnavailableError
from strata.integrations.review_types import ReviewAnswer, ReviewRequest
from strata.logging.config import get_logger
from strata.models.audit_manifest_model import (
    DeploymentChangesModel,
    DeploymentChangesNoteModel,
    DeploymentManifestModel,
)
from strata.models.review_model import ReviewModel
from strata.utils.ci_output import neutralise
from strata.utils.diagnostics import Diagnostics
from strata.utils.secret_values import SecretValues

log = get_logger(__name__)

#: strata's prompt frame for the paragraph. Raise `PROMPT_VERSION` with every change to its meaning.
FRAME = Path(__file__).resolve().parent.parent / "templates" / "review" / "changes_system.md"
PROMPT_VERSION = "deployment-changes/1"
SUMMARY_LIMIT = 800
NOTE_LIMIT = 300

#: What the model must answer; strict for both providers' structured outputs, lengths applied here.
CHANGES_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["summary", "notes"],
    "properties": {
        "summary": {"type": "string"},
        "notes": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["key", "note"],
                "properties": {"key": {"type": "string"}, "note": {"type": "string"}},
            },
        },
    },
}

_CHANGE_WORD = {"+": "added", "-": "removed", "~": "changed"}


def changes_input(records: Sequence[Record], folder: str) -> tuple[dict[str, Any], Record] | None:
    """What the model reads about the run recorded in `folder`, and the previous deploy it is compared with; `None`
    when there is nothing to narrate: the run is not the deploy that now decides what runs, it is the first deploy
    or the first after a destroy, either side's pins are not recorded, or no pin changed.

    The input is not yet masked: `narrate_changes()` masks it before it is checked and sent.
    """
    record = next((record for record in records if record.folder == folder), None)
    if record is None or record.manifest.action != "deploy":
        return None
    deciding, _ = decide(item.manifest for item in records)
    if deciding is not record.manifest:
        return None
    previous, between = previous_deploy(records, deciding)
    if previous is None or previous.manifest.action != "deploy":
        return None
    before, after = deployed_pins(previous.manifest), deployed_pins(deciding)
    if isinstance(before, str) or isinstance(after, str):
        return None
    differences = pin_differences(before, after)
    if not differences:
        return None
    changes = [
        {
            "key": difference.key,
            "change": _CHANGE_WORD[difference.mark],
            "before": difference.deployed,
            "after": difference.pinned,
            "document": _document(deciding if difference.pinned is not None else previous.manifest, difference.key),
        }
        for difference in differences
    ]
    payload: dict[str, Any] = {
        "deployment": deciding.deployment,
        "this_deploy": _deploy(deciding),
        "previous_deploy": _deploy(previous.manifest),
        "changes": changes,
        "attempts_between": between,
        "plan_review": _review(deciding),
    }
    return payload, previous


def _document(manifest: DeploymentManifestModel, key: str) -> str | None:
    pin = (manifest.pins or {}).get(key)
    return None if pin is None else pin.document


def _deploy(manifest: DeploymentManifestModel) -> dict[str, Any]:
    return {"completed_at": manifest.completed_at or manifest.started_at, "versions": list(manifest.versions or [])}


def _review(manifest: DeploymentManifestModel) -> dict[str, Any] | None:
    review = manifest.review
    if review is None:
        return None
    if review.withheld:
        return {"person_asked": True, "withheld": True}
    return {
        "person_asked": review.required,
        "reasons": list(review.reasons or []),
        "ai_risk": None if review.ai is None else review.ai.risk,
    }


def _texts(payload: dict[str, Any]) -> Iterator[str]:
    """Every text in the payload that came from configuration or a record. strata's own words (its keys, `added`,
    `changed`, `removed`) are not searched: a secret equal to one must not stop every paragraph."""
    yield payload["deployment"]
    for deploy in (payload["this_deploy"], payload["previous_deploy"]):
        yield deploy["completed_at"]
        yield from deploy["versions"]
    for change in payload["changes"]:
        yield from (value for value in (change["key"], change["before"], change["after"], change["document"]) if value)
    review = payload["plan_review"]
    if review is not None:
        yield from review.get("reasons", [])


def masked_content(payload: dict[str, Any], secrets: SecretValues) -> str:
    """The payload with every secret value masked and every pipeline command broken in the texts that came from
    configuration or a record (`_texts()`), checked by the canary, as sent. strata's own words are left as they are.

    Raises:
        RedactionError: A secret value is still there after masking (JSON-escaped or base64-encoded).
    """

    def clean(value: str | None) -> str | None:
        return None if value is None else neutralise(secrets.redact(value))

    def deploy(value: dict[str, Any]) -> dict[str, Any]:
        return {"completed_at": clean(value["completed_at"]), "versions": [clean(v) for v in value["versions"]]}

    review = payload["plan_review"]
    masked: dict[str, Any] = {
        **payload,
        "deployment": clean(payload["deployment"]),
        "this_deploy": deploy(payload["this_deploy"]),
        "previous_deploy": deploy(payload["previous_deploy"]),
        "changes": [
            {**change, **{field: clean(change[field]) for field in ("key", "before", "after", "document")}}
            for change in payload["changes"]
        ],
        "plan_review": review
        if review is None or "reasons" not in review
        else {**review, "reasons": [clean(reason) for reason in review["reasons"]]},
    }
    check_text("\n".join(_texts(masked)), secrets, what="changes input")
    return json.dumps(masked, ensure_ascii=False, sort_keys=True)


def read_changes_answer(
    answer: ReviewAnswer,
    keys: set[str],
    *,
    integration: str,
    provider: str,
    digest: str | None,
    content: str,
    previous: str,
) -> DeploymentChangesModel:
    """Check the answer against `CHANGES_SCHEMA` and keep only notes about pins that changed.

    Raises:
        ReviewUnavailableError: `invalid_answer`, naming where it fails, never what it says.
    """
    errors = sorted(Draft202012Validator(CHANGES_SCHEMA).iter_errors(dict(answer.data)), key=lambda e: list(e.path))
    if errors:
        where = "/".join(str(part) for part in errors[0].absolute_path) or "the answer"
        raise ReviewUnavailableError("invalid_answer", f"the answer does not match the schema at {where}")
    notes: list[DeploymentChangesNoteModel] = []
    dropped = 0
    for item in answer.data["notes"]:
        if item["key"] not in keys or any(note.key == item["key"] for note in notes):
            dropped += 1
            continue
        notes.append(DeploymentChangesNoteModel(key=item["key"], note=one_paragraph(item["note"], NOTE_LIMIT)))
    return DeploymentChangesModel(
        integration=integration,
        provider=provider,
        model=answer.model,
        prompt_version=PROMPT_VERSION,
        instructions_sha256=digest,
        input_sha256=hashlib.sha256(content.encode("utf-8")).hexdigest(),
        previous=previous,
        summary=one_paragraph(answer.data["summary"], SUMMARY_LIMIT),
        notes=notes,
        input_tokens=answer.input_tokens,
        output_tokens=answer.output_tokens,
        dropped=dropped,
    )


def narrate_changes(
    context: SolutionContext,
    deployment: str,
    settings: ReviewModel,
    payload: dict[str, Any],
    previous: str,
    secrets: SecretValues,
    *,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[DeploymentChangesModel | None, Diagnostics]:
    """The paragraph for `payload` (`changes_input()`), or `None` with one warning when it cannot be written.

    Never raises: the deploy succeeded and its record must still be pushed. Every call or skip writes one
    `deployment_changes_ai` log event.
    """
    diagnostics = Diagnostics()
    name = settings.integration or ""
    provider = "unknown"
    started = clock()

    def _heard(value: str) -> None:
        nonlocal provider
        provider = value

    try:
        call = prepare_call(context, deployment, settings, secrets, frame_path=FRAME, on_provider=_heard)
        content = masked_content(payload, secrets)
        answer = call.integration.complete(ReviewRequest(system=call.system, content=content, schema=CHANGES_SCHEMA))
        keys = {change["key"] for change in payload["changes"]}
        section = read_changes_answer(
            answer,
            keys,
            integration=name,
            provider=provider,
            digest=call.instructions_sha256,
            content=content,
            previous=previous,
        )
    except (ReviewSkippedError, ReviewUnavailableError) as exc:
        return None, _unavailable(diagnostics, name, provider, exc.reason, str(exc), clock() - started)
    except RedactionError as exc:
        return None, _unavailable(diagnostics, name, provider, "redaction", str(exc), clock() - started)
    except Exception as exc:  # advisory: nothing here may stop the record from being pushed
        log.exception("deployment_changes_ai_error", integration=name, provider=provider)
        message = f"an unexpected {type(exc).__name__}; the log has the details"
        return None, _unavailable(diagnostics, name, provider, "error", message, clock() - started)
    log.info(
        "deployment_changes_ai",
        integration=name,
        provider=provider,
        model=section.model,
        prompt_version=PROMPT_VERSION,
        instructions_sha256=section.instructions_sha256,
        input_tokens=section.input_tokens,
        output_tokens=section.output_tokens,
        duration_seconds=round(clock() - started, 3),
        dropped=section.dropped,
    )
    return section, diagnostics


def _unavailable(
    diagnostics: Diagnostics, integration: str, provider: str, reason: str, message: str, duration: float
) -> Diagnostics:
    log.info(
        "deployment_changes_ai",
        integration=integration,
        provider=provider,
        prompt_version=PROMPT_VERSION,
        duration_seconds=round(duration, 3),
        skipped_reason=reason,
    )
    diagnostics.warning(
        f"No AI paragraph in the deployment README ({reason}): {message}. The README is written without it.",
        code="audit_readme_ai_skipped",
    )
    return diagnostics


def changes_narrator(
    context: SolutionContext,
    deployment: str,
    settings: ReviewModel,
    secrets: SecretValues,
    diagnostics: Diagnostics,
) -> Callable[[Path], Path | None]:
    """What `audit_push` calls with a record's folder in a synced checkout, before it rewrites the README: writes
    `_changes.json` there when `changes_input()` finds something to narrate, and returns its path to commit.

    One call per run at most: a second git sink with the same history reuses the answer. Findings join
    `diagnostics`.
    """
    answered: dict[str, DeploymentChangesModel | None] = {}

    def narrate(record_dir: Path) -> Path | None:
        records, _ = read_records(record_dir.parent, deployment)
        built = changes_input(records, record_dir.name)
        if built is None:
            return None
        payload, previous = built
        key = hashlib.sha256(json.dumps([payload, previous.folder], sort_keys=True).encode("utf-8")).hexdigest()
        if key not in answered:
            section, found = narrate_changes(context, deployment, settings, payload, previous.folder, secrets)
            diagnostics.extend(found)
            answered[key] = section
        section = answered[key]
        if section is None:
            return None
        path = record_dir / CHANGES_FILENAME
        path.write_text(section.model_dump_json(indent=2, exclude_none=True) + "\n", encoding="utf-8")
        return path

    return narrate
