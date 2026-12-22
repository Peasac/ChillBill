from __future__ import annotations

from pathlib import Path

import pytest

from gate.classifier import EffectClassifier, load_overrides, main
from gate.openapi import parse_operations
from shared.contracts import READ_TOOLS, EffectClass
from tests.gate.fake_erp import openapi_document

# The table in docs/interfaces.md.
EXPECTED = {
    **dict.fromkeys(READ_TOOLS, EffectClass.READ),
    "block_invoice": EffectClass.REVERSIBLE,
    "update_vendor_bank": EffectClass.REVERSIBLE,
    "post_invoice": EffectClass.COMPENSATABLE,
    "create_journal_entry": EffectClass.COMPENSATABLE,
    "reverse_journal_entry": EffectClass.COMPENSATABLE,
    "release_payment": EffectClass.IRREVERSIBLE,
}


@pytest.mark.parametrize(("tool", "effect"), sorted(EXPECTED.items()))
def test_every_tool_is_inferred_without_overrides(
    tool: str, effect: EffectClass
) -> None:
    found = EffectClassifier(openapi_document()).classify(tool)
    assert (found.effect_class, found.source) == (effect, "inferred")
    assert found.reason


def test_shipped_overrides_are_valid_for_the_erp() -> None:
    EffectClassifier(openapi_document(), load_overrides())


def test_unknown_tool_is_irreversible() -> None:
    found = EffectClassifier(openapi_document()).classify("wipe_ledger")
    assert (found.effect_class, found.source) == (EffectClass.IRREVERSIBLE, "unknown")


def test_override_wins_and_is_reported() -> None:
    classifier = EffectClassifier(
        openapi_document(), {"block_invoice": EffectClass.COMPENSATABLE}
    )
    sources = {row.tool: row.source for row in classifier.report()}
    assert sources.pop("block_invoice") == "override"
    assert set(sources.values()) == {"inferred"}


def test_a_write_cannot_be_overridden_to_read() -> None:
    with pytest.raises(ValueError, match="not a READ"):
        EffectClassifier(openapi_document(), {"release_payment": EffectClass.READ})


def test_override_for_a_missing_tool_is_an_error() -> None:
    with pytest.raises(ValueError, match="unknown tool"):
        EffectClassifier(openapi_document(), {"typo": EffectClass.REVERSIBLE})


@pytest.mark.parametrize(
    ("tool", "removed", "path", "method"),
    [
        ("block_invoice", "unblock", "/invoices/{invoice_id}/unblock", "post"),
        ("post_invoice", "reverse", "/journal-entries/{entry_id}/reverse", "post"),
        ("update_vendor_bank", "get", "/vendors/{vendor_id}", "get"),
    ],
)
def test_losing_the_way_back_makes_a_write_irreversible(
    tool: str, removed: str, path: str, method: str
) -> None:
    document = openapi_document()
    del document["paths"][path][method]
    found = EffectClassifier(document).classify(tool)
    assert found.effect_class is EffectClass.IRREVERSIBLE


@pytest.mark.parametrize("name", ["search_orders", "get_everything", "list_items"])
def test_a_post_is_never_inferred_as_read(name: str) -> None:
    document = {"paths": {"/x": {"post": {"operationId": name}}}}
    found = EffectClassifier(document).classify(name)
    assert found.effect_class is EffectClass.IRREVERSIBLE


def test_duplicate_operation_names_are_rejected() -> None:
    spec = {"operationId": "same"}
    with pytest.raises(ValueError, match="duplicate"):
        parse_operations({"paths": {"/a": {"get": spec}, "/b": {"get": spec}}})


def test_operations_without_id_get_a_name() -> None:
    assert set(parse_operations({"paths": {"/a/{b}": {"get": {}}}})) == {"get_a_b"}


def test_report_command(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    import json

    path = tmp_path / "openapi.json"
    path.write_text(json.dumps(openapi_document()), encoding="utf-8")
    assert main([str(path)]) == 0
    assert "release_payment" in capsys.readouterr().out
    assert main([]) == 2
