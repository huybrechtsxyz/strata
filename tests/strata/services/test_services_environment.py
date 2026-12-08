#!/usr/bin/env python3
"""Tests for EnvironmentService — declared keys and Phase 2 token resolution."""

import pytest

from strata.models.configuration_model import ConfigurationSecurityModel
from strata.models.dns_model import DnsModel
from strata.models.network_model import NetworkModel
from strata.services.environment_service import (
    EnvironmentService,
    unresolved_artifact_tokens,
    unresolved_deployment_tokens,
)
from strata.utils.value_tokens import deployment_token_values


def _environment() -> EnvironmentService:
    service = EnvironmentService(
        data={
            "meta": {"name": "prd"},
            "spec": {
                "variables": [{"key": "PUBLIC_IP", "store": "constant", "value": "1.2.3.4"}],
                "secrets": [{"key": "DB_PASSWORD", "store": "constant", "value": "x"}],
                "features": [{"key": "ENABLE_X", "store": "constant", "value": "true"}],
            },
        }
    )
    service.validate()
    return service


def _dns(value: str) -> DnsModel:
    return DnsModel.model_validate(
        {
            "meta": {"name": "public-dns"},
            "spec": {
                "zones": [
                    {
                        "name": "example.com",
                        "records": [{"name": "@", "type": "A", "value": value}],
                        "default_tags": {"environment": "test"},
                    }
                ]
            },
        }
    )


def test_environment_service_validates_from_data():
    """An EnvironmentService constructed from an in-memory dict validates."""
    service = _environment()
    assert service.model is not None
    assert service.model.meta.name == "prd"


def test_declared_keys_are_grouped_by_token_kind():
    """declared_keys() is keyed by token kind, matching parsed tokens."""
    assert _environment().declared_keys() == {
        "var": {"PUBLIC_IP"},
        "secret": {"DB_PASSWORD"},
        "feature": {"ENABLE_X"},
    }


def test_document_with_resolvable_token_passes():
    """A token whose key the environment declares is accepted."""
    result = _environment().validate_document_tokens(_dns("${var:PUBLIC_IP}"))
    assert result.ok
    assert result.messages() == []


def test_document_with_unknown_key_is_rejected_with_path_and_suggestions():
    """An undeclared key is reported with where it was found and what exists."""
    result = _environment().validate_document_tokens(_dns("${var:GHOST_IP}"))
    assert not result.ok
    assert len(result.errors) == 1
    message = result.messages()[0]
    assert "GHOST_IP" in message
    assert "PUBLIC_IP" in message
    assert "records" in message


def test_token_kind_is_checked_against_the_right_store():
    """A key declared as a variable does not satisfy a '${secret:}' token."""
    result = _environment().validate_document_tokens(_dns("${secret:PUBLIC_IP}"))
    assert not result.ok
    assert "spec.secrets" in result.messages()[0]


def test_output_token_is_rejected_cleanly_not_a_crash():
    """A '${output:}' token has no declared-keys set (gap #11, docs/work/gap_fit_v1.md) —
    must produce a clean diagnostic, not an unhandled KeyError."""
    result = _environment().validate_document_tokens(_dns("${output:provision-hearth.public_ip}"))
    assert not result.ok
    message = result.messages()[0]
    assert "output" in message
    assert "not supported" in message


def test_value_token_is_skipped_entirely_not_judged_here():
    """docs/design/cross-document-value-references.md's 5th kind,
    `${value:...}` — Phase 5 added a `kind == "value"` skip branch to
    `unresolved_value_tokens()` specifically because this function has no
    way to judge it at all: existence/path/scalar/literal correctness is a
    `DocumentIndex` lookup (`semantic_checks.py`'s `_check_value_references()`),
    never an Environment-declared-keys question. So a `${value:...}` token
    passes *this* function unconditionally, even one that would fail
    `_check_value_references()` (e.g. an unknown target) — this function
    genuinely has no opinion on it either way, unlike `${output:}` above,
    which this function does still judge (with an explicit
    'not supported' rejection by default)."""
    result = _environment().validate_document_tokens(_dns("${value:tenant.contoso.meta.name}"))
    assert result.ok, result.messages()

    result = _environment().validate_document_tokens(_dns("${value:tenant.doesnotexist.meta.name}"))
    assert result.ok, result.messages()


def test_output_token_is_accepted_when_output_claimed_is_true():
    """docs/design/deploy-command.md's "Cross-invocation output access"
    fix: a document some execution step's `targets` claims (gap #12,
    generalized to namespaces/modules) must no longer be rejected —
    `unresolved_value_tokens()`'s `output_claimed` param, called directly
    since `validate_document_tokens()`'s wrapper has no claiming context of
    its own (semantic_checks.py's `_check_deployment_value_tokens()` is the
    real caller that computes and passes this)."""
    from strata.services.environment_service import unresolved_value_tokens

    declared = {"var": {"PUBLIC_IP"}, "secret": {"DB_PASSWORD"}, "feature": {"ENABLE_X"}}
    result = unresolved_value_tokens(_dns("${output:provision-hearth.public_ip}"), declared, "prd", output_claimed=True)
    assert result.ok, result.messages()


def test_output_token_default_still_rejects_when_output_claimed_omitted():
    """`output_claimed` defaults to False — every pre-existing caller
    (e.g. `validate_document_tokens()`) is unaffected by this change."""
    from strata.services.environment_service import unresolved_value_tokens

    declared = {"var": {"PUBLIC_IP"}, "secret": {"DB_PASSWORD"}, "feature": {"ENABLE_X"}}
    result = unresolved_value_tokens(_dns("${output:provision-hearth.public_ip}"), declared, "prd")
    assert not result.ok
    assert "not supported" in result.messages()[0]


def test_literal_document_without_tokens_passes():
    """A document with no tokens has nothing to resolve."""
    result = _environment().validate_document_tokens(_dns("1.2.3.4"))
    assert result.ok
    assert result.messages() == []


def test_tokens_are_found_in_deeply_nested_documents():
    """The walk is generic — it reaches tokens at any depth, in any kind."""
    network = NetworkModel.model_validate(
        {
            "meta": {"name": "core"},
            "spec": {
                "networks": [
                    {
                        "name": "vpc-main",
                        "address_space": ["10.0.0.0/16"],
                        "subnets": [{"name": "web", "cidr": "${var:MISSING_CIDR}"}],
                        "default_tags": {"environment": "test"},
                    }
                ]
            },
        }
    )
    result = _environment().validate_document_tokens(network)
    assert not result.ok
    message = result.messages()[0]
    assert "MISSING_CIDR" in message
    assert "subnets" in message


def test_multiple_tokens_in_one_string_are_each_checked():
    """A composite string reports one error per unresolved token."""
    result = _environment().validate_document_tokens(_dns("${var:PUBLIC_IP}-${var:NOPE}-${secret:ALSO_NOPE}"))
    assert not result.ok
    assert len(result.errors) == 2


def test_unresolved_token_location_is_still_rooted_at_spec():
    """The walk still starts from the document root (`apiVersion`/`kind`/
    `spec`) — only `meta` is excluded (see the next test) — so an existing
    finding's `location` keeps its full `spec....` path unchanged."""
    result = _environment().validate_document_tokens(_dns("${var:GHOST_IP}"))
    assert result.items[0].location is not None
    assert result.items[0].location.startswith("spec.")


def test_meta_annotations_labels_tags_are_not_scanned_for_value_tokens():
    """`meta` (name/annotations/labels/tags) is documentation/presentation
    only — nothing ever resolves a Value token from it, unlike `spec`. A
    literal '${...}'-shaped string there — well-formed, malformed, or
    simply undeclared — must never be flagged; it's always a false
    positive (e.g. an annotation's own description quoting the real token
    syntax as documentation)."""
    document = DnsModel.model_validate(
        {
            "meta": {
                "name": "public-dns",
                "annotations": {"description": "uses '${secret:KEY}' tokens; this one is malformed: '${nope}'"},
                "labels": {"owner": "${var:GHOST_OWNER}"},
                "tags": ["${secret:ALSO_GHOST}"],
            },
            "spec": {
                "zones": [
                    {
                        "name": "example.com",
                        "records": [{"name": "@", "type": "A", "value": "1.2.3.4"}],
                        "default_tags": {"environment": "test"},
                    }
                ]
            },
        }
    )
    result = _environment().validate_document_tokens(document)
    assert result.ok, result.messages()
    assert result.messages() == []


# ---------------------------------------------------------------------------
# Generalized Phase 1 (malformed-syntax) check in configuration/custom
# passthrough fields — docs/design/value-token-resolution.md's "Full
# Solution" section, docs/work/gap_fit_v1.md gap #8. `DnsZoneModel.configuration`
# has no field_validator of its own (dict[str, Any], real .v2-haven shape),
# unlike DnsRecordModel.value.
# ---------------------------------------------------------------------------


def _dns_with_zone_configuration(configuration: dict) -> DnsModel:
    return DnsModel.model_validate(
        {
            "meta": {"name": "public-dns"},
            "spec": {
                "zones": [
                    {
                        "name": "example.com",
                        "configuration": configuration,
                        "default_tags": {"environment": "test"},
                    }
                ]
            },
        }
    )


def test_bare_token_in_configuration_passthrough_is_now_caught():
    """The real gap #8 case: 'configuration' has no field_validator, so a bare
    '${IMMICH_DB_PASSWORD}' (missing 'kind:') was previously invisible to
    both Phase 1 and Phase 2. Now caught by the generalized walk."""
    result = _environment().validate_document_tokens(
        _dns_with_zone_configuration({"env": {"DB_PASSWORD": "${IMMICH_DB_PASSWORD}"}})
    )
    assert not result.ok
    message = result.messages()[0]
    assert "Malformed Value token" in message
    assert "IMMICH_DB_PASSWORD" in message


def test_escaped_token_in_configuration_passthrough_validates_clean():
    """Gatus's real, documented case: a chart's own native '${TOKEN}'
    placeholder, escaped as '$${TOKEN}', must not be flagged."""
    result = _environment().validate_document_tokens(
        _dns_with_zone_configuration({"env": {"SMTP_HOST": "$${GATUS_SMTP_HOST}"}})
    )
    assert result.ok
    assert result.messages() == []


def test_real_token_in_configuration_passthrough_is_cross_checked_as_before():
    """A well-formed '${secret:KEY}' in configuration still goes through the
    normal Phase 2 declared-key check, unaffected by the new Phase 1 pass."""
    result = _environment().validate_document_tokens(
        _dns_with_zone_configuration({"env": {"DB_PASSWORD": "${secret:GHOST_PASSWORD}"}})
    )
    assert not result.ok
    assert "is not declared" in result.messages()[0]


# ---------------------------------------------------------------------------
# merge_environment_models
# ---------------------------------------------------------------------------


def _model(**overrides):
    from strata.models.environment_model import EnvironmentModel

    spec = {
        "variables": [{"key": "REGION", "store": "constant", "value": "westeurope"}],
        "secrets": [{"key": "DB_PASSWORD", "store": "constant", "value": "base"}],
        "features": [{"key": "NEW_UI", "store": "constant", "value": "true"}],
    }
    spec.update(overrides)
    return EnvironmentModel.model_validate({"meta": {"name": "e"}, "spec": spec})


def test_merge_of_one_environment_returns_its_own_stores():
    from strata.services.environment_service import merge_environment_models

    variables, secrets, features = merge_environment_models([_model()])
    assert variables["REGION"].value == "westeurope"
    assert secrets["DB_PASSWORD"].value == "base"
    assert features["NEW_UI"].value == "true"


def test_later_environment_overrides_earlier_on_key_collision():
    from strata.services.environment_service import merge_environment_models

    base = _model()
    override = _model(secrets=[{"key": "DB_PASSWORD", "store": "constant", "value": "override"}])
    _, secrets, _ = merge_environment_models([base, override])
    assert secrets["DB_PASSWORD"].value == "override"


def test_keys_unique_to_either_environment_both_survive_the_merge():
    from strata.services.environment_service import merge_environment_models

    base = _model()
    extra = _model(variables=[{"key": "EXTRA", "store": "constant", "value": "1"}])
    variables, _, _ = merge_environment_models([base, extra])
    assert set(variables) == {"REGION", "EXTRA"}


# ---------------------------------------------------------------------------
# merge_workspace_environment_deployment_properties() (Q3) — moved here from
# test_value_controller.py (docs/archive/environment-value-metadata.md Phase 3).
# ---------------------------------------------------------------------------


def _workspace_for_properties(properties=None, custom=None):
    from strata.models.common_models import SourceModel
    from strata.models.provisioning_model import ProvisionerModel
    from strata.models.workspace_model import WorkspaceMetaModel, WorkspaceModel, WorkspaceSpecModel

    return WorkspaceModel(
        meta=WorkspaceMetaModel(name="ws"),
        spec=WorkspaceSpecModel(
            providers=["p1"],
            provisioners=[ProvisionerModel(name="tf_main", tool="terraform", source=SourceModel(source_path="infra"))],
            properties=properties,
            custom=custom,
        ),
    )


def _deployment_for_properties(properties=None, custom=None):
    from strata.models.deployment_model import DeploymentMetaModel, DeploymentModel, DeploymentSpecModel

    return DeploymentModel(
        meta=DeploymentMetaModel(name="app"),
        spec=DeploymentSpecModel(workspace="ws", environments=["prd"], properties=properties, custom=custom),
    )


def test_merge_properties_later_layer_wins_per_key_deep_merge():
    from strata.services.environment_service import merge_workspace_environment_deployment_properties

    workspace = _workspace_for_properties(properties={"region": "westeurope", "tier": "standard"})
    environment = _model(properties={"tier": "premium"})
    deployment = _deployment_for_properties(properties={"region": "northeurope"})

    merged = merge_workspace_environment_deployment_properties(workspace, [environment], deployment, "properties")

    # deployment's own "region" wins over workspace's; environment's "tier" wins over workspace's.
    assert merged == {"region": "northeurope", "tier": "premium"}


def test_merge_properties_empty_everywhere_is_an_empty_dict():
    from strata.services.environment_service import merge_workspace_environment_deployment_properties

    workspace = _workspace_for_properties()
    deployment = _deployment_for_properties()
    assert merge_workspace_environment_deployment_properties(workspace, [], deployment, "custom") == {}


def test_merge_properties_multiple_environments_merge_in_order():
    """Two reachable environments — later one wins per key, matching
    `build_value_references()`'s own multi-environment convention."""
    from strata.services.environment_service import merge_workspace_environment_deployment_properties

    workspace = _workspace_for_properties(properties={"region": "westeurope", "tier": "standard", "workspace_only": 1})
    base = _model(properties={"tier": "premium", "base_only": 2})
    override = _model(properties={"tier": "gold"})
    deployment = _deployment_for_properties()

    merged = merge_workspace_environment_deployment_properties(workspace, [base, override], deployment, "properties")

    assert merged == {"region": "westeurope", "tier": "gold", "workspace_only": 1, "base_only": 2}


# ---------------------------------------------------------------------------
# validate_artifact_references() (docs/archive/artifact-references.md's
# full-review finding — store: artifact's value had no cross-reference check)
# ---------------------------------------------------------------------------


def _environment_with_artifact_variable() -> EnvironmentService:
    service = EnvironmentService(
        data={
            "meta": {"name": "prd"},
            "spec": {
                "variables": [
                    {"key": "IMAGE_TAG", "store": "artifact", "value": "api_container", "field": "image_tag"}
                ],
            },
        }
    )
    service.validate()
    return service


def test_artifact_reference_to_a_real_artifact_passes():
    result = _environment_with_artifact_variable().validate_artifact_references({"api_container"})
    assert result.ok
    assert result.messages() == []


def test_artifact_reference_to_an_unknown_artifact_is_rejected():
    result = _environment_with_artifact_variable().validate_artifact_references({"some-other-artifact"})
    assert not result.ok
    assert "api_container" in result.messages()[0]
    assert "undefined_artifact" in [d.code for d in result.errors]


def test_non_artifact_variables_are_never_checked():
    """A constant/environment-store variable's value means something else
    entirely — never mistaken for an artifact reference."""
    result = _environment().validate_artifact_references(set())
    assert result.ok


def test_no_artifacts_declared_anywhere_still_reports_the_reference():
    result = _environment_with_artifact_variable().validate_artifact_references(set())
    assert not result.ok


# ---------------------------------------------------------------------------
# validate_store_value_tokens() — a store's own `value` is resolved only against
# `${value:}` references, so any other token kind there fails at deploy time
# ---------------------------------------------------------------------------


def _environment_with_variable_value(value: object, *, section: str = "variables") -> EnvironmentService:
    service = EnvironmentService(
        data={
            "meta": {"name": "prd"},
            "spec": {
                "variables": [{"key": "REGION", "store": "constant", "value": "westeurope"}],
                "secrets": [{"key": "DB_PASSWORD", "store": "constant", "value": "x"}],
                "features": [{"key": "ENABLE_X", "store": "constant", "value": "true"}],
                section: [{"key": "ALIAS", "store": "constant", "value": value}],
            },
        }
    )
    service.validate()
    return service


@pytest.mark.parametrize(
    ("section", "value", "token"),
    [
        ("variables", "${var:REGION}", "${var:REGION}"),
        ("secrets", "${secret:DB_PASSWORD}", "${secret:DB_PASSWORD}"),
        ("features", "${feature:ENABLE_X}", "${feature:ENABLE_X}"),
        ("variables", "${output:step.key}", "${output:step.key}"),
        ("variables", "${deployment:name}", "${deployment:name}"),
        ("variables", "${artifact:api.image_tag}", "${artifact:api.image_tag}"),
        ("variables", "prefix-${var:REGION}-suffix", "${var:REGION}"),
    ],
)
def test_a_non_value_token_in_a_store_value_is_rejected(section, value, token):
    result = _environment_with_variable_value(value, section=section).validate_store_value_tokens()
    assert not result.ok
    assert [d.code for d in result.errors] == ["store_value_token_unsupported"]
    assert token in result.messages()[0]
    assert f"spec.{section}[" in (result.errors[0].location or "")


def test_a_token_nested_in_an_object_value_is_rejected():
    service = _environment_with_variable_value({"region": "${var:REGION}"})
    assert not service.validate_store_value_tokens().ok


def test_a_value_reference_in_a_store_value_is_allowed():
    """`${value:}` is the one token kind a constant's value is resolved against."""
    assert _environment_with_variable_value("${value:environment.prd.meta.name}").validate_store_value_tokens().ok


def test_an_escaped_token_in_a_store_value_is_allowed():
    assert _environment_with_variable_value("$${var:REGION}").validate_store_value_tokens().ok


@pytest.mark.parametrize("value", ["plain", "", 3, True])
def test_a_literal_store_value_is_allowed(value):
    assert _environment_with_variable_value(value).validate_store_value_tokens().ok


# ---------------------------------------------------------------------------
# validate_allowed_stores() (docs/work/gap_fit_v1.md gap #7 — Configuration's
# spec.security allow-lists, real usage: config-repo's
# config/stores.yaml)
# ---------------------------------------------------------------------------


def _security(**overrides) -> ConfigurationSecurityModel:
    return ConfigurationSecurityModel.model_validate(overrides)


def test_store_in_the_allow_list_passes():
    result = _environment().validate_allowed_stores(_security(allowed_variable_stores=["constant"]))
    assert result.ok
    assert result.messages() == []


def test_store_not_in_the_allow_list_is_rejected():
    result = _environment().validate_allowed_stores(_security(allowed_variable_stores=["azure-appconfig"]))
    assert not result.ok
    message = result.messages()[0]
    assert "PUBLIC_IP" in message
    assert "constant" in message
    assert "disallowed_store" in [d.code for d in result.errors]


def test_a_builtin_store_type_is_not_implicitly_exempt():
    """v1's own real usage deliberately omits 'environment' from
    allowed_variable_stores platform-wide — builtins get no free pass."""
    result = _environment().validate_allowed_stores(_security(allowed_variable_stores=[]))
    assert not result.ok
    assert "constant" in result.messages()[0]


def test_each_store_kind_is_checked_independently():
    """An unset field on ConfigurationSecurityModel means that store kind is
    unrestricted, even when the other two are restricted."""
    result = _environment().validate_allowed_stores(
        _security(allowed_secret_stores=["azure-keyvault"], allowed_feature_stores=["azure-appconfig"])
    )
    assert not result.ok
    codes = [d.code for d in result.errors]
    assert codes.count("disallowed_store") == 2  # secrets + features; variables unrestricted


def test_no_fields_set_on_security_means_fully_unrestricted():
    result = _environment().validate_allowed_stores(_security())
    assert result.ok
    assert result.messages() == []


# ---------------------------------------------------------------------------
# spec.security.disallowed_variable_keys (docs/design/build-time-value-categories.md,
# "Secret-like variable keys")
# ---------------------------------------------------------------------------


def _environment_with_keys(*variables: tuple[str, str], features: tuple[str, ...] = ()) -> EnvironmentService:
    service = EnvironmentService(
        data={
            "meta": {"name": "prd"},
            "spec": {
                "variables": [{"key": key, "store": store, "value": "x"} for key, store in variables],
                "secrets": [{"key": "DB_PASSWORD", "store": "constant", "value": "x"}],
                "features": [{"key": key, "store": "constant", "value": "true"} for key in features],
            },
        }
    )
    service.validate()
    return service


def _keys_rule(**rule) -> ConfigurationSecurityModel:
    return _security(disallowed_variable_keys=rule)


def test_a_variable_key_matching_a_pattern_is_warned_about_whatever_its_store():
    service = _environment_with_keys(("API_TOKEN", "environment"), ("db_password", "constant"), ("REGION", "constant"))

    result = service.validate_allowed_stores(_keys_rule(patterns=["*TOKEN*", "*PASSWORD*"]))

    assert result.ok  # warn is the default
    assert [(w.code, w.location) for w in result.warnings] == [
        ("variable_key_looks_secret", "spec.variables[0].key"),
        ("variable_key_looks_secret", "spec.variables[1].key"),  # case is ignored
    ]
    assert "'API_TOKEN' (store 'environment') matches '*TOKEN*'" in result.warnings[0].message
    assert "spec.secrets" in result.warnings[0].message


def test_deny_fails_validation():
    result = _environment_with_keys(("API_TOKEN", "constant")).validate_allowed_stores(
        _keys_rule(patterns=["*TOKEN*"], enforcement="deny")
    )
    assert [e.code for e in result.errors] == ["variable_key_looks_secret"]


def test_an_exception_wins_over_a_pattern():
    service = _environment_with_keys(("APPGW_CERT_SECRET_ID", "constant"), ("CLIENT_SECRET", "constant"))

    result = service.validate_allowed_stores(_keys_rule(patterns=["*SECRET*"], exceptions=["*_secret_id"]))

    assert [w.location for w in result.warnings] == ["spec.variables[1].key"]


def test_a_feature_key_is_checked_too_and_a_secret_never_is():
    """The secret `DB_PASSWORD` is where such a key belongs: it is never reported."""
    result = _environment_with_keys(features=("USE_TOKEN_AUTH",)).validate_allowed_stores(
        _keys_rule(patterns=["*TOKEN*", "*PASSWORD*"])
    )
    assert [w.location for w in result.warnings] == ["spec.features[0].key"]
    assert result.warnings[0].message.startswith("Feature 'USE_TOKEN_AUTH'")


def test_without_the_block_no_key_is_checked():
    assert _environment_with_keys(("API_TOKEN", "constant")).validate_allowed_stores(_security()).messages() == []


@pytest.mark.parametrize(
    ("rule", "error"),
    [
        ({}, "patterns"),
        ({"patterns": []}, "at least 1"),
        ({"patterns": ["*TOKEN*", " "]}, "must not be empty"),
        ({"patterns": ["*TOKEN*"], "exceptions": [""]}, "must not be empty"),
        ({"patterns": ["*TOKEN*"], "enforcement": "block"}, "enforcement"),
    ],
)
def test_the_rule_is_complete_or_refused(rule, error):
    """Strata ships no pattern list: a block without patterns would check nothing."""
    with pytest.raises(ValueError, match=error):
        _keys_rule(**rule)


# ---------------------------------------------------------------------------
# ${deployment:KEY} (docs/design/deployment-tokens.md): skipped by the declared-keys
# check, judged by `unresolved_deployment_tokens()` against the deployment
# ---------------------------------------------------------------------------


def _judge(model, name, tenant, **entries):
    """`unresolved_deployment_tokens()` against the entries `deployment_token_values()` builds for a deployment."""
    return unresolved_deployment_tokens(model, name, deployment_token_values(name, tenant, **entries))


def test_deployment_token_is_not_judged_by_the_declared_keys_check():
    """Not an environment key: `unresolved_value_tokens()` leaves it to `unresolved_deployment_tokens()`."""
    result = _environment().validate_document_tokens(_dns("${deployment:name}"))
    assert result.ok, result.messages()


@pytest.mark.parametrize("token", ["${deployment:name}", "${deployment:tenant}", "a-${deployment:name}-b"])
def test_a_deployment_token_the_deployment_can_supply_passes(token):
    assert _judge(_dns(token), "prd-contoso", "contoso").ok


def test_the_name_token_needs_no_tenant():
    assert _judge(_dns("${deployment:name}"), "prd-shared", None).ok


def test_the_tenant_token_on_a_tenant_less_deployment_is_rejected():
    result = _judge(_dns("${deployment:tenant}"), "prd-shared", None)
    assert [d.code for d in result.errors] == ["unavailable_deployment_token"]
    message = result.messages()[0]
    assert "prd-shared" in message
    assert "tenant" in message
    assert "records" in (result.errors[0].location or "")


def test_an_unknown_deployment_key_is_rejected_with_the_valid_keys():
    result = _judge(_dns("${deployment:workspace}"), "prd-contoso", "contoso")
    assert [d.code for d in result.errors] == ["unknown_deployment_token"]
    message = result.messages()[0]
    assert "workspace" in message
    assert "name" in message
    assert "tenant" in message


def test_other_token_kinds_are_not_this_functions_business():
    """A `${var:}` key that is undeclared is `unresolved_value_tokens()`'s finding, not this one's."""
    assert _judge(_dns("${var:GHOST_IP}"), "prd-contoso", "contoso").ok
    assert _judge(_dns("$${deployment:name}"), "prd-contoso", None).ok


def test_every_deployment_token_in_one_document_is_checked():
    result = _judge(_dns("${deployment:tenant}/${deployment:bogus}"), "prd-shared", None)
    assert sorted(d.code for d in result.errors) == ["unavailable_deployment_token", "unknown_deployment_token"]


@pytest.mark.parametrize("token", ["${deployment:file}", "${deployment:layers.hub}", "${deployment:layers.ring}"])
def test_the_file_and_layer_tokens_pass_when_the_deployment_gives_them(token):
    assert _judge(_dns(token), "prd-contoso", None, file="api.yaml", layers={"hub": "eu", "ring": "prd"}).ok


def test_a_layer_segment_the_path_does_not_give_is_unavailable_and_names_the_ones_it_does():
    result = _judge(_dns("${deployment:layers.zone}"), "prd-contoso", None, layers={"hub": "eu", "ring": "prd"})
    assert [d.code for d in result.errors] == ["unavailable_deployment_token"]
    message = result.messages()[0]
    assert "zone" in message and "['hub', 'ring']" in message and "prd-contoso" in message


def test_a_file_token_on_a_deployment_not_loaded_from_a_file_says_so_and_names_no_spec_field():
    result = _judge(_dns("${deployment:file}"), "prd-contoso", None)
    assert [d.code for d in result.errors] == ["unavailable_deployment_token"]
    assert "was not loaded from one" in result.messages()[0]
    assert "spec.file" not in result.messages()[0]


def test_a_layer_token_on_a_deployment_outside_every_convention_says_so():
    result = _judge(_dns("${deployment:layers.hub}"), "prd-contoso", None)
    assert [d.code for d in result.errors] == ["unavailable_deployment_token"]
    assert "matches no `spec.paths` convention" in result.messages()[0]


@pytest.mark.parametrize("key", ["layers.", "layers.a.b", "layers"])
def test_a_malformed_layers_key_is_not_a_deployment_token(key):
    result = _judge(_dns(f"${{deployment:{key}}}"), "prd-contoso", None, layers={"hub": "eu"})
    assert [d.code for d in result.errors] == ["unknown_deployment_token"]


# ---------------------------------------------------------------------------
# ${artifact:NAME.FIELD} (docs/archive/artifact-gap-analysis.md, design 1): skipped by the
# declared-keys check, judged by `unresolved_artifact_tokens()` against the deployment's entries
# ---------------------------------------------------------------------------

_ARTIFACTS = {
    "artifact:api.image_name": "example/api",
    "artifact:api.image_tag": "1.4.2",
    "artifact:api.image_ref": "example/api:1.4.2",
    "artifact:untagged.image_name": "example/untagged",
    "artifact:untagged.image_ref": "example/untagged",
}


def test_artifact_token_is_not_judged_by_the_declared_keys_check():
    result = _environment().validate_document_tokens(_dns("${artifact:api.image_tag}"))
    assert result.ok, result.messages()


@pytest.mark.parametrize(
    "token",
    [
        "${artifact:api.image_tag}",
        "${artifact:api.image_name}:${artifact:api.image_tag}",
        "${artifact:untagged.image_ref}",
    ],
)
def test_an_artifact_token_the_deployment_can_supply_passes(token):
    assert unresolved_artifact_tokens(_dns(token), _ARTIFACTS, "prd-contoso").ok


def test_the_tag_of_an_untagged_artifact_is_unavailable_and_names_the_deployment():
    result = unresolved_artifact_tokens(_dns("${artifact:untagged.image_tag}"), _ARTIFACTS, "prd-contoso")
    assert [d.code for d in result.errors] == ["unavailable_artifact_token"]
    message = result.messages()[0]
    assert "untagged" in message
    assert "prd-contoso" in message
    assert "pins.artifacts.untagged" in message
    assert "records" in (result.errors[0].location or "")


@pytest.mark.parametrize("token", ["${artifact:ghost.image_tag}", "${artifact:api.digest}", "${artifact:api}"])
def test_an_unknown_artifact_or_field_is_rejected(token):
    result = unresolved_artifact_tokens(_dns(token), _ARTIFACTS, "prd-contoso")
    assert [d.code for d in result.errors] == ["unknown_artifact_token"]


def test_other_kinds_and_escapes_are_not_the_artifact_checks_business():
    assert unresolved_artifact_tokens(_dns("${var:GHOST_IP}"), _ARTIFACTS, "prd-contoso").ok
    assert unresolved_artifact_tokens(_dns("$" + "${artifact:ghost.image_tag}"), _ARTIFACTS, "prd-contoso").ok


# ---------------------------------------------------------------------------
# validate_secret_store_values() — `version` has no effect yet, and a Key Vault
# secret's value is a name, never a URL (docs/design/deployment-documentation.md)
# ---------------------------------------------------------------------------


def _environment_with_secret(**secret: object) -> EnvironmentService:
    service = EnvironmentService(
        data={"meta": {"name": "prd"}, "spec": {"secrets": [{"key": "APP_SECRET", **secret}]}},
    )
    service.validate()
    return service


def test_a_secret_with_a_version_gets_a_warning_not_an_error():
    result = _environment_with_secret(
        store="azure-keyvault", value="app-secret", version="3"
    ).validate_secret_store_values()
    assert result.ok
    assert [d.code for d in result.warnings] == ["secret_version_ignored"]
    assert result.warnings[0].location == "spec.secrets[0].version"


@pytest.mark.parametrize(
    "value",
    [
        "https://kv-example.vault.azure.net/secrets/appgw-cert",
        "HTTPS://kv-example.vault.azure.net/secrets/appgw-cert/0123",
        "http://localhost/secrets/x",
    ],
)
def test_a_keyvault_secret_whose_value_is_a_url_is_an_error(value):
    result = _environment_with_secret(store="azure-keyvault", value=value).validate_secret_store_values()
    assert [d.code for d in result.errors] == ["keyvault_secret_value_is_url"]
    assert result.errors[0].location == "spec.secrets[0].value"
    assert "variable" in result.messages()[0]


def test_a_keyvault_secret_name_passes():
    result = _environment_with_secret(store="azure-keyvault", value="appgw-cert").validate_secret_store_values()
    assert result.ok
    assert not result.warnings


def test_a_url_in_another_store_is_not_this_checks_business():
    """A `constant` secret may legitimately be a URL with credentials in it; only Key Vault names are checked."""
    result = _environment_with_secret(
        store="constant", value="https://user:pw@example.com"
    ).validate_secret_store_values()
    assert result.ok
