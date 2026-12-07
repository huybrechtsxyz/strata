#!/usr/bin/env python3
"""Tests for version pin checking (`version_pins.py`)."""

from pathlib import Path

import pytest
from solution_files import create_declared_sources

from strata.controllers.solution_context import open_solution
from strata.models.version_model import PIN_CATEGORIES

MANIFEST_TEMPLATE = """apiVersion: strata.huybrechts.xyz/v2
kind: solution
meta:
  name: test-solution
spec:
  remotes:
    - name: strata-remote
      type: git
      url: https://example.com/a.git
      reference: v1.0.0
    - name: external-remote
      type: git
      url: https://example.com/b.git
      reference: v1.0.0
      fetch: external
"""


def _write(root: Path, relative: str, content: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    create_declared_sources(root, content)


def _solution(tmp_path: Path, pins: str) -> Path:
    root = tmp_path / "sln"
    _write(root, "strata.yaml", MANIFEST_TEMPLATE)
    _write(
        root,
        "module.yaml",
        """apiVersion: strata.huybrechts.xyz/v2
kind: module
meta:
  name: web-module
spec:
  type: docker-compose
  default_labels:
    environment: test
  source:
    source_path: modules/web
  services:
    - name: web
      image: nginx:1.26
""",
    )
    _write(
        root,
        "chart-module.yaml",
        """apiVersion: strata.huybrechts.xyz/v2
kind: module
meta:
  name: chart-module
spec:
  type: helm
  default_labels:
    environment: test
  source:
    remote: strata-remote
    chart_name: some-chart
""",
    )
    _write(
        root,
        "version.yaml",
        f"apiVersion: strata.huybrechts.xyz/v2\nkind: version\nmeta:\n  name: prd\nspec:\n{pins}\n",
    )
    return root


def _resolve(root: Path):
    context = open_solution(root)
    assert context.ok, context.diagnostics.messages()
    context.resolve()
    # These solutions have a version document no deployment lists, which is information of its own
    # (version_document_unlisted, tested in test_version_composition.py); this file is about pin targets.
    context.diagnostics.items[:] = [d for d in context.diagnostics.items if d.code != "version_document_unlisted"]
    return context


# ---------------------------------------------------------------------------
# Resolvable pins produce nothing
# ---------------------------------------------------------------------------


def test_resolvable_pins_produce_no_findings(tmp_path):
    context = _resolve(
        _solution(
            tmp_path,
            "  pins:\n"
            "    images:\n      web: nginx:1.27\n"
            "    charts:\n      chart-module: 2.0.0\n"
            "    remotes:\n      strata-remote: v2.0.0\n",
        )
    )
    assert context.diagnostics.messages() == []


# ---------------------------------------------------------------------------
# Image pins: a whole reference that pins something, for the image the service runs
# ---------------------------------------------------------------------------

_IMAGE_DIGEST = "sha256:" + "9f86d081" * 8


def _image_pin(tmp_path: Path, value: str) -> Path:
    return _solution(tmp_path, f"  pins:\n    images:\n      web: '{value}'\n")


@pytest.mark.parametrize(
    "value",
    [
        "nginx:1.27",
        "docker.io/library/nginx:1.27",
        "index.docker.io/library/nginx:1.27-alpine",
        f"nginx@{_IMAGE_DIGEST}",
        f"nginx:1.27@{_IMAGE_DIGEST}",
    ],
)
def test_an_image_pin_naming_the_service_image_with_a_tag_or_digest_is_clean(tmp_path, value):
    assert _resolve(_image_pin(tmp_path, value)).diagnostics.messages() == []


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        ("1.27", "has no tag or digest, so it pins nothing"),
        ("nginx", "has no tag or digest, so it pins nothing"),
        ("Nginx:1.27", "may hold only lowercase letters"),
        ("nginx:", "nothing follows ':'"),
        ("nginx@", "nothing follows '@'"),
        ("nginx:-1", "the tag '-1'"),
        ("nginx@sha256:abc", "the digest 'sha256:abc'"),
        ("bad_host:99/nginx:1.27", "the registry 'bad_host:99' is not a host name"),
    ],
)
def test_an_image_pin_of_another_shape_is_an_error(tmp_path, value, reason):
    context = _resolve(_image_pin(tmp_path, value))
    assert not context.ok
    [error] = context.diagnostics.errors
    assert error.code == "image_pin_invalid"
    assert error.location == "spec.pins.images.web.version"
    assert error.message.startswith(f"image pin 'web': '{value}'")
    assert reason in error.message


def test_a_tag_only_image_pin_suggests_the_service_image_with_that_tag(tmp_path):
    [error] = _resolve(_image_pin(tmp_path, "1.27")).diagnostics.errors
    assert "for example 'nginx:1.27'" in error.message


def test_a_name_only_image_pin_asks_for_the_tag(tmp_path):
    [error] = _resolve(_image_pin(tmp_path, "nginx")).diagnostics.errors
    assert "Add the tag, for example 'nginx:<tag>'" in error.message


def test_an_image_pin_naming_another_image_is_a_warning(tmp_path):
    context = _resolve(_image_pin(tmp_path, "redis:7"))
    assert context.ok
    [warning] = context.diagnostics.warnings
    assert warning.code == "image_pin_renamed"
    assert warning.location == "spec.pins.images.web.version"
    assert "pulls 'redis', but service 'web' runs 'nginx' (module 'web-module')" in warning.message


def test_an_image_pin_is_judged_against_every_service_with_that_name(tmp_path):
    root = _image_pin(tmp_path, "redis:7")
    _write(
        root,
        "other.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: module\nmeta:\n  name: other-module\nspec:\n"
        "  type: docker-compose\n  default_labels:\n    environment: test\n  source:\n    source_path: modules/o\n"
        "  services:\n    - name: web\n      image: docker.io/library/redis:6\n",
    )
    assert _resolve(root).diagnostics.messages() == []


@pytest.mark.parametrize(
    ("service", "hint"), [("    - name: web\n", False), ("    - name: web\n      artifact: catalog\n", True)]
)
def test_an_image_pin_for_a_service_with_no_image_changes_nothing(tmp_path, service, hint):
    root = _with_artifact(_image_pin(tmp_path, "nginx:1.27"))
    module = (root / "module.yaml").read_text(encoding="utf-8")
    (root / "module.yaml").write_text(
        module.replace("    - name: web\n      image: nginx:1.26\n", service), encoding="utf-8"
    )
    context = _resolve(root)
    assert context.ok
    [warning] = context.diagnostics.warnings
    assert warning.code == "pin_not_applicable"
    assert "targets a service that declares no image (module 'web-module'), so the pin changes nothing" in (
        warning.message
    )
    assert ("pins.artifacts" in warning.message) is hint


def test_a_stale_image_pin_is_still_shape_checked(tmp_path):
    context = _resolve(_solution(tmp_path, "  pins:\n    images:\n      ghost: '1.27'\n"))
    assert [d.code for d in context.diagnostics.errors] == ["image_pin_invalid"]
    assert [d.code for d in context.diagnostics.warnings] == ["stale_pin"]
    assert "Write the whole reference, NAME:TAG" in context.diagnostics.errors[0].message


# ---------------------------------------------------------------------------
# Stale pins — warnings, not failures
# ---------------------------------------------------------------------------


def test_image_pin_matching_no_service_is_a_warning(tmp_path):
    context = _resolve(_solution(tmp_path, "  pins:\n    images:\n      ghost-service: nginx:1.27\n"))
    assert context.ok  # warnings alone do not fail the run
    warning = context.diagnostics.warnings[0]
    assert warning.code == "stale_pin"
    assert "ghost-service" in warning.message


def test_chart_pin_matching_no_module_is_a_warning(tmp_path):
    context = _resolve(_solution(tmp_path, "  pins:\n    charts:\n      ghost-module: 1.0.0\n"))
    assert context.ok
    assert context.diagnostics.warnings[0].code == "stale_pin"


def test_remote_pin_matching_no_remote_is_a_warning(tmp_path):
    context = _resolve(_solution(tmp_path, "  pins:\n    remotes:\n      ghost-remote: v1.0.0\n"))
    assert context.ok
    assert context.diagnostics.warnings[0].code == "stale_pin"


# ---------------------------------------------------------------------------
# Pin exists but cannot apply
# ---------------------------------------------------------------------------


def test_chart_pin_against_a_git_mode_module_is_a_warning(tmp_path):
    """The module exists, but has no chart_name — a real, non-stale mismatch."""
    context = _resolve(_solution(tmp_path, "  pins:\n    charts:\n      web-module: 1.0.0\n"))
    assert context.ok
    warning = context.diagnostics.warnings[0]
    assert warning.code == "pin_not_applicable"
    assert "not chart-based" in warning.message


def test_remote_pin_against_fetch_external_is_an_error(tmp_path):
    """ADR-0019: CI already placed it before strata ran — this must fail the run."""
    context = _resolve(_solution(tmp_path, "  pins:\n    remotes:\n      external-remote: v9.9.9\n"))
    assert not context.ok
    error = context.diagnostics.errors[0]
    assert error.code == "pin_not_applicable"
    assert "fetch:external" in error.message


# ---------------------------------------------------------------------------
# Attribution and scope
# ---------------------------------------------------------------------------


def _with_assets(root: Path) -> Path:
    header = "apiVersion: strata.huybrechts.xyz/v2\nkind: asset\n"
    location = "  location:\n    type: git\n    url: https://example.com/c.git\n    reference: v1\n"
    _write(root, "asset-located.yaml", header + "meta:\n  name: located-api\nspec:\n  source_path: api\n" + location)
    _write(
        root,
        "asset-external.yaml",
        header + "meta:\n  name: external-api\nspec:\n  source_path: api\n" + location + "    fetch: external\n",
    )
    _write(
        root,
        "asset-remote.yaml",
        header + "meta:\n  name: remote-api\nspec:\n  source_path: api\n  remote: strata-remote\n",
    )
    return root


def test_asset_pin_against_a_located_asset_is_clean(tmp_path):
    root = _with_assets(_solution(tmp_path, "  pins:\n    assets:\n      located-api: v2\n"))
    assert _resolve(root).diagnostics.messages() == []


def test_asset_pin_matching_no_asset_is_a_warning(tmp_path):
    root = _with_assets(_solution(tmp_path, "  pins:\n    assets:\n      ghost-api: v2\n"))
    context = _resolve(root)
    assert context.ok
    assert context.diagnostics.warnings[0].code == "stale_pin"
    assert context.diagnostics.warnings[0].location == "spec.pins.assets.ghost-api"


def test_asset_pin_against_a_manifest_remote_asset_is_a_warning_pointing_at_remotes(tmp_path):
    root = _with_assets(_solution(tmp_path, "  pins:\n    assets:\n      remote-api: v2\n"))
    context = _resolve(root)
    assert context.ok
    warning = context.diagnostics.warnings[0]
    assert warning.code == "pin_not_applicable"
    assert "pins.remotes" in warning.message


def test_asset_pin_against_a_fetch_external_location_is_an_error(tmp_path):
    root = _with_assets(_solution(tmp_path, "  pins:\n    assets:\n      external-api: v2\n"))
    context = _resolve(root)
    assert not context.ok
    error = context.diagnostics.errors[0]
    assert error.code == "pin_not_applicable"
    assert "fetch:external" in error.message


# ---------------------------------------------------------------------------
# Artifact pins
# ---------------------------------------------------------------------------


def _with_artifact(root: Path) -> Path:
    _write(
        root,
        "artifact.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: artifact\nmeta:\n  name: catalog\n"
        "spec:\n  image_name: example/catalog-api\n",
    )
    return root


def test_artifact_pin_against_a_real_artifact_is_clean(tmp_path):
    root = _with_artifact(_solution(tmp_path, "  pins:\n    artifacts:\n      catalog: '1.2.3'\n"))
    assert _resolve(root).diagnostics.messages() == []


def test_artifact_pin_matching_no_artifact_is_a_warning(tmp_path):
    root = _with_artifact(_solution(tmp_path, "  pins:\n    artifacts:\n      catalog-api: '1.2.3'\n"))
    context = _resolve(root)
    assert context.ok
    warning = context.diagnostics.warnings[0]
    assert warning.code == "stale_pin"
    assert warning.location == "spec.pins.artifacts.catalog-api"
    assert "catalog-api" in warning.message


_DIGEST = "sha256:" + "9f86d081" * 8


@pytest.mark.parametrize("value", ["1.2.3", _DIGEST, f"1.2.3@{_DIGEST}"])
def test_an_artifact_pin_may_be_a_tag_a_digest_or_both(tmp_path, value):
    root = _with_artifact(_solution(tmp_path, f"  pins:\n    artifacts:\n      catalog: '{value}'\n"))
    assert _resolve(root).diagnostics.messages() == []


def test_an_artifact_pin_of_another_shape_is_an_error(tmp_path):
    root = _with_artifact(_solution(tmp_path, "  pins:\n    artifacts:\n      catalog: '1.2.3@sha256:abc'\n"))
    context = _resolve(root)
    assert not context.ok
    [error] = context.diagnostics.errors
    assert error.code == "artifact_tag_invalid"
    assert error.location == "spec.pins.artifacts.catalog.version"
    assert error.message.startswith("artifact pin 'catalog': '1.2.3@sha256:abc' is not a tag (1.4.2)")


# ---------------------------------------------------------------------------
# Every category is checked
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("category", PIN_CATEGORIES)
def test_every_pin_category_reports_a_pin_naming_nothing_as_stale(tmp_path, category):
    """A new category added to `PIN_CATEGORIES` without a branch in `check_version_pins()` fails here."""
    value = "nginx:1.27" if category == "images" else "x"
    context = _resolve(_solution(tmp_path, f"  pins:\n    {category}:\n      ghost: {value}\n"))
    assert context.ok
    warnings = context.diagnostics.warnings
    assert [w.code for w in warnings] == ["stale_pin"]
    assert warnings[0].location == f"spec.pins.{category}.ghost"


# ---------------------------------------------------------------------------
# Attribution and scope
# ---------------------------------------------------------------------------


def test_finding_is_attributed_to_the_version_document(tmp_path):
    context = _resolve(_solution(tmp_path, "  pins:\n    images:\n      ghost: x\n"))
    assert "version.yaml" in str(context.diagnostics.warnings[0].source)


def test_location_names_the_category_and_key(tmp_path):
    context = _resolve(_solution(tmp_path, "  pins:\n    images:\n      ghost: x\n"))
    assert context.diagnostics.warnings[0].location == "spec.pins.images.ghost"


def test_checked_once_per_version_document_not_per_referencing_deployment(tmp_path):
    """A version file shared by two deployments must not be double-reported."""
    root = _solution(tmp_path, "  pins:\n    images:\n      ghost: x\n")
    _write(
        root,
        "workspace.yaml",
        """apiVersion: strata.huybrechts.xyz/v2
kind: workspace
meta:
  name: main
spec:
  providers: [azure-main]
  provisioners:
    - name: tf
      tool: terraform
      source: {source_path: terraform/main}
""",
    )
    _write(
        root,
        "provider.yaml",
        """apiVersion: strata.huybrechts.xyz/v2
kind: provider
meta:
  name: azure-main
spec:
  type: azure
  region: westeurope
""",
    )
    for name in ("dep-a", "dep-b"):
        _write(
            root,
            f"{name}.yaml",
            f"apiVersion: strata.huybrechts.xyz/v2\nkind: deployment\nmeta:\n  name: {name}\n"
            "spec:\n  workspace: main\n  environments: [prd]\n  version: prd\n",
        )
    _write(
        root,
        "environment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: environment\nmeta:\n  name: prd\nspec: {}\n",
    )

    context = _resolve(root)
    assert len(context.diagnostics.warnings) == 1


def test_no_version_documents_means_nothing_to_check(tmp_path):
    root = tmp_path / "sln"
    _write(root, "strata.yaml", MANIFEST_TEMPLATE)
    context = _resolve(root)
    assert context.ok


# ---------------------------------------------------------------------------
# log_pin_applied() (ADR-0019 decision 7 — "every application must be logged")
# ---------------------------------------------------------------------------


def test_log_pin_applied_emits_a_structured_entry():
    import io
    import json

    from strata.controllers.version_pins import log_pin_applied
    from strata.logging.config import configure_logging, get_logger, shutdown_logging

    stream = io.StringIO()
    try:
        configure_logging(level="INFO", json_output=True, stream=stream)
        log_pin_applied("images", "web", "nginx:1.26", "nginx:1.27", "prd")
    finally:
        shutdown_logging()

    line = stream.getvalue().strip().splitlines()[-1]
    payload = json.loads(line)
    assert payload["event"] == "version pin applied"
    assert payload["category"] == "images"
    assert payload["name"] == "web"
    assert payload["declared"] == "nginx:1.26"
    assert payload["pinned"] == "nginx:1.27"
    assert payload["version"] == "prd"
    # Re-fetch via get_logger to confirm it's the same bound-logger path
    # other callers in this module will use — not a separate mechanism.
    assert get_logger(__name__) is not None


def test_log_pin_applied_accepts_none_declared_value():
    """A target that declared nothing of its own before the pin applied
    (e.g. a module service with no `image` set) is a valid, real case."""
    import io
    import json

    from strata.controllers.version_pins import log_pin_applied
    from strata.logging.config import configure_logging, shutdown_logging

    stream = io.StringIO()
    try:
        configure_logging(level="INFO", json_output=True, stream=stream)
        log_pin_applied("charts", "chart-module", None, "2024.12.0", "prd")
    finally:
        shutdown_logging()

    line = stream.getvalue().strip().splitlines()[-1]
    payload = json.loads(line)
    assert payload["declared"] is None
    assert payload["pinned"] == "2024.12.0"
