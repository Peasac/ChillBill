"""PDF audit pack: the log of one session, mapped to record-keeping rules."""

from __future__ import annotations

import io
from collections import Counter
from typing import Any
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import (
    Flowable,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from shared.contracts import AuditEvent, AuditRecord, ChainStatus, utcnow

DISCLAIMER = (
    "This pack is supporting evidence, not a certificate. ChillBill does not make an "
    "organisation compliant with any of these texts. Whether and how they apply, and "
    "whether the controls work in practice, is for the organisation and its auditors "
    "to judge."
)

LIMITS = (
    "The hash chain shows changed, missing, inserted and reordered records. It cannot "
    "show a rewrite of the whole chain by someone with full access to the database. "
    "Keep the final hash above in a separate system to detect that. Reads are not "
    "logged, and names of approvers are as entered, since the gate does not "
    "authenticate users."
)

MAX_REASONS = 8
"""A table row must fit on one page, so longer lists end with a count."""

CONTROL_MAP = (
    (
        "SOX Section 404 (internal control over financial reporting)",
        "Each write is checked against policy rules before it reaches the ledger. "
        "Writes above the approval limit, and irreversible ones, wait for a named "
        "person.",
        "DECISION, APPROVAL and REJECTION records: verdict, rule IDs, actor",
    ),
    (
        "EU AI Act, Article 12 (record-keeping for high-risk AI systems)",
        "Events are recorded automatically while the system runs, with time, input, "
        "evidence and result. Article 12 applies to high-risk systems; whether this "
        "deployment is one has to be assessed separately.",
        "All records: timestamp, call, evidence, model and verdict",
    ),
    (
        "RBI FREE-AI report, 2025 (recommendations on responsible AI in finance)",
        "Supports its themes of accountability, human oversight and explainability: "
        "reasons are stored for every decision and people can override the AI.",
        "Reasons and evidence in DECISION records, APPROVAL and REJECTION records",
    ),
)


def build_pdf(session_id: str, records: list[AuditRecord], chain: ChainStatus) -> bytes:
    """Render the audit pack."""
    styles = getSampleStyleSheet()
    body, small = styles["BodyText"], styles["BodyText"].clone("small", fontSize=7)
    small.leading = 8.5
    small.wordWrap = "CJK"  # Breaks long hashes and IDs anywhere.

    def text(value: Any, style: Any = body) -> Paragraph:
        return Paragraph(escape(str(value)).replace("\n", "<br/>"), style)

    def table(rows: list[list[Any]], widths: list[float]) -> Table:
        cells = [[text(cell, small) for cell in row] for row in rows]
        grid = Table(cells, colWidths=[w * mm for w in widths], repeatRows=1)
        grid.setStyle(
            TableStyle(
                [
                    ("GRID", (0, 0), (-1, -1), 0.25, colors.grey),
                    ("BACKGROUND", (0, 0), (-1, 0), colors.whitesmoke),
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ]
            )
        )
        return grid

    decisions = Counter(
        r.verdict.decision.value for r in records if r.event is AuditEvent.DECISION
    )
    state = "INTACT" if chain.valid else f"BROKEN: {chain.error}"
    story: list[Flowable] = [
        text("ChillBill audit pack", styles["Title"]),
        text(f"Session: {session_id}"),
        text(f"Generated: {utcnow():%Y-%m-%d %H:%M:%S} UTC"),
        text(f"Records: {len(records)}"),
        text(f"Hash chain: {state}"),
        text(f"Final hash: {records[-1].hash if records else 'none'}"),
        text(
            "Decisions: "
            + (", ".join(f"{k} {v}" for k, v in sorted(decisions.items())) or "none")
        ),
        Spacer(1, 4 * mm),
        text(DISCLAIMER),
        text(LIMITS),
        text("What the log offers for each framework", styles["Heading2"]),
        table(
            [
                ["Framework", "What the gate does", "Where to look"],
                *map(list, CONTROL_MAP),
            ],
            [70, 120, 77],
        ),
        text("Records", styles["Heading2"]),
        table(
            [
                ["#", "Time (UTC)", "Event", "Call", "Outcome", "Actor", "Reasons"],
                *(_row(record) for record in records),
            ],
            [10, 28, 24, 55, 32, 28, 90],
        ),
    ]
    buffer = io.BytesIO()
    SimpleDocTemplate(
        buffer,
        pagesize=landscape(A4),
        title="ChillBill audit pack",
        leftMargin=15 * mm,
        rightMargin=15 * mm,
        topMargin=15 * mm,
        bottomMargin=15 * mm,
    ).build(story)
    return buffer.getvalue()


def _row(record: AuditRecord) -> list[Any]:
    args = ", ".join(f"{k}={_short(v)}" for k, v in record.call.args.items())
    reasons = [_short(reason, 300) for reason in record.verdict.reasons[:MAX_REASONS]]
    left_out = len(record.verdict.reasons) - len(reasons)
    if left_out:
        reasons.append(f"... and {left_out} more reasons (see JSONL export)")
    return [
        record.seq,
        f"{record.timestamp:%Y-%m-%d %H:%M:%S}",
        record.event,
        f"{record.call.tool}({args})",
        f"{record.verdict.decision} / {record.status}\n{record.effect_class}",
        record.actor,
        "\n".join([*reasons, f"hash {record.hash}"]),
    ]


def _short(value: Any, limit: int = 160) -> str:
    """Keep table cells within one page. The JSONL export has the full text."""
    shown = str(value)
    return shown if len(shown) <= limit else f"{shown[:limit]}... (see JSONL export)"
