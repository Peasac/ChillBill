# Deploying ChillBill

There are two ways: [free on Render](#free-hosting-on-render), or
[Railway](#1-neon-database), which costs a little and stays awake. Both keep their data in
Neon. You run every step that logs in, spends money or handles a secret. Never paste a secret into a chat, an issue or a
file in this repository.

## What protects a public deployment

| Protection | How it works |
|---|---|
| Approval inbox | Needs `UI_PASSWORD`. Logins last 8 hours and end on logout or when the password changes. The approver's name is still required. |
| Gate | Approvals, audit, metrics and everything else accept only the UI, which holds `GATE_SERVICE_TOKEN`. An agent can propose writes but never approve them. |
| MCP | `POST /mcp` needs a live sandbox session ID, or `GATE_AGENT_TOKEN` for your own agents. |
| Sandbox | Each visitor starts a session of their own with invented data. It ends after 30 minutes, and then its ERP data, approvals and audit records are deleted. |
| Limits per address | 5 logins in 15 minutes; 6 sandboxes, 10 demo runs and 30 MCP writes an hour; 60 MCP requests a minute |
| LLM budget | A daily cap on calls and cost, stored in the database. When it is reached, no call is sent: the demo says so, and the gate holds writes for a person. |

**Password and public demo.** A visitor without the password can only use, and approve in,
their own sandbox. Every other session needs the password. A logged-in approver cannot open
a visitor's sandbox. A visitor may give their session ID, the part of the
`chillbill_sandbox` cookie between the dots, to an agent of their own. That ID works for
MCP only: approving also needs the signed cookie.

All this is off unless the variables below are set, so local development is unchanged. With
`APP_ENV=production` the gate and the UI refuse to start without their secrets, and the gate
also without a working LLM cap.

Limits to know:

- Limits, demo runs and logouts are kept in memory. A restart forgets them, and a login that
  was logged out before the restart works again until it expires. The LLM budget is not affected.
- Many addresses together can use up the daily budget. The demo then rests until 00:00 UTC.
- The caps cover calls made by the gate, retries included. Set a quota for the key in
  Google's console too, as a second limit.
- The sandbox shares the database with your own sessions. Use a separate Neon project if you
  ever keep anything there that matters.

## Free hosting on Render

`render.yaml` runs all three services in one container on Render's free plan. The ERP and the
gate listen only inside the container, so the website is the only thing on the internet.

What you give up:

- The site sleeps after 15 minutes without visitors. The next visitor waits a minute or two.
- A restart ends all sandboxes. The database keeps your own sessions.
- Agents from outside cannot connect, because MCP is not published. The demo works.
- Speed is modest: the plan has a tenth of a CPU and 512 MB. A demo run used 366 MB here.

Steps:

1. **Neon.** Follow [section 1](#1-neon-database), in the Singapore region like `render.yaml`.
2. **Gemini.** Create a key at <https://aistudio.google.com/apikey>, in a project without billing,
   so that it can never cost anything. Google may use what is sent on the free tier; the demo sends
   only invented data. Look up which low-cost model has a free quota for your project and note
   its exact name.
3. **Render.** Sign up at <https://render.com> with GitHub and allow access to this repository only.
   Click **New > Blueprint** and choose the repository.
4. Fill in what Render asks for. Never put these values in a file or a chat.

   | Variable | Value |
   |---|---|
   | `DATABASE_URL` | the Neon string |
   | `GEMINI_API_KEY` | your key |
   | `UI_PASSWORD` | the approvers' password, at least 12 characters |
   | `AGENT_MODEL`, `VERIFIER_MODEL` | the model name from step 2, twice |

5. Click **Deploy Blueprint**, check that the plan says **Free**, and wait for **Live**.
6. Open the address, start a sandbox and run each demo task once.
7. Check that addresses cannot be forged. This sends seven wrong logins, each with an invented
   address. The last line must **not** contain `wrong_password`. If it does, the limits do not
   work: suspend the service.

   ```
   SITE=https://YOUR-SITE
   for i in $(seq 7); do curl -s -o /dev/null -w "%{http_code} %{redirect_url}\n" \
     -H "Origin: $SITE" -H "CF-Connecting-IP: 9.9.9.$i" \
     -d "password=wrong-password" $SITE/api/login; done
   ```

`LLM_DAILY_CALL_CAP` is 200 a day. Lower it if your free Gemini quota is smaller. When either
limit is reached, writes that the model should review wait for a person. New commits deploy by
themselves once all tests pass.

## Files

| File | Purpose |
|---|---|
| `Dockerfile.python` | `erp_mock` and `gate`, one build with two targets |
| `Dockerfile.ui` | `ui` |
| `Dockerfile.free`, `all_in_one.py` | all services in one container, for free hosting; settings in `render.yaml` |
| `railway/railway.ts` | Railway settings: builds, health checks, restarts, variables |
| `compose.prod.yml` | local check of the production setup |
| `compose.erp-port.yml` | publishes the ERP on `127.0.0.1:8001` for local work |
| `smoke.py` | end-to-end check of a running stack, without LLM calls |
| `make_demo_tasks.py` | writes the demo's examples to `gate/public/demo_tasks.json`, without the answers |

There is no `railway.toml`. Railway no longer accepts it for new services and stops reading
existing ones on 2027-01-01. `railway.ts` replaces it.

## Check locally first

```
export GATE_SERVICE_TOKEN=$(openssl rand -hex 32)
export UI_PASSWORD=$(openssl rand -hex 12)
docker compose -f deploy/compose.prod.yml up --build -d --wait
uv run python deploy/smoke.py
docker compose -f deploy/compose.prod.yml down -v
```

It uses ports 8000 and 3000, like the development stack, so stop that one first. To test
against Neon, set `PROD_DATABASE_URL` in your shell to the Neon connection string. Without
a Gemini key the gate holds every write that the rules allow and the LLM would review, and
the demo stops with an error. These commands are for a POSIX shell such as Git Bash;
`echo $UI_PASSWORD` shows the password you just made.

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
| `gate` | `AGENT_MODEL`, `VERIFIER_MODEL`, `JUDGE_MODEL` | a current low-cost Gemini model name |
| `gate` | `LLM_PRICE_IN_PER_M`, `LLM_PRICE_OUT_PER_M` | its price in USD per million tokens. With different models, use the highest price. |
| `gate` | `LLM_DAILY_BUDGET_USD` | the most you want to spend on Gemini per day, such as `1` |
| `gate` | `GATE_SERVICE_TOKEN` | a new secret from `openssl rand -hex 32` |
| `ui` | `UI_PASSWORD` | the approvers' password, at least 12 characters. Use a password manager to make it. |

Save or deploy the staged changes if the dashboard asks. Everything else is set by
`railway.ts`, which also passes the service token on to `ui`.

### All deployment variables

| Service | Variable | Default | Meaning |
|---|---|---|---|
| both | `APP_ENV` | `development` | `production` makes the secrets and the caps mandatory |
| both | `GATE_SERVICE_TOKEN` | none | shared secret of 32 characters or more. Setting it closes the gate to everybody but the UI. |
| both | `SANDBOX_MODE` | off | `1` turns on the sandbox and the demo |
| both | `CLIENT_IP_HEADER` | none | the header in which your proxy puts the visitor's address, replacing what the client sent. `x-real-ip` on Railway. |
| `ui` | `UI_PASSWORD` | none | 12 characters or more; needs the service token, and the other way round |
| `gate` | `GATE_AGENT_TOKEN` | none | lets your own agents use MCP outside the sandbox, with `Authorization: Bearer ...` |
| `gate` | `LLM_DAILY_CALL_CAP` | none | most LLM calls per UTC day; `0` stops all calls |
| `gate` | `LLM_DAILY_BUDGET_USD` | none | most LLM cost per UTC day. The gate does not start if this is set without both prices. |
| `gate` | `SANDBOX_MINUTES`, `SANDBOX_MAX_SESSIONS` | 30, 50 | lifetime of a sandbox, and how many may exist |
| `gate` | `DEMO_MAX_CONCURRENT`, `DEMO_TIMEOUT_S` | 2, 180 | demo runs at the same time, and seconds per run |
| `gate` | `RATE_MCP_PER_MINUTE`, `RATE_MCP_WRITES_PER_HOUR` | 60, 30 | per address, for sandbox sessions |
| `gate` | `RATE_DEMO_PER_HOUR`, `RATE_SANDBOX_PER_HOUR` | 10, 6 | per address |
| `gate` | `LOG_FORMAT` | `text`, or `json` in production | JSON logs hold no secrets, prompts, or readable session IDs |

Without `CLIENT_IP_HEADER` the UI cannot know who a visitor is, so all visitors share one
limit. Never name a header that your proxy only passes on: visitors could then invent
addresses. `X-Forwarded-For` is not read.

If you use `GATE_AGENT_TOKEN`, also uncomment it in `railway.ts`, or the next apply deletes it.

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

```
railway domain --service gate --port 8000
railway domain --service ui --port 3000
```

The domain for `gate` is only needed for agents that connect from outside. The demo works
without it. Never create a domain for `erp-mock`. It has no authentication and would let
anyone go around the gate.

## 8. Smoke test

```
uv run python deploy/smoke.py --gate https://GATE-DOMAIN --ui https://UI-DOMAIN --expect-sandbox
```

It checks that strangers are refused, then starts a sandbox like a visitor and works in it.
It needs no password and calls no LLM.

Then check by hand that addresses cannot be forged. Send 61 requests within a minute, each
with an invented address. The last must answer 429; if all answer 401, stop and remove the
domains, because the limits do not work:

```
for i in $(seq 61); do curl -s -o /dev/null -w "%{http_code}\n" -X POST \
  -H "X-Real-Ip: 9.9.9.$i" -H "X-Forwarded-For: 9.9.9.$i" https://GATE-DOMAIN/mcp; done | tail -1
```

Finally open the UI, start a sandbox and run each demo task once. This does call Gemini.
Compare the cost on the metrics page with Google's console.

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
passing at the same time, and the limits and the list of sandboxes are in memory too.

**Emergency stop.** Set `LLM_DAILY_CALL_CAP` to `0` to stop all LLM calls, set
`SANDBOX_MODE` to `0` on both services to close the demo, or remove the public domains.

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
`DATABASE_URL`, `GEMINI_API_KEY`, `GATE_SERVICE_TOKEN` and `UI_PASSWORD` as secrets, find out
which header holds the client address there before setting `CLIENT_IP_HEADER`, use `/health` for the probes, and limit
`gate` to one replica. Neon still works as the database. There is no Bicep file yet.

**AWS EC2.** On a machine with at least 2 GB of memory, install Docker, clone the
repository, export `PROD_DATABASE_URL`, `GEMINI_API_KEY`, `PROD_LLM_MODEL`,
`GATE_SERVICE_TOKEN`, `UI_PASSWORD` and `CLIENT_IP_HEADER=x-real-ip`, and start
`deploy/compose.prod.yml`. The ports are bound to `127.0.0.1`, so put a reverse proxy with
TLS, such as Caddy, in front of `ui`, and open only ports 80, 443 and your own SSH access.
The proxy must overwrite `X-Real-IP` with the address of the client; in Caddy that is
`header_up X-Real-IP {remote_host}`.
You handle updates and backups.
