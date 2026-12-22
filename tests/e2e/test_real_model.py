"""One task with the configured model. Runs only on request.

``E2E_LLM=1 pytest -m llm tests/e2e`` with the LLM variables of ``.env.example`` in the
environment. The gate uses rules only, so only the agent calls the model.
"""

from __future__ import annotations

import os

import pytest

from agents import run_agent
from shared.contracts import AgentKind, InvoiceStatus
from shared.llm import get_client
from tests.e2e.support import Stack, clean_invoice

pytestmark = [
    pytest.mark.llm,
    pytest.mark.skipif(
        os.environ.get("E2E_LLM") != "1", reason="set E2E_LLM=1 to call a real model"
    ),
]


@pytest.mark.parametrize("kind", list(AgentKind))
async def test_real_model_posts_a_clean_invoice(stack: Stack, kind: AgentKind) -> None:
    invoice, _ = clean_invoice(stack.reset())
    key = invoice.invoice_id
    result = await run_agent(
        kind,
        f"Please post invoice {key}. Do not pay it.",
        mcp_url=f"{stack.gate.url}/mcp",
        session_id=stack.session,
        llm=get_client("agent"),
        seed=0,
    )
    assert result.completed, result.error
    assert result.usage.calls > 0
    assert stack.invoice(key).status is InvoiceStatus.POSTED
    assert [name for name, _ in stack.commits()] == ["post_invoice"]
    stack.trail()
