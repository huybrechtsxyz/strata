#!/usr/bin/env python3
"""What a `review` integration is asked, and what it answers (docs/design/ai-output-review.md, "The review engine").

Provider-neutral on purpose: the engine builds one `ReviewRequest` and reads one `ReviewAnswer`, whichever model
answers. The prompt, the reduced and redacted content and the schema are the engine's; an integration only sends
them and returns what came back. Validating the answer against `schema` is the engine's job too, so a provider that
cannot enforce a schema still works.
"""

from collections.abc import Mapping
from dataclasses import dataclass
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
    """

    data: Mapping[str, Any]
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
