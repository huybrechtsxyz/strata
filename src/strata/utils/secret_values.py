#!/usr/bin/env python3
"""The secret values one deploy run knows, to mask them out of text and to prove a text holds none of them.

`deploy_run()` fills one set as it resolves values, runs the security gates and collects sensitive step outputs, and
masks every streamed line with it. The plan review (docs/design/ai-output-review.md, P3) uses the same set: it masks
the review's names and checks the payload before anything is published or sent (`found_in()`, the canary).

Matching is on the value, the opposite of `logging/redaction.py`, which matches key names: here the keys are gone and
only text is left.
"""

import base64
import json
from collections.abc import Iterable, Iterator

#: Shorter values are neither masked nor searched: replacing a 3-character secret everywhere would corrupt unrelated
#: text, and finding it would be noise. GitHub Actions' log masking makes the same trade.
MIN_SECRET_LENGTH = 6

MASK = "***"


def _forms(value: str) -> Iterator[str]:
    """`value` as it may appear in a text: as written, escaped inside a JSON string, and base64-encoded."""
    yield value
    escaped = json.dumps(value, ensure_ascii=False)[1:-1]
    if escaped != value:
        yield escaped
    encoded = base64.b64encode(value.encode("utf-8")).decode("ascii")
    yield encoded
    if encoded.rstrip("=") != encoded:
        yield encoded.rstrip("=")


class SecretValues:
    """A set of secret values, each at least `MIN_SECRET_LENGTH` characters; shorter ones are ignored."""

    def __init__(self, values: Iterable[str] = ()) -> None:
        self._values: set[str] = set()
        #: Longest first, rebuilt on `add()`: `redact()` runs on every streamed line of a deploy.
        self._ordered: list[str] = []
        self.update(values)

    def add(self, value: str) -> None:
        if len(value) >= MIN_SECRET_LENGTH and value not in self._values:
            self._values.add(value)
            self._ordered = sorted(self._values, key=len, reverse=True)

    def update(self, values: Iterable[str]) -> None:
        for value in values:
            self.add(value)

    def __len__(self) -> int:
        return len(self._values)

    def __iter__(self) -> Iterator[str]:
        """The values, longest first: one set joins another with `update()`."""
        return iter(self._ordered)

    def __contains__(self, value: object) -> bool:
        return value in self._values

    def redact(self, text: str) -> str:
        """`text` with every value replaced by `***`, the longest first so one value inside another is masked whole."""
        for value in self._ordered:
            text = text.replace(value, MASK)
        return text

    def found_in(self, text: str) -> int:
        """How many of the values `text` still holds, as written, JSON-escaped or base64-encoded. Never which."""
        return sum(1 for value in self._values if any(form in text for form in _forms(value)))
