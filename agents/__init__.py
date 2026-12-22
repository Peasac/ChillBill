"""Accounts-payable agents: a LangGraph multi-agent clerk and a naive baseline.

``run_agent`` is the only public entry point. The same code runs against ``erp_mock``
directly or through the gate; only ``mcp_url`` changes.
"""

from __future__ import annotations

from agents.runner import run_agent

__all__ = ["run_agent"]
