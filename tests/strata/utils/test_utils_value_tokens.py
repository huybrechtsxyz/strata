#!/usr/bin/env python3
"""Tests for `value_tokens.resolve_value_tokens()`/`resolve_value_tokens_in_mapping()`
— the deploy-time Value token resolver (docs/design/value-token-resolution.md,
docs/design/deploy-command.md)."""

import pytest

from strata.utils.value_tokens import (
    DEPLOYMENT_TEMPLATE_KEYS,
    DEPLOYMENT_TOKEN_KEYS,
    VALUE_TOKEN_PATTERN,
    deployment_template_values,
    deployment_token_values,
    escape_path_segment,
    extract_value_tokens,
    find_malformed_value_tokens,
    has_value_tokens,
    is_deployment_token_key,
    referenced_output_keys,
    resolve_value_tokens,
    resolve_value_tokens_in_mapping,
    resolve_value_tokens_renaming_secrets,
    resolve_value_tokens_tracking_secrets,
    split_path,
    strip_escaped_value_tokens,
    validate_value_tokens,
)


def test_resolve_value_tokens_replaces_a_single_token():
    assert resolve_value_tokens("${var:REGION}", {"REGION": "westeurope"}) == "westeurope"


def test_resolve_value_tokens_replaces_multiple_tokens_in_one_string():
    result = resolve_value_tokens(
        "postgres://${var:HOST}/${secret:DB_PASS}",
        {"HOST": "db.internal", "DB_PASS": "hunter2"},
    )
    assert result == "postgres://db.internal/hunter2"


def test_resolve_value_tokens_ignores_kind_prefix_only_key_matters():
    """var/secret/feature only matter to the token's author — resolution reads key only."""
    assert resolve_value_tokens("${feature:ENABLE_X}", {"ENABLE_X": "true"}) == "true"
    assert resolve_value_tokens("${secret:ENABLE_X}", {"ENABLE_X": "true"}) == "true"


def test_resolve_value_tokens_plain_literal_passes_through_unchanged():
    assert resolve_value_tokens("cdn-feeds.acme.com", {}) == "cdn-feeds.acme.com"


def test_resolve_value_tokens_raises_on_unresolved_key():
    with pytest.raises(ValueError, match="did not resolve to a value"):
        resolve_value_tokens("${var:MISSING}", {})


def test_resolve_value_tokens_matches_extract_value_tokens_keys():
    """Sanity check both functions agree on what a token's key is."""
    text = "${var:tf_state_resource_group}"
    (kind, key) = extract_value_tokens(text)[0]
    assert kind == "var"
    assert resolve_value_tokens(text, {key: "rg-prod"}) == "rg-prod"


def test_resolve_value_tokens_in_mapping_resolves_flat_string_values():
    """Real shape: provisioner.backend.configuration's real values (config-repo)."""
    data = {
        "resource_group_name": "${var:tf_state_resource_group}",
        "storage_account_name": "${var:tf_state_storage_account}",
        "use_azuread_auth": "true",
    }
    values = {"tf_state_resource_group": "rg-int", "tf_state_storage_account": "stint001"}
    resolved = resolve_value_tokens_in_mapping(data, values)
    assert resolved == {
        "resource_group_name": "rg-int",
        "storage_account_name": "stint001",
        "use_azuread_auth": "true",
    }


def test_resolve_value_tokens_in_mapping_recurses_into_nested_dicts_and_lists():
    data = {
        "nested": {"key": "${var:REGION}"},
        "list": ["${var:REGION}", "literal"],
    }
    resolved = resolve_value_tokens_in_mapping(data, {"REGION": "westeurope"})
    assert resolved == {"nested": {"key": "westeurope"}, "list": ["westeurope", "literal"]}


def test_resolve_value_tokens_in_mapping_passes_through_non_string_leaves():
    data = {"count": 3, "enabled": True, "nothing": None}
    assert resolve_value_tokens_in_mapping(data, {}) == data


def test_resolve_value_tokens_in_mapping_raises_on_unresolved_key():
    with pytest.raises(ValueError, match="did not resolve to a value"):
        resolve_value_tokens_in_mapping({"key": "${secret:MISSING}"}, {})


def test_malformed_token_still_rejected_by_validate_value_tokens_first():
    """resolve_value_tokens() assumes Phase 1 syntax validation already ran —
    confirm a malformed token is still caught upstream, not silently ignored."""
    with pytest.raises(ValueError, match="Malformed Value token"):
        validate_value_tokens("${vars:region}")


# ---------------------------------------------------------------------------
# Escape syntax ($${...}) — docs/design/value-token-resolution.md
# ---------------------------------------------------------------------------


def test_strip_escaped_value_tokens_removes_escaped_span():
    assert strip_escaped_value_tokens("$${TOKEN}") == ""


def test_strip_escaped_value_tokens_leaves_surrounding_text_and_real_tokens_alone():
    result = strip_escaped_value_tokens("prefix-$${TOKEN}-${var:REGION}-suffix")
    assert result == "prefix--${var:REGION}-suffix"


def test_strip_escaped_value_tokens_plain_literal_passes_through_unchanged():
    assert strip_escaped_value_tokens("cdn-feeds.acme.com") == "cdn-feeds.acme.com"


def test_find_malformed_value_tokens_ignores_escaped_candidates():
    """Gatus's real case (.v2-haven): a chart's own '${TOKEN}' placeholder,
    escaped, must not be flagged — that's the entire point of the escape."""
    assert find_malformed_value_tokens("$${TOKEN}") == []


def test_find_malformed_value_tokens_still_catches_an_unescaped_bare_token():
    assert find_malformed_value_tokens("${TOKEN}") == ["${TOKEN}"]


def test_find_malformed_value_tokens_accepts_well_formed_real_tokens():
    assert find_malformed_value_tokens("${var:region}") == []


def test_validate_value_tokens_accepts_an_escaped_literal():
    """Doesn't raise — an escaped '${...}' is never a candidate at all."""
    validate_value_tokens("$${TOKEN}")


def test_has_value_tokens_is_false_for_an_escape_only_string():
    assert has_value_tokens("$${TOKEN}") is False


def test_has_value_tokens_is_true_when_a_real_token_remains_alongside_an_escape():
    assert has_value_tokens("$${TOKEN}-${var:REGION}") is True


def test_extract_value_tokens_ignores_an_escaped_span_entirely():
    """Without escape-awareness, an unanchored match would find '${var:x}'
    inside '$${var:x}' and wrongly treat an intentional literal as a real
    token needing resolution — the exact bug found validating this design."""
    assert extract_value_tokens("$${var:x}") == []


def test_extract_value_tokens_finds_a_real_token_alongside_an_escaped_one():
    result = extract_value_tokens("$${TOKEN}-${var:REGION}")
    assert result == [("var", "REGION")]


def test_resolve_value_tokens_unescapes_an_escaped_literal_without_looking_it_up():
    """The exact bug found validating this design: an unanchored real-token
    match would otherwise find '${TOKEN}' inside '$${TOKEN}' and try to
    resolve it, even though no such key was ever provided."""
    assert resolve_value_tokens("$${TOKEN}", {}) == "${TOKEN}"


def test_resolve_value_tokens_resolves_a_real_token_alongside_an_escaped_one():
    result = resolve_value_tokens("$${TOKEN}-${var:REGION}", {"REGION": "westeurope"})
    assert result == "${TOKEN}-westeurope"


# ---------------------------------------------------------------------------
# ${value:kind.name.path} — docs/design/cross-document-value-references.md's
# 5th token kind, Phase 2: syntax recognition only, no existence/resolution
# check yet (that's Phase 3+, `value_controller.py`, not this module).
# ---------------------------------------------------------------------------


def test_extract_value_tokens_recognizes_a_value_kind_token():
    assert extract_value_tokens("${value:tenant.contoso.meta.name}") == [("value", "tenant.contoso.meta.name")]


def test_find_malformed_value_tokens_accepts_a_well_formed_value_token():
    assert find_malformed_value_tokens("${value:tenant.contoso.meta.name}") == []


def test_validate_value_tokens_accepts_a_well_formed_value_token():
    """Doesn't raise — '${value:...}' is syntactically well-formed like any
    other kind, even though nothing resolves it yet."""
    validate_value_tokens("${value:tenant.contoso.meta.name}")


def test_extract_value_tokens_accepts_a_bare_single_segment_value_token():
    """Deliberately NOT a Phase 1 malformed-token error: the regex's `key`
    group doesn't parse `kind.name.path` internally, only Phase 3's resolver
    does — a missing `name`/`path` surfaces later as
    `value_reference_invalid_path`, not here."""
    assert extract_value_tokens("${value:onlyonesegment}") == [("value", "onlyonesegment")]
    assert find_malformed_value_tokens("${value:onlyonesegment}") == []


# ---------------------------------------------------------------------------
# referenced_output_keys() — docs/design/output-declarations.md Phase 1, the
# per-step output pre-flight check's key-extraction helper.
# ---------------------------------------------------------------------------


def test_referenced_output_keys_empty_payload_returns_empty_set():
    assert referenced_output_keys({}) == set()
    assert referenced_output_keys([]) == set()
    assert referenced_output_keys("no tokens here") == set()


def test_referenced_output_keys_finds_a_single_key_in_a_flat_string():
    assert referenced_output_keys("${output:provision_infra.vm_ip}") == {"provision_infra.vm_ip"}


def test_referenced_output_keys_finds_keys_nested_in_dicts_and_lists():
    payload = {
        "backend": {
            "resource_group_name": "${output:provision_infra.rg_name}",
            "tags": ["static", "${output:provision_infra.env_tag}"],
        },
        "other": "literal",
    }
    assert referenced_output_keys(payload) == {"provision_infra.rg_name", "provision_infra.env_tag"}


def test_referenced_output_keys_ignores_non_output_token_kinds():
    payload = {
        "a": "${var:REGION}",
        "b": "${secret:DB_PASSWORD}",
        "c": "${feature:ENABLE_X}",
        "d": "${value:tenant.contoso.meta.name}",
        "e": "${output:provision_infra.vm_ip}",
    }
    assert referenced_output_keys(payload) == {"provision_infra.vm_ip"}


def test_referenced_output_keys_deduplicates_a_repeated_key():
    payload = ["${output:provision_infra.vm_ip}", "${output:provision_infra.vm_ip}"]
    assert referenced_output_keys(payload) == {"provision_infra.vm_ip"}


def test_referenced_output_keys_handles_scalar_non_string_leaves():
    """Ints/bools/None leaves (real passthrough payload shapes) are simply
    not strings — walked without error, contribute no keys."""
    payload = {"count": 3, "enabled": True, "note": None, "url": "${output:step1.endpoint}"}
    assert referenced_output_keys(payload) == {"step1.endpoint"}


def test_resolve_value_tokens_raises_on_an_unresolved_value_token():
    """This low-level function has no special knowledge of `value:`'s own
    `(kind, name)`-lookup semantics — that resolution happens upstream, in
    `resolve_values()`/`value_references.py` (Phase 3/4, now implemented),
    which populates the `"kind.name.path"` entry in `values` *before*
    calling this function. Called directly with an empty `values` dict
    (bypassing that upstream resolution), a `${value:...}` token still
    raises the same "did not resolve" error an undeclared var/secret key
    would — this function's own raw contract is unaffected by Phase 3/4,
    only `resolve_values()`'s wrapping of it changed."""
    with pytest.raises(ValueError, match="did not resolve to a value"):
        resolve_value_tokens("${value:tenant.contoso.meta.name}", {})


def test_resolve_value_tokens_substitutes_a_value_token_once_its_key_is_populated():
    """The positive case completing the pair above — once a caller (in
    practice, `resolve_values()`'s Phase 4 merge) has populated the exact
    `"kind.name.path"` key, this function substitutes a `${value:...}`
    token exactly like any other kind — no special-casing needed, matching
    `kind` only ever mattering to the token's author."""
    result = resolve_value_tokens("code=${value:tenant.contoso.meta.name}", {"tenant.contoso.meta.name": "contoso"})
    assert result == "code=contoso"


def test_resolve_value_tokens_in_mapping_unescapes_nested_escaped_literals():
    data = {"env": {"SMTP_HOST": "$${GATUS_SMTP_HOST}"}}
    assert resolve_value_tokens_in_mapping(data, {}) == {"env": {"SMTP_HOST": "${GATUS_SMTP_HOST}"}}


# ---------------------------------------------------------------------------
# resolve_value_tokens_tracking_secrets() — Full Solution Phase 3
# (docs/design/value-token-resolution.md), the path-tracking sibling Helm
# (--set-string <path>=<value>) and Compose (env: kwarg) delivery need.
# ---------------------------------------------------------------------------


def test_tracking_secrets_resolves_non_secret_leaves_in_place():
    data = {"env": {"REGION": "${var:REGION}"}}
    resolved, secrets = resolve_value_tokens_tracking_secrets(data, {"REGION": "westeurope"})
    assert resolved == {"env": {"REGION": "westeurope"}}
    assert secrets == {}


def test_tracking_secrets_leaves_a_secret_shaped_leaf_unresolved_in_the_dict():
    data = {"env": {"DB_PASSWORD": "${secret:db_password}"}}
    resolved, secrets = resolve_value_tokens_tracking_secrets(data, {"db_password": "hunter2"})
    assert resolved == {"env": {"DB_PASSWORD": "${secret:db_password}"}}
    assert secrets == {"env.DB_PASSWORD": "hunter2"}


def test_tracking_secrets_matches_the_real_immich_style_nested_path():
    """Real gap #8 shape: controllers.main.containers.main.env.DB_PASSWORD."""
    data = {"controllers": {"main": {"containers": {"main": {"env": {"DB_PASSWORD": "${secret:db_password}"}}}}}}
    resolved, secrets = resolve_value_tokens_tracking_secrets(data, {"db_password": "hunter2"})
    assert resolved["controllers"]["main"]["containers"]["main"]["env"]["DB_PASSWORD"] == "${secret:db_password}"
    assert secrets == {"controllers.main.containers.main.env.DB_PASSWORD": "hunter2"}


def test_tracking_secrets_tracks_a_list_index_path():
    data = {"services": [{"env": {"DB_PASSWORD": "${secret:db_password}"}}]}
    resolved, secrets = resolve_value_tokens_tracking_secrets(data, {"db_password": "hunter2"})
    assert resolved["services"][0]["env"]["DB_PASSWORD"] == "${secret:db_password}"
    assert secrets == {"services.0.env.DB_PASSWORD": "hunter2"}


def test_tracking_secrets_a_mixed_var_and_secret_string_is_secret_shaped_as_a_whole():
    """A connection string mixing ${var:}/${secret:} is reported only in the
    secrets map, fully resolved — never partially rewritten into the dict."""
    data = {"env": {"DATABASE_URL": "postgres://${var:HOST}/db?password=${secret:db_password}"}}
    resolved, secrets = resolve_value_tokens_tracking_secrets(data, {"HOST": "db.internal", "db_password": "hunter2"})
    assert resolved["env"]["DATABASE_URL"] == "postgres://${var:HOST}/db?password=${secret:db_password}"
    assert secrets == {"env.DATABASE_URL": "postgres://db.internal/db?password=hunter2"}


def test_tracking_secrets_handles_an_escaped_literal_alongside_a_real_secret():
    data = {"env": {"MIXED": "$${TOKEN}-${secret:db_password}"}}
    resolved, secrets = resolve_value_tokens_tracking_secrets(data, {"db_password": "hunter2"})
    assert resolved["env"]["MIXED"] == "$${TOKEN}-${secret:db_password}"
    assert secrets == {"env.MIXED": "${TOKEN}-hunter2"}


def test_tracking_secrets_plain_literal_passes_through_unchanged():
    data = {"env": {"ENABLED": "true"}}
    resolved, secrets = resolve_value_tokens_tracking_secrets(data, {})
    assert resolved == data
    assert secrets == {}


def test_tracking_secrets_a_dotted_real_key_does_not_corrupt_the_path():
    """A real key containing a literal '.' (a DNS zone name like
    example.com) must not be confused with the '.' path separator —
    the escaped path must still split back to the real key via
    split_path(), unescaped."""
    data = {"zones": {"example.com": {"value": "${secret:dns_secret}"}}}
    resolved, secrets = resolve_value_tokens_tracking_secrets(data, {"dns_secret": "1.2.3.4"})
    assert resolved["zones"]["example.com"]["value"] == "${secret:dns_secret}"
    (path,) = secrets
    assert secrets[path] == "1.2.3.4"
    assert split_path(path) == ["zones", "example.com", "value"]


# ---------------------------------------------------------------------------
# escape_path_segment() / split_path() — the dotted-path escaping
# convention `resolve_value_tokens_tracking_secrets()` (and
# `terraform_projection.py`'s `_set_path()`/`find_secret_paths()`) rely on
# so a literal '.' inside a real key can't be confused with the '.'
# separator joining path segments.
# ---------------------------------------------------------------------------


def test_escape_path_segment_escapes_a_literal_dot():
    assert escape_path_segment("example.com") == "example\\.com"


def test_escape_path_segment_escapes_a_literal_backslash_first():
    assert escape_path_segment("a\\b") == "a\\\\b"


def test_escape_path_segment_is_a_no_op_for_a_plain_key():
    assert escape_path_segment("public-dns") == "public-dns"


def test_split_path_splits_plain_segments_on_the_separator():
    assert split_path("dns.public-dns.value") == ["dns", "public-dns", "value"]


def test_split_path_treats_an_escaped_dot_as_literal_within_a_segment():
    assert split_path("zones.example\\.com.value") == ["zones", "example.com", "value"]


def test_split_path_reverses_escape_path_segment_round_trip():
    segments = ["zones", "example.com", "a\\b", "value"]
    joined = ".".join(escape_path_segment(s) for s in segments)
    assert split_path(joined) == segments


def test_split_path_single_segment_with_no_dots():
    assert split_path("workspace") == ["workspace"]


# ---------------------------------------------------------------------------
# resolve_value_tokens_renaming_secrets() — Full Solution Phase 5
# (docs/design/value-token-resolution.md), Compose's bare `${KEY}`-rename
# delivery — unlike Phase 3's per-leaf tracking (Helm's --set-string), this
# rewrites per token, since Compose interpolates ${KEY} occurrences within a
# string using its own process environment, not a whole-path override.
# ---------------------------------------------------------------------------


def test_renaming_secrets_resolves_non_secret_leaves_in_place():
    data = {"environment": {"REGION": "${var:REGION}"}}
    resolved, secrets = resolve_value_tokens_renaming_secrets(data, {"REGION": "westeurope"})
    assert resolved == {"environment": {"REGION": "westeurope"}}
    assert secrets == {}


def test_renaming_secrets_rewrites_a_secret_token_to_bare_dollar_brace_key():
    data = {"environment": {"DB_PASSWORD": "${secret:db_password}"}}
    resolved, secrets = resolve_value_tokens_renaming_secrets(data, {"db_password": "hunter2"})
    assert resolved == {"environment": {"DB_PASSWORD": "${db_password}"}}
    assert secrets == {"db_password": "hunter2"}


def test_renaming_secrets_resolves_var_and_renames_secret_within_the_same_string():
    """Unlike Phase 3's whole-leaf secret-shaped rule, a mixed string resolves
    the var token to its literal value while only the secret token is renamed
    — both halves independently correct, matching Compose's own per-${KEY}
    interpolation (no whole-path override mechanism exists for Compose)."""
    data = {"environment": {"DATABASE_URL": "postgres://${var:HOST}/db?password=${secret:db_password}"}}
    resolved, secrets = resolve_value_tokens_renaming_secrets(data, {"HOST": "db.internal", "db_password": "hunter2"})
    assert resolved["environment"]["DATABASE_URL"] == "postgres://db.internal/db?password=${db_password}"
    assert secrets == {"db_password": "hunter2"}


def test_renaming_secrets_tracks_a_list_index_path():
    data = {"services": [{"environment": {"DB_PASSWORD": "${secret:db_password}"}}]}
    resolved, secrets = resolve_value_tokens_renaming_secrets(data, {"db_password": "hunter2"})
    assert resolved["services"][0]["environment"]["DB_PASSWORD"] == "${db_password}"
    assert secrets == {"db_password": "hunter2"}


def test_renaming_secrets_handles_an_escaped_literal_alongside_a_real_secret():
    data = {"environment": {"MIXED": "$${TOKEN}-${secret:db_password}"}}
    resolved, secrets = resolve_value_tokens_renaming_secrets(data, {"db_password": "hunter2"})
    assert resolved["environment"]["MIXED"] == "${TOKEN}-${db_password}"
    assert secrets == {"db_password": "hunter2"}


def test_renaming_secrets_two_leaves_sharing_one_secret_key_both_get_renamed():
    data = {"environment": {"A": "${secret:shared}", "B": "${secret:shared}"}}
    resolved, secrets = resolve_value_tokens_renaming_secrets(data, {"shared": "hunter2"})
    assert resolved == {"environment": {"A": "${shared}", "B": "${shared}"}}
    assert secrets == {"shared": "hunter2"}


def test_renaming_secrets_plain_literal_passes_through_unchanged():
    data = {"environment": {"ENABLED": "true"}}
    resolved, secrets = resolve_value_tokens_renaming_secrets(data, {})
    assert resolved == data
    assert secrets == {}


def test_renaming_secrets_raises_on_unresolvable_key():
    data = {"environment": {"DB_PASSWORD": "${secret:missing}"}}
    with pytest.raises(ValueError, match="did not resolve to a value"):
        resolve_value_tokens_renaming_secrets(data, {})


# ---------------------------------------------------------------------------
# ${deployment:KEY} - built-in tokens for the deployment being run
# (docs/design/deployment-tokens.md)
# ---------------------------------------------------------------------------


def test_deployment_token_values_has_the_name_and_the_tenant():
    assert deployment_token_values("prd-contoso", "contoso") == {
        "deployment:name": "prd-contoso",
        "deployment:tenant": "contoso",
    }


def test_deployment_token_values_leaves_the_tenant_out_when_there_is_none():
    assert deployment_token_values("prd-shared", None) == {"deployment:name": "prd-shared"}
    assert deployment_token_values("prd-shared", "") == {"deployment:name": "prd-shared"}


def test_deployment_token_keys_are_exactly_the_keys_the_values_carry():
    values = deployment_token_values(
        "prd-contoso", "contoso", kube_context="aks-prd", docker_context="swarm-prd", file="api.yaml"
    )
    built = {key.removeprefix("deployment:") for key in values}
    assert built == set(DEPLOYMENT_TOKEN_KEYS)


def test_deployment_token_values_carry_one_entry_per_layer_segment():
    """docs/design/argocd-on-aks.md, D4: `${deployment:layers.SEGMENT}` from the path convention the deployment follows."""
    values = deployment_token_values("prd", None, layers={"region": "eu", "ring": "prd", "zone": ""})
    assert values == {"deployment:name": "prd", "deployment:layers.region": "eu", "deployment:layers.ring": "prd"}
    assert resolve_value_tokens("apps/${deployment:layers.region}/${deployment:name}", values) == "apps/eu/prd"


@pytest.mark.parametrize(
    ("key", "expected"),
    [("name", True), ("file", True), ("layers.ring", True), ("layers.", False), ("layers.a.b", False), ("x", False)],
)
def test_is_deployment_token_key(key, expected):
    assert is_deployment_token_key(key) is expected


def test_deployment_template_values_gather_the_layers_and_leave_an_unset_key_out():
    """docs/design/argocd-on-aks.md, D5: the template's `deployment`, read from the same entries as the tokens. An
    unset key is absent, not `None`, so a template reading it fails as the token does."""
    values = deployment_token_values("prd", None, file="api.yaml", layers={"region": "eu", "ring": "prd"})

    assert deployment_template_values(values) == {
        "name": "prd",
        "file": "api.yaml",
        "layers": {"region": "eu", "ring": "prd"},
    }
    full = deployment_token_values("prd", "acme", kube_context="aks", docker_context="swarm", file="api.yaml")
    assert set(deployment_template_values(full)) == set(DEPLOYMENT_TEMPLATE_KEYS)


def test_a_missing_layer_segment_names_the_ones_the_deployment_gives():
    values = deployment_token_values("prd", None, layers={"region": "eu"})
    with pytest.raises(ValueError, match=r"\['region'\]"):
        resolve_value_tokens("${deployment:layers.ring}", values)


def test_deployment_token_values_carry_the_target_contexts_only_when_set():
    """docs/design/deployment-tokens.md: `${deployment:kube_context}` without one fails, never an empty string."""
    values = deployment_token_values("prd", None, kube_context="aks-prd")
    assert values == {"deployment:name": "prd", "deployment:kube_context": "aks-prd"}
    assert resolve_value_tokens("--context=${deployment:kube_context}", values) == "--context=aks-prd"
    with pytest.raises(ValueError, match="needs a docker_context"):
        resolve_value_tokens("${deployment:docker_context}", values)


def test_extract_value_tokens_returns_the_deployment_kind():
    assert extract_value_tokens("${deployment:tenant}/${deployment:name}.tfstate") == [
        ("deployment", "tenant"),
        ("deployment", "name"),
    ]


def test_a_deployment_token_is_well_formed():
    validate_value_tokens("${deployment:name}.tfstate")
    assert find_malformed_value_tokens("${deployment:name}.tfstate") == []
    assert has_value_tokens("${deployment:name}.tfstate")


def test_a_deployment_token_without_a_key_is_malformed():
    assert find_malformed_value_tokens("${deployment:}") == ["${deployment:}"]


def test_resolve_value_tokens_reads_the_prefixed_deployment_key():
    values = deployment_token_values("prd-contoso", "contoso")
    assert resolve_value_tokens("${deployment:name}.tfstate", values) == "prd-contoso.tfstate"
    assert resolve_value_tokens("${deployment:tenant}", values) == "contoso"


def test_resolve_value_tokens_combines_deployment_with_other_kinds():
    values = {"prefix": "state", **deployment_token_values("prd-contoso", "contoso")}
    result = resolve_value_tokens("${var:prefix}/${deployment:tenant}/${deployment:name}.tfstate", values)
    assert result == "state/contoso/prd-contoso.tfstate"


def test_a_declared_key_named_name_does_not_collide_with_the_deployment_name():
    values = {"name": "declared", **deployment_token_values("prd-contoso", None)}
    assert resolve_value_tokens("${deployment:name}", values) == "prd-contoso"
    assert resolve_value_tokens("${var:name}", values) == "declared"


def test_resolve_value_tokens_raises_when_the_deployment_has_no_tenant():
    with pytest.raises(ValueError, match="'\\$\\{deployment:tenant\\}' needs a tenant"):
        resolve_value_tokens("${deployment:tenant}", deployment_token_values("prd-shared", None))


def test_a_deployment_token_does_not_fall_back_to_a_bare_key():
    """Only `deployment:<key>` counts: a declared `name` must not stand in for the deployment's name."""
    with pytest.raises(ValueError, match="needs a name"):
        resolve_value_tokens("${deployment:name}", {"name": "declared"})


def test_an_escaped_deployment_token_stays_literal():
    assert resolve_value_tokens("$${deployment:name}", {}) == "${deployment:name}"


def test_resolve_value_tokens_in_mapping_resolves_a_deployment_token():
    data = {"key": "${deployment:name}.tfstate", "nested": ["${deployment:tenant}"]}
    resolved = resolve_value_tokens_in_mapping(data, deployment_token_values("prd-contoso", "contoso"))
    assert resolved == {"key": "prd-contoso.tfstate", "nested": ["contoso"]}


def test_tracking_secrets_resolves_a_deployment_token_without_treating_it_as_a_secret():
    resolved, secrets = resolve_value_tokens_tracking_secrets(
        {"image": "app:${deployment:name}"}, deployment_token_values("prd-contoso", None)
    )
    assert resolved == {"image": "app:prd-contoso"}
    assert secrets == {}


def test_renaming_secrets_resolves_a_deployment_token_in_place():
    resolved, secrets = resolve_value_tokens_renaming_secrets(
        {"image": "app:${deployment:name}", "password": "${secret:DB_PASS}"},
        {"DB_PASS": "hunter2", **deployment_token_values("prd-contoso", None)},
    )
    assert resolved == {"image": "app:prd-contoso", "password": "${DB_PASS}"}
    assert secrets == {"DB_PASS": "hunter2"}


def test_renaming_secrets_raises_when_the_deployment_has_no_tenant():
    with pytest.raises(ValueError, match="needs a tenant"):
        resolve_value_tokens_renaming_secrets(
            {"label": "${deployment:tenant}"}, deployment_token_values("prd-shared", None)
        )


def test_a_deployment_entry_cannot_collide_with_a_key_of_any_other_kind():
    """The flat key holds a colon, which the token regex never lets into a var/secret/feature/output key."""
    assert all(":" in key for key in deployment_token_values("prd-contoso", "contoso"))
    assert VALUE_TOKEN_PATTERN.fullmatch("${var:deployment:name}") is None
    assert VALUE_TOKEN_PATTERN.fullmatch("${output:deployment:name}") is None


def test_resolve_value_tokens_names_an_unknown_deployment_key_and_the_valid_ones():
    with pytest.raises(
        ValueError,
        match=r"is not a deployment token. Available: \['docker_context', 'file', 'kube_context', 'name', 'tenant'\] and layers\.SEGMENT",
    ):
        resolve_value_tokens("${deployment:workspace}", deployment_token_values("prd-contoso", "contoso"))


def test_the_missing_tenant_message_does_not_expose_the_internal_key():
    with pytest.raises(ValueError) as excinfo:
        resolve_value_tokens("${deployment:tenant}", deployment_token_values("prd-shared", None))
    assert "deployment:tenant'" not in str(excinfo.value)
    assert "needs a tenant" in str(excinfo.value)
