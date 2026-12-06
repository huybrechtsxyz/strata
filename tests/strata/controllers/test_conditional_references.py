#!/usr/bin/env python3
"""Tests for the references no `References(kind)` annotation carries (docs/design/graph-command.md)."""

from strata.controllers.conditional_references import (
    ConditionalReference,
    conditional_references,
    pin_references,
    store_references,
    token_references,
)
from strata.models.environment_model import EnvironmentModel
from strata.models.version_model import VersionModel


def _version(pins: dict) -> VersionModel:
    return VersionModel.model_validate(
        {"apiVersion": "strata.huybrechts.xyz/v2", "kind": "version", "meta": {"name": "prd"}, "spec": {"pins": pins}}
    )


def test_a_store_artifact_variable_names_its_artifact_at_its_value():
    dumped = {
        "spec": {
            "variables": [
                {"key": "REGION", "store": "constant", "value": "westeurope"},
                {"key": "API_TAG", "store": "artifact", "value": "example-api", "field": "image_tag"},
            ]
        }
    }

    assert store_references(dumped) == [
        ConditionalReference(
            location="spec.variables.1.value", kind="artifact", name="example-api", via="store", detail="API_TAG"
        )
    ]


def test_an_artifact_token_names_the_artifact_at_the_string_that_holds_it():
    dumped = {"spec": {"custom": {"api_image": "${artifact:example-api.image_ref}"}}}

    assert token_references(dumped, "artifact") == [
        ConditionalReference(location="spec.custom.api_image", kind="artifact", name="example-api", via="token")
    ]


def test_a_value_token_names_any_kind_and_a_short_key_names_nothing():
    dumped = {
        "spec": {
            "variables": [
                {"value": "${value:tenant.contoso.meta.name}"},
                {"value": "${value:widget.w1.x}"},  # a kind strata does not know: kept as written
                {"value": "${value:tenant}"},  # no name: no document
                {"value": "$${value:tenant.escaped.meta.name}"},  # escaped: a literal, not a token
            ]
        }
    }

    assert [(r.location, r.kind, r.name) for r in token_references(dumped, "value")] == [
        ("spec.variables.0.value", "tenant", "contoso"),
        ("spec.variables.1.value", "widget", "w1"),
    ]


def test_pins_name_modules_artifacts_and_assets_but_not_remotes():
    version = _version(
        {
            "images": {"db": {"version": "postgres:16"}},
            "charts": {"authentik": {"version": "2026.5.2"}},
            "remotes": {"infra": {"version": "v1.0.0"}},
            "artifacts": {"example-api": {"version": "1.4.2"}},
            "assets": {"contoso-api": {"version": "v2"}},
        }
    )
    services = {"db": [("authentik", object()), ("keycloak", object())]}

    found = [(r.location, r.kind, r.name, r.via) for r in pin_references(version, services)]  # type: ignore[arg-type]

    assert found == [
        ("spec.pins.images.db", "module", "authentik", "pin"),
        ("spec.pins.images.db", "module", "keycloak", "pin"),
        ("spec.pins.charts.authentik", "module", "authentik", "pin"),
        ("spec.pins.artifacts.example-api", "artifact", "example-api", "pin"),
        ("spec.pins.assets.contoso-api", "asset", "contoso-api", "pin"),
    ]


def test_an_image_pin_no_module_runs_names_nothing():
    """`stale_pin` reports it; the graph draws no edge to a module that is not there to name."""
    assert pin_references(_version({"images": {"ghost": {"version": "nginx:1"}}}), {}) == []


def test_a_document_reads_store_and_artifact_tokens_outside_meta_and_value_tokens_anywhere():
    environment = EnvironmentModel.model_validate(
        {
            "apiVersion": "strata.huybrechts.xyz/v2",
            "kind": "environment",
            "meta": {"name": "prd", "annotations": {"note": "${artifact:in-meta.image_ref}"}},
            "spec": {
                "variables": [
                    {"key": "API_TAG", "store": "artifact", "value": "example-api", "field": "image_tag"},
                    {"key": "CODE", "store": "constant", "value": "${value:tenant.contoso.meta.name}"},
                ]
            },
        }
    )

    found = [(r.kind, r.name, r.via) for r in conditional_references(environment, {})]

    assert found == [("artifact", "example-api", "store"), ("tenant", "contoso", "token")]


def test_a_name_still_holding_a_token_names_no_document():
    """A template's value before its parameter sets fill it in."""

    class _Template:
        def model_dump(self, **_kwargs):
            return {"spec": {"variables": [{"key": "API_TAG", "store": "artifact", "value": "${param:app.artifact}"}]}}

    assert store_references(_Template().model_dump())[0].name == "${param:app.artifact}"  # the walk finds it
    assert conditional_references(_Template(), {}) == []  # and it is left out


def test_a_templated_name_is_read_from_the_resolved_document_at_the_same_key():
    """The resolved list may be reordered by an `extends` merge: the item is matched by its `key`."""

    class _Dumped:
        def __init__(self, dumped):
            self._dumped = dumped

        def model_dump(self, **_kwargs):
            return self._dumped

    written = _Dumped({"spec": {"variables": [{"key": "IMG", "store": "artifact", "value": "${param:c.artifact}"}]}})
    resolved = _Dumped(
        {
            "spec": {
                "variables": [
                    {"key": "BASE", "store": "artifact", "value": "base-img"},
                    {"key": "IMG", "store": "artifact", "value": "api"},
                ]
            }
        }
    )

    found = conditional_references(written, {}, resolved=resolved)

    assert [(r.location, r.name, r.via) for r in found] == [("spec.variables.0.value", "api", "store")]
