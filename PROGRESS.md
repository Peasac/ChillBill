# Progress

- [x] Phase 0: foundation and contracts (2026-12-23)
- [x] Phase 0b: models chosen, see `docs/DECISIONS.md` (2026-12-23)
- [x] Phase 1: workers (`erp_mock`, `tasks`, `agents`, `gate`, `ui`, `evals`)
- [ ] Phase 2: independent verification per module
  - [x] `erp_mock`: PASS, round 0 (2026-12-23)
  - [x] `agents`: PASS after fix round 1 (2026-12-23)
  - [x] `tasks`: PASS after fix round 1 (2026-12-23)
  - [ ] `ui`: fix round 1 done, re-verification running
  - [ ] `gate`: fix round 1 done, re-verification running
  - [ ] `evals`: FAIL (3 major), fix round 1 running
- [ ] Phase 3: integration and e2e
- [ ] Phase 4: `make eval-small`
- [ ] Phase 4b: deployment prep, then stop for the human
- [ ] Phase 5: docs and final report

## Resume notes (2026-12-23 00:45 IST)

- Agents stopped once on a usage limit and were resumed; usage was 1% weekly at 01:00 IST.
- `tasks`, `ui`, `gate` and `evals` exist in the working tree but are **not committed**, because
  they are not verified yet.
- CI `test` is red only because `tests/agents` imports `evals`, which is not committed yet.
- Next: re-verify each fixed module with a fresh agent, commit it, then Phase 3 (start Docker
  Desktop first).
