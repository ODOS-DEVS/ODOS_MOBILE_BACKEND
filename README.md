# ODOS Backend

The API behind ODOS — a multi-vendor marketplace. One shopper's cart can hold
products from several vendors; each vendor fulfils and delivers their own part
of the order. Most of the interesting logic in here follows from that.

Serves the shopping app, the website, the rider app and the admin dashboard.

| | |
|---|---|
| Mobile app | [ODOS_MOBILE_CLIENT](https://github.com/ODOS-DEVS/ODOS_MOBILE_CLIENT) |
| Admin dashboard | [ODOS_ADMIN](https://github.com/ODOS-DEVS/ODOS_ADMIN) |
| Website | [web_odos](https://github.com/ODOS-DEVS/web_odos) |
| Rider app | [ODOS_DELIVERY_APP](https://github.com/ODOS-DEVS/ODOS_DELIVERY_APP) |

## What it's built on

FastAPI, SQLAlchemy 2, Alembic, PostgreSQL. Redis for rate limiting and
catalogue caching, Celery for background and scheduled work, WebSockets for
live admin and catalogue updates. Paystack for payments, Cloudinary for media,
Brevo for email, Arkesel for SMS. Deployed with Coolify on a self-hosted VPS.

## Accounts for testers

`python scripts/test_accounts.py on` makes a test shop with two GH₵ 1 products and free delivery, three shoppers,
a seller and two riders, with a password you choose. `off` switches them all off again.

## The API reference is generated, not written

FastAPI publishes the whole surface from the code itself, so there is no
hand-maintained endpoint list here to fall out of date:

| | |
|---|---|
| Swagger UI | `/docs` |
| OpenAPI JSON | `/openapi.json` |
| Health | `/api/health` |

That is ~310 operations across ~275 schemas. If you are building a client,
generate it rather than hand-writing calls:

```bash
npx openapi-typescript http://127.0.0.1:8000/openapi.json -o schema.d.ts
```

One thing the spec gets wrong, because the handler reads the raw request
instead of declaring a typed body: **`POST /api/auth/login` accepts either**
`{"email", "password"}` as JSON, or form-encoded `username`/`password` in the
OAuth2 style. The spec shows no body at all.

## Running it locally

Docker, and `make`. One command:

```bash
make up        # Postgres 18, Redis, object storage, mail catcher, API, worker, beat, nginx
make seed      # an admin account to sign in with
make verify    # prove it works, and that it reaches nothing hosted
```

The API is on **http://localhost:8080** (through nginx) and :8000 (direct, for
telling an application fault from a proxy one). `make` lists every command.

The stack is isolated by construction, not by discipline: the database, Redis,
object storage, the payment gateways and the mail relay are hardcoded to local
services, so a `DATABASE_URL` in your shell or in `.env` cannot repoint it. That
matters here — this repo's `.env` points at a hosted Neon database and a hosted
Upstash Redis.

Never assume which backend you reached. `GET /api/health` reports `branch`:
`main` is production, `staging` is staging, `unknown` is local.

**Read [docs/LOCAL_DEVELOPMENT.md](docs/LOCAL_DEVELOPMENT.md)** for the frontends,
the mobile app, email and phone verification, simulated payments, seeding,
resetting, and where local deliberately differs from production.

### Without Docker

A virtualenv still works if you want to run uvicorn directly:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
```

This reads `.env`, which in this repo points at hosted services — check
`DATABASE_URL` and `REDIS_URL` before you start, or you will be developing
against them. `make up` has none of that risk, which is why it is the default
above.

Everything else is optional and degrades gracefully when unset: `REDIS_URL`,
the `CLOUDINARY_*` keys, `BREVO_*`, `PAYSTACK_*`, `GOOGLE_CLIENT_IDS`, and the
`ASSISTANT_*` / `GEMINI_API_KEY` group. `GET /api/health/services` tells you
which of them are actually live.

### Two things that will bite you on a connection string

**TLS.** A managed provider requires it; a plain container cannot offer it. The
app decides which applies from the shape of the host — a single-label name
(`db`, `postgres`, any container name) is treated as internal, a
fully-qualified one (`*.neon.tech`, `*.rds.amazonaws.com`) as public. An
explicit `?sslmode=` in the URL always wins.

**Passwords containing `@ : / ? # &`** must be percent-encoded. Anything that
parses the URL — `pg_dump`, `psql`, the app's own pooling setup — will
otherwise read the host wrongly and fail somewhere confusing.

## Checks

```bash
pytest          # 237 pass; 47 more need Postgres (see tests/conftest.py)
ruff check .    # clean; config lives in pyproject.toml
```

Both should pass before anything is pushed. Two ruff rules are switched off on
purpose, and the reasons are written down in `pyproject.toml` rather than left
for someone to rediscover: `B008` conflicts with FastAPI's `Depends()` idiom,
and `UP042` would rewrite `(str, Enum)` as `StrEnum`, which is *not*
equivalent — they render differently in f-strings, and these enums reach API
responses and customer-facing copy.

## Layout

```text
app/
  routes/        FastAPI routers — endpoint definitions and dependencies
  controllers/   request-level logic; what a route actually does
  services/      domain logic, reusable across controllers
  models/        SQLAlchemy tables
  schemas/       Pydantic request/response shapes
  core/          auth, database, config, caching, pagination
  helpers/       small shared utilities, incl. the admin audit log
alembic/versions/  migrations
tests/
```

A route should stay thin: validate, delegate, return. If logic is worth
testing, it belongs in a service.

### Orders split into packages

The part most likely to catch you out. One `Order` is what the shopper pays
for. It is split into one `OrderPackage` per vendor, and the package — not the
order — is the unit of fulfilment, delivery and settlement. There is a unique
constraint on `(order_id, vendor_user_id)`.

An order's overall status is the **least advanced** of its packages, so a
problem on one vendor's package surfaces above another's "delivered" rather
than being hidden by it.

Two rules worth knowing before touching payouts:

- A vendor is never paid on their own say-so. Settlement fires on
  customer-confirmed delivery, on auto-release, or on an audited admin
  override with a mandatory reason. A database constraint blocks double
  settlement even under concurrent requests.
- Order totals are always recomputed server-side. A client-submitted amount is
  never trusted.

## Migrations

```bash
alembic upgrade head                        # apply
alembic revision --autogenerate -m "..."    # create, then read what it wrote
```

Always read a generated migration before committing it. Autogenerate is good
at columns and bad at intent — it will happily produce a drop-and-recreate for
something that wanted an `ALTER`.

**The image migrates before it serves.** `scripts/migrate.py` runs
`alembic upgrade head` behind a Postgres advisory lock, and the Dockerfile CMD
will not start uvicorn until it exits 0.

This used to be a Coolify pre-deploy hook instead, on the reasoning that with
more than one replica every container would race to migrate. The reasoning was
sound and the arrangement still failed twice, the same way both times: the hook
was not running, the image booted anyway, and the API 500'd on the first query
touching a missing column while `/api/health` stayed green. First
`stores.offerings`, then `stores.provider_service_areas` on 1 December 2026.

A default that silently serves a broken API when a hook is missing is the wrong
default however good its reasoning, so the race is now solved rather than
avoided. The advisory lock means exactly one container migrates and the rest
wait for it, which is safe at any replica count and needs nothing configured on
the platform. If the migration fails, the container exits instead of serving
code its schema cannot support.

A pre-deploy hook is still *better* where it works, because it fails the deploy
before any new container takes traffic. If you keep one, point it at
`python scripts/migrate.py` rather than bare alembic so both paths behave
identically; the image will then find the database at head and start straight
away.

## Deployment

Coolify builds the Dockerfile and runs the API, worker and beat. Configuration
is environment variables only; there is nothing to edit on the server.

The build strategy must stay on **Dockerfile**. It was briefly set to Railpack,
which ignores this repo's Dockerfile and builds its own image via mise. That
broke on 1 October 2026 when mise could no longer fetch a precompiled Python
3.13.16 — a failure with no connection to anything in this repository, and one
that only appeared once the build cache for that step expired.

Nothing in this repository can trigger a deploy: there is no CI workflow, no
deploy webhook and no Coolify token checked in. Shipping is a Deploy in the
Coolify dashboard, by hand.

Worth knowing:

- A push does **not** deploy on its own. On 1 December 2026 four backend
  commits sat pushed and unshipped for over half an hour; the way to tell is
  `/openapi.json`, which shows the schema the running image actually has.
- Changing an environment variable needs a **Redeploy**, not a Restart. A
  "Changes pending" badge means the running container is still on the old
  values.
- `DB_POOL_SIZE` and `DB_MAX_OVERFLOW` bound how many database connections the
  API can hold. Set them too low and requests queue behind the pool and time
  out under load, which looks like a slow database rather than a small pool.

## Payments

KutanaPay collects order payments. Paystack is still live for two things it was
never replaced for: customer wallet top-ups and every vendor payout. So
"switching payments to live" is two switches, not one, and the second is easy
to forget because nothing about an order checkout touches it.

| What | Gateway | Env |
|---|---|---|
| Order checkout | KutanaPay | `KUTANAPAY_API_KEY`, `KUTANAPAY_WEBHOOK_SECRET` |
| Wallet top-up | Paystack | `PAYSTACK_SECRET_KEY`, `PAYSTACK_WEBHOOK_SECRET` — refuses unless the key is `sk_live_` |
| Vendor payout | Paystack | `PAYSTACK_SECRET_KEY`, `PAYSTACK_PAYOUTS_ENABLED` |

### Going live

`GET /api/health/payments` reports what the running container is actually
configured with, so each step below can be confirmed before the next.
Anonymously it returns only the readiness booleans (`ready_to_collect`,
`ready_to_confirm`, `wallet_topups_allowed`); the configuration behind them
(which secrets are set, fingerprints, Paystack mode, `payouts_enabled`) is
returned when the request carries an admin bearer token with `settings.view`
(super admins have it). It returns no secret -- credentials appear as the first 8 hex of their SHA-256, so
"is this the live key or still the test one" is answerable by comparison:

```
printf %s "$KUTANAPAY_API_KEY" | shasum -a 256 | cut -c1-8
```

1. **Get the live credentials *and* the production API host.** Both, together.
   `api.kutanapay.com` is the **sandbox** API: a key issued in the live portal
   is rejected there with `401 {"detail":"Invalid API key"}`, while a sandbox
   key succeeds and returns `checkout_url` values on `dev.kutanapay.com`.

   A sandbox checkout looks completely healthy and never pays. It reaches the
   hosted page, accepts a phone number, and then sits at "Waiting" until it
   expires -- no prompt, no error, nothing in any log. If payments are not
   arriving, check the host before anything else.

   Secret keys carry no `test`/`live` marker (both are `mk_…`), so the key
   itself tells you nothing. The publishable key does (`pk_live_…`), and the
   `checkout_url` host is the other giveaway.

   KutanaPay publish no developer docs -- no `docs.`, `developer.` or
   `developers.` host resolves -- so the production base URL has to come from
   them directly.
2. **Register the webhook** in the KutanaPay dashboard, on the live account:

   ```
   https://appbe.odos.market/api/payments/kutanapay/webhook
   ```

   Test and live are separate registrations. A live key with the webhook only
   registered on sandbox is the worst of the failure modes: checkouts succeed,
   customers are charged, and no order is ever activated.
3. **Set `KUTANAPAY_WEBHOOK_SECRET` to the live signing secret.** It is a
   different secret per mode. Note that `kutanapay_is_configured` does not
   require it -- checkouts are created without it and only the callback fails,
   so a wrong value here looks like working checkout and silently broken
   fulfilment. `/api/health/payments` reports it as `ready_to_confirm`.
4. **Decide about Paystack.** Leaving it on test keys is a supported choice,
   but it has one hard consequence: **wallet top-ups refuse with a 503 while
   Paystack is not live.** They have to. A top-up credits `available_balance`
   directly, that balance buys real goods through `create_wallet_checkout`, and
   Paystack publishes its test card numbers — so a test-mode top-up is free
   spendable money and a vendor owed a real settlement against none. The gate
   fails closed: a key that is not positively `sk_live_` is treated as not
   live. `WALLET_TOPUPS_ALLOW_TEST_GATEWAY=true` overrides it, and is only ever
   correct on staging.

   Vendor payouts are not gated — they are admin-initiated, not customer-facing
   — but on a test key they do not move real funds. `paystack.mode` and
   `wallet_topups_allowed` on the health endpoint report both.
5. **Redeploy, don't restart.** An env change needs a Redeploy to reach the
   container; see Deployment above.
6. **Confirm, then test with a real payment** -- small, on a real card or
   wallet, end to end, and check the order activates. The reconciliation loop
   only steps in after `GRACE_WINDOW_MINUTES`, so an order that activates
   immediately proves the webhook, which is the part that silently breaks.

The app needs no new build for any of this. It opens whatever
`authorization_url` the backend hands it, so the gateway and its mode are
entirely a backend concern. `EXPO_PUBLIC_COLLECTIONS_PROVIDER` only chooses
*which* gateway, and exists so a live collection problem can be rolled back to
Paystack without shipping through review.

### KutanaPay caps a customer at 5 pending checkouts

> `Customer <email> has reached the limit of 5 pending checkouts.`

Every checkout attempt creates a fresh order and a fresh checkout, so a
customer who backs out and retries reaches that limit quickly. The sixth
attempt is refused, and what they see is "the payment provider rejected this
checkout" -- which reads as a card problem and points nowhere near the cause.

`_release_stale_checkouts` cancels a customer's recent pending checkouts
before opening another. It is best effort and never blocks the new checkout: a
customer who cannot pay because we failed to tidy up is worse off than one
carrying a stray record. A transaction is marked cancelled locally **only**
when the gateway confirms it, because a checkout the customer has just paid
cannot be cancelled, and recording it as cancelled would hide a real payment
from the reconciliation loop, which only re-checks pending rows.

### If a payment is taken and the order stays pending

That is a webhook that did not arrive or did not verify. Nothing is lost -- a
background loop re-verifies pending transactions against their own gateway
every 5 minutes, from 10 minutes old until 24 hours old, and the app re-verifies
whenever the customer returns to it. Check, in order: the webhook registration
on the **live** account, `ready_to_confirm` on the health endpoint, and the logs
for `Failed reconciling stuck … order payment`.

Each transaction is verified against the provider stored on its own row. This
is load-bearing: references are provider-specific, and asking the wrong gateway
returns "not found", which reads as a failure. Rows from the retired iPay
integration are still in the table and are deliberately left untouched for
exactly that reason.

## Troubleshooting

| What you see | Where to look |
|---|---|
| `QueuePool limit ... reached` | `DB_POOL_SIZE` / `DB_MAX_OVERFLOW`; redeploy, don't restart |
| 500s right after a deploy | migrations not applied — `alembic upgrade head` |
| Browser calls blocked | `CORS_ORIGINS` must list the exact origin, scheme included |
| Rate limiting or caching silently off | `REDIS_URL` unset — confirm at `/api/health/services` |
| Empty recommendations | behaviour tables need data; the user must have viewed products |
| Paid but order still pending | webhook not registered on the **live** KutanaPay account — `/api/health/payments` |
| Checkout 503s, "temporarily unavailable" | `KUTANAPAY_API_KEY` unset — `ready_to_collect` on the same endpoint |
| Test money taken in production | key still on sandbox; compare `api_key_fingerprint` against the live key |
| Checkout opens but no MoMo prompt, expires at "Waiting" | `KUTANAPAY_BASE_URL` is the sandbox API — see Payments |
| `401 {"detail":"Invalid API key"}` from the gateway | live key against the sandbox host, or the reverse |
| Checkout rejected after a customer retried a few times | KutanaPay caps a customer at 5 pending checkouts — see Payments |
| Wallet top-up 503s | by design while `PAYSTACK_SECRET_KEY` is not `sk_live_` — see Payments |

## Licence

Proprietary — ODOS-DEVS.
