#!/usr/bin/env python3
"""Redaction of the plan review (docs/design/ai-output-review.md, P3).

P2's review keeps names only, never a value, but some names come from data: a `for_each` key in an address, a map key
in a replace path. One built from a secret would reach the pipeline's summary, and later the model. So:

1. `redact_review()` masks every secret value the run knows (`SecretValues`) in every text of the review, and breaks
   any pipeline command in it (`ci_output.neutralise()`): a name or a model's answer must never set `required`;
2. `review_payload()` is the allow-list of what a model may receive, built from the redacted review;
3. the canary (`check_payload()`, `safe_review()`) searches every text that came from data, a tool or a model for
   every secret value as written, JSON-escaped and base64-encoded. One found is an error, and nothing is published
   or sent. strata's own words (the table's headings, the JSON's keys, an action) are not searched: a secret equal to
   `update` must not withhold every review.
"""

import json
from collections.abc import Iterator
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
from strata.utils.ci_output import neutralise
from strata.utils.secret_values import SecretValues


class RedactionError(ValueError):
    """Text about to leave the run still holds a secret value. The message says how many, never which."""


class _Cleaner:
    """Masks secret values, then breaks pipeline commands."""

    def __init__(self, secrets: SecretValues) -> None:
        self.secrets = secrets

    def __call__(self, text: str) -> str:
        return neutralise(self.secrets.redact(text))

    def optional(self, text: str | None) -> str | None:
        return self(text) if text is not None else None


def _redact_change(change: ResourceChange, clean: _Cleaner) -> ResourceChange:
    return replace(
        change,
        address=clean(change.address),
        type=clean(change.type),
        replace_paths=tuple(clean(path) for path in change.replace_paths),
        changed=tuple(clean(name) for name in change.changed),
        previous_address=clean.optional(change.previous_address),
    )


def _redact_step(step: StepReview, clean: _Cleaner) -> StepReview:
    return replace(
        step,
        step=clean(step.step),
        changes=tuple(_redact_change(change, clean) for change in step.changes),
        problem=clean.optional(step.problem),
        plan_file=clean.optional(step.plan_file),
    )


def _redact_ai(ai: AiSection | None, clean: _Cleaner) -> AiSection | None:
    if ai is None:
        return None
    return replace(
        ai,
        model=clean(ai.model),
        summary=clean(ai.summary),
        notes=tuple(AiNote(clean(n.step), clean(n.address), clean(n.note)) for n in ai.notes),
    )


def redact_review(review: PlanReview, secrets: SecretValues) -> PlanReview:
    """`review` with every secret value masked (`***`) and every pipeline command broken, in every text it holds, the
    AI's included. Counts and actions are kept."""
    clean = _Cleaner(secrets)
    return replace(
        review,
        deployment=clean(review.deployment),
        steps=tuple(_redact_step(step, clean) for step in review.steps),
        reasons=tuple(clean(reason) for reason in review.reasons),
        ai=_redact_ai(review.ai, clean),
        ai_skipped=clean.optional(review.ai_skipped),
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


def mask_payload(payload: Any, secrets: SecretValues, *, vocabulary: frozenset[str], what: str) -> Any:
    """`payload` (a JSON-shaped value) with every text masked and every pipeline command broken, checked by the
    canary. A text under a key in `vocabulary` is strata's own word (a state, an action) and is left as it is: a
    secret equal to one must not stop every call. Shared by the AI uses that send a record's facts
    (docs/design/ai-output-review.md, P5, P7b, P8).

    Raises:
        RedactionError: A secret value is still there after masking (as written, JSON-escaped or base64-encoded).
    """
    clean = _Cleaner(secrets)

    def walk(value: Any, key: str) -> Any:
        if isinstance(value, str):
            return value if key in vocabulary else clean(value)
        if isinstance(value, list):
            return [walk(item, key) for item in value]
        if isinstance(value, dict):
            return {name: walk(item, name) for name, item in value.items()}
        return value

    def texts(value: Any, key: str) -> Iterator[str]:
        if isinstance(value, str):
            if key not in vocabulary:
                yield value
        elif isinstance(value, list):
            for item in value:
                yield from texts(item, key)
        elif isinstance(value, dict):
            for name, item in value.items():
                yield from texts(item, name)

    masked = walk(payload, "")
    check_text("\n".join(texts(masked, "")), secrets, what=what)
    return masked


def _payload_data(payload: dict[str, Any]) -> Iterator[str]:
    """The payload's names from the plans. Its keys, tools, statuses, actions and reason codes are strata's or
    Terraform's own vocabulary and are not searched."""
    for step in payload["steps"]:
        yield step["step"]
        for change in step["changes"]:
            yield change["address"]
            yield change["type"]
            yield from change["replace_paths"]
            yield from change["changed"]


def check_payload(payload: dict[str, Any], secrets: SecretValues) -> str:
    """The canary over the payload's names; returns the payload serialised, as it would be sent.

    Raises:
        RedactionError: A name in the payload holds a secret value.
    """
    check_text("\n".join(_payload_data(payload)), secrets, what="review payload")
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def _data_texts(review: PlanReview) -> Iterator[str]:
    """Every text in the review that strata did not write: names from the plans, a tool's error line, the AI's words.

    The reasons, the Markdown and the outputs are built from these and strata's own words, so these are all the
    canary needs to search.
    """
    yield review.deployment
    for step in review.steps:
        yield step.step
        if step.problem is not None:
            yield step.problem
        if step.plan_file is not None:
            yield step.plan_file
        for change in step.changes:
            yield change.address
            yield change.type
            yield from change.replace_paths
            yield from change.changed
            if change.previous_address is not None:
                yield change.previous_address
    if review.ai is not None:
        yield review.ai.model
        yield review.ai.summary
        for note in review.ai.notes:
            yield from (note.step, note.address, note.note)
    if review.ai_skipped is not None:
        yield review.ai_skipped


@dataclass(frozen=True)
class SafeReview:
    """What `deploy plan --summary` may write and publish: the review, its Markdown and its outputs."""

    review: PlanReview
    markdown: str
    outputs: dict[str, str]
    #: Set when the redacted review still held a secret value and was withheld.
    withheld_because: RedactionError | None = None


def safe_review(review: PlanReview, secrets: SecretValues) -> SafeReview:
    """Redact `review`, then run the canary over the payload and every text that came from data, a tool or a model.

    A hit withholds the review: in its place a review with no step, `required` true and one reason that names no
    value, so the pipeline still asks for a person instead of reading a missing `required` as "no".
    """
    redacted = redact_review(review, secrets)
    try:
        check_payload(review_payload(redacted), secrets)
        check_text("\n".join(_data_texts(redacted)), secrets, what="plan review")
    except RedactionError as exc:
        withheld = PlanReview.withheld_for(
            neutralise(secrets.redact(review.deployment)), f"not reviewed: {exc}, so the review was withheld"
        )
        return SafeReview(withheld, render_markdown(withheld), pipeline_outputs(withheld), exc)
    return SafeReview(redacted, render_markdown(redacted), pipeline_outputs(redacted))
