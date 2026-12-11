#!/usr/bin/env python3
"""The digest of a `kind: version` document: one value that says which pins it chooses.

`strata version digest NAME` prints it, so a build record can state exactly which document a build used
(docs/config/version.md, "Digest").

What it covers, and only that: `meta.name` and each pin's `version`, grouped by category and target. A pin's
`status`, `reason`, `available` and `reviewed`, `spec.description` and `spec.promotion` explain or place a document;
they do not choose a value, so changing them keeps the digest. It is computed from the parsed document, after the
`target: 1.2` shorthand is expanded, so comments, key order, quoting, line endings and the shorthand itself never
change it, and an empty category is the same as an absent one.

The bytes hashed are the RFC 8785 (JSON Canonicalization Scheme) form of `{"name": ..., "pins": {category: {target:
version}}}`. Every value is a string, so the scheme reduces to: keys sorted by their UTF-16 code units, no whitespace,
and strings escaped as `json.dumps(ensure_ascii=False)` escapes them, which matches RFC 8785's rules for strings.

The scheme is a promise: a digest stated in a build record must still match years later. Changing what it covers
means a new scheme with a new prefix, never a silent change to this one; the tests pin known values.
"""

import hashlib
import json
from typing import Any

from strata.models.version_model import VersionModel

DIGEST_PREFIX = "sha256:"


def _utf16_key(key: str) -> bytes:
    """RFC 8785 sorts object keys by their UTF-16 code units, not by code points as Python does."""
    return key.encode("utf-16-be")


def _canonical(value: Any) -> str:
    """The RFC 8785 form of a tree of dicts and strings, the only types the digest payload holds."""
    if isinstance(value, dict):
        members = (
            f"{json.dumps(key, ensure_ascii=False)}:{_canonical(value[key])}" for key in sorted(value, key=_utf16_key)
        )
        return "{" + ",".join(members) + "}"
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    raise TypeError(f"The version digest holds only objects and strings, not {type(value).__name__}.")


def digest_payload(version: VersionModel) -> dict[str, Any]:
    """What the digest covers: the document's name and its pins' values, by category and target."""
    pins: dict[str, dict[str, str]] = {}
    for category, target, pin in version.spec.pins.iter_pins():
        pins.setdefault(category, {})[target] = pin.version
    return {"name": version.meta.name, "pins": pins}


def version_digest(version: VersionModel) -> str:
    """The document's digest, `sha256:<64 hex>`."""
    canonical = _canonical(digest_payload(version)).encode("utf-8")
    return DIGEST_PREFIX + hashlib.sha256(canonical).hexdigest()
