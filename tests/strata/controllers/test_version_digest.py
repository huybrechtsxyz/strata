#!/usr/bin/env python3
"""Tests for the version document digest (`version_digest.py`)."""

import hashlib

import pytest
import yaml

from strata.controllers.version_digest import digest_payload, version_digest
from strata.models.version_model import VersionModel


def _version(text: str) -> VersionModel:
    return VersionModel.model_validate(yaml.safe_load(text))


RELEASE = """apiVersion: strata.huybrechts.xyz/v2
kind: version
meta:
  name: datahub-20260930-8
spec:
  pins:
    artifacts:
      datahub-api: env_20260930.8@sha256:9f2c
      datahub-admin-app: env_20260930.8@sha256:07ab
    remotes:
      iac: v2.3.0
"""

# The scheme is a promise: a digest written into a build record must still match years later. If this value has to
# change, the scheme changed, and that needs a new prefix, not a new expected value.
RELEASE_DIGEST = (
    "sha256:"
    + hashlib.sha256(
        b'{"name":"datahub-20260930-8","pins":{"artifacts":{"datahub-admin-app":"env_20260930.8@sha256:07ab",'
        b'"datahub-api":"env_20260930.8@sha256:9f2c"},"remotes":{"iac":"v2.3.0"}}}'
    ).hexdigest()
)


def test_the_digest_is_the_sha256_of_the_canonical_name_and_pins():
    assert version_digest(_version(RELEASE)) == RELEASE_DIGEST


def test_the_digest_is_a_known_value():
    """Pinned as a literal, so a change to the scheme cannot pass by changing both sides of the comparison."""
    assert RELEASE_DIGEST == "sha256:7be1cbd71800e44b06a5adc2666ad9a508f771ec59571f76d4f81d2b15d084a3"


@pytest.mark.parametrize(
    "variant",
    [
        # comments, key order and quoting
        RELEASE.replace("    remotes:\n      iac: v2.3.0\n", "").replace(
            "  pins:\n", "  pins:\n    remotes:\n      iac: 'v2.3.0'  # the IaC remote\n"
        ),
        # the shorthand expanded
        RELEASE.replace("iac: v2.3.0", "iac: {version: v2.3.0}"),
        # what explains a pin rather than choosing it
        RELEASE.replace(
            "iac: v2.3.0",
            "iac: {version: v2.3.0, status: held, reason: waiting on a fix, available: v2.4.0, reviewed: 2026-12-01}",
        ),
        RELEASE.replace("spec:\n", "spec:\n  description: signed off 2026-10-01\n"),
        RELEASE.replace("spec:\n", "spec:\n  promotion: {ring: qas, order: 2}\n"),
        # an empty category is the same as an absent one
        RELEASE.replace("  pins:\n", "  pins:\n    images: {}\n"),
        # line endings
        RELEASE.replace("\n", "\r\n"),
    ],
    ids=["format", "shorthand", "pin-notes", "description", "promotion", "empty-category", "crlf"],
)
def test_what_does_not_choose_a_value_does_not_change_the_digest(variant):
    assert version_digest(_version(variant)) == RELEASE_DIGEST


@pytest.mark.parametrize(
    "variant",
    [
        RELEASE.replace("name: datahub-20260930-8", "name: datahub-20260930-9"),
        RELEASE.replace("@sha256:9f2c", "@sha256:9f2d"),
        RELEASE.replace("    remotes:\n      iac: v2.3.0\n", ""),
        RELEASE.replace("    remotes:\n", "    assets:\n"),
        RELEASE.replace("datahub-admin-app:", "datahub-admin:"),
    ],
    ids=["name", "value", "pin-removed", "category", "target"],
)
def test_what_chooses_a_value_changes_the_digest(variant):
    assert version_digest(_version(variant)) != RELEASE_DIGEST


def test_the_payload_holds_only_the_name_and_the_pin_values():
    assert digest_payload(_version(RELEASE)) == {
        "name": "datahub-20260930-8",
        "pins": {
            "artifacts": {
                "datahub-api": "env_20260930.8@sha256:9f2c",
                "datahub-admin-app": "env_20260930.8@sha256:07ab",
            },
            "remotes": {"iac": "v2.3.0"},
        },
    }


def test_a_document_without_pins_has_a_digest_of_its_name_alone():
    empty = "apiVersion: strata.huybrechts.xyz/v2\nkind: version\nmeta:\n  name: dev\nspec:\n  pins: {}\n"
    assert version_digest(_version(empty)) == "sha256:" + hashlib.sha256(b'{"name":"dev","pins":{}}').hexdigest()


def test_keys_sort_by_utf16_code_units_as_rfc_8785_says():
    """U+1F600 sorts before U+FF61 in UTF-16 (0xD83D < 0xFF61), after it by code point, as Python sorts."""
    from strata.controllers.version_digest import _canonical

    assert _canonical({"\U0001f600": "a", "\uff61": "b"}) == '{"\U0001f600":"a","\uff61":"b"}'


def test_strings_are_escaped_as_rfc_8785_escapes_them():
    from strata.controllers.version_digest import _canonical

    assert _canonical({"k": 'a"b\\c\n\x01é'}) == '{"k":"a\\"b\\\\c\\n\\u0001é"}'
