"""Entry point shared by both agents."""

from __future__ import annotations

from agents.clerk import run_clerk
from agents.naive import run_naive
from agents.runtime import MeteredLLM, Run, Toolbox, describe_error
from shared.contracts import AgentKind, AgentResult
from shared.llm import LLMClient


async def run_agent(
    kind: AgentKind,
    prompt: str,
    *,
    mcp_url: str,
    session_id: str,
    llm: LLMClient,
    seed: int,
) -> AgentResult:
    """Carry out one request against the tools at ``mcp_url``.

    Never raises for agent, model or tool failures: those return ``completed=False``
    with ``error`` set, along with every call made up to that point. Writes that the
    gate blocks or holds are normal outcomes and leave ``completed`` true. A write that
    was sent without a readable reply ends the run and is reported as unknown.
    """
    toolbox: Toolbox | None = None
    metered = MeteredLLM(llm)
    message: str | None = None
    error: str | None = None
    try:
        # A malformed URL already fails here.
        toolbox = Toolbox(mcp_url, session_id, agent_id=f"clerk-{kind.value}")
        async with toolbox:
            run = Run(tools=toolbox, llm=metered, seed=seed)
            agent = run_clerk if kind is AgentKind.MULTI else run_naive
            message = await agent(run, prompt)
    except Exception as exc:
        # A failure while disconnecting does not undo a finished run.
        if message is None:
            error = describe_error(exc)
    if message is None:
        lost = [o for o in toolbox.writes if o.unknown] if toolbox else []
        if lost:
            error = f"OutcomeUnknown: {lost[0].summary()}. Cause: {error}"
        writes = (toolbox.write_report() if toolbox else "") or "No writes were made."
        message = f"Stopped before finishing: {error}\n{writes}"
    return AgentResult(
        final_message=message,
        completed=error is None,
        tool_calls=toolbox.calls if toolbox else [],
        gate_results=toolbox.gate_results if toolbox else [],
        usage=metered.usage,
        error=error,
    )
