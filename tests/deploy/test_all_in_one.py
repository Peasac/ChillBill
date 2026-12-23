"""The single container gives each service only what it needs."""

from __future__ import annotations

from deploy.all_in_one import environments

ENV = {
    "PATH": "/bin",
    "PORT": "10000",
    "DATABASE_URL": "postgresql://db",
    "GEMINI_API_KEY": "key",
    "UI_PASSWORD": "password",
    "SANDBOX_MODE": "1",
}


def test_only_the_ui_listens_on_the_network() -> None:
    erp, gate, ui = environments(ENV)
    assert (erp["HOST"], erp["PORT"]) == ("127.0.0.1", "8001")
    assert (gate["HOST"], gate["PORT"]) == ("127.0.0.1", "8000")
    assert (ui["HOSTNAME"], ui["PORT"]) == ("0.0.0.0", "10000")
    assert gate["ERP_URL"] == "http://127.0.0.1:8001"
    assert ui["GATE_URL"] == "http://127.0.0.1:8000"


def test_secrets_reach_only_the_service_that_needs_them() -> None:
    erp, gate, ui = environments(ENV)
    assert "GEMINI_API_KEY" in gate
    assert "UI_PASSWORD" in ui
    for name, others in {
        "GEMINI_API_KEY": (erp, ui),
        "UI_PASSWORD": (erp, gate),
        "DATABASE_URL": (ui,),
        "GATE_SERVICE_TOKEN": (erp,),
    }.items():
        assert all(name not in other for other in others), name


def test_the_service_token_is_shared_and_new_at_every_start() -> None:
    _, gate, ui = environments(ENV)
    assert gate["GATE_SERVICE_TOKEN"] == ui["GATE_SERVICE_TOKEN"]
    assert len(gate["GATE_SERVICE_TOKEN"]) >= 32
    assert environments(ENV)[1]["GATE_SERVICE_TOKEN"] != gate["GATE_SERVICE_TOKEN"]
    given = ENV | {"GATE_SERVICE_TOKEN": "t" * 32}
    assert environments(given)[2]["GATE_SERVICE_TOKEN"] == "t" * 32
