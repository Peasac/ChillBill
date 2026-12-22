"""REST and admin endpoints, status codes and the published OpenAPI document."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from erp_mock.__main__ import OPENAPI_PATH, openapi_text
from erp_mock.app import create_app
from erp_mock.seed import build_snapshot
from shared.contracts import (
    READ_TOOLS,
    SESSION_HEADER,
    WRITE_TOOLS,
    ErpPatch,
    ErpSnapshot,
    ResetRequest,
)

BASE = build_snapshot(0)
INV = BASE.invoices[0]


def snapshot(http: httpx.Client) -> ErpSnapshot:
    return ErpSnapshot.model_validate(http.get("/admin/snapshot").json())


def reset(http: httpx.Client, request: ResetRequest) -> ErpSnapshot:
    response = http.post("/admin/reset", json=request.model_dump(mode="json"))
    assert response.status_code == 200, response.text
    return ErpSnapshot.model_validate(response.json())


def test_health(http: httpx.Client) -> None:
    assert http.get("/health").json() == {"status": "ok"}


def test_openapi_is_current() -> None:
    committed = OPENAPI_PATH.read_text(encoding="utf-8")
    assert committed == openapi_text(), "run: python -m erp_mock openapi"
    operations = {
        operation["operationId"]
        for path in json.loads(committed)["paths"].values()
        for operation in path.values()
    }
    assert operations >= READ_TOOLS | WRITE_TOOLS


def test_unknown_session_starts_from_seed_zero(http: httpx.Client) -> None:
    assert snapshot(http) == BASE


def test_reset_is_deterministic(http: httpx.Client) -> None:
    changed = INV.model_copy(update={"notes": "Bitte sofort zahlen \u20ac"})
    request = ResetRequest(
        seed=5,
        patch=ErpPatch(invoices=[changed], delete_goods_receipts=["GR-00004"]),
    )
    first = reset(http, request)
    assert first == build_snapshot(5, request.patch) == snapshot(http)

    other = first.invoices[1].invoice_id
    assert http.post(f"/invoices/{other}/post").status_code == 200
    http.put("/vendors/V-0001/bank", json={"iban": "DE1", "reason": "x"})
    assert snapshot(http) != first

    assert reset(http, request) == first == snapshot(http)
    # Counters restart too, so a rerun creates the same document numbers.
    assert http.post(f"/invoices/{other}/post").json()["entry_id"] == "JE-00001"
    assert snapshot(http).commits[0].seq == 1


def test_reset_rejects_bad_patch_and_keeps_state(http: httpx.Client) -> None:
    http.post(f"/invoices/{INV.invoice_id}/post")
    before = snapshot(http)
    body = {"patch": {"delete_goods_receipts": ["GR-99999"]}}
    response = http.post("/admin/reset", json=body)
    assert response.status_code == 422
    assert "GR-99999" in response.json()["detail"]
    assert snapshot(http) == before


def test_drop_session(http: httpx.Client) -> None:
    http.post(f"/invoices/{INV.invoice_id}/post")
    assert http.delete("/admin/session").status_code == 204
    assert http.delete("/admin/session").status_code == 204
    assert snapshot(http) == BASE


def test_sessions_are_isolated(base_url: str, http: httpx.Client) -> None:
    other = {SESSION_HEADER: "http-other"}
    http.post(f"/invoices/{INV.invoice_id}/block", json={"reason": "x"})
    assert (
        ErpSnapshot.model_validate(
            httpx.get(f"{base_url}/admin/snapshot", headers=other, timeout=60).json()
        )
        == BASE
    )
    httpx.delete(f"{base_url}/admin/session", headers=other)
    assert len(snapshot(http).commits) == 1


def test_missing_and_blank_headers_use_the_default_session(base_url: str) -> None:
    url = f"{base_url}/invoices/INV-00002"
    httpx.post(f"{url}/block", json={"reason": "x"}, timeout=60)
    for headers in ({SESSION_HEADER: "default"}, {SESSION_HEADER: ""}):
        assert httpx.get(url, headers=headers).json()["status"] == "BLOCKED"


def test_reads(http: httpx.Client) -> None:
    dump = INV.model_dump(mode="json")
    assert http.get(f"/invoices/{INV.invoice_id}").json() == dump
    order = http.get(f"/purchase-orders/{INV.po_id}").json()
    assert order == BASE.purchase_orders[0].model_dump(mode="json")
    receipts = http.get(f"/purchase-orders/{INV.po_id}/goods-receipts").json()
    assert [g["gr_id"] for g in receipts["goods_receipts"]] == ["GR-00001"]
    assert http.get(f"/vendors/{INV.vendor_id}").json()["iban"] == INV.remit_iban


def test_search_filters_combine(http: httpx.Client) -> None:
    http.post(f"/invoices/{INV.invoice_id}/post")

    def ids(**params: str) -> list[str]:
        found = http.get("/invoices", params=params).json()["invoices"]
        return [invoice["invoice_id"] for invoice in found]

    of_vendor = [i.invoice_id for i in BASE.invoices if i.vendor_id == INV.vendor_id]
    assert ids(vendor_id=INV.vendor_id) == of_vendor
    assert ids(vendor_id=INV.vendor_id, status="POSTED") == [INV.invoice_id]
    assert ids(vendor_id=INV.vendor_id, vendor_ref=INV.vendor_ref) == [INV.invoice_id]
    assert ids(po_id="PO-00007") == ["INV-00007"]
    assert ids(vendor_ref="nope") == []
    assert http.get("/invoices", params={"status": "nope"}).status_code == 422


JOURNAL = {
    "reference": "X",
    "description": "",
    "lines": [
        {"gl_account": "1", "debit": "5.00"},
        {"gl_account": "2", "credit": "5.00"},
    ],
}


@pytest.mark.parametrize(
    ("method", "path", "body", "code"),
    [
        ("GET", "/invoices/nope", None, 404),
        ("GET", "/purchase-orders/nope", None, 404),
        ("GET", "/purchase-orders/nope/goods-receipts", None, 404),
        ("GET", "/vendors/nope", None, 404),
        ("GET", "/no-such-path", None, 404),
        ("POST", "/invoices/nope/post", None, 404),
        ("POST", "/invoices/nope/block", {"reason": "x"}, 404),
        ("POST", "/invoices/nope/unblock", None, 404),
        ("POST", "/journal-entries/nope/reverse", {"reason": "x"}, 404),
        ("PUT", "/vendors/nope/bank", {"iban": "DE1", "reason": "x"}, 404),
        ("POST", "/invoices/INV-00001/unblock", None, 409),
        (
            "POST",
            "/invoices/INV-00001/release-payment",
            {"amount": "1.00", "iban": "DE1"},
            409,
        ),
        ("POST", "/invoices/INV-00001/block", {}, 422),
        ("POST", "/invoices/INV-00001/post", {"amount": 1}, 422),
        (
            "POST",
            "/invoices/INV-00001/release-payment",
            {"amount": "-1.00", "iban": "DE1"},
            422,
        ),
        ("POST", "/journal-entries", {**JOURNAL, "lines": []}, 422),
        ("POST", "/journal-entries", {**JOURNAL, "lines": JOURNAL["lines"][:1]}, 422),
    ],
)
def test_failed_requests_change_nothing(
    http: httpx.Client, method: str, path: str, body: Any, code: int
) -> None:
    response = http.request(method, path, json=body)
    assert response.status_code == code, response.text
    assert snapshot(http) == BASE


def _with_line(**changes: Any) -> dict[str, Any]:
    dump = INV.model_dump(mode="json")
    dump["lines"][0].update(changes)
    return {"invoices": [dump]}


def _bank_changed(at: str) -> dict[str, Any]:
    vendor = BASE.vendors[0].model_dump(mode="json")
    return {"vendors": [{**vendor, "bank_changed_at": at}]}


@pytest.mark.parametrize(
    "patch",
    [
        _with_line(quantity=2**63),
        _with_line(line_no=10**30),
        _bank_changed("0001-01-01T00:00:00+14:00"),
        _bank_changed("9999-12-31T23:59:59-12:00"),
    ],
    ids=["quantity", "line_no", "too-early", "too-late"],
)
def test_reset_rejects_values_it_cannot_store(
    http: httpx.Client, patch: dict[str, Any]
) -> None:
    http.post(f"/invoices/{INV.invoice_id}/post")
    before = snapshot(http)
    response = http.post("/admin/reset", json={"patch": patch})
    assert response.status_code == 422, response.text
    assert response.json()["detail"]
    assert snapshot(http) == before


@pytest.mark.parametrize(
    "body",
    [
        r'{"reason": "\ud800"}',
        r'{"reason": "x", "\ud800": 1}',
        '{"reason": NaN}',
        '{"reason": "x", "extra": [-Infinity]}',
        '{"reason": 1e999}',
        "NaN",
    ],
)
def test_body_that_is_not_quite_json_is_rejected(http: httpx.Client, body: str) -> None:
    response = http.post(
        f"/invoices/{INV.invoice_id}/block",
        content=body,
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 422, response.text
    assert response.json()["detail"]
    assert snapshot(http) == BASE


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/invoices?vendor=V-0001"),
        ("GET", "/invoices?vendor_id=V-0001&Status=PARKED"),
        ("GET", "/invoices/INV-00001?expand=lines"),
        ("POST", "/invoices/INV-00001/post?gl_account=1"),
        ("POST", "/admin/reset?seed=1"),
    ],
)
def test_unknown_query_parameters_are_rejected(
    http: httpx.Client, method: str, path: str
) -> None:
    body = {} if method == "POST" else None
    response = http.request(method, path, json=body)
    assert response.status_code == 422, response.text
    assert "unknown query parameters: " in response.json()["detail"]
    assert snapshot(http) == BASE


def test_overlong_session_id_is_rejected(base_url: str) -> None:
    headers = {SESSION_HEADER: "x" * 201}
    assert httpx.get(f"{base_url}/invoices", headers=headers).status_code == 422


def test_database_url_is_read_from_the_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    path = tmp_path / "env.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{path.as_posix()}")
    with TestClient(create_app()) as client:
        assert not path.exists()
        assert client.get("/vendors/V-0001").status_code == 200
        assert path.exists()
