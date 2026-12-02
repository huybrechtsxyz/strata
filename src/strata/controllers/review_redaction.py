#!/usr/bin/env python3
"""Redaction of the plan review (docs/work/ai-output-review.md, P3).

P2's review keeps names only, never a value, but some names come from data: a `for_each` key in an address, a map key
in a replace path. One built from a secret would reach the pipeline's summary, and later the model. So:

1. `redact_review()` masks every secret value the run knows (`SecretValues`) in every text of the review;
2. `review_payload()` is the allow-list of what a model may receive, built from the redacted review;
3. `check_payload()` is the canary: the serialised text, searched for every secret value as written, JSON-escaped and
   base64-encoded. One found is an error, and nothing is published or sent.
"""

import json
from dataclasses import dataclass, replace
from typing import Any

from strata.controllers.plan_review import (
    COUNTED,
    OTHER,
    AiNote,
    AiSection,
    PlanReview,
    ResourceChange,
    StepReview,
    pipeline_outputs,
    render_markdown,
)
from strata.utils.secret_values import SecretValues


class RedactionError(ValueError):
    """Text about to leave the run still holds a secret value. The message says how many, never which."""


def _redact_change(change: ResourceChange, secrets: SecretValues) -> ResourceChange:
    return replace(
        change,
        address=secrets.redact(change.address),
        type=secrets.redact(change.type),
        replace_paths=tuple(secrets.redact(path) for path in change.replace_paths),
        changed=tuple(secrets.redact(name) for name in change.changed),
        previous_address=secrets.redact(change.previous_address) if change.previous_address is not None else None,
    )


def _redact_step(step: StepReview, secrets: SecretValues) -> StepReview:
    return replace(
        step,
        step=secrets.redact(step.step),
        changes=tuple(_redact_change(change, secrets) for change in step.changes),
        problem=secrets.redact(step.problem) if step.problem is not None else None,
    )


def _redact_ai(ai: AiSection | None, secrets: SecretValues) -> AiSection | None:
    if ai is None:
        return None
    return replace(
        ai,
        summary=secrets.redact(ai.summary),
        notes=tuple(
            AiNote(secrets.redact(n.step), secrets.redact(n.address), secrets.redact(n.note)) for n in ai.notes
        ),
    )


def redact_review(review: PlanReview, secrets: SecretValues) -> PlanReview:
    """`review` with every secret value masked (`***`) in every text it holds, the AI's included. Counts and actions
    are kept."""
    if not len(secrets):
        return review
    return replace(
        review,
        deployment=secrets.redact(review.deployment),
        steps=tuple(_redact_step(step, secrets) for step in review.steps),
        reasons=tuple(secrets.redact(reason) for reason in review.reasons),
        ai=_redact_ai(review.ai, secrets),
        ai_skipped=secrets.redact(review.ai_skipped) if review.ai_skipped is not None else None,
    )


def review_payload(review: PlanReview) -> dict[str, Any]:
    """What a model may receive about the plans, by allow-list; pass the redacted review.

    Per step its name, tool, status and counts; per change its address, type, action, Terraform's reason code, replace
    paths and changed attribute names. Never a value, never the deployment's name, a path on disk, or a tool's own
    output (a step's `problem`).
    """
    return {
        "steps": [
            {
                "step": step.step,
                "tool": step.tool,
                "status": step.status,
                "counts": {action: step.count(action) for action in (*COUNTED, *OTHER)},
                "changes": [
                    {
                        "address": change.address,
                        "type": change.type,
                        "action": change.action,
                        "reason": change.reason,
                        "replace_paths": list(change.replace_paths),
                        "changed": list(change.changed),
                    }
                    for change in step.changes
                ],
            }
            for step in review.steps
        ],
    }


def check_text(text: str, secrets: SecretValues, *, what: str) -> None:
    """The canary over one text.

    Raises:
        RedactionError: `text` holds a secret value, as written, JSON-escaped or base64-encoded.
    """
    found = secrets.found_in(text)
    if found:
        raise RedactionError(f"{found} secret value(s) found in the {what}")


def check_payload(payload: dict[str, Any], secrets: SecretValues) -> str:
    """The canary over the payload; returns it serialised, as it would be sent.

    Raises:
        RedactionError: The payload holds a secret value.
    """
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    check_text(text, secrets, what="review payload")
    return text


@dataclass(frozen=True)
class SafeReview:
    """What `deploy plan --summary` may write and publish: the review, its Markdown and its outputs."""

    review: PlanReview
    markdown: str
    outputs: dict[str, str]
    #: Set when the redacted review still held a secret value and was withheld.
    withheld_because: RedactionError | None = None


def safe_review(review: PlanReview, secrets: SecretValues) -> SafeReview:
    """Redact `review`, then run the canary over everything that leaves the run: the files, the outputs, the payload.

    A hit withholds the review: in its place a review with no step, `required` true and one reason that names no
    value, so the pipeline still asks for a person instead of reading a missing `required` as "no".
    """
    redacted = redact_review(review, secrets)
    markdown = render_markdown(redacted)
    outputs = pipeline_outputs(redacted)
    try:
        check_payload(review_payload(redacted), secrets)
        document = json.dumps(redacted.to_dict(), ensure_ascii=False)
        check_text("\n".join([markdown, document, *outputs.values()]), secrets, what="plan review")
    except RedactionError as exc:
        withheld = PlanReview.withheld_for(
            secrets.redact(review.deployment), f"not reviewed: {exc}, so the review was withheld"
        )
        return SafeReview(withheld, render_markdown(withheld), pipeline_outputs(withheld), exc)
    return SafeReview(redacted, markdown, outputs)
