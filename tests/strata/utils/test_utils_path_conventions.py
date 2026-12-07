#!/usr/bin/env python3
"""Tests for path_conventions (docs/design/path-conventions.md)."""

import pytest

from strata.utils.path_conventions import (
    compile_pattern,
    fill_pattern,
    in_scope,
    layers_of,
    match_directory,
    match_filename,
    matches_segment_pattern,
    segment_tokens,
    split_directory_and_filename,
)

# ---------------------------------------------------------------------------
# in_scope()
# ---------------------------------------------------------------------------


def test_path_under_scope_prefix_is_in_scope():
    assert in_scope("customers/contoso/tenant.yaml", "customers/**") is True


def test_path_outside_scope_prefix_is_not_in_scope():
    assert in_scope("providers/westeurope.yaml", "customers/**") is False


def test_multi_segment_scope_prefix_is_respected():
    assert in_scope("deploy/hubs/hub1/spoke1/fabrikam/dev/deployment.yaml", "deploy/hubs/**") is True
    assert in_scope("deploy/control/dev/deployment.yaml", "deploy/hubs/**") is False


def test_scope_prefix_is_not_a_substring_match_of_a_different_directory():
    """'deploy/hub/**' must not match 'deploy/hubs/...' — startswith on the
    real prefix, not a loose substring check."""
    assert in_scope("deploy/hubs/hub1/spoke1/deployment.yaml", "deploy/hub/**") is False


# ---------------------------------------------------------------------------
# split_directory_and_filename()
# ---------------------------------------------------------------------------


def test_split_separates_directory_from_filename():
    assert split_directory_and_filename("customers/contoso/tenant.yaml") == ("customers/contoso", "tenant.yaml")


def test_split_with_no_slash_has_no_directory_component():
    """A document filed directly at the solution root — no real scope
    (always '<dir>/**') can ever match this, but the split still has a
    defined, non-crashing answer."""
    assert split_directory_and_filename("configuration.yaml") == ("", "configuration.yaml")


# ---------------------------------------------------------------------------
# match_directory()
# ---------------------------------------------------------------------------


def test_directory_pattern_matches_and_extracts_the_segment():
    match = match_directory("customers/contoso/tenant.yaml", "customers/{code}")
    assert match is not None
    assert match.group("code") == "contoso"


def test_directory_pattern_with_extra_depth_does_not_match():
    """The real, empirically-found v1 bug class: a file one directory too
    deep for its convention must be caught, not silently accepted."""
    match = match_directory("customers/contoso/nested/tenant.yaml", "customers/{code}")
    assert match is None


def test_directory_pattern_with_missing_depth_does_not_match():
    match = match_directory("customers/tenant.yaml", "customers/{code}")
    assert match is None


def test_directory_pattern_ignores_the_filename_entirely():
    """v1's own real hub-path/control-path shape: any filename is accepted
    under a matching directory when there's no filename_pattern at all."""
    match = match_directory("deploy/control/dev/deployment.yaml", "deploy/control/{control}")
    assert match is not None
    assert match.group("control") == "dev"
    match = match_directory("deploy/control/dev/anything-else.yaml", "deploy/control/{control}")
    assert match is not None
    assert match.group("control") == "dev"


def test_multiple_directory_captures_are_each_extracted():
    match = match_directory(
        "deploy/hubs/hub1/spoke1/fabrikam/dev/deployment.yaml",
        "deploy/hubs/{hub}/{spoke}/{customer}/{ring}",
    )
    assert match is not None
    assert match.groupdict() == {"hub": "hub1", "spoke": "spoke1", "customer": "fabrikam", "ring": "dev"}


def test_a_directory_capture_never_matches_across_a_slash():
    """{code} is [^/]+ — it cannot absorb an extra path segment."""
    match = match_directory("customers/contoso/extra/tenant.yaml", "customers/{code}")
    assert match is None


def test_directory_pattern_can_be_a_pure_literal_with_no_capture():
    """provider-path's real shape: the directory has no capture at all —
    the capture lives entirely in the filename."""
    match = match_directory("providers/westeurope.yaml", "providers")
    assert match is not None
    assert match.groupdict() == {}


# ---------------------------------------------------------------------------
# match_filename()
# ---------------------------------------------------------------------------


def test_filename_pattern_matches_a_literal():
    assert match_filename("customers/contoso/tenant.yaml", "tenant.yaml") is not None
    assert match_filename("customers/contoso/config.yaml", "tenant.yaml") is None


def test_literal_dot_in_filename_pattern_is_escaped_not_treated_as_regex_wildcard():
    """'tenant.yaml' must not match 'tenantXyaml' — the '.' is literal."""
    assert match_filename("customers/contoso/tenantXyaml", "tenant.yaml") is None
    assert match_filename("customers/contoso/tenant.yaml", "tenant.yaml") is not None


def test_filename_pattern_can_capture_with_no_directory_capture():
    """provider-path's real shape: {region} lives entirely in the filename."""
    match = match_filename("providers/westeurope.yaml", "{region}.yaml")
    assert match is not None
    assert match.group("region") == "westeurope"


def test_filename_pattern_does_not_see_the_directory():
    """A directory-shaped mismatch must not be caught by match_filename() —
    that's match_directory()'s job."""
    match = match_filename("providers/azure/westeurope.yaml", "{region}.yaml")
    assert match is not None  # only the bare filename is considered
    assert match.group("region") == "westeurope"


# ---------------------------------------------------------------------------
# compile_pattern() / matches_segment_pattern()
# ---------------------------------------------------------------------------


def test_compile_pattern_returns_a_reusable_compiled_regex():
    compiled = compile_pattern("{region}.yaml")
    assert compiled.match("westeurope.yaml").group("region") == "westeurope"
    assert compiled.match("azure/westeurope.yaml") is None


def test_matches_segment_pattern_true_and_false():
    assert matches_segment_pattern("^[a-z]{3}$", "dev") is True
    assert matches_segment_pattern("^[a-z]{3}$", "development") is False


# ---------------------------------------------------------------------------
# fill_pattern()
# ---------------------------------------------------------------------------


def test_fill_pattern_substitutes_a_single_token():
    assert (
        fill_pattern("assets/contoso/{deploy_tier}/openapi", {"deploy_tier": "prod"}) == "assets/contoso/prod/openapi"
    )


def test_fill_pattern_substitutes_multiple_tokens():
    template = "assets/{customer}/{region}/{deploy_tier}/openapi"
    values = {"customer": "contoso", "region": "northeurope", "deploy_tier": "prod"}
    assert fill_pattern(template, values) == "assets/contoso/northeurope/prod/openapi"


def test_fill_pattern_with_no_tokens_returns_the_template_unchanged():
    assert fill_pattern("assets/openapi", {}) == "assets/openapi"
    assert fill_pattern("assets/openapi", {"unused": "value"}) == "assets/openapi"


def test_fill_pattern_raises_on_unknown_token():
    with pytest.raises(ValueError, match=r"Unknown token '\{deploy_tier\}'"):
        fill_pattern("assets/{deploy_tier}/openapi", {})


def test_fill_pattern_ignores_extra_values_not_referenced_by_the_template():
    assert fill_pattern("assets/{customer}/openapi", {"customer": "contoso", "region": "northeurope"}) == (
        "assets/contoso/openapi"
    )


# ---------------------------------------------------------------------------
# segment_tokens()
# ---------------------------------------------------------------------------


def test_segment_tokens_returns_every_token_in_order():
    assert segment_tokens("assets/{customer}/{region}/{deploy_tier}/openapi") == [
        "customer",
        "region",
        "deploy_tier",
    ]


def test_segment_tokens_returns_empty_list_for_a_template_with_no_tokens():
    assert segment_tokens("assets/openapi") == []


# ---------------------------------------------------------------------------
# layers_of()
# ---------------------------------------------------------------------------

_CONVENTIONS = [
    ("hub-wide", "deploy/hubs/**", "deploy/hubs/{hub}"),
    ("ring-path", "deploy/hubs/**", "deploy/hubs/{hub}/{project}/{ring}"),
    ("ring-again", "deploy/hubs/**", "deploy/hubs/{zone}/{customer}/{stage}"),
    ("tenant-path", "customers/**", "customers/{code}"),
]


def test_layers_of_takes_the_convention_with_the_most_captures_in_pattern_order():
    assert layers_of("deploy/hubs/eu/p01/prd/api.yaml", _CONVENTIONS) == (
        "ring-path",
        {"hub": "eu", "project": "p01", "ring": "prd"},
    )


def test_layers_of_a_shallower_directory_matches_the_shallower_convention():
    assert layers_of("deploy/hubs/eu/env.yaml", _CONVENTIONS) == ("hub-wide", {"hub": "eu"})


def test_layers_of_reads_directory_captures_only():
    assert layers_of("customers/contoso/tenant.yaml", _CONVENTIONS) == ("tenant-path", {"code": "contoso"})


@pytest.mark.parametrize("relative", ["stacks/api/deployment.yaml", "deploy/hubs/eu/p01/api.yaml", "strata.yaml"])
def test_layers_of_is_none_outside_every_scope_or_when_nothing_matches(relative):
    assert layers_of(relative, _CONVENTIONS) is None
