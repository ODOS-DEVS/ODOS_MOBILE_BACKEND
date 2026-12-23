# Local development

Run the whole platform on your machine, against nothing but your machine.

```bash
cd ODOS_MOBILE_BACKEND
make up        # start the backend stack
make seed      # create an admin account
make verify    # prove it works AND that it is isolated
```

Then the two frontends, each in its own terminal:

```bash
cd ../web_odos   && pnpm dev      # http://localhost:3000
cd ../ODOS_ADMIN && npm run dev   # http://localhost:5173
```

`make` on its own lists every command.

## What runs where

| | Where | URL |
|---|---|---|
| API (through nginx) | Docker | http://localhost:8080 |
| API (direct) | Docker | http://localhost:8000 |
| Postgres 18 | Docker | localhost:5433 |
| Redis 7 | Docker | localhost:6379 |
| Object storage | Docker | http://localhost:9000 |
| Mail inbox | Docker | http://localhost:8025 |
| Celery worker + beat | Docker | — |
| Website | **native** | http://localhost:3000 |
| Admin dashboard | **native** | http://localhost:5173 |

The frontends run natively rather than in containers for two reasons: both compile to
static/SSR output at build time, so a container adds no production fidelity, and hot reload is
far quicker outside one. The whole Docker stack costs about 740 MB.

**Use :8080, not :8000.** 8080 goes through nginx, which is the shape a deployment has. 8000
exists so that when something breaks you can tell an application fault from a proxy one.

## Which backend am I actually talking to?

Never assume — ask the API. `GET /api/health` reports `branch`:

| `branch` | Environment |
|---|---|
| `main` | **production** |
| `staging` | staging |
| `unknown` | local |

This matters more than it sounds. Staging holds a sanitised copy of production, so comparing
the data a box returns no longer distinguishes them. `branch` is the only honest signal.

```bash
curl -s http://localhost:8080/api/health | python3 -m json.tool
```

## How isolation is enforced

Structurally, not by discipline. In `docker-compose.yml`:

| | |
|---|---|
| `DATABASE_URL` | hardcoded to the local container |
| `REDIS_URL` | hardcoded to the local container |
| `S3_*` | hardcoded to local object storage |
| Payment keys | empty, with `PAYMENTS_SIMULATED=true` |
| `BREVO_BASE_URL` | the local mail catcher |
| `STOREFRONT_URL` / `ADMIN_PANEL_URL` | the local frontends |

None of these read from the environment, so a value in your shell or in `.env` cannot reach
them. That is deliberate: the repo's `.env` points `DATABASE_URL` at a hosted Neon database and
`REDIS_URL` at a hosted Upstash instance.

Settings you *may* override use an `ODOS_LOCAL_` prefix for the same reason. Compose always
reads `.env` for `${...}` interpolation, so a plain `${CORS_ORIGINS:-…}` silently inherits
whatever is in that file — which it did, omitting `localhost:3000` and leaving the website
CORS-blocked with nothing pointing at the cause.

`make verify` checks all of this and fails loudly if any of it drifts.

### If you genuinely need a remote database

Restoring a sanitised dump, say. It is a deliberate act with a different command:

```bash
DATABASE_URL='postgresql+psycopg://…' \
  docker compose -f docker-compose.yml -f docker-compose.remote-db.yml up
```

Read the connection string before you run it. With a production string you would have an API
on `--reload`, a worker, and a beat scheduler running twelve periodic jobs — payment
reconciliation, return auto-approval, refund escalation — against live customer data.

## Signing in

`make seed` creates `admin@local.odos.market` / `LocalDev#2026`.

**Do not use a `.test`, `.local` or `localhost` address.** They are reserved domains and the
API's email validator refuses them, so the account is created and then cannot log in.
`scripts/create_admin.py` now rejects them up front rather than letting you find out at the
login screen.

## Email

Local mail goes to **http://localhost:8025**, never to a real address.

Email is sent over Brevo's HTTP API, not SMTP, so a mail catcher alone has nothing to receive.
`docker/mailbridge` accepts Brevo's JSON and relays it onward, which means the application runs
its real email code path and the result is readable in an inbox.

Without it, local signup could not be completed at all: with Brevo unconfigured the send
raises, the caller logs it, and the verification code is stored only as a hash — so there is no
way to learn it.

## Phone verification

No stub needed. With Arkesel unconfigured the code is written to the log:

```bash
make otp
```

This needs `LOG_LEVEL=INFO`, which the Compose stack sets. Without it the line is discarded —
nothing in the app configures logging, so the root logger sits at `WARNING` and every
`logger.info()` in the codebase goes nowhere.

## Payments

No gateway is reachable. `PAYMENTS_SIMULATED=true` replaces checkout with a page asking whether
the payment succeeded, then feeds that answer through the **real** reconciliation — amount
check, order lock, ledger entries, timeline event. Only the gateway is absent.

This cannot be switched on where money could actually move: `payments_are_simulated` returns
false on any box holding a usable key. The absence of credentials is what permits simulation.

`WALLET_TOPUPS_ALLOW_TEST_GATEWAY` stays `false`. True would credit real spendable balance with
no money behind it, which then buys goods from vendors owed a settlement that never arrives.

## Images

Uploads go to local object storage, never to the Cloudinary account production and staging
share. The backend already supports S3-compatible storage for Contabo, and this exercises that
same code path with no code change.

Two things to know.

**That code path is unexercised in production.** `object_storage.py` says so itself: *"S3 is not
configured on any ODOS environment today."* Locally it is the only storage, so expect to be the
first person to meet any rough edges in it.

**Access control is not enforced locally.** S3Mock accepts `ACL: private` and then serves the
object to anyone — measured, not assumed. `put_private_object` exists to keep business
certificates and Ghana Card images off the public internet. **Never conclude from a local run
that document privacy works.**

Guide **video** upload does not work locally at all: it goes straight from browser to Cloudinary
and has no S3 branch. Set real `CLOUDINARY_*` values in `.env.local` if you need it.

## Everyday commands

| | |
|---|---|
| `make up` | start everything |
| `make down` | stop, keeping data |
| `make status` | health of every service |
| `make restart S=api` | restart one service |
| `make logs-api` | tail the API log |
| `make migrate` | apply migrations |
| `make migration M="…"` | create one |
| `make db-shell` | psql |
| `make db-counts` | row counts |
| `make test` | tests, against a separate database |
| `make lint` | the same check CI runs |
| `make verify` | prove the stack works and is isolated |
| `make reset` | **destroy local data** and rebuild |

### Resetting

`make reset` drops the local volumes and rebuilds from migrations. It asks for confirmation and
cannot touch anything hosted. Afterwards you get the demo catalogue — 4 markets, 8 stores, 36
products, seeded by migration `9bc09934b1e8` — and whatever `make seed` creates. No orders, no
reviews, no vendors: nothing that a person made.

### Filling it with realistic data

Three options:

1. **Create it through the UI.** Slow, but it tests the flows.
2. **Restore a sanitised production copy.** `make db-restore F=dump.sql`, then
   `scripts/anonymise_staging.sql`. Read the warnings — an unsanitised dump carries real names,
   emails, phone numbers, Ghana Card numbers and addresses.
3. **Stay on the demo catalogue** for ordinary feature work.

## The mobile app

One variable, no code change. See `odos-mobile-expo/.env.local.example`.

```bash
cd ../odos-mobile-expo
cp .env.local.example .env.local      # then set your LAN IP
```

- iOS Simulator: `http://127.0.0.1:8080/api`
- Android emulator: `http://10.0.2.2:8080/api`
- A real phone: `http://<your-mac-lan-ip>:8080/api` — find it with `ipconfig getifaddr en0`

For a **real phone**, also start the backend with a reachable image host, or images will
silently fail to load while everything else works:

```bash
ODOS_LOCAL_S3_PUBLIC_BASE_URL=http://192.168.1.50:9000/odos-media docker compose up -d
```

`.env` currently points at **production**, and the `development` EAS profile falls back to it.
The `preview` and `production` profiles set the URL explicitly in `eas.json`, so a local
`.env.local` cannot affect a release build.

## How local differs from production

Deliberate, and worth knowing:

| | Production | Local |
|---|---|---|
| Reverse proxy | Coolify's own (Caddy-shaped) | this repo's nginx |
| Media | Cloudinary | local object storage |
| Private-object ACLs | enforced | **not enforced** |
| Payments | KutanaPay, live | simulated |
| Email | Brevo, real delivery | local inbox |
| SMS | Arkesel | code written to the log |
| Scheduled jobs | in-process (`SCHEDULER_ENABLED=true`) | Celery worker + beat |
| Postgres | 18 | 18 |
| Redis | yes | yes |

The nginx difference is measurable: production returns none of the three security headers
`docker/nginx/conf.d/odos.conf` adds, so that container is demonstrably not what fronts it.
It is kept locally because it does reproduce what bites during development — the WebSocket
upgrade, the 20 MB body cap, and upstream round-robin when you scale the api service.

## Troubleshooting

**A build fails with `tls: bad record MAC`.** Transient network corruption, not a
configuration fault. Layers cache progressively, so retrying gets further each time;
`make rebuild` retries for you.

**Everything returns 502.** nginx has lost the API. It resolves the upstream through Docker's
DNS at request time now, so this should not happen — but after editing
`docker/nginx/conf.d/odos.conf`, note that the file is a **bind mount**: `docker compose up -d
nginx` does not recreate the container and the old config stays loaded. Reload it:

```bash
docker compose exec nginx nginx -s reload
```

**Editing a file in `scripts/` seems to do nothing.** It used to: only `app/` was mounted, so
the container ran whatever was baked into the image. Both are mounted now. If you change
anything else — `requirements.txt`, the Dockerfile — you do need `make rebuild`.

**Postgres exits immediately on start.** Version 18 changed its data directory layout and
refuses the old one. The mount must be `/var/lib/postgresql`, not
`/var/lib/postgresql/data`. If you are carrying a volume from a 16-era stack, `make reset`.

**The admin dashboard opens on 5174 instead of 5173.** Something already holds 5173 — often an
older dev server. Find it with `lsof -nP -iTCP:5173 -sTCP:LISTEN`. It works on either port: the
dev server proxies `/api` same-origin, so CORS never applies.

**The first page load is slow.** 37–52 s cold for the website, ~7 s warm. That is Turbopack
compiling on a 4-core Intel machine, not a fault.
