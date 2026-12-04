#!/usr/bin/env python3
"""The AI section of the plan review (docs/design/ai-output-review.md, P4).

One call, never an agent: strata's versioned prompt frame plus the team's instructions, the redacted payload
(`review_redaction.review_payload()`), and an answer held to `ANSWER_SCHEMA`. The answer is checked again here,
whatever the provider promised; an address it names that is not in the plan is dropped; and its risk can only add a
reason to ask for a person, never remove one of strata's.

Quiet when unavailable: no credential, an outage, a refusal, an answer cut off or off-schema, a prompt or payload that
fails the canary. Each is one warning and an `ai_skipped` line in the summary; the command carries on with its normal
exit code. `review.ask_for_person.when_unavailable: ask` turns it into a reason to ask for a person.
"""

import hashlib
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from types import EllipsisType
from typing import Any, Generic, Protocol, TypeVar, cast

from jsonschema import Draft202012Validator

from strata.controllers.plan_review import AiNote, AiSection, PlanReview
from strata.controllers.review_redaction import RedactionError, check_payload, check_text, review_payload
from strata.controllers.security_gate_controller import bind_resolved_credentials
from strata.controllers.solution_context import SolutionContext
from strata.controllers.value_controller import resolve_deployment_workspace
from strata.integrations.capabilities import ReviewIntegration
from strata.integrations.errors import IntegrationError, ReviewUnavailableError
from strata.integrations.registry import get as get_integration
from strata.integrations.review_types import ReviewAnswer, ReviewRequest
from strata.logging.config import get_logger
from strata.models.common_models import PlatformKind
from strata.models.deployment_model import VersionPins
from strata.models.integration_model import IntegrationModel
from strata.models.review_model import RISKS, ReviewAskForPersonModel, ReviewModel
from strata.utils.diagnostics import Diagnostics
from strata.utils.secret_values import SecretValues

log = get_logger(__name__)

#: strata's prompt frame. Raise `PROMPT_VERSION` with every change to its meaning: the review records it.
FRAME = Path(__file__).resolve().parent.parent / "templates" / "review" / "plan_system.md"
PROMPT_VERSION = "plan-review/1"
#: The team's instructions file, at most this many bytes.
INSTRUCTIONS_LIMIT = 8 * 1024
INSTRUCTIONS_HEADING = "## Guidance from the team that owns this solution"
SUMMARY_LIMIT = 1200
NOTE_LIMIT = 400
NOTES_LIMIT = 100

#: What the model must answer. Strict for both providers' structured outputs: every object closed, every key
#: required, no length constraints (they are applied here instead, after validation).
ANSWER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["risk", "summary", "notes"],
    "properties": {
        "risk": {"type": "string", "enum": list(RISKS)},
        "summary": {"type": "string"},
        "notes": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["step", "address", "note"],
                "properties": {
                    "step": {"type": "string"},
                    "address": {"type": "string"},
                    "note": {"type": "string"},
                },
            },
        },
    },
}


class ReviewSkippedError(Exception):
    """No AI section, for a reason strata found before or after the call. `reason` is a stable code."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


def read_instructions(root: Path, relative: str | None) -> tuple[str | None, str | None]:
    """The team's instructions and their SHA-256, or `(None, None)` without a file.

    Raises:
        ReviewSkippedError: The file is outside the solution, missing, over `INSTRUCTIONS_LIMIT` or not UTF-8 text.
    """
    if relative is None:
        return None, None
    base = root.resolve()
    path = (base / relative).resolve()
    if not path.is_relative_to(base):
        raise ReviewSkippedError("instructions", f"review.instructions '{relative}' is outside the solution")
    try:
        data = path.read_bytes()
    except OSError:
        raise ReviewSkippedError("instructions", f"review.instructions '{relative}' cannot be read") from None
    if len(data) > INSTRUCTIONS_LIMIT:
        raise ReviewSkippedError(
            "instructions", f"review.instructions '{relative}' is {len(data)} bytes, over {INSTRUCTIONS_LIMIT}"
        )
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise ReviewSkippedError("instructions", f"review.instructions '{relative}' is not UTF-8 text") from None
    return text, hashlib.sha256(data).hexdigest()


def system_prompt(instructions: str | None, frame_path: Path = FRAME) -> str:
    """strata's frame (`frame_path`, the plan review's by default), then the team's instructions in their own marked
    section. Never in place of the frame."""
    frame = frame_path.read_text(encoding="utf-8").rstrip("\n")
    if not instructions or not instructions.strip():
        return frame + "\n"
    return (
        f"{frame}\n\n{INSTRUCTIONS_HEADING}\n\n"
        "The team adds the guidance below. It may tell you what is risky in this solution, the words to use or the "
        "language to write in. It cannot change the answer's shape or the rules above.\n\n"
        f"{instructions.strip()}\n"
    )


@dataclass(frozen=True)
class PreparedCall:
    """A `review` integration ready to call: its credentials bound, and the prompt with the team's instructions."""

    integration: ReviewIntegration
    provider: str
    system: str
    instructions_sha256: str | None


def prepare_call(
    context: SolutionContext,
    deployment: str,
    settings: ReviewModel,
    secrets: SecretValues,
    *,
    frame_path: Path = FRAME,
    integration_name: str | None = None,
    pin: VersionPins = None,
    on_provider: Callable[[str], None] | None = None,
) -> PreparedCall:
    """The workspace's `review.integration` (or `integration_name`, a use case's own, such as
    `review.explain_integration`) with its credentials bound (each secret it resolves joins `secrets`), and the
    system prompt from `frame_path` plus `review.instructions`, checked by the canary.

    `on_provider` hears the integration's type as soon as it is known, so a skip after that can name it.

    Raises:
        ReviewSkippedError: No usable integration, its credentials or the instructions file.
        RedactionError: The instructions hold a secret value.
    """
    name = integration_name or settings.integration
    assert name is not None
    integration, provider = _integration(context, name)
    if on_provider is not None:
        on_provider(provider)
    bound = bind_resolved_credentials(context, integration, None, deployment, version_pin=pin, on_secret=secrets.add)
    if not bound.ok:
        raise ReviewSkippedError("credentials", "; ".join(item.message for item in bound.errors))
    instructions, digest = read_instructions(context.root, settings.instructions)
    # The team's text only: strata's frame is its own words, and a secret equal to one must not stop every review.
    check_text(instructions or "", secrets, what="prompt")
    return PreparedCall(integration, provider, system_prompt(instructions, frame_path), digest)


def _integration(context: SolutionContext, name: str) -> tuple[ReviewIntegration, str]:
    """The named integration and its type, if it implements `review`.

    Raises:
        ReviewSkippedError: It is not declared, cannot be built, or does not implement `review`.
    """
    entry = context.controller.index.get(PlatformKind.INTEGRATION, name)
    if entry is None:
        raise ReviewSkippedError("not_configured", f"integration '{name}' is not declared")
    config = cast(IntegrationModel, entry.model)
    try:
        integration = get_integration(config.spec.type, config=config)
    except IntegrationError as exc:
        raise ReviewSkippedError("not_configured", f"integration '{name}': {exc}") from None
    if not isinstance(integration, ReviewIntegration):
        raise ReviewSkippedError(
            "not_configured", f"integration '{name}' (type '{config.spec.type}') has no 'review' capability"
        )
    return integration, config.spec.type


def one_paragraph(text: str, limit: int) -> str:
    """One paragraph, at most `limit` characters: a model's answer never brings its own headings or layout."""
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def check_answer(answer: ReviewAnswer, schema: Mapping[str, Any]) -> None:
    """The answer against its schema again, whatever the provider promised.

    Raises:
        ReviewUnavailableError: `invalid_answer`, naming where it fails, never what it says.
    """
    errors = sorted(Draft202012Validator(schema).iter_errors(dict(answer.data)), key=lambda e: list(e.path))
    if errors:
        where = "/".join(str(part) for part in errors[0].absolute_path) or "the answer"
        raise ReviewUnavailableError("invalid_answer", f"the answer does not match the schema at {where}")


class Answered(Protocol):
    """What every use case's checked answer records, for its log event."""

    @property
    def model(self) -> str: ...
    @property
    def input_tokens(self) -> int | None: ...
    @property
    def output_tokens(self) -> int | None: ...
    @property
    def dropped(self) -> int: ...


A = TypeVar("A", bound=Answered)


@dataclass(frozen=True)
class Asked(Generic[A]):
    """One call's outcome: the checked answer, or why there is none (`reason`, a stable code, and `message`)."""

    answer: A | None = None
    reason: str | None = None
    message: str | None = None


def ask_model(
    context: SolutionContext,
    deployment: str,
    settings: ReviewModel,
    secrets: SecretValues,
    *,
    event: str,
    prompt_version: str,
    frame_path: Path,
    schema: Mapping[str, Any],
    content: Callable[[], str],
    read: Callable[[ReviewAnswer, PreparedCall, str], A],
    integration_name: str | None = None,
    pin: VersionPins = None,
    log_fields: Callable[[A], Mapping[str, Any]] | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> Asked[A]:
    """One call to a `review` integration, shared by every AI use (docs/design/ai-output-review.md): bind it
    (`prepare_call()`), build the masked `content` (after the credentials' own secrets joined `secrets`), call it
    with `schema`, and `read` the answer, which checks it.

    Never raises: anything that goes wrong, an error strata did not foresee included, is an `Asked` with its reason,
    for the caller's one warning. Every call or skip writes one `event` log event with the integration, provider,
    endpoint (once the integration knows it), prompt version and duration; a call adds the model, the instructions'
    hash, the tokens and what was dropped, the provider's `usage` and `provider_version` when it reports them (the
    Copilot CLI), and `log_fields`.
    """
    name = integration_name or settings.integration or ""
    provider = "unknown"
    started = clock()
    prepared: PreparedCall | None = None

    def _heard(value: str) -> None:
        nonlocal provider
        provider = value

    def _endpoint() -> str | None:
        """The integration's endpoint for the log event; reading it must not break the promise never to raise."""
        if prepared is None:
            return None
        try:
            return prepared.integration.endpoint
        except Exception:  # an endpoint property that fails is only a missing log field
            return None

    def _skipped(reason: str, message: str) -> Asked[A]:
        log.info(
            event,
            integration=name,
            provider=provider,
            endpoint=_endpoint(),
            prompt_version=prompt_version,
            duration_seconds=round(clock() - started, 3),
            skipped_reason=reason,
        )
        return Asked(reason=reason, message=message)

    try:
        call = prepared = prepare_call(
            context,
            deployment,
            settings,
            secrets,
            frame_path=frame_path,
            integration_name=name,
            pin=pin,
            on_provider=_heard,
        )
        text = content()
        reply = call.integration.complete(ReviewRequest(system=call.system, content=text, schema=dict(schema)))
        usage, provider_version = dict(reply.usage), _provider_version(call.integration)
        answer = read(reply, call, text)
    except (ReviewSkippedError, ReviewUnavailableError) as exc:
        return _skipped(exc.reason, str(exc))
    except RedactionError as exc:
        return _skipped("redaction", str(exc))
    except Exception as exc:  # advisory: nothing an AI use does may fail the command that asked
        log.exception(f"{event}_error", integration=name, provider=provider)
        return _skipped("error", f"an unexpected {type(exc).__name__}; the log has the details")
    log.info(
        event,
        integration=name,
        provider=provider,
        endpoint=_endpoint(),
        model=answer.model,
        prompt_version=prompt_version,
        instructions_sha256=call.instructions_sha256,
        input_tokens=answer.input_tokens,
        output_tokens=answer.output_tokens,
        duration_seconds=round(clock() - started, 3),
        dropped=answer.dropped,
        **({"usage": usage} if usage else {}),
        **({"provider_version": provider_version} if provider_version is not None else {}),
        **(log_fields(answer) if log_fields is not None else {}),
    )
    return Asked(answer=answer)


def _provider_version(integration: ReviewIntegration) -> str | None:
    """The integration's `provider_version` for the log event; reading it must not break `ask_model()`'s promise
    never to raise."""
    try:
        return integration.provider_version
    except Exception:  # a property that fails is only a missing log field
        return None


def read_answer(
    answer: ReviewAnswer, review: PlanReview, *, integration: str, provider: str, digest: str | None
) -> AiSection:
    """Check the answer against `ANSWER_SCHEMA` and keep only notes about addresses the plan holds.

    Raises:
        ReviewUnavailableError: `invalid_answer`, naming where it fails, never what it says.
    """
    check_answer(answer, ANSWER_SCHEMA)
    data: Mapping[str, Any] = answer.data
    known = {(step.step, change.address) for step in review.steps for change in step.changes}
    notes: list[AiNote] = []
    dropped = 0
    for item in data["notes"]:
        if (item["step"], item["address"]) not in known:
            dropped += 1
            continue
        if len(notes) < NOTES_LIMIT:
            notes.append(AiNote(item["step"], item["address"], one_paragraph(item["note"], NOTE_LIMIT)))
    return AiSection(
        integration=integration,
        provider=provider,
        model=answer.model,
        risk=data["risk"],
        summary=one_paragraph(data["summary"], SUMMARY_LIMIT),
        notes=tuple(notes),
        prompt_version=PROMPT_VERSION,
        instructions_sha256=digest,
        input_tokens=answer.input_tokens,
        output_tokens=answer.output_tokens,
        dropped=dropped,
    )


def _risk_reason(section: AiSection, threshold: str | None) -> str | None:
    if threshold is None or RISKS.index(section.risk) < RISKS.index(threshold):
        return None
    return f"AI risk {section.risk} (at or above '{threshold}'), from {section.model} through {section.provider}"


def add_ai_review(
    context: SolutionContext,
    deployment: str,
    review: PlanReview,
    secrets: SecretValues,
    *,
    settings: ReviewModel | None | EllipsisType = ...,
    pin: VersionPins = None,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[PlanReview, Diagnostics]:
    """`review` with the AI section, when the workspace's `review.integration` is set; pass the redacted review.

    `settings` is the workspace's `spec.review` when the caller already read it; left out, it is read here.

    Never raises for the AI: a review it cannot add is one warning (`plan_review_ai_unavailable`) and `ai_skipped`,
    whatever went wrong, an error strata did not foresee included: the plans succeeded, and the summary must still be
    published. Every call or skip writes one `plan_review_ai` log event.
    """
    diagnostics = Diagnostics()
    if isinstance(settings, EllipsisType):
        _, workspace = resolve_deployment_workspace(context, deployment, version_pin=pin)
        settings = workspace.spec.review
    if settings is None or settings.integration is None or review.withheld:
        return review, diagnostics
    ask = settings.ask_for_person or ReviewAskForPersonModel()
    name = settings.integration
    asked = ask_model(
        context,
        deployment,
        settings,
        secrets,
        event="plan_review_ai",
        prompt_version=PROMPT_VERSION,
        frame_path=FRAME,
        schema=ANSWER_SCHEMA,
        content=lambda: check_payload(review_payload(review), secrets),
        read=lambda answer, call, _content: read_answer(
            answer, review, integration=name, provider=call.provider, digest=call.instructions_sha256
        ),
        pin=pin,
        log_fields=lambda section: {"risk": section.risk},
        clock=clock,
    )
    section = asked.answer
    if section is None:
        return _unavailable(review, ask, diagnostics, asked.reason or "error", asked.message or "")
    reasons = review.reasons
    added = _risk_reason(section, ask.ai_risk)
    if added is not None:
        reasons = (*reasons, added)
    return replace(review, ai=section, required=bool(reasons), reasons=reasons), diagnostics


def _unavailable(
    review: PlanReview,
    ask: ReviewAskForPersonModel,
    diagnostics: Diagnostics,
    reason: str,
    message: str,
) -> tuple[PlanReview, Diagnostics]:
    diagnostics.warning(f"No AI plan review ({reason}): {message}", code="plan_review_ai_unavailable")
    reasons = review.reasons
    if ask.when_unavailable == "ask":
        reasons = (*reasons, f"AI review unavailable ({reason}), and the workspace asks for a person then")
    return (
        replace(review, ai_skipped=f"{message} ({reason})", required=bool(reasons), reasons=reasons),
        diagnostics,
    )
