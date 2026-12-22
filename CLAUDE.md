# CLAUDE.md — How to build this repo with multiple agents

Read `PROJECT.md` first. It is the source of truth for *what* to build. This file says *how* to build it.

## 0. Your role

The main session is the **Orchestrator**. You plan, write the shared contracts, spawn subagents, review their output, run verification, and integrate. You do **not** write large modules yourself — delegate them. Keep your own context small: read handoff summaries, not whole files, unless debugging.

## 1. Agent roster

| Role | Who | Does | Never does |
|---|---|---|---|
| **Orchestrator** | main session | plans phases, writes `shared/contracts.py`, spawns agents, merges, decides | writes whole modules |
| **Worker** (one per module) | subagent | builds exactly one module dir + its unit tests | edits files outside its module or `shared/` |
| **Verifier** | fresh subagent | independently reviews a finished module against `PROJECT.md` acceptance criteria; runs tests, lint, types; tries to break it | fixes code (reports only) |
| **Fixer** | subagent | fixes issues listed by the Verifier | adds new features |
| **Integrator** | subagent | wires modules together, docker-compose, e2e tests | changes contracts |
| **Eval runner** | subagent | runs `evals/`, sanity-checks numbers, writes `results.md` | tunes code to make numbers look better |
| **Docs writer** | subagent | README, diagrams, paper outline | invents results |

Subagents start with no memory of this conversation. Every spawn prompt must be self-contained (see templates in §6).

## 2. Workflow

### Phase 0 — Foundation (Orchestrator only, sequential)
1. Read `PROJECT.md`. Write `docs/plan.md`: modules, owners, dependencies, order.
2. Create repo skeleton, `pyproject.toml` (ruff, mypy, pytest), `Makefile` (`test`, `lint`, `typecheck`, `eval-small`), `docker-compose.yml` stub, `.env.example`, GitHub Actions CI.
3. Write `shared/contracts.py`. **Freeze it.** Any later change needs an entry in `docs/DECISIONS.md` and a notice to all affected workers.
4. Turn off Claude Code's own commit/PR attribution in this repo's `.claude/settings.json` (use the setting your Claude Code version supports, e.g. `includeCoAuthoredBy: false` or the `attribution` setting), so no trailer is ever added.
5. Write `.gitignore` per §3, copy `PROJECT.md` to `docs/spec.md`, then commit `chore: project foundation` and push.

### Phase 0b — Pick models (Orchestrator, before Phase 1)
The human uses **Ollama now** and **Gemini in production** (PROJECT.md §6.9). Discover what's available yourself; don't ask:
1. Check Ollama is running: `ollama list` and `curl -s $OLLAMA_HOST/api/tags` (default `http://localhost:11434`). If it isn't running, tell the human to start it.
2. Check whether `OLLAMA_API_KEY` or `GEMINI_API_KEY` exist in the environment or `.env` — report only "set" / "not set". **Never print, log or commit key values.**
3. For each installed model, run `ollama show <model>` and note: parameter size, quantization, context length, and whether capabilities include **tools**.
4. Check hardware: RAM, GPU/VRAM (`nvidia-smi` or system info).
5. Choose and write to `.env` + `docs/DECISIONS.md` with reasons:
   - `AGENT_MODEL`: best tool-calling model that runs comfortably on this machine.
   - `VERIFIER_MODEL`: strongest reasoning model that fits (may equal AGENT_MODEL if only one is good).
   - `JUDGE_MODEL`: same as or different from verifier; note the choice.
   - A smaller/faster model for unit-test smoke runs if available.
   Prefer models with native tool support; avoid ones that don't fit in memory alongside another loaded model.
6. Run a 3-call smoke test (plain chat, one tool call, one JSON structured output) on each chosen model. If a model fails tool calling, pick another or use the JSON fallback.
7. Keep Ollama load light during evals: limit concurrency (e.g. `EVAL_CONCURRENCY=1–2`), since GPU-memory pressure slows local models sharply.
8. Leave `GEMINI_API_KEY` empty for now. Gemini is wired and unit-tested with mocks only; the human adds the key before production.

### Phase 1 — Build (Workers, parallel)
Spawn Workers in parallel, one per module: `erp_mock`, `tasks`, `agents`, `gate`, `ui`, `evals`.
- `gate` and `agents` may stub `erp_mock` via the contracts + a fake MCP client until it lands.
- Each Worker must finish with green unit tests for its module and a handoff (§5).

### Phase 2 — Verify loop (per module)
For each finished module:
1. Spawn a **fresh Verifier** (never the same agent that built it).
2. If verdict = PASS → commit `phase1: <module>`.
3. If FAIL → spawn a Fixer with the Verifier's issue list → re-verify.
4. **Max 3 fix rounds.** After that, record the problem in `docs/KNOWN_ISSUES.md`, simplify scope, and move on. Don't loop forever.

### Phase 3 — Integrate
Spawn the Integrator: `docker compose up` works, e2e test (task → agent → gate → erp_mock → audit → UI approve) passes, `make test` + CI green. Then a Verifier on the whole system.

### Phase 4 — Evaluate
Spawn the Eval runner: `make eval-small` (30 tasks, k=3, cheapest configured model). It must sanity-check results (e.g. `no_gate` should leak more than `chillbill_full`; if not, investigate the grader before trusting numbers) and write `evals/results.md`.

### Phase 4b — Deployment prep
Spawn a Deploy Worker for `deploy/` (PROJECT.md §6.8): production Dockerfiles, `railway.toml` per service, CD workflow, sandbox mode, rate limits, LLM budget cap, and `deploy/README.md` with exact Railway steps. Verify locally with `docker compose -f deploy/compose.prod.yml up`.

Then pause and tell the human: "Deploy prep done. Run `railway login` in this terminal, set a spending limit in the Railway dashboard, then tell me to deploy." Only after the human confirms, the Orchestrator may run Railway CLI commands (`railway init/link/up/variables/logs/domain`) to deploy, run migrations + seed, and smoke-test the public URL. Never create accounts, enter payment details, print secrets, or change billing. Ask the human to set API keys with `railway variables` themselves.

### Phase 5 — Document & finish
Spawn the Docs writer. Then the Orchestrator writes the final report in `PROGRESS.md`: what works, what doesn't, how to run, next steps.

## 3. Hard rules

- **File ownership.** A Worker writes only inside its module directory (+ its tests). Shared changes go through the Orchestrator.
- **Contracts first.** Code against `shared/contracts.py`. Never redefine those types locally.
- **No fake success.** Never mark something done without running its tests. Never hard-code eval results, never weaken tests or graders to pass, never skip tests silently. If something can't be done, say so in the handoff.
- **Determinism.** All randomness seeded. Evals must be reproducible from a seed.
- **Secrets.** Read keys from env only. Never commit `.env`. Never print keys.
- **Models.** Development and evals use **local Ollama** (no API key). In Phase 0, run `ollama list` to see installed models and pick one that supports tool calling; if none is installed, or Ollama isn't running, tell the human which model to pull (e.g. `ollama pull <model>`) instead of pulling large models yourself. Do not search the filesystem or shell config for API keys. Production uses Gemini via `GEMINI_API_KEY`, which the human sets later. Keep everything provider-agnostic (`LLM_PROVIDER` env).
- **Cost & load control.** Unit tests use mocked LLMs. Real model calls only in `evals/` and one e2e smoke test, using the local Ollama models chosen in Phase 0b. Cap eval runs with `MAX_TASKS`, `K` env vars. Never call Gemini until the human has added its key and asked for it.
- **Commit after every verified step** with a clear conventional message (`feat(gate): ...`, `test(evals): ...`). Never force-push or rewrite history.
- **Push often.** After every commit, `git push` to `origin` (current branch). If a push fails (no remote, auth, network), note it in PROGRESS.md, keep working, and retry at the next commit. Never change the remote, credentials or git config to make a push work — tell the human instead.
- **No AI attribution anywhere.** No "Co-Authored-By: Claude", "Generated with Claude Code", robot emojis or similar lines in commit messages, PR descriptions, code comments, README or docs. Commits are authored with the repo's existing git user config.
- **Keep agent working files out of git.** Add to `.gitignore` in Phase 0: `CLAUDE.md`, `.claude/`, `PROGRESS.md`, `**/HANDOFF.md`, `docs/plan.md`, `docs/KNOWN_ISSUES.md`. `PROJECT.md` is committed as `docs/spec.md`; `docs/DECISIONS.md` is committed.
- **Don't stop at the first error.** Debug, fix, re-test. Ask the human only for things you truly can't resolve (missing credentials, a product decision).

## 4. Shared memory files

| File | Purpose | Who writes |
|---|---|---|
| `PROGRESS.md` | phase checklist, what's done/in progress/blocked, timestamps | Orchestrator |
| `docs/plan.md` | module plan and dependencies | Orchestrator |
| `docs/DECISIONS.md` | design decisions + reasons (ADR style, one line each) | Orchestrator |
| `docs/KNOWN_ISSUES.md` | unresolved problems after 3 fix rounds | Orchestrator |
| `<module>/HANDOFF.md` | worker's handoff (§5) | Worker |

If the session is interrupted, resume by reading `PROGRESS.md` first.

## 5. Handoff format (every Worker/Fixer ends with this, in `<module>/HANDOFF.md` and as its final message)

```
## Module: <name>
Status: DONE | PARTIAL | BLOCKED
Built: <bullet list of files/components>
Tests: <command> → <N passed / M failed>
Lint/types: <ruff + mypy result>
Acceptance criteria (from PROJECT.md): <each criterion: met / not met + why>
Assumptions made: <list>
Known issues: <list>
How to use: <2-5 lines>
```

Verifier output format:
```
## Verify: <module>
Verdict: PASS | FAIL
Checked: tests run, lint, types, each acceptance criterion
Issues (FAIL only): numbered, each with file:line, what's wrong, how to reproduce, severity
```

## 6. Spawn prompt templates

**Worker**
```
You are the Worker for module `<module>/` in the ChillBill repo at <abs path>.
Read PROJECT.md §6.<n> (your spec), CLAUDE.md §3 (rules) and shared/contracts.py.
Build only inside `<module>/` and `tests/<module>/`. Use the contracts; do not redefine them.
Write unit tests with mocked external calls. Run: pytest tests/<module> && ruff check <module> && mypy <module>.
Iterate until green. Finish by writing <module>/HANDOFF.md in the format of CLAUDE.md §5 and return it as your final message.
```

**Verifier**
```
You are an independent Verifier. You did not write this code. Module: `<module>/` in <abs path>.
Read PROJECT.md §6.<n> acceptance criteria and <module>/HANDOFF.md, but don't trust the handoff — check yourself.
Run tests, lint, types. Read the code for bugs, contract violations, hard-coded results, weakened tests, missing edge cases (empty input, duplicates, large payloads, failures of dependencies).
Do NOT edit code. Return the Verifier format from CLAUDE.md §5.
```

**Fixer**
```
You are a Fixer for `<module>/` in <abs path>. Fix exactly these issues: <paste verifier list>.
Stay inside the module. Don't add features. Re-run tests/lint/types until green. Update HANDOFF.md and return it.
```

**Integrator / Eval runner / Docs writer**: same pattern — name the scope, the spec section, the rules, the commands that must pass, and the handoff format.

## 7. Parallelism guidance

- Spawn independent Workers in the **same turn** so they run in parallel.
- Dependencies: `shared` → everything. `erp_mock` before real integration of `gate`/`agents`/`evals` (they stub until then). `ui` depends only on gate's HTTP API — stub it from contracts.
- Don't run more than ~6 subagents at once.
- If two Workers need the same thing, the Orchestrator builds it in `shared/` first.

## 8. Definition of done

See `PROJECT.md` §8. Don't declare the project finished until every item there is checked in `PROGRESS.md` — or explicitly listed as not done with the reason.
