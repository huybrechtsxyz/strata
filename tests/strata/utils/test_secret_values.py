#!/usr/bin/env python3
"""`SecretValues`: masking secret values out of text, and finding them in it."""

import base64
import json

from strata.utils.secret_values import MIN_SECRET_LENGTH, SecretValues


def test_short_values_are_ignored():
    secrets = SecretValues(["abc", "x" * MIN_SECRET_LENGTH])

    assert len(secrets) == 1
    assert "abc" not in secrets
    assert secrets.redact("abc xxxxxx") == "abc ***"


def test_the_longest_value_is_masked_first():
    secrets = SecretValues(["secret", "secret-and-more"])

    assert secrets.redact("a secret-and-more b") == "a *** b"


def test_found_in_counts_values_never_names_them():
    secrets = SecretValues(["alpha-value", "beta-value"])

    assert secrets.found_in("alpha-value and beta-value and alpha-value") == 2
    assert secrets.found_in("nothing here") == 0


def test_found_in_sees_a_json_escaped_value():
    secrets = SecretValues(['pa"ss\\word'])
    text = json.dumps({"k": 'pa"ss\\word'})

    assert 'pa"ss\\word' not in text
    assert secrets.found_in(text) == 1


def test_found_in_sees_a_base64_value_with_or_without_padding():
    secrets = SecretValues(["hunter2-x"])
    encoded = base64.b64encode(b"hunter2-x").decode()

    assert secrets.found_in(f"data: {encoded}") == 1
    assert secrets.found_in(f"data: {encoded.rstrip('=')}") == 1


def test_a_value_added_later_is_masked_longest_first_too():
    secrets = SecretValues(["secret"])
    secrets.add("secret-and-more")
    secrets.add("secret")

    assert len(secrets) == 2
    assert secrets.redact("secret-and-more secret") == "*** ***"


def test_an_empty_set_changes_nothing():
    assert SecretValues().redact("text") == "text"
    assert SecretValues().found_in("text") == 0
