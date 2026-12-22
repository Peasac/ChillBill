from __future__ import annotations

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from itertools import pairwise
from pathlib import Path

import pytest
from sqlalchemy import Engine, text

from gate.audit import GENESIS, AuditLog, record_hash
from gate.report import _row, build_pdf
from gate.storage import open_database
from shared.contracts import (
    AuditEvent,
    AuditRecord,
    ChainStatus,
    Decision,
    EffectClass,
    GateStatus,
    Verdict,
)
from tests.gate.conftest import post


def append(engine: Engine, session: str = "default", note: str = "ok") -> AuditRecord:
    with engine.begin() as conn:
        return AuditLog(engine).append(
            conn,
            event=AuditEvent.DECISION,
            call=post(session),
            effect_class=EffectClass.COMPENSATABLE,
            verdict=Verdict(decision=Decision.ALLOW, reasons=[note], confidence=1.0),
            status=GateStatus.EXECUTED,
            actor="agent",
            detail={"latency_ms": 1.5, "text": "Zürich \x00 <b>"},
        )


@pytest.fixture
def log(engine: Engine) -> AuditLog:
    for number in range(5):
        append(engine, note=f"record {number}")
    return AuditLog(engine)


def sql(engine: Engine, statement: str) -> None:
    with engine.begin() as conn:
        assert conn.execute(text(statement)).rowcount > 0


def test_chain_links_and_verifies(log: AuditLog) -> None:
    records = log.records("default")
    assert [r.seq for r in records] == [1, 2, 3, 4, 5]
    assert records[0].prev_hash == GENESIS
    assert all(b.prev_hash == a.hash for a, b in pairwise(records))
    assert log.verify_chain("default") == ChainStatus(valid=True, records=5)
    assert log.verify_chain("unused") == ChainStatus(valid=True, records=0)


def test_hash_follows_the_contract(log: AuditLog) -> None:
    """Recomputed from the API form, exactly as ``AuditRecord`` documents it."""
    data = log.records("default")[2].model_dump(mode="json")
    stored = data.pop("hash")
    form = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    assert hashlib.sha256(form.encode()).hexdigest() == stored


ROWS = "gate_audit_records"


@pytest.mark.parametrize(
    ("statement", "bad"),
    [
        (f"UPDATE {ROWS} SET body=replace(body,'record 2','record x') WHERE seq=3", 3),
        (f"UPDATE {ROWS} SET body = body || ' ' WHERE seq = 3", 3),
        (f"UPDATE {ROWS} SET body = '{{}}' WHERE seq = 3", 3),
        (f"UPDATE {ROWS} SET hash = 'x' WHERE seq = 2", 2),
        (f"DELETE FROM {ROWS} WHERE seq = 1", 1),
        (f"DELETE FROM {ROWS} WHERE seq = 3", 3),
        (f"DELETE FROM {ROWS} WHERE seq > 3", 4),
        (f"DELETE FROM {ROWS}", 1),
        ("DELETE FROM gate_audit_heads", 6),
        ("UPDATE gate_audit_heads SET hash = 'x'", 6),
    ],
)
def test_tampering_is_detected(
    engine: Engine, log: AuditLog, statement: str, bad: int
) -> None:
    sql(engine, statement)
    status = log.verify_chain("default")
    assert not status.valid
    assert status.first_bad_seq == bad
    assert status.error


def test_reordering_is_detected(engine: Engine, log: AuditLog) -> None:
    for old, new in ((2, 99), (3, 2), (99, 3)):
        sql(engine, f"UPDATE {ROWS} SET seq = {new} WHERE seq = {old}")
    assert log.verify_chain("default").first_bad_seq == 2


def test_recomputing_one_hash_is_not_enough(engine: Engine, log: AuditLog) -> None:
    record = json.loads(log.records("default")[2].model_dump_json())
    record["actor"] = "nobody"
    record["hash"] = record_hash(record)
    body = json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    with engine.begin() as conn:
        conn.execute(
            text(f"UPDATE {ROWS} SET body = :b, hash = :h WHERE seq = 3"),
            {"b": body, "h": record["hash"]},
        )
    assert log.verify_chain("default").first_bad_seq == 4


def test_records_cannot_move_between_sessions(engine: Engine, log: AuditLog) -> None:
    sql(engine, f"UPDATE {ROWS} SET session_id = 'other'")
    sql(engine, "UPDATE gate_audit_heads SET session_id = 'other'")
    assert not log.verify_chain("other").valid


def test_failed_transaction_leaves_no_gap(engine: Engine, log: AuditLog) -> None:
    with pytest.raises(RuntimeError), engine.begin() as conn:
        AuditLog(engine).append(
            conn,
            event=AuditEvent.DECISION,
            call=post(),
            effect_class=EffectClass.READ,
            verdict=Verdict(decision=Decision.ALLOW, confidence=1.0),
            status=GateStatus.FAILED,
            actor="a",
        )
        raise RuntimeError
    append(engine)
    assert log.verify_chain("default") == ChainStatus(valid=True, records=6)


def test_concurrent_appends_keep_every_chain_intact(engine: Engine) -> None:
    sessions = ["a", "b"] * 20
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda session: append(engine, session), sessions))
    log = AuditLog(engine)
    for session in ("a", "b"):
        assert log.verify_chain(session) == ChainStatus(valid=True, records=20)


def test_paging_and_export(log: AuditLog) -> None:
    assert [r.seq for r in log.records("default", after_seq=2, limit=2)] == [3, 4]
    previous = GENESIS
    lines = list(log.export_jsonl("default"))
    assert len(lines) == 5
    for line in lines:
        data = json.loads(line)
        assert data["prev_hash"] == previous
        assert record_hash(data) == data["hash"]
        previous = data["hash"]


def test_pdf_handles_long_and_odd_text(engine: Engine, log: AuditLog) -> None:
    append(engine, note="<b>" + "x" * 5000)
    records = log.records("default")
    # The tallest row possible: more long reasons than the pack shows.
    records[-1].verdict.reasons *= 50
    records[-1].actor = "a" * 200
    records[-1].call.args = {f"arg{n}": "y" * 5000 for n in range(5)}
    good = build_pdf("default", records, log.verify_chain("default"))
    assert good.startswith(b"%PDF")
    broken = ChainStatus(valid=False, records=0, error="record 1: <gone>")
    assert build_pdf("s & <s>", [], broken).startswith(b"%PDF")


@pytest.mark.parametrize(("count", "left_out"), [(8, None), (9, "1"), (20, "12")])
def test_pdf_says_how_many_reasons_it_leaves_out(
    log: AuditLog, count: int, left_out: str | None
) -> None:
    record = log.records("default")[0]
    record.verdict.reasons = [f"reason {n}" for n in range(count)]
    cell = _row(record)[-1]
    assert "reason 7" in cell
    assert ("more reasons" in cell) is (left_out is not None)
    if left_out:
        assert f"and {left_out} more reasons" in cell


def test_in_memory_database_is_refused() -> None:
    with pytest.raises(ValueError, match="SQLite file"):
        open_database("sqlite://")


def test_log_survives_reopening(tmp_path: Path) -> None:
    url = f"sqlite:///{(tmp_path / 'a.db').as_posix()}"
    for _ in range(2):
        engine = open_database(url)
        append(engine)
        status = AuditLog(engine).verify_chain("default")
        engine.dispose()
    assert status == ChainStatus(valid=True, records=2)
