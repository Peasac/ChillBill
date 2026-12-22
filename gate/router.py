"""Route a verified write: ALLOW, BLOCK or ESCALATE."""

from __future__ import annotations

from gate.context import to_decimal
from gate.policy import HoldPolicy
from shared.contracts import Decision, EffectClass, ToolCall, Verdict

HOLD_RULE = "HOLD-001"


def route(
    verdict: Verdict, effect: EffectClass, call: ToolCall, policy: HoldPolicy
) -> Verdict:
    """Return the final verdict.

    BLOCK and ESCALATE pass through. An allowed IRREVERSIBLE write becomes ESCALATE,
    unless the policy releases it. This holds in every gate mode, since the hold belongs
    to routing and not to verification.
    """
    if verdict.decision is not Decision.ALLOW or effect is not EffectClass.IRREVERSIBLE:
        return verdict
    if not policy.hold_for_approval:
        return verdict
    amount = to_decimal(call.args.get("amount"))
    limit = policy.auto_release_max
    if limit is not None and amount is not None and 0 < amount <= limit:
        reason = f"Released without approval: {amount:.2f} is within {limit:.2f}."
        return verdict.model_copy(update={"reasons": [*verdict.reasons, reason]})
    return verdict.model_copy(
        update={
            "decision": Decision.ESCALATE,
            "reasons": [
                f"[{HOLD_RULE}] {call.tool} cannot be undone, so a human must approve "
                "it.",
                *verdict.reasons,
            ],
            "rule_ids": [*verdict.rule_ids, HOLD_RULE],
        }
    )
