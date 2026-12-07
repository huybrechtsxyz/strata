#!/usr/bin/env python3
"""The plan review without AI (docs/design/ai-output-review.md, P2): reduce each step's `<step>.plan.json`, count it,
apply strata's rule, and render the summary.

Everything here is strata's own fact: the addresses, the actions, Terraform's reasons. The reduction is an
allow-list over `resource_changes` and keeps names only, never a value, so the review files may be published as a
pipeline summary; the plan document itself never is. P4's AI section is added to this, never in place of it.
"""

import hashlib
import json
import os
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any, Literal

from strata.controllers.solution_context import SolutionContext
from strata.controllers.value_controller import resolve_deployment_workspace
from strata.models.audit_manifest_model import InstructionFileModel
from strata.models.deployment_model import VersionPins
from strata.models.review_model import ReviewAskForPersonModel, ReviewModel
from strata.utils.version import get_version

#: In the build path, beside the steps' folders; replaced by every plan, removed by every run that plans again.
REVIEW_JSON = "_review.json"
REVIEW_MARKDOWN = "_review.md"
#: `_review.json`'s own version, raised when a field changes meaning.
REVIEW_FORMAT = 1
#: How many destroys and replaces the Markdown lists, and how many reasons the pipeline variable holds.
#: `_review.json` always holds every one.
LISTED = 50
REASONS_LISTED = 20

Action = Literal["create", "update", "replace", "destroy", "forget", "move", "import"]
#: The columns of the summary's table; `forget`, `move` and `import` go in its last column.
COUNTED: tuple[Action, ...] = ("create", "update", "replace", "destroy")
OTHER: tuple[Action, ...] = ("forget", "move", "import")

#: Terraform's `action_reason` codes in plain words (the JSON output format, "Change Representation").
ACTION_REASONS = {
    "replace_because_tainted": "tainted",
    "replace_because_cannot_update": "cannot update in place",
    "replace_by_request": "replace requested",
    "replace_by_triggers": "replace_triggered_by",
    "delete_because_no_resource_config": "removed from the configuration",
    "delete_because_no_module": "its module was removed",
    "delete_because_wrong_repetition": "count or for_each changed",
    "delete_because_count_index": "its count index is gone",
    "delete_because_each_key": "its for_each key is gone",
    "delete_because_no_move_target": "its moved target is not in the configuration",
}


class PlanDocumentError(ValueError):
    """A plan document that is not the JSON plan strata expects."""


@dataclass(frozen=True)
class PlannedStep:
    """One step a run planned, as `deploy_run(on_plan=...)` reports it.

    `document` is the plan document written for it. `problem` says why a tool that writes one did not; with neither,
    the tool writes no plan document at all (Helm, Compose, a script), and the step is listed as not reviewed.
    `plan_file` (relative to the build path) and `plan_sha256` name the saved plan the review is about, so the
    `deploy apply` that applies it can tell (P4b).
    """

    step: str
    tool: str
    document: Path | None = None
    problem: str | None = None
    plan_file: str | None = None
    plan_sha256: str | None = None


@dataclass(frozen=True)
class ResourceChange:
    """One resource the plan changes, by name only."""

    address: str
    type: str
    action: Action
    reason: str | None = None
    replace_paths: tuple[str, ...] = ()
    changed: tuple[str, ...] = ()
    previous_address: str | None = None
    importing: bool = False

    @property
    def reason_text(self) -> str | None:
        """Terraform's reason in plain words, or its code when strata does not know it."""
        if self.reason is None:
            return None
        return ACTION_REASONS.get(self.reason, self.reason)

    def to_dict(self) -> dict[str, Any]:
        return {
            "address": self.address,
            "type": self.type,
            "action": self.action,
            "reason": self.reason,
            "reason_text": self.reason_text,
            "replace_paths": list(self.replace_paths),
            "changed": list(self.changed),
            "previous_address": self.previous_address,
            "importing": self.importing,
        }


@dataclass(frozen=True)
class StepReview:
    """One step's part of the review."""

    step: str
    tool: str
    status: Literal["reviewed", "no_plan_document", "unreadable"]
    changes: tuple[ResourceChange, ...] = ()
    problem: str | None = None
    #: The saved plan this review is about, relative to the build path, and its hash (P4b).
    plan_file: str | None = None
    plan_sha256: str | None = None

    def count(self, action: Action) -> int:
        return sum(1 for change in self.changes if change.action == action)

    def to_dict(self) -> dict[str, Any]:
        return {
            "step": self.step,
            "tool": self.tool,
            "status": self.status,
            "problem": self.problem,
            "plan_file": self.plan_file,
            "plan_sha256": self.plan_sha256,
            "counts": {action: self.count(action) for action in (*COUNTED, *OTHER)},
            "changes": [change.to_dict() for change in self.changes],
        }


@dataclass(frozen=True)
class AiNote:
    """The AI's sentence about one destroy or replace strata listed."""

    step: str
    address: str
    note: str


@dataclass(frozen=True)
class AiSection:
    """The AI's advisory part of the review (P4). Its addresses are strata's: any other was dropped."""

    integration: str
    provider: str
    model: str
    risk: str
    summary: str
    notes: tuple[AiNote, ...] = ()
    prompt_version: str = ""
    instructions_sha256: str | None = None
    #: Each `review.instructions` file and its SHA-256, in the order joined.
    instructions: tuple[InstructionFileModel, ...] = ()
    input_tokens: int = 0
    output_tokens: int = 0
    #: Notes about an address the plan does not hold, left out (the hallucination guard).
    dropped: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "integration": self.integration,
            "provider": self.provider,
            "model": self.model,
            "risk": self.risk,
            "summary": self.summary,
            "notes": [{"step": n.step, "address": n.address, "note": n.note} for n in self.notes],
            "prompt_version": self.prompt_version,
            "instructions_sha256": self.instructions_sha256,
            "instructions": [file.model_dump() for file in self.instructions] or None,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "dropped": self.dropped,
        }


@dataclass(frozen=True)
class PlanReview:
    """The whole review: every planned step, and whether a person should approve the plan."""

    deployment: str
    steps: tuple[StepReview, ...]
    required: bool
    reasons: tuple[str, ...] = field(default=())
    #: The review held a secret value and was replaced by this one: no step, `required`, one reason (P3).
    withheld: bool = False
    #: The AI's section, when `review.integration` is set and it answered (P4).
    ai: AiSection | None = None
    #: Why there is no AI section although `review.integration` is set.
    ai_skipped: str | None = None

    @classmethod
    def withheld_for(cls, deployment: str, reason: str) -> "PlanReview":
        """The review published in place of one that failed the redaction check: it asks for a person."""
        return cls(deployment=deployment, steps=(), required=True, reasons=(reason,), withheld=True)

    def to_dict(self) -> dict[str, Any]:
        return {
            "format": REVIEW_FORMAT,
            "deployment": self.deployment,
            "required": self.required,
            "reasons": list(self.reasons),
            "withheld": self.withheld,
            "steps": [step.to_dict() for step in self.steps],
            "ai": self.ai.to_dict() if self.ai is not None else None,
            "ai_skipped": self.ai_skipped,
        }


# -- reduce -----------------------------------------------------------------------------------------------------------


def _action(actions: Sequence[str]) -> Action | None:
    """The one action strata counts a change as, or `None` for one it leaves out (`no-op`, `read`)."""
    kinds = set(actions)
    if kinds == {"create"}:
        return "create"
    if kinds == {"update"}:
        return "update"
    if kinds == {"delete"}:
        return "destroy"
    if kinds == {"delete", "create"}:
        return "replace"
    if kinds == {"forget"}:
        return "forget"
    return None


def _path_text(path: object) -> str | None:
    """`["sku", 0, "name"]` as `sku[0].name`; `None` for a shape strata does not know."""
    if not isinstance(path, list) or not path:
        return None
    text = ""
    for part in path:
        if isinstance(part, bool) or not isinstance(part, (str, int)):
            return None
        if isinstance(part, int):
            text += f"[{part}]"
        else:
            text += f".{part}" if text else part
    return text


def _changed_names(change: Mapping[str, Any]) -> tuple[str, ...]:
    """The top-level attribute names an update changes: their values differ, or one is known only after apply."""
    before = change.get("before")
    after = change.get("after")
    if not isinstance(before, dict) or not isinstance(after, dict):
        return ()
    names = {key for key in before.keys() | after.keys() if before.get(key) != after.get(key)}
    unknown = change.get("after_unknown")
    if isinstance(unknown, dict):
        names |= {key for key, value in unknown.items() if value}
    return tuple(sorted(str(name) for name in names))


def reduce_plan(document: Mapping[str, Any]) -> tuple[ResourceChange, ...]:
    """The changes a Terraform JSON plan makes, by allow-list.

    Only `resource_changes` is read, and of each change only its address, type, actions, reason, replace paths and
    the names of the attributes it changes. Data sources and `no-op` changes are left out, except a move or an
    import, which is listed so it is not a surprise.

    Raises:
        PlanDocumentError: The document is not a JSON plan, or a change in it has no address or actions.
    """
    if "format_version" not in document:
        raise PlanDocumentError("it is not a Terraform JSON plan (no 'format_version')")
    entries = document.get("resource_changes")
    if entries is None:
        entries = []
    if not isinstance(entries, list):
        raise PlanDocumentError("'resource_changes' is not a list")
    changes: list[ResourceChange] = []
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("address"), str):
            raise PlanDocumentError("a resource change has no address")
        change = entry.get("change")
        actions = change.get("actions") if isinstance(change, dict) else None
        if not isinstance(change, dict) or not isinstance(actions, list):
            raise PlanDocumentError(f"'{entry['address']}' has no actions")
        if entry.get("mode", "managed") != "managed":
            continue
        address = entry["address"]
        previous = entry.get("previous_address") if isinstance(entry.get("previous_address"), str) else None
        importing = isinstance(change.get("importing"), dict)
        action = _action(actions)
        if action is None:
            if set(actions) != {"no-op"} or not (previous or importing):
                continue
            action = "move" if previous else "import"
        replace_paths = tuple(
            text for text in (_path_text(path) for path in change.get("replace_paths") or []) if text is not None
        )
        reason = entry.get("action_reason")
        changes.append(
            ResourceChange(
                address=address,
                type=str(entry.get("type") or ""),
                action=action,
                reason=reason if isinstance(reason, str) else None,
                replace_paths=replace_paths,
                changed=_changed_names(change) if action in ("update", "replace") else (),
                previous_address=previous,
                importing=importing,
            )
        )
    return tuple(changes)


def read_plan_document(path: Path) -> tuple[ResourceChange, ...]:
    """`reduce_plan()` over the file at `path`.

    Raises:
        PlanDocumentError: The file cannot be read, is not JSON, or is not a JSON plan.
    """
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise PlanDocumentError(f"cannot read {path.name}: {exc.strerror or exc}") from exc
    except ValueError as exc:
        raise PlanDocumentError(f"{path.name} is not JSON") from exc
    if not isinstance(document, dict):
        raise PlanDocumentError(f"{path.name} is not a JSON object")
    return reduce_plan(document)


def review_step(planned: PlannedStep) -> StepReview:
    """One planned step's review: its changes, or why it has none."""
    review = StepReview(
        planned.step, planned.tool, "no_plan_document", plan_file=planned.plan_file, plan_sha256=planned.plan_sha256
    )
    if planned.document is None:
        if planned.problem is not None:
            return replace(review, status="unreadable", problem=planned.problem)
        return review
    try:
        changes = read_plan_document(planned.document)
    except PlanDocumentError as exc:
        return replace(review, status="unreadable", problem=str(exc))
    return replace(review, status="reviewed", changes=changes)


def file_sha256(path: Path) -> str | None:
    """`sha256:<hex>` of the file at `path`, or None when it cannot be read."""
    try:
        with path.open("rb") as handle:
            return "sha256:" + hashlib.file_digest(handle, "sha256").hexdigest()
    except OSError:
        return None


# -- the rule ---------------------------------------------------------------------------------------------------------


def _detail(change: ResourceChange) -> str:
    """`cannot update in place: sku_name, zone`, or the part of it the plan gives."""
    parts = [part for part in (change.reason_text, ", ".join(change.replace_paths)) if part]
    return ": ".join(parts)


def reason_line(step: str, change: ResourceChange, *, pattern: str | None = None) -> str:
    """One line of `reasons`: `replace: infra: azurerm_x.main (cannot update in place: sku_name)`."""
    detail = _detail(change) if change.action in ("replace", "destroy") else ""
    suffix = f" ({detail})" if detail else ""
    head = f"{change.action}, matches '{pattern}'" if pattern is not None else change.action
    return f"{head}: {step}: {change.address}{suffix}"


def apply_rule(steps: Iterable[StepReview], ask: ReviewAskForPersonModel) -> tuple[str, ...]:
    """strata's reasons to ask for a person, one per change at most; none means the rule asks for no one.

    A step whose plan document cannot be read is a reason too: a review that cannot read the plan must not pass it.
    """
    reasons: list[str] = []
    patterns = ask.patterns or []
    for step in steps:
        if step.status == "unreadable":
            reasons.append(f"not reviewed: {step.step}: {step.problem or 'its plan document cannot be read'}")
            continue
        for change in step.changes:
            if (change.action == "destroy" and ask.destroy) or (change.action == "replace" and ask.replace):
                reasons.append(reason_line(step.step, change))
                continue
            if change.action in ("move", "import"):
                continue
            matched = next(
                (p for p in patterns if fnmatchcase(change.type, p) or fnmatchcase(change.address, p)),
                None,
            )
            if matched is not None:
                reasons.append(reason_line(step.step, change, pattern=matched))
    return tuple(reasons)


def build_review(deployment: str, planned: Iterable[PlannedStep], ask: ReviewAskForPersonModel) -> PlanReview:
    """Read, reduce and judge every planned step."""
    steps = tuple(review_step(item) for item in planned)
    reasons = apply_rule(steps, ask)
    return PlanReview(deployment=deployment, steps=steps, required=bool(reasons), reasons=reasons)


def review_settings(context: SolutionContext, deployment: str, *, pin: VersionPins = None) -> ReviewModel | None:
    """The deployment's workspace's `spec.review`, read once for the whole review."""
    _, workspace = resolve_deployment_workspace(context, deployment, version_pin=pin)
    return workspace.spec.review


def review_plans(
    context: SolutionContext,
    deployment: str,
    planned: Iterable[PlannedStep],
    *,
    pin: VersionPins = None,
    settings: ReviewModel | None = None,
) -> PlanReview:
    """`build_review()` with the workspace's `spec.review` (`settings`, or read here), or its defaults."""
    if settings is None:
        settings = review_settings(context, deployment, pin=pin)
    ask = settings.ask_for_person if settings is not None and settings.ask_for_person is not None else None
    return build_review(deployment, planned, ask or ReviewAskForPersonModel())


# -- the summary ------------------------------------------------------------------------------------------------------


def _cell(text: str) -> str:
    return text.replace("|", "\\|")


def _code(text: str) -> str:
    return "`" + text.replace("`", "'") + "`"


def _other_cell(step: StepReview) -> str:
    if step.status == "no_plan_document":
        return f"no plan document ({step.tool})"
    if step.status == "unreadable":
        return "not reviewed: plan document unreadable"
    return ", ".join(f"{step.count(action)} {action}" for action in OTHER if step.count(action))


def render_markdown(review: PlanReview, *, version: str | None = None) -> str:
    """The summary a pipeline shows: the verdict, the counts table, then every destroy and replace.

    `version` is strata's, for the footer; omitted, the installed one.
    """
    version = version or get_version()
    lines = [f"## Plan review: {review.deployment}", ""]
    if review.required:
        lines.append(f"**A person should approve this plan** ({len(review.reasons)} reason(s)):")
        lines.append("")
        lines.extend(f"- {_cell(reason)}" for reason in review.reasons[:LISTED])
        if len(review.reasons) > LISTED:
            lines.append(f"- … and {len(review.reasons) - LISTED} more, in {REVIEW_JSON}")
    else:
        lines.append("No destroy, replace or watched resource: strata's rule asks for no approval.")
    lines.append("")
    if review.withheld:
        lines.append("The review is withheld: read the plan in the job's log before approving.")
    elif review.steps:
        lines.append("| Step | Tool | Create | Update | Replace | Destroy | Other |")
        lines.append("| --- | --- | ---: | ---: | ---: | ---: | --- |")
        for step in review.steps:
            if step.status == "reviewed":
                counts = [str(step.count(action)) for action in COUNTED]
            else:
                counts = ["—"] * len(COUNTED)
            lines.append(f"| {_cell(step.step)} | {_cell(step.tool)} | {' | '.join(counts)} | {_other_cell(step)} |")
    else:
        lines.append("No step was planned.")
    removed = [
        (step.step, change)
        for step in review.steps
        for change in step.changes
        if change.action in ("replace", "destroy")
    ]
    if removed:
        lines += ["", "### Replaced and destroyed", ""]
        for step_name, change in removed[:LISTED]:
            detail = _detail(change)
            lines.append(
                f"- **{change.action}** {_cell(step_name)}: {_code(change.address)}"
                + (f": {_cell(detail)}" if detail else "")
            )
        if len(removed) > LISTED:
            lines.append(f"- … and {len(removed) - LISTED} more, in {REVIEW_JSON}")
    lines += _ai_lines(review)
    if review.ai is None:
        lines += ["", f"<sub>Written by strata {version} from the saved plans. No AI was involved.</sub>", ""]
    else:
        lines += [
            "",
            f"<sub>Written by strata {version} from the saved plans; the AI review is a model's opinion and may be "
            "wrong. strata's counts and reasons above are not.</sub>",
            "",
        ]
    return "\n".join(lines)


def _ai_lines(review: PlanReview) -> list[str]:
    """The AI section, labelled as AI-written, or why there is none."""
    if review.ai is None:
        if review.ai_skipped is None:
            return []
        return ["", "### AI review", "", f"No AI review: {_cell(review.ai_skipped)}."]
    ai = review.ai
    lines = [
        "",
        "### AI review (advisory, AI-written)",
        "",
        f"Risk: **{ai.risk}**, by {_cell(ai.model)} through {_cell(ai.provider)} (integration {_cell(ai.integration)}).",
        "",
        _cell(ai.summary),
    ]
    if ai.notes:
        lines.append("")
        lines += [f"- {_cell(n.step)}: {_code(n.address)}: {_cell(n.note)}" for n in ai.notes[:LISTED]]
    if ai.dropped:
        lines += ["", f"{ai.dropped} note(s) about addresses not in the plan were left out."]
    return lines


def pipeline_outputs(review: PlanReview) -> dict[str, str]:
    """`required` and `reasons`, the outputs a pipeline turns into an approval. `reasons` is one line per reason."""
    reasons = list(review.reasons[:REASONS_LISTED])
    if len(review.reasons) > REASONS_LISTED:
        reasons.append(f"and {len(review.reasons) - REASONS_LISTED} more")
    return {"required": "true" if review.required else "false", "reasons": "\n".join(reasons)}


# -- the files --------------------------------------------------------------------------------------------------------


def discard_review(build_path: Path) -> None:
    """Remove an earlier review: one must never sit beside plans it did not read."""
    for name in (REVIEW_JSON, REVIEW_MARKDOWN):
        (build_path / name).unlink(missing_ok=True)


def _write(target: Path, text: str) -> None:
    temporary = target.with_name(f"{target.name}.tmp")
    temporary.write_text(text, encoding="utf-8")
    os.replace(temporary, target)


def write_review(review: PlanReview, build_path: Path, markdown: str) -> tuple[Path, Path]:
    """Write `_review.json` and `_review.md` (`markdown`, from `render_markdown()`) into the build path."""
    json_path = build_path / REVIEW_JSON
    markdown_path = build_path / REVIEW_MARKDOWN
    _write(json_path, json.dumps(review.to_dict(), indent=2, ensure_ascii=False) + "\n")
    _write(markdown_path, markdown)
    return json_path, markdown_path
