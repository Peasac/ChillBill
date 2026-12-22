"use client";

import { useRouter } from "next/navigation";
import { useEffect, useMemo, useRef, useState } from "react";
import { ApprovalRequest, isDict, SESSION_HEADER } from "@/lib/contracts";
import { hasVisibleText, humanize } from "@/lib/format";
import { parseJson } from "@/lib/json";
import { Outcome } from "./Outcome";

const NAME_KEY = "chillbill.reviewer";
type Verb = "approve" | "reject";

interface Problem {
  text: string;
  /** Offers to read the state again, for when the shown one may be out of date. */
  recheck?: boolean;
}

const UNREADABLE =
  "The current state could not be read, so the outcome of your decision is unknown.";
const MAYBE_EARLIER =
  "This request is already resolved, possibly by your earlier attempt that was not confirmed. " +
  "This is the state the gate reports now.";
const STILL_UNCONFIRMED = "Your earlier attempt is still unconfirmed.";

/**
 * Remembers that a decision was sent without a confirmed answer. It is kept per tab, so it
 * survives a reload, and in memory for when storage is disabled.
 */
function useUnconfirmed(key: string) {
  const memory = useRef(false);
  return useMemo(
    () => ({
      get(): boolean {
        try {
          // Once seen it stays, even if a view that was left behind clears the storage.
          memory.current ||= sessionStorage.getItem(key) !== null;
        } catch {
          // Memory has it.
        }
        return memory.current;
      },
      set(value: boolean) {
        memory.current = value;
        try {
          if (value) sessionStorage.setItem(key, "1");
          else sessionStorage.removeItem(key);
        } catch {
          // Memory has it.
        }
      },
    }),
    [key],
  );
}

async function errorOf(response: Response): Promise<{ code: string; message: string }> {
  const body: unknown = await response.json().catch(() => null);
  const error = isDict(body) && isDict(body.error) ? body.error : {};
  return {
    // Without a readable answer nobody knows whether the decision arrived.
    code: typeof error.code === "string" ? error.code : "no_answer",
    message: typeof error.message === "string" ? error.message : `HTTP ${response.status}`,
  };
}

const EFFECT_NOTES: Record<ApprovalRequest["effect_class"], string> = {
  READ: "",
  REVERSIBLE: "It can be reversed later.",
  COMPENSATABLE: "Undoing it takes a compensating entry.",
  IRREVERSIBLE: "It cannot be undone.",
};

export function DecisionPanel({ approval, session }: { approval: ApprovalRequest; session: string }) {
  const router = useRouter();
  const [fresh, setFresh] = useState<ApprovalRequest | null>(null);
  const [sending, setSending] = useState<Verb | "check" | null>(null);
  const [problem, setProblem] = useState<Problem | null>(null);
  const [nameMissing, setNameMissing] = useState(false);
  const panel = useRef<HTMLElement>(null);
  const name = useRef<HTMLInputElement>(null);
  const comment = useRef<HTMLTextAreaElement>(null);
  const busy = useRef(false);
  const unconfirmed = useUnconfirmed(`chillbill.unconfirmed/${session}/${approval.approval_id}`);

  const current = approval.status === "PENDING" ? (fresh ?? approval) : approval;
  const url = `/api/approvals/${encodeURIComponent(approval.approval_id)}`;
  const resolvedHere = fresh !== null && fresh.status !== "PENDING";

  useEffect(() => {
    try {
      if (name.current && !name.current.value) {
        name.current.value = localStorage.getItem(NAME_KEY) ?? "";
      }
    } catch {
      // Storage can be disabled. The reviewer then types their name each time.
    }
  }, []);

  // After a reload: the page shows the gate's state, but not that a decision was under way.
  const pendingAtLoad = useRef(approval.status === "PENDING");
  useEffect(() => {
    if (!unconfirmed.get()) return;
    if (pendingAtLoad.current) {
      setProblem({
        text:
          "Your earlier decision on this request was not confirmed, so it may still arrive. " +
          "The request was listed as pending when this page loaded.",
        recheck: true,
      });
    } else {
      unconfirmed.set(false);
      setProblem({ text: MAYBE_EARLIER });
    }
  }, [unconfirmed]);

  useEffect(() => {
    if (resolvedHere) panel.current?.querySelector("h2")?.focus();
  }, [resolvedHere]);

  function accept(next: ApprovalRequest) {
    setFresh(next);
    if (next.status !== "PENDING") router.refresh();
  }

  /** Shows the gate's current state. Returns null when it cannot be read. */
  async function reload(): Promise<ApprovalRequest | null> {
    try {
      const response = await fetch(url, { headers: { [SESSION_HEADER]: session } });
      if (!response.ok) return null;
      const next = ApprovalRequest(parseJson(await response.text()));
      accept(next);
      return next;
    } catch {
      return null;
    }
  }

  async function explainUnknown() {
    const next = await reload();
    if (next && next.status !== "PENDING") {
      unconfirmed.set(false);
      setProblem({ text: "The gate was slow to answer. This is the state it reports now." });
      return;
    }
    setProblem({
      text:
        "The gate did not confirm the decision, so it may or may not have arrived. " +
        (next ? "The request is still listed as pending. " : `${UNREADABLE} `) +
        "Trying again is safe: the gate runs a held call at most once.",
      recheck: true,
    });
  }

  /** The gate refused because the request is resolved. By whom is open if `earlier` is set. */
  async function explainConflict(earlier: boolean) {
    const next = await reload();
    if (!earlier) {
      unconfirmed.set(false);
      setProblem({
        text: `This request was already resolved, so your decision was not applied.${
          next ? "" : " Reload the page to see the result."
        }`,
        recheck: !next,
      });
    } else if (next && next.status !== "PENDING") {
      unconfirmed.set(false);
      setProblem({ text: MAYBE_EARLIER });
    } else {
      setProblem({
        text:
          "This request is already resolved, possibly by your earlier attempt that was not " +
          `confirmed. ${UNREADABLE}`,
        recheck: true,
      });
    }
  }

  async function check() {
    // Without an unconfirmed attempt, only a plain conflict offers this.
    if (!unconfirmed.get()) return explainConflict(false);
    const next = await reload();
    if (next && next.status !== "PENDING") {
      unconfirmed.set(false);
      setProblem({ text: MAYBE_EARLIER });
    } else {
      setProblem({
        text: next
          ? `The request is still listed as pending. ${STILL_UNCONFIRMED} It may still arrive.`
          : UNREADABLE,
        recheck: true,
      });
    }
  }

  async function send(verb: Verb, reviewer: string) {
    const earlier = unconfirmed.get();
    // Set before sending, so that a reload in the meantime does not lose it.
    unconfirmed.set(true);
    let response: Response;
    try {
      response = await fetch(`${url}/${verb}`, {
        method: "POST",
        headers: { "Content-Type": "application/json", [SESSION_HEADER]: session },
        body: JSON.stringify({ resolved_by: reviewer, comment: comment.current?.value || null }),
      });
    } catch {
      await explainUnknown();
      return;
    }
    if (response.ok) {
      try {
        accept(ApprovalRequest(parseJson(await response.text())));
        unconfirmed.set(false);
      } catch {
        await explainUnknown();
      }
      return;
    }
    const { code, message } = await errorOf(response);
    if (code === "conflict") {
      await explainConflict(earlier);
    } else if (code === "no_answer" || code === "gate_error") {
      await explainUnknown();
    } else {
      // This attempt had no effect, so only an earlier one can still be open.
      unconfirmed.set(earlier);
      const down = "The gate is not reachable. Nothing was sent";
      if (code !== "unreachable") {
        setProblem({ text: earlier ? `${message} ${STILL_UNCONFIRMED}` : message, recheck: earlier });
      } else if (earlier) {
        setProblem({ text: `${down} this time. ${STILL_UNCONFIRMED}`, recheck: true });
      } else {
        setProblem({ text: `${down}, and the request is still pending.` });
      }
    }
  }

  async function run(action: Verb | "check", work: () => Promise<void>) {
    if (busy.current) return;
    busy.current = true;
    setSending(action);
    try {
      await work();
    } finally {
      busy.current = false;
      setSending(null);
    }
  }

  async function decide(verb: Verb) {
    if (busy.current) return;
    const reviewer = name.current?.value.trim() ?? "";
    const missing = !hasVisibleText(reviewer);
    setNameMissing(missing);
    if (missing) {
      name.current?.focus();
      return;
    }
    try {
      localStorage.setItem(NAME_KEY, reviewer);
    } catch {
      // See above.
    }
    setProblem(null);
    await run(verb, () => send(verb, reviewer));
  }

  return (
    <section className="card decision" aria-label="Decision" ref={panel}>
      <div role="alert">{problem && <p className="notice warning">{problem.text}</p>}</div>
      {problem?.recheck && (
        <p>
          <button type="button" disabled={sending !== null} onClick={() => run("check", check)}>
            {sending === "check" ? "Checking…" : "Check again"}
          </button>
        </p>
      )}
      {current.status === "PENDING" ? (
        // Enter must never approve by accident, so there is no submit button.
        <form onSubmit={(event) => event.preventDefault()} aria-busy={sending !== null}>
          <h2>Your decision</h2>
          <p>
            Approving runs <strong>{humanize(current.call.tool)}</strong> right away.{" "}
            {EFFECT_NOTES[current.effect_class]}
          </p>
          <label htmlFor="reviewer">Your name</label>
          <input
            id="reviewer"
            ref={name}
            maxLength={200}
            autoComplete="name"
            required
            aria-invalid={nameMissing}
            aria-describedby={nameMissing ? "reviewer-error" : undefined}
          />
          {nameMissing && (
            <p id="reviewer-error" className="error-text">
              Enter your name. It goes into the audit log.
            </p>
          )}
          <label htmlFor="comment">Comment (optional)</label>
          <textarea id="comment" ref={comment} rows={3} maxLength={4000} />
          <div className="row">
            <button
              type="button"
              className="primary"
              disabled={sending !== null}
              onClick={() => decide("approve")}
            >
              {sending === "approve" ? "Approving…" : "Approve and run"}
            </button>
            <button type="button" disabled={sending !== null} onClick={() => decide("reject")}>
              {sending === "reject" ? "Rejecting…" : "Reject"}
            </button>
          </div>
        </form>
      ) : (
        <Outcome approval={current} />
      )}
    </section>
  );
}
