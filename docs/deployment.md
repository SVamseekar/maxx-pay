# Deployment

**https://maxx.msvai.space** runs entirely on
Cloudflare's free plan: see [Everything on Cloudflare](#everything-on-cloudflare). The PayPal
hackathon entry keeps the older stack described first.

The PayPal entry's demo at **https://pay.souravamseekar.com** runs entirely on free plans, as its own
stack (Vercel project `maxx-pay`, Render service `maxx-pay-api` in its own workspace, Neon
project `maxx-pay`), separate from the Nebius × NVIDIA entry's demo:

| Part | Where | Notes |
|---|---|---|
| Web (Next.js) | Vercel, Hobby plan | Server-side proxy to the API; the browser never talks to the API directly and never sees a provider key. |
| API (FastAPI) | Render, free plan, Docker (`deploy/Dockerfile.api`) | One service, one worker, no disk. Settings in [`render.yaml`](../render.yaml). |
| Database | Neon Postgres, free plan | The single `DATABASE_URL`; the API migrates it with Alembic before it accepts traffic. |
| AI | Nebius Token Factory | Nemotron 3.5 Super VL, Nemotron 3.5 Lightning, Nemotron 3 Super, Nemotron 3 Ultra, Qwen3 embeddings. |
| Web search | Tavily | Search and Extract, called from the API only. |
| Email | Brevo SMTP relay on port 2525 | Render's free plan blocks outbound ports 25, 465 and 587. |

## What the free plans mean for visitors

- **Cold start.** A free Render instance stops after 15 idle minutes and takes about a minute to
  start. Every page request sends one background wake request, and pages show a banner with a
  progress bar until the API answers. Buttons that need the API wait and say "Waking server…".
  Nothing pings the API to keep it awake.
- **Timers.** A Bloc's countdown is stored in Postgres. While the API sleeps no deadline fires; on
  wake the worker closes anything that is due.
- **Streaming.** Negotiation rounds stream over server-sent events through a Vercel function
  (300-second limit). A negotiation is capped at 90 seconds, and a dropped stream resumes from its
  last event (`Last-Event-ID`).

## Nothing runs when nobody is here

The web app runs per request, and Render and Neon stop when idle. The API's worker used to query the
database every second, which kept Neon awake for as long as the API was. Now, two minutes after the
last request (`WORKER_IDLE_SECONDS`), with no open room and no unfinished payment or parcel, it stops
querying. It resumes on the next request or when a Bloc is due to close, and otherwise makes one pass
an hour (`WORKER_REST_SECONDS`). Health checks and crawlers do not count as visitors. Do not point an
uptime monitor at a page or at `/health/ready`: either would wake the API, and the database with it.

## State

All durable state lives in Postgres through one `DATABASE_URL`: Blocs, members, jobs, the event
journal, the money ledger, the six-hour price cache, demand signals and model-call metadata (model
id, tokens, latency, cost; never prompts, images or keys). Screenshots are processed in memory and
discarded. Run exactly one API worker (`WEB_CONCURRENCY=1`): rate limits and the job runner are
in-process. Back up the database with Neon's point-in-time restore or `pg_dump`, and test a restore
before relying on it.

## Production settings

The API refuses to start in `ENVIRONMENT=production` unless these are safe:

- `SECRET_KEY` set; `ALLOWED_HOSTS` is the API's own host name, not `*`.
- `PUBLIC_BASE_URL` is the web app's `https://` address (cookies, links in emails, OAuth).
- `EMAIL_MODE=smtp` with `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `EMAIL_FROM`.
- The local development database password is rejected.

Also set:

- `NEBIUS_API_KEY`, `TAVILY_API_KEY`; `SCAN_MODE`, `MATCH_MODE`, `NEGOTIATION_MODE` = `live`.
- `JUDGE_ACCESS_CODE` (12+ characters) to turn on one-tap judge entry at `/judge`.
- `PROXY_CLIENT_IP_SECRET` (32+ characters), the **same value on Vercel and Render**. The web app
  sends the visitor's address to the API signed with it; without it every visitor shares one
  allowance.
- `PAYPAL_MODE=sandbox` with `PAYPAL_CLIENT_ID`, `PAYPAL_CLIENT_SECRET` and
  `PAYPAL_SELLER_RECEIVER` (a sandbox account other than the app's own, or payouts fail with
  `SELF_PAY_NOT_ALLOWED`). Production refuses to start without `PAYPAL_WEBHOOK_ID`: register
  `https://<api>/money/webhooks/paypal` on the sandbox app first, then set the id.
- The AI spending caps (`AI_BUDGET_USD`, `AI_DAILY_BUDGET_USD` and the per-person, per-address and
  per-negotiation caps) and Tavily credit caps (`TAVILY_DAILY_CREDITS`, `TAVILY_MONTHLY_CREDITS`).
  See [AI guardrails](ai-guardrails.md) and `.env.example`.

On Vercel set `API_BASE_URL` (the Render URL), `PUBLIC_BASE_URL`, `PAYPAL_MODE` and
`PROXY_CLIENT_IP_SECRET`, with the project's root directory set to `apps/web`.

## Deploying

1. Create the database as described in [Database](#database).
2. Create the Render service from `render.yaml` (or with the same settings) and fill the
   `sync: false` values. Automatic deploys are off: deploy a commit on purpose. Render's 750 free
   hours a month are shared by every free service in a workspace, and running out suspends all of
   them, so this service has its own workspace.
3. Check `https://<api>/health/ready` returns `{"status":"ok","database":"ok"}`.
4. Deploy `apps/web` to Vercel with the variables above and attach the domain.
5. Open `/judge`, enter the code, run **Try successful deal**, approve the hold with a sandbox
   test buyer, and confirm the room streams rounds, the hold is captured, and after delivery the
   payout reaches SUCCESS (see [verification](verification.md)).

## Database

Create a Neon project and write its connection string as `postgresql+psycopg://…?sslmode=require`.

Neon's free plan stops a project until the next calendar month once it passes 5 GB of traffic or
100 compute-hours, and the API cannot start without its database. This happened in December 2026:
the worker read every finished order every 20 seconds. Keep recurring queries to rows that need
work (`tests/test_worker_traffic.py`), and check usage with
`neonctl projects get <project-id> --output json` (`data_transfer_bytes`, `compute_time_seconds`).

Any other Postgres works through `DATABASE_URL`. To move, stop the API, then:

```bash
cd services/api
DATABASE_URL="$TARGET_DATABASE_URL" uv run --locked alembic upgrade head
uv run --locked python -m maxx.copy_database   # reads SOURCE_ and TARGET_DATABASE_URL
```

The old database is only read. Every table is compared after the copy, and nothing is kept unless
all of them match.

## Everything on Cloudflare

https://maxx.msvai.space uses no other host. Payments there are the labelled simulator.

| Part | Where |
|---|---|
| Web | Worker `maxx`: [`apps/web/worker.js`](../apps/web/worker.js) hands each request to a Durable Object that runs Next.js, because the free plan gives a Worker 10 ms of CPU and a Durable Object 30 s. |
| API, background work and database | Worker `maxx-api`: one Durable Object, [`services/api/worker/entry.py`](../services/api/worker/entry.py), runs FastAPI in Python and keeps the data in its own SQLite storage. It has no public address; only the web Worker's binding reaches it. |
| Email | Brevo over a TCP socket, port 2525 with STARTTLS. |

**Deploying.** Commit first: both scripts build from a clean export of `HEAD`.

```bash
npm ci
scripts/deploy-api-cloudflare.sh    # `build` stops before the upload
scripts/deploy-web-cloudflare.sh
```

Settings are in the two `wrangler.jsonc` files. Secrets are set with `npx wrangler secret put NAME
--name maxx-api`; the file lists them. `PROXY_CLIENT_IP_SECRET` must be the same on both Workers.
Keep `SECRET_KEY` with its data: stored addresses and authenticator secrets are encrypted with it.
New tables, columns and indexes are added when the object starts (`durable_sqlite.add_missing`); any
other schema change must be written by hand, as Alembic runs only on Postgres.

**When nobody is here** the object finishes its work, sets one alarm for the next closing time (six
hours at most) and sleeps. The next visitor starts it in about three or four seconds.

**Limits that shape the code** (free plan, December 2026):

- **128 MB of memory for everything.** Past it the object restarts and a running negotiation ends
  with every hold released. So whole Blocs are read one at a time, the view cache is bounded, large
  screenshots are shrunk in the browser, and heavy libraries load only when used. Every compiled
  library is held several times over, so `scripts/slim-api-packages.sh` removes the unused ones and
  [`node_crypto.py`](../services/api/worker/node_crypto.py) answers for `cryptography`. Watch
  `npx wrangler tail maxx-api` for "Python's memory is now … MB": 74 is normal, 107 is too much.
- **50 outgoing requests per event.** Each pass of the background worker is an alarm of its own.
- **100,000 rows written a day.** A 600-buyer negotiation writes about 2,800.
- **SQL without BEGIN or SAVEPOINT.** [`durable_sqlite.py`](../services/api/maxx/durable_sqlite.py)
  undoes a failed transaction itself, which is sound only while no transaction awaits;
  `tests/test_durable_sqlite.py` checks that. `MAXX_TEST_DATABASE=durable uv run pytest` runs the
  whole suite on this driver.
- **No public webhook address.** PayPal's sandbox, Stripe Identity and EasyPost send webhooks, so
  the web Worker needs a route for them before any of those is turned on here.

Passkeys belong to one domain, so people who registered one on an older address must register again.
The adapter's support for `proxy.ts` is experimental: re-check sign-in redirects and the
Content-Security-Policy after upgrading it.

### Moving the data

`maxx.transfer` copies a Postgres database into the object and compares every table by count and
hash. It refuses to write over existing accounts, and only reads the source.

1. `npx wrangler secret put IMPORT_TOKEN --name maxx-api` with 32 or more random characters.
2. `scripts/deploy-api-cloudflare.sh receive` gives the Worker a public address, where only
   `/import` answers and only with the token.
3. Run the transfer as described at the top of
   [`transfer.py`](../services/api/maxx/transfer.py).
4. Delete the secret and deploy normally, which removes the address.

## Hosted setups, one codebase

The first version of Maxx lived in a separate repository, `maxx-app`. Its whole history is part of
this repository (up to `89495fe`), and every setup now builds from the same code:

| Setup | Settings | Money | Seller tour |
|---|---|---|---|
| https://pay.souravamseekar.com | [`render.yaml`](../render.yaml) | PayPal sandbox | Off |
| https://maxx.msvai.space | the two `wrangler.jsonc` files | Labelled simulator | On |
| https://maxx.souravamseekar.com (older copy) | [`deploy/render.simulator.yaml`](../deploy/render.simulator.yaml) | Labelled simulator (`PAYPAL_MODE=simulator`) | On (`DEMO_TOOLS=true`) |

Each keeps its own database. `PAYPAL_MODE` must be the same for the web app and the API of a setup.
The older copy still runs the last `maxx-app` version; its data was copied to maxx.msvai.space on
22 December 2026.

## Docker

`deploy/compose.yaml` runs Postgres, the API and the web app locally with the same Dockerfiles.
Only Postgres has a volume. Builds exclude `.env`, local databases and caches.
