# Deploying ChillBill

Railway runs the three services and Neon holds the database. You run every command that
logs in, spends money or handles a secret. Never paste a secret into a chat, an issue or a
file in this repository.

## Not ready for the public yet

These parts of docs/spec.md §6.8 are **not built**:

- login on the approval inbox: anyone who can open the UI or the gate can approve payments
- sandbox sessions: visitors share the `default` session unless they choose another, and
  nothing resets or expires it
- rate limits
- the daily LLM budget cap

They must be in place before you give any service a public domain. Until then you can follow
steps 1 to 6 and stop: without a domain nothing is reachable from the internet. Do not add
the `RAILWAY_TOKEN` secret for automatic deployments yet either.

## Files

| File | Purpose |
|---|---|
| `Dockerfile.python` | `erp_mock` and `gate`, one build with two targets |
| `Dockerfile.ui` | `ui` |
| `railway/railway.ts` | Railway settings: builds, health checks, restarts, variables |
| `compose.prod.yml` | local check of the production setup |
| `compose.erp-port.yml` | publishes the ERP on `127.0.0.1:8001` for local work |
| `smoke.py` | end-to-end check of a running stack, without LLM calls |

There is no `railway.toml`. Railway no longer accepts it for new services and stops reading
existing ones on 2027-01-01. `railway.ts` replaces it.

## Check locally first

```
docker compose -f deploy/compose.prod.yml up --build -d --wait
uv run python deploy/smoke.py
docker compose -f deploy/compose.prod.yml down -v
```

It uses ports 8000 and 3000, like the development stack, so stop that one first. To test
against Neon, set `PROD_DATABASE_URL` in your shell to the Neon connection string. Without
a Gemini key the gate holds every write that the rules allow and the LLM would review.

## 1. Neon database

1. Create a project at <https://console.neon.tech>, in a region close to the Railway region
   you will use.
2. Click **Connect** and turn **Connection pooling** off. The host name must not contain
   `-pooler`.
3. Copy the connection string. It must contain `sslmode=require`. Keep `channel_binding`
   if it is there.

Both services accept the string as it is. They share this database and create their tables
when they start. Each session is seeded on first use, so there is no migration or seed
command. A sleeping Neon database takes a moment to answer the first request.

## 2. Railway CLI and project

Needs Node.js 22 or later. Run everything from the repository root.

```
npm install --global @railway/cli
railway login
railway init
railway add --service erp-mock
railway add --service gate
railway add --service ui
```

Name the project `chillbill` when `railway init` asks.

## 3. Spending limit

Do this before deploying. Open <https://railway.com/workspace/usage>, click **Set Usage
Limits**, and set an email alert and a hard limit for Compute. The smallest hard limit is
$10. Reaching it takes all services offline.

This does not limit Gemini. Set a quota or budget for the key in Google's console too.

## 4. Variables

In the Railway dashboard, open each service and its **Variables** tab. The dashboard keeps
secrets out of your shell history.

| Service | Variable | Value |
|---|---|---|
| `erp-mock` | `DATABASE_URL` | the Neon string |
| `gate` | `DATABASE_URL` | the same Neon string |
| `gate` | `GEMINI_API_KEY` | your key |
| `gate` | `VERIFIER_MODEL`, `JUDGE_MODEL` | a current low-cost Gemini model name |
| `gate` | `LLM_PRICE_IN_PER_M`, `LLM_PRICE_OUT_PER_M` | that model's price in USD per million tokens |

Save or deploy the staged changes if the dashboard asks. Everything else is set by
`railway.ts`.

## 5. Settings

```
npm install --prefix deploy/railway
railway config plan --file deploy/railway/railway.ts
railway config apply --file deploy/railway/railway.ts
```

Read the plan before you apply it. It should change the three services and delete nothing.
`railway.ts` describes the whole project: **applying it deletes services and variables that
it does not mention.**

## 6. Deploy

```
railway up --service erp-mock
railway up --service gate
railway up --service ui
```

This uploads your working folder, including uncommitted changes, but not files listed in
`.gitignore`. Each command ends when the deployment is healthy or has failed.

## 7. Public addresses

Only after the missing protections above are built:

```
railway domain --service gate --port 8000
railway domain --service ui --port 3000
```

Never create a domain for `erp-mock`. It has no authentication and would let anyone go
around the gate.

## 8. Smoke test

```
uv run python deploy/smoke.py --gate https://GATE-DOMAIN --ui https://UI-DOMAIN
```

It writes to a session of its own and calls no LLM. Once the inbox has a login, the script
needs credentials and has to be extended.

## Logs and rollback

```
railway logs --service gate
railway logs --service gate --build
railway deployment list --service gate
```

If a new version fails its health check, Railway keeps the old one running. To go back,
open the service in the dashboard, then **Deployments**, the three dots next to an earlier
deployment, and **Rollback**. This restores the image and the variables, not the database.
For the database, use Neon's restore from history.

Keep `gate` at one replica. It holds a lock in memory that stops two related writes from
passing at the same time.

## Automatic deployment

`.github/workflows/deploy.yml` runs on tags such as `v0.1.0`: first all tests, then the three
`railway up` commands. Without the `RAILWAY_TOKEN` secret it deploys nothing. To turn it on,
create a project token in the Railway project settings and add it under GitHub **Settings >
Secrets and variables > Actions**. It deploys code only; run step 5 yourself after changing
`railway.ts`.

## Railway Postgres instead of Neon

1. Run `railway add --database postgres`.
2. In `railway.ts`, import `postgres`, add `const db = postgres("Postgres");` with the name
   shown in the dashboard, list `db` under `resources`, and use `db.env.DATABASE_URL` for
   both `DATABASE_URL` values. If you leave it out, the next apply deletes the database.

It runs all the time and counts towards the Railway bill. Neon can sleep when idle.

## Alternatives, not set up here

**Azure Container Apps.** Push the images to a registry and create three apps in one
environment. Give `erp-mock` internal ingress and `ui` external ingress. Store
`DATABASE_URL` and `GEMINI_API_KEY` as secrets, use `/health` for the probes, and limit
`gate` to one replica. Neon still works as the database. There is no Bicep file yet.

**AWS EC2.** On a machine with at least 2 GB of memory, install Docker, clone the
repository, export `PROD_DATABASE_URL`, `GEMINI_API_KEY` and `PROD_LLM_MODEL`, and start
`deploy/compose.prod.yml`. The ports are bound to `127.0.0.1`, so put a reverse proxy with
TLS, such as Caddy, in front of `ui`, and open only ports 80, 443 and your own SSH access.
You handle updates and backups.
