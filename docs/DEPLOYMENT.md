# Deployment

## What is actually running today

Everything is on one Contabo VPS at `169.58.197.157`, managed by Coolify.

| Service | Domain | Repo | Branch |
|---|---|---|---|
| API | `appbe.odos.market` | `ODOS_MOBILE_BACKEND` | `main` |
| Shopper site | `odos.market`, `www.odos.market` | `web_odos` | `main` |
| Admin | `admin.odos.market` | `ODOS_ADMIN` | `main` |
| Staging API | `appbe-staging.odos.market` | `ODOS_MOBILE_BACKEND` | `staging` |
| Staging site | `staging.odos.market` | `web_odos` | `staging` |
| Staging admin | `admin-staging.odos.market` | `ODOS_ADMIN` | `staging` |

**Coolify auto-deploys.** A merge into a watched branch starts a build and
a rolling container swap without anyone pressing anything — `main` for the
production apps, `staging` for the staging ones. There is still no CI
deployment job and no Coolify token in this repository; the trigger is
Coolify's own webhook on the GitHub App.

Practical consequence: merging a pull request into `main` is a production
deploy. Treat the merge button as the deploy button.

**There is a staging environment**, built 2026-12-06. See "Staging" below for
what it is and what is deliberately switched off in it.

## How the API deploys

Coolify clones the branch, builds the Dockerfile, and runs the image.

The image **migrates before it serves**: the CMD runs `scripts/migrate.py`,
which takes a Postgres advisory lock, applies `alembic upgrade head`, and
only then starts uvicorn. If the migration fails the container exits and
Coolify keeps the previous one running.

This replaced a pre-deploy hook, for a reason worth remembering: the hook ran
`alembic upgrade head` **inside the previous container**, which can only ever
apply migrations the previous image knows about. A brand-new migration could
never reach the database that way. It caused two outages, both the same
shape — `/api/health` green while every query touching the changed table
returned 500.

Build strategy must stay **Dockerfile**. Railpack ignores this repo's
Dockerfile and builds its own image, which would drop the migrate step.

## Rolling back

Coolify keeps previous deployments. Redeploy the last good one from the
dashboard.

**A code rollback does not roll back the database.** If the bad release
included a migration, the older image may not understand the newer schema.
Every migration in this repo is reversible and tested down-and-up in CI, but
reversing one that dropped a column loses the data in it. Decide
deliberately; do not reflexively downgrade.

Health check: `GET /api/health`. It only proves the process is up — it does
not touch the database. After any deploy involving a migration, also check an
endpoint that reads real tables:

```
curl -s -o /dev/null -w "%{http_code}\n" https://appbe.odos.market/api/catalog/stores
```

That is the exact check that would have caught both previous outages.

## Environment variables

Set in the Coolify dashboard, per application. Nothing is read from a
committed file. See `ENVIRONMENT_VARIABLES.md` for the list and what each is
for.

`NEXT_PUBLIC_*` in `web_odos` and `VITE_*` in `ODOS_ADMIN` are compiled into
the JavaScript bundle **at build time**. Changing one needs a **Redeploy**,
not a Restart — a Restart reuses the existing build and the new value will
not be there. They must also have **Buildtime** ticked on the variable in
Coolify, or the value never reaches the build at all.

The API is Python and reads its environment at startup, so a **Restart** is
enough there.

### Edit variables one row at a time

**Do not edit in Coolify's Developer View.** Pasting a block of variables
works, but *editing a value inside that textarea silently does not save* —
the UI accepts it, shows no error, and keeps the old value. Use the
single-variable row editor instead.

This is not theoretical. On 2026-12-06 the staging API was created by pasting
production's variables into Developer View and editing the ones that had to
differ. Four of them kept production's values:

| Variable | Consequence |
|---|---|
| `DATABASE_URL` | Staging ran against the **production database** and served live vendor data |
| `KUTANAPAY_API_KEY` + `KUTANAPAY_LIVE` | Staging could take **real payments** on the live key |
| `PAYSTACK_PAYOUTS_ENABLED` | Staging could trigger **real transfers** |
| `CORS_ORIGINS` | Staging allowed production's origins and rejected its own |

Nothing was damaged, which was partly luck: the `staging` branch carried no
migration `main` lacked, so the boot-time migration applied nothing to the
production database, and no order was placed before it was caught.

### Verify by effect, never by the form

After changing anything that matters, read it back from the running service.
Every one of the faults above was invisible in the dashboard and obvious from
outside:

| Question | How to answer it |
|---|---|
| Which database is this? | `GET /api/catalog/stores` — staging returns the demo rows seeded by migration `9bc09934b1e8` (`zara-store`), production returns real vendors (`dimar-beauty-hub`). Identical responses mean one database. |
| Can it take money? | `GET /api/health/payments` — check `ready_to_collect`, `wallet_topups_allowed`; with a super-admin (`settings.view`) bearer token it also returns `payouts_enabled` and `api_key_fingerprint` — compare fingerprints between environments. Matching fingerprints mean the same key. |
| Is Redis shared? | `GET /api/health` — `rate_limit` and `cache` read `active` only when `REDIS_URL` is set. |
| Which origins are allowed? | `curl -s -D- -o /dev/null -H "Origin: https://example.com" <api>/api/health` and look for `access-control-allow-origin`. |

`/api/health/payments` exists precisely for this; `.env.example` has said so
all along.

## Staging

Built 2026-12-06. Two applications and a database, in the `staging`
environment of the `Odos Backend` project in Coolify.

| | Production | Staging |
|---|---|---|
| Website | `odos.market` | `staging.odos.market` |
| API | `appbe.odos.market` | `appbe-staging.odos.market` |
| Admin | `admin.odos.market` | `admin-staging.odos.market` |
| Branch | `main` | `staging` |
| Database | `postgresql-odos-db` | `postgresql-odos-staging` |
| Data | real vendors | an anonymised copy of production, taken 2026-12-07 |

Both staging domains resolve through the existing `*.odos.market` wildcard A
record — no per-subdomain DNS entry was needed or created.

### Staging's data is a scrubbed copy of production

Taken 2026-12-07 so testing starts from the real catalogue rather than eight
demo rows. Every store, product, price, order, booking, review and wallet
balance is the real one. Every **identity** is not: names, emails, phone
numbers, Ghana Card numbers, dates of birth, street addresses, saved card
details and push tokens were all replaced after the restore.

Accounts are `user<n>@staging.odos.market` and share one password held by the
team. Find a vendor's login with:

```sql
SELECT u.email, s.title FROM users u JOIN stores s ON s.vendor_user_id = u.id;
```

Two consequences worth knowing.

**Staging and production now return identical data**, so comparing responses
no longer distinguishes them. Use `/api/health` and read `branch` instead —
`main` is production, `staging` is staging. That field exists for this.

**Staging now holds real commercial data** — real prices, real sales history,
real revenue — even though no individual is identifiable. It is excluded from
search engines but has no password on it. Treat the address as confidential
until one is added.

Refreshing the copy, in this order:

1. On the staging API, blank `BREVO_API_KEY` and `ARKESEL_API_KEY` and set
   `SCHEDULER_ENABLED=false`. **Before** any data moves. Those nine scheduled
   jobs act on whatever contact details they find.
2. `pg_dump` production, restore into the staging database.
3. Run `scripts/anonymise_staging.sql` against staging — not production; it
   refuses to run without an explicit marker.
4. Restore the email key if you need to test sign-up. Safe once every address
   in the database is fake.

Do not start the API between steps 2 and 3, and never run a bulk or marketing
send from staging: those addresses cannot receive mail, every one would hard
bounce, and Brevo counts bounces against the sending reputation production
depends on.

### What is deliberately off

| | Why |
|---|---|
| `REDIS_URL` empty | Sharing production's Redis would overwrite live cached data and spend real users' rate-limit budget. Caching and rate limiting are therefore **disabled** on staging, so it does not exercise either. |
| `KUTANAPAY_API_KEY` empty, `KUTANAPAY_LIVE=false` | No order payment can be taken. |
| `PAYMENTS_SIMULATED=true` | Because no payment *can* be taken, checkout instead opens a page asking whether it succeeded, and feeds that answer through the same reconciliation the live webhook uses — amount check, order lock, ledger entries and timeline event included. Only the gateway is absent. The flag is ignored unless KutanaPay is non-live with no key, so production cannot turn it on. |
| `PAYSTACK_SECRET_KEY` empty, `PAYSTACK_PAYOUTS_ENABLED=false` | Paystack reports `mode: unconfigured`. No transfer can leave an account. |
| `S3_*` empty | Set, staging would write test images into the bucket serving real product photos. Blank, uploads fall back to Cloudinary — **which staging shares with production**. Test images will appear there. Known trade, not a clean separation. |
| Search engine indexing off | On both staging domains. |
| `ASSISTANT_ENABLED=false` | Does not spend AI quota. |

`SECRET_KEY` is different from production's, so a token minted on staging is
rejected by the live API and vice versa.

### Known broken on staging

- **Google sign-in.** The OAuth client only accepts origins registered in the
  Google Cloud console and `staging.odos.market` is not one. Add it there if
  the flow needs testing.
- **Mapbox.** `NEXT_PUBLIC_MAPBOX_TOKEN` is unset in both environments, so the
  address map picker does not render anywhere yet.

### Using it

Merge `develop` into `staging`. Coolify deploys both staging apps
automatically. Test, then cut the release branch.

Keep `staging` level with `main` after every release, the same way `develop`
is kept level — otherwise staging drifts behind production and tests the past.

### Still missing

- **A second Redis**, which would let staging exercise caching and rate
  limiting instead of running without them.
- **A separate Cloudinary folder or account**, so test uploads stop landing
  alongside production media.
- **A domain-level password on the staging site.** It is excluded from search
  engines but reachable by anyone who knows the address.

