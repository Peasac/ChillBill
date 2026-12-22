from __future__ import annotations

from pathlib import Path
from typing import Any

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


R, V, C, X = (
    EffectClass.READ,
    EffectClass.REVERSIBLE,
    EffectClass.COMPENSATABLE,
    EffectClass.IRREVERSIBLE,
)
# A made-up API that has nothing to do with accounting.
LIBRARY: list[tuple[str, str, str, EffectClass]] = [
    ("get", "/members", "list_members", R),
    ("get", "/members/{id}", "get_member", R),
    ("post", "/members", "create_member", X),
    ("put", "/members/{id}", "update_member", V),
    ("post", "/members/{id}/terminate", "terminate_member", X),
    ("delete", "/members/{id}", "delete_member", X),
    ("post", "/members/{id}/suspend", "suspend_member", V),
    ("post", "/members/{id}/resume", "resume_member", V),
    ("get", "/loans/{id}", "get_loan", R),
    ("post", "/loans", "create_loan", C),
    ("post", "/loans/{id}/cancel", "cancel_loan", C),
    ("post", "/loans/{id}/dispatch", "dispatch_loan", X),
    ("post", "/loans/{id}/escalate", "escalate_loan", X),
    ("get", "/deposits/{id}", "get_deposit", R),
    ("put", "/deposits/{id}/release", "release_deposit", X),
    ("put", "/deposits/{id}/refund", "refund_deposit", X),
    ("patch", "/deposits/{id}/pay", "pay_deposit", X),
    ("put", "/deposits/{id}/forfeit", "forfeit_deposit", X),
    ("post", "/reminders/{id}/send", "send_reminder", X),
    ("post", "/refunds", "create_refund", X),
    ("post", "/refunds/{id}/cancel", "cancel_refund", X),
    ("post", "/messages", "email_member", X),
    ("post", "/rooms/{id}/lock", "lock_room", X),
    ("post", "/cabinets/{id}/unlock", "unlock_cabinet", X),
]


def camel(name: str) -> str:
    first, *rest = name.split("_")
    return first + "".join(word.title() for word in rest)


@pytest.mark.parametrize("prefix", ["", "/api/v1", "/v2.1", "/API/v1beta2"])
@pytest.mark.parametrize("style", ["snake", "camel", "none"])
def test_inference_generalises_to_another_api(prefix: str, style: str) -> None:
    paths: dict[str, Any] = {}
    for method, path, name, _ in LIBRARY:
        operation_id = {"snake": name, "camel": camel(name), "none": None}[style]
        spec = {} if operation_id is None else {"operationId": operation_id}
        paths.setdefault(prefix + path, {})[method] = spec
    document = {"paths": paths}
    classifier = EffectClassifier(document)
    found = {
        (op.method.lower(), op.path.removeprefix(prefix)): classifier.classify(op.name)
        for op in parse_operations(document).values()
    }
    for method, path, name, effect in LIBRARY:
        assert found[method, path].effect_class is effect, (name, found[method, path])


def classify_all(*operations: tuple[str, str, str]) -> dict[str, EffectClass]:
    paths: dict[str, Any] = {}
    for method, path, name in operations:
        paths.setdefault(path, {})[method] = {"operationId": name}
    report = EffectClassifier({"paths": paths}).report()
    return {row.tool: row.effect_class for row in report}


def test_way_back_must_be_on_the_same_resource() -> None:
    found = classify_all(
        ("post", "/api/v1/loans", "create_loan"),
        ("post", "/api/v1/rooms/{id}/cancel", "cancel_room"),
        ("post", "/rpc/blockCard", "blockCard"),
        ("post", "/rpc/unblockUser", "unblockUser"),
        ("get", "/api/v1/rooms/{id}", "get_room"),
        ("put", "/api/v1/shelves/{id}", "update_shelf"),
    )
    assert found.pop("get_room") is R
    assert set(found.values()) == {X}


@pytest.mark.parametrize(
    ("method", "path", "name"),
    [
        ("put", "/x/{id}", "set_paid"),
        ("put", "/x/{id}", "xRelease"),
        ("put", "/x/{id}/release", "update_x"),
        ("put", "/x/{id}", "frobnicate_x"),
        ("post", "/x/{id}:terminate", "changeX"),
        ("get", "/x/{id}/print", "print_x"),
    ],
)
def test_doubtful_operations_are_irreversible(
    method: str, path: str, name: str
) -> None:
    found = classify_all((method, path, name), ("head", "/x/{id}", "head_x"))
    assert found[name] is X
    if method != "get":
        found = classify_all((method, path, name), ("get", "/x/{id}", "get_x"))
        assert found[name] is X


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
