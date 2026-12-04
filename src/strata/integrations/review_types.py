#!/usr/bin/env python3
"""What a `review` integration is asked, and what it answers (docs/design/ai-output-review.md, "The integrations").

Provider-neutral on purpose: the engine builds one `ReviewRequest` and reads one `ReviewAnswer`, whichever model
answers. The prompt, the reduced and redacted content and the schema are the engine's; an integration only sends
them and returns what came back. Validating the answer against `schema` is the engine's job too, so a provider that
cannot enforce a schema still works.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class ReviewRequest:
    """One review call.

    Attributes:
        system: The prompt: strata's frame with the team's instructions.
        content: The reduced, redacted input, usually JSON. Never holds a secret value.
        schema: The JSON schema the answer must match.
        max_output_tokens: The most the model may write.
    """

    system: str
    content: str
    schema: Mapping[str, Any]
    max_output_tokens: int = 4096


@dataclass(frozen=True)
class ReviewAnswer:
    """What the model answered, parsed but not yet validated against the request's schema.

    Attributes:
        data: The answer as parsed JSON.
        model: The model that answered, as the provider names it.
        input_tokens: Tokens read, as the provider counts them; 0 when it does not say.
        output_tokens: Tokens written; 0 when the provider does not say.
        usage: What the call was billed in units other than tokens, for the log only: the Copilot CLI's
            `premium_requests` and `ai_units`. Empty for a provider that bills by token.
    """

    data: Mapping[str, Any]
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    usage: Mapping[str, float] = field(default_factory=dict)
