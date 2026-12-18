#!/usr/bin/env python3
"""Tests for `strata.utils.yaml_spans`: editor coordinates of values in strata YAML files."""

import re

from strata.utils.yaml_spans import Span, YamlSpans

TWO_DOCUMENTS = """apiVersion: strata.huybrechts.xyz/v2
kind: environment
meta:
  name: tst
spec:
  workspace: core
---
apiVersion: strata.huybrechts.xyz/v2
kind: Environment
meta:
  name: prd
spec:
  workspace: "edge"
  variables:
    - key: a
      value: one
    - key: b
      value: 'two'
  labels:
    app.kubernetes.io/name: shop
"""


def _text(text: str, span: Span) -> str:
    """The text a one-line span covers (columns as code points: these tests use ASCII lines only)."""
    line = text.splitlines()[span.line - 1]
    assert span.end_line == span.line
    return line[span.column - 1 : span.end_column - 1]


def test_finds_the_document_by_kind_and_name_case_ignored():
    spans = YamlSpans(TWO_DOCUMENTS)
    assert spans.document("environment", "prd") is not None
    assert spans.document("environment", "tst") is not None
    assert spans.document("environment", "acc") is None
    assert spans.document("workspace", "prd") is None


def test_a_plain_value_spans_exactly_its_text():
    spans = YamlSpans(TWO_DOCUMENTS)
    located = spans.locate("environment", "tst", "spec.workspace")
    assert located is not None
    span = spans.span_of(located.node)
    assert span == Span(6, 14, 6, 18)
    assert _text(TWO_DOCUMENTS, span) == "core"


def test_a_quoted_value_spans_its_text_without_the_quotes():
    spans = YamlSpans(TWO_DOCUMENTS)
    for location, expected in (("spec.workspace", "edge"), ("spec.variables.1.value", "two")):
        located = spans.locate("environment", "prd", location)
        assert located is not None
        assert _text(TWO_DOCUMENTS, spans.span_of(located.node)) == expected


def test_list_positions_pick_the_item_and_the_key_is_kept():
    spans = YamlSpans(TWO_DOCUMENTS)
    located = spans.locate("environment", "prd", "spec.variables.0.value")
    assert located is not None
    assert located.node.value == "one"
    assert located.key is not None and located.key.value == "value"


def test_a_key_holding_dots_is_one_segment():
    spans = YamlSpans(TWO_DOCUMENTS)
    located = spans.locate("environment", "prd", "spec.labels.app.kubernetes.io/name")
    assert located is not None
    assert located.node.value == "shop"


def test_a_location_the_file_does_not_write_has_no_place():
    spans = YamlSpans(TWO_DOCUMENTS)
    assert spans.locate("environment", "tst", "spec.variables.0.value") is None
    assert spans.locate("environment", "prd", "spec.variables.5.value") is None
    assert spans.locate("environment", "prd", "spec.variables.x") is None


def test_columns_count_utf16_units():
    text = "kind: environment\nmeta:\n  name: tst\nspec:\n  note: é😀 ${value:module.api.image}\n"
    spans = YamlSpans(text)
    located = spans.locate("environment", "tst", "spec.note")
    assert located is not None
    [(span, _match)] = spans.spans_in(located.node, re.compile(r"\$\{value:[^}]*\}"))
    # `  note: ` is 8 units, `é` 1, `😀` 2 (a surrogate pair), the space 1: the token starts at unit 13.
    assert span == Span(5, 13, 5, 13 + len("${value:module.api.image}"))


def test_lines_break_at_crlf_and_lone_cr_and_a_bom_is_not_counted():
    text = "﻿kind: environment\r\nmeta:\r  name: tst\nspec:\r\n  workspace: core\r\n"
    spans = YamlSpans(text)
    located = spans.locate("environment", "tst", "spec.workspace")
    assert located is not None
    assert spans.span_of(located.node) == Span(5, 14, 5, 18)
    name = spans.locate("environment", "tst", "meta.name")
    assert name is not None
    assert spans.span_of(name.node) == Span(3, 9, 3, 12)


def test_a_match_in_a_block_scalar_lands_on_its_own_line():
    text = "kind: module\nmeta:\n  name: api\nspec:\n  script: |\n    echo start\n    echo ${value:module.db.host}\n"
    spans = YamlSpans(text)
    located = spans.locate("module", "api", "spec.script")
    assert located is not None
    [(span, match)] = spans.spans_in(located.node, re.compile(r"\$\{value:[^}]*\}"))
    assert match.group(0) == "${value:module.db.host}"
    assert span == Span(7, 10, 7, 10 + len(match.group(0)))


def test_a_multi_line_quoted_value_keeps_its_whole_extent():
    text = 'kind: module\nmeta:\n  name: api\nspec:\n  note: "one\n    two"\n'
    spans = YamlSpans(text)
    located = spans.locate("module", "api", "spec.note")
    assert located is not None
    assert spans.span_of(located.node) == Span(5, 9, 6, 9)


def test_a_file_that_does_not_parse_has_no_documents():
    spans = YamlSpans("kind: module\nmeta: [unclosed\n")
    assert spans.document("module", "api") is None
    assert spans.locate("module", "api", "meta.name") is None


def test_as_dict_is_the_json_form():
    assert Span(1, 2, 3, 4).as_dict() == {"line": 1, "column": 2, "end_line": 3, "end_column": 4}


# ---------------------------------------------------------------------------
# finding_span: where a validate finding belongs
# ---------------------------------------------------------------------------

RESOURCES = """kind: resource
meta:
  name: vault
spec:
  sku: standard
---
kind: resource
meta:
  name: gateway
spec:
  sku: premium
  tiers:
    - a
"""


def test_a_finding_lands_in_the_document_it_names():
    spans = YamlSpans(RESOURCES)
    assert _text(RESOURCES, spans.finding_span("resource/gateway", "spec.sku")) == "premium"
    assert _text(RESOURCES, spans.finding_span("resource/vault", "meta.name")) == "vault"


def test_without_a_document_the_one_where_the_whole_location_exists():
    spans = YamlSpans(RESOURCES)
    assert spans.finding_span(None, "spec.tiers.0") == Span(13, 7, 13, 8)
    assert spans.finding_span(None, "spec.sku") is None, "both documents have it: no guess"


def test_a_single_document_file_needs_no_document():
    text = "kind: module\nmeta:\n  name: api\nspec:\n  image: x\n"
    assert _text(text, YamlSpans(text).finding_span(None, "spec.image")) == "x"


def test_a_section_lands_on_its_key_and_a_missing_field_on_its_nearest_parent():
    spans = YamlSpans(RESOURCES)
    assert _text(RESOURCES, spans.finding_span("resource/gateway", "spec.tiers")) == "tiers"
    assert _text(RESOURCES, spans.finding_span("resource/gateway", "spec.region")) == "spec"
    assert _text(RESOURCES, spans.finding_span("resource/gateway", "spec.tiers.4.name")) == "tiers"
    assert spans.finding_span("resource/gateway", "status.ready") is None, "not even the first key is there"


def test_a_document_not_in_the_file_falls_back_like_none():
    text = "kind: module\nmeta:\n  name: api\nspec:\n  image: x\n"
    spans = YamlSpans(text)
    assert _text(text, spans.finding_span("module/other", "spec.image")) == "x"
    assert _text(text, spans.finding_span("@infra/module/api", "spec.image")) == "x"


def test_a_short_form_value_is_the_place_itself():
    text = "kind: workspace\nmeta:\n  name: main\nspec:\n  providers:\n    - azure-main\n"
    assert _text(text, YamlSpans(text).finding_span(None, "spec.providers.0.provider")) == "azure-main"


ENVIRONMENT = """kind: environment
meta:
  name: prd
spec:
  variables:
    - key: REGION
      value: westeurope
  pins:
    artifacts:
      api: 2.0.0
      web:
        version: 1.0.0
"""


def test_a_declaration_in_a_list_is_its_item_key():
    spans = YamlSpans(ENVIRONMENT)
    assert spans.declaration_span("environment", "prd", "spec.variables", "key", "REGION") == Span(6, 12, 6, 18)
    assert spans.declaration_span("environment", "prd", "spec.variables", "key", "OTHER") is None


def test_a_declared_field_is_its_value_and_a_section_its_key():
    spans = YamlSpans(ENVIRONMENT)
    assert spans.declaration_span("environment", "prd", "meta.name") == Span(3, 9, 3, 12)
    assert spans.declaration_span("environment", "prd", "spec.pins.artifacts.api") == Span(10, 12, 10, 17)
    assert spans.declaration_span("environment", "prd", "spec.pins.artifacts.web") == Span(11, 7, 11, 10)


def test_a_declaration_the_file_does_not_write_has_no_place():
    spans = YamlSpans(ENVIRONMENT)
    assert spans.declaration_span("environment", "prd", "spec.tenant") is None
    assert spans.declaration_span("environment", "dev", "meta.name") is None
    assert spans.declaration_span("environment", "prd", "meta.name", "key", "x") is None


# ---------------------------------------------------------------------------
# fixes: where a replacement goes, which lines a removal takes
# ---------------------------------------------------------------------------

PINS = """kind: version
meta:
  name: v1
spec:
  pins:
    artifacts:
      api:
        version: 1.0.0
      # web is next
      web:
        version: 2.0.0

    charts:
      only: 1.0.0
  flow: [a, b]
  providers:
    - provider: azure-mian
      name: x
    - "azure-qq"
    - azure-zz
"""


def _lines(text: str, span: Span | None) -> str | None:
    """The whole lines a removal takes."""
    if span is None:
        return None
    assert span.column == 1 and span.end_column == 1
    return "".join(text.splitlines(keepends=True)[span.line - 1 : span.end_line - 1])


def test_a_removal_takes_the_entry_and_leaves_the_comment_of_the_next():
    spans = YamlSpans(PINS)
    assert (
        _lines(PINS, spans.removal("version/v1", "spec.pins.artifacts.api")) == "      api:\n        version: 1.0.0\n"
    )


def test_a_removal_leaves_the_blank_line_after_the_entry():
    spans = YamlSpans(PINS)
    assert (
        _lines(PINS, spans.removal("version/v1", "spec.pins.artifacts.web")) == "      web:\n        version: 2.0.0\n"
    )


def test_a_removal_takes_a_list_item_with_its_dash():
    spans = YamlSpans(PINS)
    assert _lines(PINS, spans.removal("version/v1", "spec.providers.1")) == '    - "azure-qq"\n'


def test_the_last_line_of_a_file_without_a_final_break_is_removed_to_its_end():
    text = PINS.removesuffix("\n")
    span = YamlSpans(text).removal("version/v1", "spec.providers.2")
    assert span == Span(20, 1, 20, 15)


def test_no_removal_that_would_leave_an_untidy_file():
    spans = YamlSpans(PINS)
    # The only entry of its collection: its key would be left empty.
    assert spans.removal("version/v1", "spec.pins.charts.only") is None
    # A flow list: the line would have to be rewritten.
    assert spans.removal("version/v1", "spec.flow.1") is None
    # The first key of a list item shares its line with the dash.
    assert spans.removal("version/v1", "spec.providers.0.provider") is None
    # The document itself, and a location the file does not write.
    assert spans.removal("version/v1", "") is None
    assert spans.removal("version/v1", "spec.pins.images.x") is None


def test_a_replacement_is_the_scalar_inside_its_quotes():
    spans = YamlSpans(PINS)
    span = spans.replacement("version/v1", "spec.providers.0.provider", "azure-mian", "azure-main")
    assert span is not None and _text(PINS, span) == "azure-mian"
    span = spans.replacement("version/v1", "spec.providers.1.provider", "azure-qq", "azure-main")
    assert span is not None and _text(PINS, span) == "azure-qq"


def test_no_replacement_when_the_file_says_something_else():
    spans = YamlSpans(PINS)
    assert spans.replacement("version/v1", "spec.providers.0.provider", "azure-other", "azure-main") is None
    assert spans.replacement("version/v1", "spec.pins.artifacts", "x", "y") is None


def test_no_replacement_whose_value_would_read_back_differently():
    spans = YamlSpans(PINS)
    # Plain: a value YAML would read as something else, or not as one scalar.
    assert spans.replacement("version/v1", "spec.providers.0.provider", "azure-mian", "a: b") is None
    assert spans.replacement("version/v1", "spec.providers.0.provider", "azure-mian", "#x") is None
    # Quoted: its own quote character would end the string.
    assert spans.replacement("version/v1", "spec.providers.1.provider", "azure-qq", 'a"b') is None


def test_offset_is_the_inverse_of_a_span_start_in_utf16_units():
    text = "kind: x\nmeta:\n  name: n\n  note: \U0001f600 after\r\nend: 1\n"
    spans = YamlSpans(text)
    after = text.index("after")
    span = spans.span_at(after, after + len("after"))
    # The emoji is two UTF-16 units: the column counts it so, and `offset()` reads it back.
    assert (span.line, span.column) == (4, 12)
    assert spans.offset(span.line, span.column) == after
    assert spans.offset(span.end_line, span.end_column) == after + len("after")
    assert spans.line_text(4) == "  note: \U0001f600 after"
    assert spans.offset(5, 99) == text.index("end: 1") + len("end: 1")
