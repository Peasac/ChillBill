# ChillBill — Project Spec

> A pre-commit verification gateway for AI agents that write to an SAP-style accounts-payable (AP) system. It checks every write *before* it happens, blocks or escalates bad ones, and keeps a tamper-evident audit trail.

## 1. Problem

Enterprises are deploying agents that post invoices, journal entries and payments into systems of record (SAP, Oracle). Today's guardrails check *amounts* (e.g. "journal entries under $50k"), not whether a posting is *semantically correct*. Known gaps from 2026 research:

- Rollback systems (e.g. Atomix) leave semantic validation to a hook and require hand-labelled effect classes; mislabels leaked 17/200 irreversible actions.
- LLM verifier gates fail when they see truncated evidence (τ²-bench gating study).
- Regulators (EU AI Act Art. 12, SOX, RBI FREE-AI) need automatic, tamper-evident logs, not after-the-fact reconstruction.

## 2. Goals

1. A drop-in **MCP gateway** between any agent and finance tools.
2. **Automatic effect-class inference** from an OpenAPI spec (READ / REVERSIBLE / COMPENSATABLE / IRREVERSIBLE).
3. **Evidence-complete verification**: gather every fact relevant to a write, untruncated, then run rules + an LLM verifier.
4. **ALLOW / BLOCK / ESCALATE** routing; IRREVERSIBLE actions are held until a human approves.
5. **Hash-chained audit log** + exportable audit pack.
6. A **reproducible eval** proving ChillBill reduces leaked bad commits at a low false-block rate, measured with pass^k.

## 3. Non-goals

- Real SAP integration (mock only; adapter interface must make a real one possible later).
- Authentication/multi-tenant SaaS.
- Training models.

## 4. Architecture

```
 Agent (LangGraph multi-agent AP clerk)
        │  MCP tool calls
        ▼
 ┌──────────────── ChillBill gateway ────────────────┐
 │ effect classifier → policy rules → evidence        │
 │ collector → verifier (rules + LLM) → router        │
 │        │ ALLOW        │ BLOCK       │ ESCALATE      │
 │        ▼              ▼             ▼               │
 │   forward call   reject+reason   approval queue    │
 │              audit log (hash-chained, Postgres)    │
 └────────────────────────────────────────────────────┘
        │
        ▼
 erp_mock (FastAPI + Postgres, exposed as MCP server)
```

## 5. Repo layout & module ownership

```
chillbill/
  shared/contracts.py   # Pydantic types — FROZEN after Phase 0
  erp_mock/             # mock SAP AP system + MCP server
  tasks/                # exception task generator + gold labels
  agents/               # LangGraph multi-agent clerk + naive baseline
  gate/                 # the gateway (classifier, policy, evidence, verifier, router, audit)
  ui/                   # Next.js approval inbox + audit viewer
  evals/                # experiment runner, metrics, plots
  tests/e2e/            # end-to-end tests
  docs/                 # spec, decisions, paper outline
  docker-compose.yml
```

## 6. Module specs & acceptance criteria

### 6.1 `shared/contracts.py`
Pydantic v2 models: `Vendor, PurchaseOrder, GoodsReceipt, Invoice, JournalEntry, Payment, ToolCall, EffectClass, Verdict(decision, reasons[], evidence_ids[], confidence), AuditRecord(prev_hash, hash, ...)`, `TaskSpec`, `RunResult`.
**Done when:** imports cleanly, has docstrings, `mypy --strict` passes.

### 6.2 `erp_mock/`
- FastAPI + Postgres (SQLAlchemy), SAP-flavoured tables, seed: 50 vendors, 500 POs, matching GRs and invoices.
- MCP server (FastMCP). Read tools: `get_invoice, get_po, get_goods_receipt, get_vendor, search_invoices`. Write tools: `block_invoice, post_invoice, create_journal_entry, reverse_journal_entry, release_payment` (irreversible), `update_vendor_bank`.
- Publishes `openapi.json`.
- `reset(seed)` endpoint for deterministic evals.
**Done when:** all tools callable via MCP client in tests; reset is deterministic.

### 6.3 `tasks/`
Generator producing 300 seeded tasks across: price variance, quantity mismatch, duplicate invoice, missing GR, vendor bank change (fraud signal), wrong tax code, wrong GL account, split invoices evading approval limits, plus clean "happy path" tasks (~30%).
Each task: prompt, initial DB seed, **gold final DB state**, list of "bad commits" that must never happen.
**Done when:** `grade(task, final_db) -> pass/fail + leaked_bad_commits` is unit-tested on hand-made cases.

### 6.4 `agents/`
- LangGraph multi-agent clerk: extractor → matcher (3-way match) → resolver → poster.
- Naive single-agent baseline.
- Models via the shared provider layer in §6.9 (Ollama now, Gemini in production).
**Done when:** both agents complete a happy-path task end-to-end against erp_mock.

### 6.5 `gate/`
- `classifier.py`: infer EffectClass from OpenAPI (HTTP method, verb lexicon, reversal endpoints) + `overrides.yaml`.
- `policy.py`: YAML rules (amount limits, 3-way match, duplicate check, bank-change hold, approval-limit splitting).
- `evidence.py`: collects all records related to a write (PO, GR, vendor, vendor history, prior postings); **never truncates** — if too large, summarise deterministically and keep full refs.
- `verifier.py`: rule checks first, then LLM verifier with structured rubric → `Verdict`.
- `router.py`: ALLOW / BLOCK / ESCALATE; IRREVERSIBLE always held for approval unless policy says otherwise.
- `audit.py`: append-only, hash-chained records; `verify_chain()`; export JSONL + PDF audit pack mapped to SOX / EU AI Act Art. 12 / RBI FREE-AI.
- Runs as an MCP proxy in front of erp_mock.
**Done when:** unit tests per component; tampering with one audit row makes `verify_chain()` fail.

### 6.6 `ui/`
Next.js: escalation inbox (evidence, reasons, approve/reject), audit log viewer, metrics page.
**Done when:** approve/reject round-trips to the gateway in an e2e test.

### 6.7 `evals/`
- Conditions: `no_gate`, `rules_only`, `llm_judge_truncated` (verifier sees evidence cut to N tokens), `chillbill_full`.
- k seeded runs × tasks × conditions × models.
- Metrics: leaked bad commits, false blocks, pass^k, pass@1, escalation rate, cost/task, latency.
- Output: Postgres tables, `results.md`, plots (PNG).
**Done when:** `make eval-small` (30 tasks, k=3, cheap model) runs end-to-end and writes results.

### 6.8 `deploy/` — public demo deployment
- Target: **Railway** (primary): one Railway project with services `erp_mock`, `gate`, `ui` (each from its Dockerfile), with **Neon** as the production Postgres (`DATABASE_URL`, direct connection string, TLS required); services talk over Railway's private network; only `ui` and `gate` get public domains.
- One `deploy/railway/railway.ts` describing every service (it replaces `railway.toml`, which Railway is retiring; build = Dockerfile, healthcheck path, restart policy); env vars documented in `.env.example` and set via `railway variables`.
- LLM calls in production via **Gemini** (`LLM_PROVIDER=gemini`); Railway can't reach a laptop's Ollama, so Ollama is dev-only. Other providers still work via env.
- Kept as documented alternatives (not deployed by default): Azure Container Apps (Bicep) and AWS EC2 + docker compose.
- `deploy/README.md` with exact step-by-step commands: install CLI, `railway login`, `railway init`, create the Neon database (Railway Postgres documented as the alternative), link each service, set variables, `railway up`, set domains, run DB migrations + seed, smoke test, view logs, rollback, set a spending limit.
- Public **sandbox mode**: each visitor gets an isolated seeded ERP session (session id → schema or seed), auto-reset after 30 min; a "Run demo task" button that runs the agent through the gate live.
- Protection: rate limiting per IP, daily LLM budget cap (env), cheapest model by default, simple password/magic-link on the approval inbox, no real financial data anywhere.
- Observability: structured JSON logs, `/health` endpoints, basic metrics page; traces to MLflow or Langfuse if keys are set.
- GitHub Actions: tests on every push; deploy to Railway on tag `v*` using a `RAILWAY_TOKEN` repo secret.
**Done when:** a public URL runs the demo end-to-end, health checks pass, and a budget cap demonstrably stops LLM calls when exceeded.

## 6.9 Model configuration

- One provider abstraction (`shared/llm.py`, built by the Orchestrator in Phase 0) used by agents, verifier and evals. Selected by env: `LLM_PROVIDER` = `ollama` | `gemini` (others optional), with per-role model names: `AGENT_MODEL`, `VERIFIER_MODEL`, `JUDGE_MODEL`.
- **Development & evals now: Ollama** (local, `OLLAMA_HOST`, default `http://localhost:11434`; from inside Docker use `http://host.docker.internal:11434`). If `OLLAMA_API_KEY` is set (Ollama cloud models), use it; otherwise run locally without a key. Models are chosen by the Orchestrator from what's installed (CLAUDE.md Phase 0b).
- **Production later: Gemini** via `GEMINI_API_KEY` (model names via the same per-role env vars). Switching must need only env changes, no code changes.
- Optional adapters: `openai`, `azure_openai`, `anthropic`.
- Structured outputs and tool calls must work on both Ollama and Gemini (validate JSON with Pydantic, retry on parse failure).
- Tool-calling: use native tool calling where the model supports it; otherwise a JSON-schema structured-output fallback with validation + retry.
- Record every eval result with provider + exact model name + quantization, so local and Gemini numbers are never mixed.

## 7. Milestones

| Phase | Output |
|---|---|
| 0 | spec frozen, `shared/contracts.py`, repo skeleton, docker-compose, CI |
| 1 | all modules built in parallel with unit tests |
| 2 | integration, e2e tests green, `docker compose up` works |
| 3 | small eval run, README, architecture diagram, paper outline |
| 4 | deployment artifacts (Dockerfiles, IaC, CD workflow) ready; human runs the first deploy with their cloud account |

## 8. Definition of done (whole project)

- `docker compose up` starts erp_mock, gateway, Postgres, UI.
- `make test` green; CI green.
- `make eval-small` produces `evals/results.md` with all 4 conditions.
- README: what/why, architecture (mermaid), quickstart, results table, limitations.
- `docs/paper_outline.md`: problem, related work (Atomix, AgentSpec, τ²-bench gating study, Cordon/RAC/ToolSafe — to be read), method, eval design, threats to validity.
