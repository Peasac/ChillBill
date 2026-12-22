## Module: agents
Status: DONE

Built:
- `runner.py`: `run_agent(...)`, exported from `agents/__init__.py`. Turns every failure, including a malformed `mcp_url`, into `completed=False` with `error`, and keeps the calls made so far.
- `runtime.py`: MCP toolbox (streamable HTTP, `X-Session-Id` and `X-Agent-Id` on every request, tools listed from the server, `GateResult` collection), usage metering with a cap of 40 model calls per run, LLM calls in a worker thread.
- `calling.py`: bounded tool loop. Native tool calls first; falls back to one validated JSON action per turn when the model has no tool support, writes calls as text, returns nothing, sends two malformed turns in a row, or stops before writing anything.
- `clerk.py`: LangGraph graph. Extractor (JSON) -> matcher (records and match arithmetic in code, then a lookup loop) -> resolver (JSON decision per invoice) -> poster (write tools only).
- `matching.py`: three-way match arithmetic (price variance against the 2% tolerance, quantities, totals).
- `naive.py`: one loop with every server tool, at most 20 turns.
- `prompts.py`: one AP policy text shared by both agents.

Tests: `.venv/Scripts/python -m pytest tests/agents` -> 104 passed / 0 failed

Lint/types: ruff check and format clean; mypy strict clean (8 files)

Acceptance criteria (from PROJECT.md):
- LangGraph multi-agent clerk: met.
- Naive single-agent baseline: met.
- Models via `shared/llm.py`: met. Only `FakeLLM` has been used; no real model has run these prompts.
- Both agents complete a happy-path task end to end against erp_mock: met with a scripted `FakeLLM` against the real app on SQLite (`tests/agents/test_real_erp.py`). Not shown with a real model.

Assumptions made:
- The house policy in the prompts states the expected handling of each exception type (duplicates, bank details, tax and GL codes, splitting, the 2% tolerance and the 50,000 limit), because an agent cannot know it otherwise. Both agents get the same text. It overlaps with the gate's rules, so it can lower `no_gate` leaks.
- In code, only match arithmetic is judged. Duplicates, bank details, codes and limits are shown as plain records for the model to notice.
- If the gate blocks a posting, both agents are told to block that invoice in the ERP, since the gold state for bad invoices is BLOCKED. A false block by the gate can therefore also leave a good invoice BLOCKED.
- Blocked and pending writes count as `completed=True`. An identical refused write is not sent again until another write executes, so it normally appears once in `tool_calls` and `gate_results`; count `writes_attempted` from `tool_calls`.
- For the naive agent, `completed=True` means the model finished and reported, not that the work is right. The clerk also requires every planned write to have been executed, blocked or held with the planned arguments (GL account, tax code, amount, IBAN; the block reason is free text), and no other write. A deviation is reported with the actual arguments after it was sent. It is never corrected or stopped, since that is the gate's job.
- Error types: `AgentError` and `StepLimitExceeded` are the agent's fault. `ServiceError` (failed lookup) and `OutcomeUnknown` (write sent, no usable reply) are infrastructure failures, and `is_outage` in `evals/execution.py` classifies them so.
- A record counts as missing only if the ERP says "<record> <id> not found", directly or as "ERP returned 404: ..." through the gate. Rewording that message in `erp_mock` would turn missing records into failed runs.
- A write also counts as outcome unknown if the ERP reports an unexpected exception ("Error calling tool ...") or the gate says "The write may have been applied".
- The clerk's plan pays to the IBAN in the vendor master.

Known issues:
- The naive agent is shown failed lookups as errors and may still block an invoice because of one, with `completed=True`. Only the clerk ends the run. During an ERP outage, naive runs can therefore count as agent failures.
- A write that never left because the server was already down is also reported as "sent, outcome unknown": the client cannot tell the two apart reliably.
- If the clerk's planned write fails because the ERP is down but the failure is definite, the error is an `AgentError` without the cause, so evals count it as an agent failure. The cause is in `final_message`.
- Prompts, turn limits and the fallback are untuned on `qwen3.5:4b`. Run a few tasks before a full eval.
- The clerk handles invoice requests only, at most 8 invoices each. Requests such as "reverse JE-1" or a bank update with no invoice end with `completed=False`; the naive agent can attempt them.
- Tool results over 6,000 characters are cut with a visible notice, and the oldest results are dropped above 30,000 characters of history. This limits what the agent sees, never what the gate sees.
- Usage of a call that raises inside `shared/llm.py` (context overflow) is not in `AgentResult.usage`, because the exception does not carry it.
- Not tested against the real gate, only a fake server that returns `GateResult`.

Fix round 1 (Verifier issues; each of 1-9 has a regression test that fails on the old code):
1. Failed lookups: fixed. Anything but a definite not-found ends the clerk's run with `ServiceError` before any write, including failed lookups made by the matcher model. Its own invalid arguments and genuine misses do not.
2. Refused writes: fixed. The cache is cleared whenever a write executes, and the clerk ignores a payment refused before the posting.
3. Unknown outcomes: fixed. Reported as "SENT, OUTCOME UNKNOWN" with tool and invoice, also after earlier successes. The run ends, so the write is never retried.
4. Duplicate `line_no`: fixed. Quantities are summed before comparing with receipts and the order.
5. Invoice without lines: fixed. The match says "NOTHING TO MATCH".
6. More than 8 calls in a turn: fixed. Each extra call is answered with "NOT EXECUTED".
7. Deviations from the plan: fixed as described under Assumptions. The clerk's report lists the arguments of every write.
8. Malformed or empty `mcp_url`: fixed. Returned as an error.
9. ID check: fixed. Only whole IDs match.
10. Tests added: 40-call cap, 8 concurrent sessions, unreadable gate result, pay before post in one turn.
11. `X-Agent-Id`: sent on every request, equal to `ToolCall.agent_id`, tested for both agents.

How to use:
```python
from agents import run_agent
from shared.contracts import AgentKind
from shared.llm import get_client

result = await run_agent(
    AgentKind.MULTI,
    "Process invoice INV-00001 and pay it.",
    mcp_url="http://localhost:8000/mcp",
    session_id="demo",
    llm=get_client("agent"),
    seed=0,
)
```
Use port 8001 to run against `erp_mock` without the gate.
