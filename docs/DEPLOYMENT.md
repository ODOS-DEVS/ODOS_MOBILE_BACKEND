# Deployment

## What is actually running today

Everything is on one Contabo VPS at `169.58.197.157`, managed by Coolify.

| Service | Domain | Repo | Branch |
|---|---|---|---|
| API | `appbe.odos.market` | `ODOS_MOBILE_BACKEND` | `main` |
| Shopper site | `odos.market`, `www.odos.market` | `web_odos` | `main` |
| Admin | `g56wepl.odos.market` | `ODOS_ADMIN` | `main` |
| Staging API | `appbe-staging.odos.market` | `ODOS_MOBILE_BACKEND` | `staging` |
| Staging site | `staging.odos.market` | `web_odos` | `staging` |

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

`NEXT_PUBLIC_*` variables in `web_odos` are compiled into the JavaScript
bundle **at build time**. Changing one needs a **Redeploy**, not a Restart —
a Restart reuses the existing build and the new value will not be there.

## Staging

Built 2026-12-06. Two applications and a database, in the `staging`
environment of the `Odos Backend` project in Coolify.

| | Production | Staging |
|---|---|---|
| Website | `odos.market` | `staging.odos.market` |
| API | `appbe.odos.market` | `appbe-staging.odos.market` |
| Branch | `main` | `staging` |
| Database | `postgresql-odos-db` | `postgresql-odos-staging` |
| Data | real vendors | the demo rows migration `9bc09934b1e8` seeds |

Both staging domains resolve through the existing `*.odos.market` wildcard A
record — no per-subdomain DNS entry was needed or created.

### What is deliberately off

| | Why |
|---|---|
| `REDIS_URL` empty | Sharing production's Redis would overwrite live cached data and spend real users' rate-limit budget. Caching and rate limiting are therefore **disabled** on staging, so it does not exercise either. |
| `KUTANAPAY_API_KEY` empty, `KUTANAPAY_LIVE=false` | No order payment can be taken. |
| `PAYSTACK_PAYOUTS_ENABLED=false` | No transfer can leave an account. |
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
- **A staging admin app.** Admin runs in production only.

