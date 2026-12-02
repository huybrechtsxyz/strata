#!/usr/bin/env python3
"""The plan review's settings (docs/work/ai-output-review.md, P2).

`WorkspaceSpecModel.review`. Not a `*_policy`: it never passes or fails a command; it says when a person should look
at a plan before it is applied, and the pipeline turns that into an approval.
"""

from typing import Annotated

from pydantic import Field

from strata.models.common_models import PlatformBaseModel


class ReviewAskForPersonModel(PlatformBaseModel):
    """When `deploy plan --summary` sets the `required` output: a person should approve this plan before it is
    applied. A plan document strata cannot read always sets it.

    Design notes:
    strata's own, deterministic part of D9. The AI's threshold joins it in P4.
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


class ReviewModel(PlatformBaseModel):
    """The summary `deploy plan --summary` writes: what each Terraform plan creates, updates, replaces and destroys,
    with Terraform's reason for each replace and destroy, and whether a person should approve the plan.

    Design notes:
    docs/work/ai-output-review.md. Omitted, `--summary` uses the defaults below.
    """

    ask_for_person: ReviewAskForPersonModel | None = Field(
        default=None, description="When the summary asks for a person. Omitted: every destroy and every replace."
    )
