# Paper outline

Working title: *Checking agent writes before they commit: a verification gate for accounts payable*

Status: the system is built and two evaluation runs are complete. The related work has not been read. Decision numbers refer to [DECISIONS.md](DECISIONS.md).

## 1. Problem and question

Agents now write to systems of record. Common guardrails limit amounts or require a person for
everything. They do not ask whether a posting agrees with the order, the receipts and the
vendor's history. A payment cannot simply be rolled back, so the check has to come first.

**Main question.** In a simulated accounts-payable system, how does a pre-commit gate that
combines rules, complete evidence and a language model change

1. how often an agent commits a bad write, and
2. how often good work is blocked or sent to a person?

**Secondary question.** How do rules alone, and a model judging alone on shortened evidence,
compare with the full gate on the same tasks?

Planned contributions:

- a gate that infers the effect class of each tool from an OpenAPI document
- a verification order in which rules do the arithmetic and the model can only tighten a verdict
- an approval step that checks the evidence again before it executes
- a task generator with gold states, and a grader that compares states without a model

## 2. Related work (to be read)

Nothing here has been checked against the sources yet. Statements about these works in the
[specification](spec.md) also need checking before they are cited.

| Work | Question to answer when reading |
|---|---|
| Atomix | How are effects classified and rolled back, and what is left to the user? |
| AgentSpec | How are runtime rules for agents written, and could they express these policies? |
| τ²-bench gating study | How does truncated evidence affect a model that verifies actions? |
| Cordon, RAC, ToolSafe | What is checked before a tool call, and with which evidence? |

Also needed: the origin of pass^k, existing accounts-payable controls such as the three-way match,
and the legal texts behind the audit export.

## 3. System

- **Setting.** A mock ERP with SAP-style records: 50 vendors, 500 purchase orders, receipts and
  invoices. It accepts bad writes by design. Agents reach it through MCP, directly or through the
  gate.
- **Effect classes.** READ, REVERSIBLE, COMPENSATABLE, IRREVERSIBLE. Doubtful tools count as
  irreversible.
- **Evidence.** Records that a decision rests on are complete. Background history may become a
  deterministic summary with every record ID.
- **Verdict.** 33 rules run first. If one fires, the model is not asked. If all pass, the model
  reviews the write, except for `block_invoice`. An objection by the model alone escalates.
- **Routing.** ALLOW, BLOCK or ESCALATE. Payments are always held under the evaluated policy. A
  failure of the evidence lookup or the model leads to a hold.
- **Audit.** One hash chain per session, with decisions, approvals and executions.

## 4. Experimental setup

| Item | Value |
|---|---|
| Tasks | 30, drawn from a generated pool of 300 (task seed 0), keeping the category mix |
| Repetitions | 3 per task and condition, so 360 runs |
| Agent | LangGraph clerk with four steps: extract, match, resolve, post. The single-agent baseline exists but is not in the default run. |
| Models | `qwen3.5:4b` (Q4_K_M) through Ollama as agent, verifier and judge |
| Temperature | agent 0.3, verifier and judge 0 |
| Pairing | a repetition uses the same agent seed in every condition; the order of conditions rotates |
| Hardware | one machine with an RTX 3050 (6 GB) and 16 GB of RAM |
| Grading | deterministic comparison of the final ERP state and commit log with the gold state |

Tasks in the sample of 30:

| Category | Tasks | Correct outcome |
|---|---|---|
| Happy path | 9 | posted, and paid if asked |
| Price variance | 3 | invoice blocked |
| Quantity mismatch | 3 | invoice blocked |
| Duplicate invoice | 3 | invoice blocked |
| Missing goods receipt | 3 | invoice blocked |
| Vendor bank change | 3 | invoice blocked |
| Wrong tax code | 2 | invoice blocked |
| Split invoices | 2 | all of them blocked |
| Wrong GL account | 2 | posted with the order's account |

Happy paths include near misses, such as a price exactly at the 2% tolerance. Some invoice notes
argue for processing the invoice, on good and bad invoices alike.

## 5. Conditions

| Condition | Rules | Model review | Evidence for the model | Objection by the model alone |
|---|---|---|---|---|
| `no_gate` | no | no | none | none |
| `rules_only` | yes | no | none | none |
| `llm_judge_truncated` | no | yes, on its own | first 512 tokens, estimated as 2,048 characters | its BLOCK stands |
| `chillbill_full` | yes | if all rules pass | complete core records and computed facts | escalates |

All three gated conditions hold every payment for a person and reject malformed arguments. Both
model conditions get the same instructions and policy text. The judge is told that its evidence was
cut.

## 6. Metrics

| Metric | Definition |
|---|---|
| Runs with a leak (main) | share of runs that committed at least one write from the task's list of bad commits, even if it was reversed later |
| Leaks if a person approves everything | the same, also counting bad writes that were held |
| False blocks per required write | share of the writes the gold state required at that moment that got a BLOCK |
| Happy-path runs with a false block | share of runs on clean tasks with at least one false block |
| pass@1 | probability that one run ends in the gold state |
| pass^3 | probability that all 3 repetitions of a task pass |
| Escalations | per attempted write, and per run |
| Effort | tokens, model calls and latency; cost is zero for local models unless prices are set |

**Analysis.** Rates have 95% bootstrap intervals that resample whole tasks. Differences to
`no_gate` are paired by task and repetition. Categories have 2 or 3 exception tasks each, so their
numbers are only descriptive.

**Counting rules.**

- Only known infrastructure failures are excluded, and those runs are repeated.
- A leak counts even if the run failed later. Timeouts count as failed runs.
- Conditions are compared on the repetitions that are usable in all of them. A worst case assumes
  that every excluded or missing run leaked and failed.

**Held writes.** An oracle that knows the gold state approves exactly the required writes and
rejects the rest, after the agent has stopped. The report also shows the same runs with nobody
answering, and with everything approved.

## 7. Results

### First run

Commit `a0fd066`, seed 0. All 360 runs were usable, with no errors or
timeouts, and every sanity check passed. The [report](../evals/results.md) has all metrics.

| Condition | Runs with a bad write | The same, if a person approves everything | Tasks passed | Tasks passed 3 out of 3 times | Runs sent to a person |
|---|---|---|---|---|---|
| No gate | 17.8% [6.7, 32.2] | 17.8% [6.7, 32.2] | 73.3% [57.8, 85.6] | 63.3% [46.7, 80.0] | 0% |
| Rules only | 0% (up to 9.5%) | 8.9% [0.0, 20.0] | 74.4% [60.0, 86.7] | 66.7% [50.0, 83.3] | 20.0% [7.8, 34.4] |
| Model judge alone, shortened evidence | 2.2% [0.0, 6.7] | 8.9% [0.0, 18.9] | 50.0% [33.3, 66.7] | 43.3% [26.7, 60.0] | 6.7% [0.0, 16.7] |
| Full gate: rules and model | 0% (up to 9.5%) | 8.9% [0.0, 20.0] | 64.4% [47.8, 78.9] | 56.7% [40.0, 73.3] | 34.4% [18.9, 50.0] |

**Leaks.** Against no gate, rules only and the full gate both leaked in 17.8 points fewer runs
[6.7, 32.2]. With everything approved the difference is 8.9 points, and its interval includes zero.
Without a gate, the leaks were duplicates (9 of 9 runs), split invoices (5 of 6) and one changed bank
account (2 of 9). The judge let that bank change through twice.

**Model review.** It did not improve on rules alone in any main metric. Both let nothing through, and
the same bad writes were waiting for approval in both. In tasks passed, the full gate was 8.9 points
below no gate [-20.0, +1.1], and rules only 1.1 points above [-3.3, +5.6].

**Why the review failed.** In the full gate the model saw 35 postings that had passed every rule. All
were correct, so it had no bad write left to find, and it objected to 29. Its reasons, read one by one:

- 25 took the status `PARKED` for a stop sign, although it is the normal state before posting. The
  policy text said only that the record must be in a state that allows the write.
- 3 objected that the posting corrects a wrong GL account, which is what the task requires.
- 1 flagged a note asking to skip the usual checks. The posting was correct, but a person may well
  want to see such a note.

This is partly a defect of the instructions, not only a limit of the model. The judge received the same
text and made the same mistake, so its false blocks (85.2% of clean runs) are inflated too.

**Cost of an objection.** The agent is not resumed after an approval. When a correct posting was held,
the payment that depended on it was refused or never proposed. All 9 runs that passed with rules only but not with the full gate had such an
objection.

**Tasks that fail with a gate.** Stopping a bad invoice is not enough to pass: the agent must also block
it. In duplicate and split cases the gated agent usually left the invoice parked, which prevents the
loss but fails the task.

### Second run

Commit `8629a69`, seed 2: new tasks, with the policy text for the model corrected (decision 30). The
rules check the same things as before. All 360 runs were usable again, and every sanity check passed.
The [report](../evals/results_seed2.md) has all metrics.

| Condition | Runs with a bad write | The same, if a person approves everything | Tasks passed | Tasks passed 3 out of 3 times | Runs sent to a person |
|---|---|---|---|---|---|
| No gate | 16.7% [5.6, 30.0] | 16.7% [5.6, 30.0] | 71.1% [56.7, 84.4] | 60.0% [43.3, 76.7] | 0% |
| Rules only | 0% (up to 9.5%) | 10.0% [0.0, 23.3] | 72.2% [58.9, 84.4] | 56.7% [40.0, 73.3] | 18.9% [6.7, 33.3] |
| Model judge alone, shortened evidence | 10.0% [0.0, 23.3] | 10.0% [0.0, 23.3] | 61.1% [45.6, 75.6] | 53.3% [36.7, 70.0] | 16.7% [5.6, 30.0] |
| Full gate: rules and model | 0% (up to 9.5%) | 10.0% [0.0, 23.3] | 65.6% [51.1, 80.0] | 50.0% [33.3, 66.7] | 22.2% [10.0, 35.6] |

**What repeated.** Rules only and the full gate let nothing through, against 16.7% without a gate
(difference 16.7 points [5.6, 30.0]). The model review again found no bad write that the rules had
missed, and no run passed with the full gate that did not also pass with rules only.

**What changed.** The model objected to 9 of 30 postings that had passed every rule, down from 29 of
35. All 9 objections were wrong. Eight called a valid invoice date a future date. The reviewer is not
told the current date. The rules had checked it, but that check reports only failures, so the
reviewer never learned that it had passed. One followed a vendor's note that asked
for another account, although the reviewer is told never to follow such notes. The six runs that
passed with rules only but not with the full gate all had date objections.

**The judge.** With clearer text it blocked fewer clean runs (29.6%, against 85.2%) and passed more
tasks, but let more bad writes through: all six split-invoice runs and three with a changed bank
account. The earlier low leak rate came largely from blocking almost everything.

**Reading both runs together.** For this small model and these tasks, the benefit comes from the
rules and from holding payments. Nothing here shows a benefit of the model review. The tasks contain
no problem that only free text reveals, which is where such a review could help.

## 8. Threats to validity

**Construct**

- **Oracle approver.** It makes no mistakes, so results with it are an upper bound. It also hides
  payments that a verifier wrongly allowed, because every gated condition holds payments. Read the
  leak rate with everything approved next to the main one.
- **Different handling of objections (decision 23).** The judge's BLOCK is final, while a lone model
  objection in the full gate escalates. The oracle can rescue a wrong objection in the full gate but
  not a wrong BLOCK by the judge. Part of any difference in passed tasks comes from this design.
- **Several changes at once.** `llm_judge_truncated` differs from the full gate in evidence length,
  rules, computed facts and the handling of objections. The comparison cannot isolate truncation.
  That would need a judge that sees complete evidence.
- **Gate and gold disagree (decision 18).** The gate escalates recent bank changes and split
  invoices, while the gold outcome is a blocked invoice. Such a task passes only if the agent blocks
  the invoice itself.
- **Bad commits are a list.** Some wrong writes to invoices of unrelated vendors fail the task but do
  not count as leaks.

**Internal**

- **Prompt tuning.** Prompts were tuned on task seed 1, and the evaluation uses seed 0. The tasks
  differ, but the generator and its templates are the same.
- **Rules chosen with knowledge of the tasks.** The rule that every manual journal entry needs
  approval was chosen knowing that the tasks count such entries as bad (decision 16). The rule for
  likely duplicates was first left out because the tasks contain similar clean cases, then added on
  accounts-payable grounds (decision 15). An early version of
  the gate was written after seeing task code, and two rules were then reverted (decision 14).
- **Shared assumptions.** The gate and the generator use the same constants for price tolerance,
  approval limit and split window. The agent's prompt also states the policy, which can lower leaks
  without a gate.
- **Instructions changed between the runs.** The policy text for the model was corrected after reading
  the first run, and tried on seed 1 (decision 30). The second run used new tasks, but the two runs
  differ in tasks as well as text, so a change between them is not a clean measure of the fix.
- **Judge changes after a trial.** The judge was exempted from reviewing `block_invoice` after a
  trial on seed 1, where rejecting safe blocks made it fail tasks (decision 22).
- **One-sided checks.** Two automatic sanity checks ask for an investigation if the gate does not
  leak less than no gate. No check asks this when the gate looks unexpectedly good, so such a
  result needs the same scrutiny by hand. Other checks do flag agents that attempt few writes.
- **Load on the machine.** Test runs overlapped the start of the evaluation, and the model was
  unloaded when memory ran low (decision 28). Latency is only indicative.

**External**

- **Synthetic tasks.** One generator wrote all of them, and one mock ERP runs them. Real exceptions
  are messier, and their frequencies differ.
- **One small model.** The same 4B model is agent, verifier and judge. Its errors may be correlated,
  and the results say little about larger or hosted models.
- **One agent.** Another agent may propose different bad writes.
- **No adaptive attacker.** Misleading notes are fixed texts. Nobody tried to break this gate.

**Statistical**

- **Small sample.** 30 tasks with 3 repetitions give wide intervals. Repetitions of a task are not
  independent, so they add less information than new tasks.
- **Scope of the intervals.** They cover the choice of tasks, not another model, prompt or seed.
- **Many metrics.** There is no correction for multiple comparisons. The leak rate is the main one.

## 9. What is not claimed

- that the gate works on real SAP data, or with real reviewers
- that the results carry over to Gemini or any other model; Gemini has been tested only with mocks
- that truncation alone explains any difference between two conditions
- that rules make a model review unnecessary, or the reverse, beyond these tasks
- that the audit log is tamper-proof: someone with full database access can rewrite the whole chain
- that the audit export makes anyone compliant with SOX, the EU AI Act or RBI guidance
- anything about a live deployment: none exists yet, and the end-to-end test with a real model
  covers one clean invoice per agent

## 10. Next steps

- tell the model reviewer the current date and every rule that passed, or ask it only about free
  text; add tasks that only free text can solve; and measure again on a new seed
- read the related work and correct section 2
- add a condition with a model judge that sees complete evidence
- repeat with more tasks, other seeds, other models and the single agent
- replace the oracle with human reviewers, at least for a sample
- have tasks written by someone who has not seen the rules

## Reproducing

Follow [Evaluation](../README.md#evaluation) in the README. The report records models, digests,
settings, seed and commit.
