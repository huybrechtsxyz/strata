#!/usr/bin/env python3
"""The plan review's settings (docs/design/ai-output-review.md, P2 and P4).

`WorkspaceSpecModel.review`. Not a `*_policy`: it never passes or fails a command; it says when a person should look
at a plan before it is applied, and the pipeline turns that into an approval.
"""

from typing import Annotated, ClassVar, Literal

from pydantic import Field, model_validator

from strata.models.common_models import PlatformBaseModel, PlatformKind, PlatformName
from strata.models.reference_fields import References

#: The AI's risk levels, lowest first.
RISKS: tuple[str, ...] = ("low", "medium", "high")


class ReviewAskForPersonModel(PlatformBaseModel):
    """When `deploy plan --summary` sets the `required` output: a person should approve this plan before it is
    applied. A plan document strata cannot read always sets it.

    Design notes:
    D9 of docs/design/ai-output-review.md: strata's deterministic rule (P2) and the AI's threshold (P4).
    """

    destroy: bool = Field(default=True, description="A resource the plan destroys sets `required`")
    replace: bool = Field(
        default=True, description="A resource the plan replaces (destroys and creates again) sets `required`"
    )
    patterns: list[Annotated[str, Field(min_length=1)]] | None = Field(
        default=None,
        description="Shell-style patterns (`azurerm_postgresql_*`, `module.network.*`). Any change to a resource "
        "whose type or address matches one sets `required`, an update included.",
    )
    ai_risk: Literal["low", "medium", "high"] | None = Field(
        default="high",
        description="With `integration`: the AI's risk at or above this sets `required`. `null`: the AI never sets "
        "it. The AI can only add a reason, never remove one of strata's.",
    )
    when_unavailable: Literal["continue", "ask"] = Field(
        default="continue",
        description="With `integration`: when the AI gives no review (no credential, an outage, a refusal, an "
        "invalid answer). `continue` leaves `required` to strata's rule; `ask` sets it.",
    )


class ReviewModel(PlatformBaseModel):
    """The summary `deploy plan --summary` writes: what each Terraform plan creates, updates, replaces and destroys,
    with Terraform's reason for each replace and destroy, and whether a person should approve the plan. With
    `integration`, a model adds an advisory section: a risk, a summary and a note per replace and destroy.

    Design notes:
    docs/design/ai-output-review.md. Omitted, `--summary` uses the defaults below, without AI.
    """

    schema_rules: ClassVar[tuple[str, ...]] = (
        "`readme: true` needs `integration`.",
        "`explain_failures: true` needs `integration` or `explain_integration`.",
        "`instructions` names each file once.",
    )

    ask_for_person: ReviewAskForPersonModel | None = Field(
        default=None, description="When the summary asks for a person. Omitted: every destroy and every replace."
    )
    integration: Annotated[PlatformName, References(PlatformKind.INTEGRATION)] | None = Field(
        default=None,
        description="An integration document with the `review` capability (`type: claude` or `copilot`) that writes "
        "the AI section. Omitted: no AI. Only names are sent, never a value, after strata masks every secret value "
        "the run knows.",
    )
    instructions: (
        Annotated[str, Field(min_length=1)]
        | Annotated[list[Annotated[str, Field(min_length=1)]], Field(min_length=1)]
        | None
    ) = Field(
        default=None,
        description="A text file in the solution, relative to its root, or a list of them, with your team's guidance "
        "for the AI (what is risky here, the words you use, the language to write in). A list is joined in the "
        "order given, one blank line between two files: name the guidance every workspace shares first, then this "
        "one's own. Plain UTF-8 text, at most 8 KB for the joined text; strata adds it to its own prompt, never in "
        "place of it, and records each file's SHA-256 with the review. `strata validate` checks every file.",
    )
    readme: bool = Field(
        default=False,
        description="With `integration`: the deployment README a git audit sink keeps (`readme: true` on the sink) "
        "gets an AI paragraph on what changed since the previous deploy. One call per successful deploy that "
        "changes a pin, from the pin keys and values, the plan review's reasons and risk, and the failed attempts "
        "between the two deploys; kept in the deploy's record as `_changes.json`.",
    )

    explain_failures: bool = Field(
        default=False,
        description="A failed or partial `deploy run`, `deploy apply` or `deploy destroy` gets an AI explanation: the "
        "probable cause, the recorded error lines that show it, and what to check. Read from the run's audit record "
        "only (the failed steps' errors, with the end of the tool's output, secrets masked); shown on the console "
        "and the job summary, and kept in the record as `_explain.md`. One call per failed run; never changes the "
        "exit code.",
    )
    explain_integration: Annotated[PlatformName, References(PlatformKind.INTEGRATION)] | None = Field(
        default=None,
        description="With `explain_failures`: the `review` integration that explains failures, when it should not "
        "be `integration`; for example a reasoning model (Opus, `effort: high`) here and a fast one for summaries. "
        "Omitted: `integration`.",
    )

    @property
    def instruction_paths(self) -> tuple[str, ...]:
        """`instructions` as a list, in order: one file is a list of one; none is empty."""
        if self.instructions is None:
            return ()
        if isinstance(self.instructions, str):
            return (self.instructions,)
        return tuple(self.instructions)

    @model_validator(mode="after")
    def _instructions_once_each(self) -> "ReviewModel":
        paths = self.instruction_paths
        repeated = sorted({path for path in paths if paths.count(path) > 1})
        if repeated:
            raise ValueError(f"review.instructions names {', '.join(repr(p) for p in repeated)} more than once")
        return self

    @model_validator(mode="after")
    def _ai_needs_integration(self) -> "ReviewModel":
        if self.readme and self.integration is None:
            raise ValueError("review.readme needs review.integration: the paragraph is written by that integration")
        if self.explain_failures and self.integration is None and self.explain_integration is None:
            raise ValueError("review.explain_failures needs review.integration or review.explain_integration")
        return self
