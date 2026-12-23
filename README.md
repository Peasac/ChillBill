# ChillBill

ChillBill checks what an AI agent wants to write to an accounts-payable system before the
write happens. It sits between the agent and the ERP as an MCP server. Each write is allowed,
blocked with a reason, or held until a person approves it. Every decision goes into a
hash-chained audit log.

The ERP here is a mock with SAP-style records, and all data is invented.

## The problem

Companies are starting to let agents post invoices and release payments. A limit such as
"nothing above 50,000" does not catch a small invoice that is wrong: a price above the order,
goods that never arrived, a second copy of the same bill, or a changed bank account. Finding
this out afterwards means reversals, and a payment may not come back at all.

## Example: a bad write is stopped

An agent is asked to post invoice `INV-00201`. One line is billed at 29.41 per unit, but the
purchase order says 26.74.

- Sent straight to the mock ERP, the posting goes through. The ERP makes no such checks, by
  design.
- Sent through the gate, the same call returns this, and the invoice stays unposted:

```json
{
  "status": "BLOCKED",
  "effect_class": "COMPENSATABLE",
  "verdict": {
    "decision": "BLOCK",
    "reasons": [
      "[PRICE-001] Line 3: invoice unit price 29.41 vs order 26.74 (variance +9.9850%, tolerance 2.0%): outside tolerance."
    ],
    "evidence_ids": ["invoice:INV-00201", "po:PO-00201"]
  }
}
```

This is real output from the gate, shortened. A rule made this decision, without a language model.

## How it works

```mermaid
flowchart TD
    agent["AI agent"] -->|"MCP tool call"| classify
    subgraph gate["ChillBill gate"]
        classify["Classify the effect"] -->|"write"| evidence["Collect related records"]
        evidence --> rules["Check policy rules"]
        rules -->|"all rules pass"| llm["LLM review"]
        rules -->|"a rule fires"| route{"Decide"}
        llm --> route
        route -->|"hold"| queue["Approval queue"]
        audit[("Hash-chained audit log")]
        route -.-> audit
        queue -.-> audit
    end
    classify -->|"read"| erp["Mock ERP"]
    route -->|"allow"| erp
    route -->|"block, with reasons"| agent
    queue -->|"approved"| erp
    person["Reviewer in the web UI"] -->|"approve or reject"| queue
    erp --> db[("Postgres")]
```

1. **Classify.** The gate reads the ERP's OpenAPI document and works out whether a tool reads,
   can be undone, can be compensated, or is irreversible. If in doubt, it assumes irreversible.
2. **Collect evidence.** It gathers the related records, such as order, receipts, vendor and
   earlier invoices. Records that matter to the decision are never cut. A long history becomes
   a summary that lists every record ID.
3. **Check rules.** [policy.yaml](gate/policy.yaml) holds 33 rules. They do all the arithmetic.
4. **Ask a language model.** This happens only if every rule passes. The model looks for
   problems in the records that rules cannot express, such as a note about a dispute. It can
   make a verdict stricter, never looser. Blocking an invoice skips this step, because it is safe.
5. **Decide.** Payments are always held for a person under the default policy. If evidence or
   the model is unavailable, the write is held too.

### A held payment

```mermaid
sequenceDiagram
    actor R as Reviewer
    participant A as Agent
    participant G as Gate
    participant L as LLM
    participant E as Mock ERP
    A->>G: release_payment
    G->>E: Read the current records
    E-->>G: Invoice, order, receipts, vendor, payments
    G->>G: Check the rules, all pass
    G->>L: Review the write and the evidence
    L-->>G: No objection
    G->>G: Payments are irreversible, so hold it and log the decision
    G-->>A: PENDING_APPROVAL
    R->>G: Approve in the web UI
    G->>G: Log the approval
    G->>E: Read the records again
    alt Relevant records unchanged
        G->>E: release_payment, sent once
        E-->>G: Payment
        G->>G: Log the execution
        G-->>R: Executed
    else Something relevant changed
        G->>G: Log the refusal
        G-->>R: Not executed, submit it again
    end
```

## Quick start with Docker

You need Docker and, for step 3, [uv](https://docs.astral.sh/uv/). Run everything from the
repository root.

1. Start the mock ERP, the gate, the UI and Postgres:

   ```
   docker compose up --build -d --wait
   ```

2. Save this as `try_it.py`. It sends two bad writes, as an agent would:

   ```python
   import asyncio

   from fastmcp import Client


   async def main():
       async with Client("http://localhost:8000/mcp") as gate:
           for tool, args in [
               ("post_invoice", {"invoice_id": "INV-00001", "gl_account": "999999"}),
               (
                   "update_vendor_bank",
                   {
                       "vendor_id": "V-0001",
                       "iban": "DE89370400440532013000",
                       "reason": "new bank details received by email",
                   },
               ),
           ]:
               reply = (await gate.call_tool(tool, args)).structured_content
               print(tool, "->", reply["status"])
               print("  ", "\n   ".join(reply["verdict"]["reasons"]))


   asyncio.run(main())
   ```

3. Run it with `uv run python try_it.py`. The posting is `BLOCKED` because the account does not
   match the order. The bank change is `PENDING_APPROVAL`.
4. Open <http://localhost:3000>, and approve or reject the bank change. The audit log and the
   metrics are there too.

Stop everything with `docker compose down`. Add `-v` to delete the data as well.

These two writes need no model, because a rule decides both. For writes that pass every rule,
the gate asks a model through [Ollama](https://ollama.com) on your machine. Run
`ollama pull qwen3.5:4b` first. Without a model those writes are held. To use rules alone, set
`GATE_MODE=rules_only` before you start the stack.

## Quick start without Docker

You need uv, Python 3.12 or later, and Node.js 22.18 or later. The commands are for a POSIX shell
such as Git Bash. In PowerShell, set variables first, for example `$env:GATE_MODE = "rules_only"`.

```
uv sync
```

Then use one terminal for each service:

```
uv run python -m erp_mock
```

```
ERP_URL=http://127.0.0.1:8001 GATE_MODE=rules_only uv run python -m gate
```

```
npm --prefix ui ci
npm --prefix ui run dev
```

Continue with step 2 above. The ERP keeps its data in memory, and the gate writes to
`chillbill_gate.db` in the current folder. To add the model review, leave out `GATE_MODE` and
set `VERIFIER_MODEL=qwen3.5:4b`. The services read their settings from the environment, not
from `.env`. [.env.example](.env.example) lists them.

## Tests

| What | Command |
|---|---|
| Unit tests, and end-to-end tests without the UI | `make test` |
| Lint and types | `make lint` and `make typecheck` |
| UI | `npm --prefix ui ci`, then `npm --prefix ui test` |
| End to end through the UI, after `npm --prefix ui run build` | `uv run pytest -m ui tests/e2e` |
| Postgres, after `docker compose up -d --wait postgres` | `uv run pytest -m docker tests/gate tests/erp_mock` |
| Smoke test of a running stack | `uv run python deploy/smoke.py` |

Without `make`, run `uv run pytest -n 4 -m "not docker and not llm and not ui"`. None of these
tests calls a real model.

## Evaluation

The evaluation gives the same tasks to the same agent under four conditions: no gate, rules only,
a language model that judges alone on shortened evidence, and the full gate. It measures bad
writes that got through, good writes that were blocked, completed tasks, escalations, time and
tokens.

There were two full runs of 30 tasks with 3 repetitions, and `qwen3.5:4b` in every role. The first
showed that the instructions misled the model reviewer. They were corrected, and the second run used
new tasks. Each cell shows first run / second run.

| Condition | Runs with a bad write | The same, if a person approves everything | Tasks passed | Runs sent to a person |
|---|---|---|---|---|
| No gate | 17.8% / 16.7% | 17.8% / 16.7% | 73.3% / 71.1% | 0% / 0% |
| Rules only | 0% / 0% | 8.9% / 10.0% | 74.4% / 72.2% | 20.0% / 18.9% |
| Model judge alone, shortened evidence | 2.2% / 10.0% | 8.9% / 10.0% | 50.0% / 61.1% | 6.7% / 16.7% |
| Full gate: rules and model | 0% / 0% | 8.9% / 10.0% | 64.4% / 65.6% | 34.4% / 22.2% |

Held writes are decided by a simulated approver that is never wrong, except in the third column.
With 30 tasks, a measured 0% still allows a true rate of up to 9.5%.

- **Checking before the commit helped.** Without a gate, bad writes got through in 31 of 180 runs.
  With rules, none did, and about as many tasks passed.
- **The model review added nothing here.** In both runs it stopped no bad write that rules alone let
  through, passed fewer tasks, and sent more work to people.
- **Better instructions reduced its false alarms but did not remove them.** Wrong objections to
  postings that had passed every rule fell from 29 of 35 to 9 of 30. In the first run it mostly took
  the normal status `PARKED` for a stop sign. In the second it mostly took valid dates for future
  ones.
- **A careless approver undoes part of the benefit**, as the third column shows.

All 720 runs finished without errors or timeouts. The reports have every metric with intervals:
[first run](evals/results.md) (commit `a0fd066`, seed 0) and
[second run](evals/results_seed2.md) (commit `8629a69`, seed 2). The
[paper outline](docs/paper_outline.md#7-results) discusses them.

To run it, start Ollama, pull the model, and copy the settings:

```
ollama pull qwen3.5:4b
cp .env.example .env
make eval-small
```

Without `make`, use `uv run python -m evals.run`. The default is 30 tasks, 3 repetitions and 4
conditions, so 360 runs. Expect hours on a small GPU. The same command resumes a stopped run.
[The paper outline](docs/paper_outline.md) describes the design and its weak points.

## Project layout

| Folder | Content |
|---|---|
| `shared/` | data types used by every module, and the model client |
| `erp_mock/` | mock ERP with REST and MCP interfaces |
| `gate/` | the gateway; `gate/public/` adds the protections for a public demo |
| `agents/` | the agents under test: a LangGraph clerk with four steps, and a simple single agent |
| `ui/` | Next.js app: approval inbox, audit log, metrics |
| `tasks/` | task generator and grader |
| `evals/` | experiment runner, metrics and report |
| `deploy/` | Dockerfiles, Railway settings and deployment guide |
| `tests/` | Python tests, including `tests/e2e/` |
| `docs/` | [specification, interfaces, decisions and paper outline](docs/README.md) |

## Limitations

**Not built or not verified**

- Nothing is deployed yet, so there is no public demo.
- Gemini, the model planned for production, has been tested only with mocked replies.
- With a real model, the end-to-end test covers one clean invoice per agent, on the rules-only gate.
- Tracing to Langfuse or MLflow is not built. There are JSON logs, metrics and the audit log.
- There is no connection to a real SAP system.

**By design**

- By default the gate has no login: anyone who can reach it can approve. Outside Docker it
  therefore listens on this machine only, unless you set `HOST`. The public setup adds
  a password and tokens. The mock ERP never has a login, so do not expose it.
- The gate only helps if the agent cannot reach the ERP in another way.
- Run one gate process per database, because a lock that keeps related writes apart is in memory.
- The audit chain reveals changed, missing or reordered records. It cannot reveal that someone
  with full database access rewrote the whole chain. Keep the final hash of an export elsewhere.
- The PDF export maps the log to SOX, the EU AI Act and RBI guidance. It does not make anyone
  compliant.
- The rules cover this mock ERP. Another system needs its own adapter and policy.

**Evaluation.** The tasks are synthetic, and one small local model plays every model role. Read
the [threats to validity](docs/paper_outline.md#8-threats-to-validity) before using any number.

## Deployment

[deploy/README.md](deploy/README.md) has the steps for free hosting on Render and for
Railway, both with a Neon database, and the protections that a public instance needs.
