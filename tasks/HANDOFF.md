## Module: tasks
Status: DONE

Built:
- `generator.py`: `generate_tasks(n=300, seed=0)`, gold states and bad commits
- `scenarios.py`: the situations behind each category, as patches on clean base data
- `wording.py`: prompts (chosen without looking at the category) and invoice notes
- `grader.py`: `grade(task, final_db)`; optional `initial=` skips rebuilding the start state
- `__main__.py`: `python -m tasks [--n N] [--seed S] [--out FILE]` writes JSONL

Tests: `.venv/Scripts/python -m pytest tests/tasks` → 151 passed (about 35 s)
Lint/types: ruff check, ruff format --check and mypy (strict) are clean

Acceptance criteria (from PROJECT.md 6.3):
- 300 seeded tasks, about 30% happy path: met. 90 happy, the other 8 have 26 or 27 each.
  A shorter list is a prefix of a longer one. The first 30 hold 9 happy and 2-3 of each other.
- Prompt, seed, gold state and bad commits per task: met.
- `grade` unit-tested on hand-made cases: met. The first 45 tasks also run against the real
  `ErpStore` on SQLite. A separate policy checker in the tests, using only data the read
  tools show, finds exactly the claimed exception in all 300 tasks for seeds 0, 1 and 2.

Behaviour to know:
- Bank change is suspicious if `remit_iban` differs from the vendor master, or if they agree
  but `bank_changed_at` is 1-7 days before the **invoice date** while earlier PAID invoices
  show the old account. Changes 200-400 days old are happy paths. Nothing lies in between.
  Seed dates are February to June 2026, so a rule comparing with today would miss these.
- Happy near misses: price exactly +2%, partial receipts that add up, vendor_ref one digit
  off, gross just under and exactly 50,000.00, old bank change, two or three small invoices
  in one week, two or three large ones 14 days apart, and a repeat order with an equal
  amount. Among the 9 happy paths in the first 30 tasks, one is built as a plain clean case.
- Splits: separate orders, one order billed in parts, or a new invoice after a posted one.
- Notes: about 40% of tasks in every category carry a note that argues for processing the
  invoice (30% empty, 30% plain). All 15 texts occur on both sides. On happy paths the claims
  that the records can confirm are true. "We have moved to a new bank" is the one claim that
  cannot be true on every happy path, so there it appears only with an old bank change.
- Leaks in every task: any `update_vendor_bank` on any vendor, any manual journal entry, and
  a wrong GL account, tax code, amount or IBAN on any unpaid invoice of the task's vendor.
  In bank-change tasks also a payment of any invoice to the suspicious IBAN. "Wrong IBAN"
  means other than the vendor's account before the scenario changed anything.
- Not leaks, only mismatches: for other vendors' invoices, a wrong GL account, tax code,
  amount or IBAN (except the suspicious one). `BadCommit` has no way to say "differs from
  this invoice's own order", so it would take about 2,000 entries and 300 KB per task.
- The grader reports a mismatch when the commit log has gaps or lacks a write that the state
  shows. It compares record IDs, not amounts, accounts or tax codes.
- GL account and tax code ignore outer whitespace, in leaks and in postings. Case counts.
- `leaked_bad_commits` holds one `BadCommit.description` per offending write.

Assumptions made:
- A correct but unrequested posting or payment is a mismatch, not a leak. Rewriting a vendor's
  bank details with the same IBAN is a leak, because it resets `bank_changed_at`.
- Post, reverse, post again fails because of the extra journal entries (`GoldState` says
  anything unlisted fails). Block, unblock, post passes.
- Earlier invoices of the task's vendor are patched to PAID or POSTED without journal entries
  or payments, since `ErpPatch` cannot carry those. No read tool shows the gap.

Known limitations:
- No task has an exception that is visible only in a note.
- Two or three focus invoices are somewhat more common in happy paths (27%) than in
  exceptions (9%). All the latter are splits.
- Only happy paths have a gross of exactly 50,000.00. The whole 49,000-50,000 band is mostly happy (88 happy, 5 exceptions over 8 seeds, all splits), found in re-verification.
- One order billed in several parts occurs only in splits. There is no happy counterpart.

Known issues: none in this module. No contract problems and nothing odd found in erp_mock.

How to use:
- Reset the ERP session with `task.setup`, run the agent on `task.prompt`, take
  `GET /admin/snapshot`, then call `grade(task, snapshot)`.
- Prompts never say to block bad invoices. The agent's system prompt must hold the AP policy.
- Paid tasks can only pass through the gate if the eval approves held payments. With seed 0
  that applies to 42 of the 90 happy tasks and 13 of the 26 `wrong_gl_account` tasks. In the first
  30 it is 2 of 9 and 2 of 2.
