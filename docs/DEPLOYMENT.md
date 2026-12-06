# Deployment

## What is actually running today

Everything is on one Contabo VPS at `169.58.197.157`, managed by Coolify.

| Service | Domain | Repo | Branch |
|---|---|---|---|
| API | `appbe.odos.market` | `ODOS_MOBILE_BACKEND` | `main` |
| Shopper site | `odos.market`, `www.odos.market` | `web_odos` | `main` |

A push to `main` does **not** deploy on its own. Deploys are triggered by
hand in the Coolify dashboard. There is no CI deployment job, no webhook in
this repository, and no Coolify token stored here.

**There is no staging environment.** `staging` exists as a branch so work can
be integrated and reviewed before release, but nothing deploys from it yet.
See "Setting up staging" below for what that would take.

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

## Setting up staging

Not done, and it cannot be done by creating a branch. It needs:

1. **A second Coolify application** per service, pointed at the `staging`
   branch.
2. **A separate database.** Production is a Coolify-hosted Postgres; staging
   needs its own. Never point staging at the production database — a test
   order or a test refund would be a real one.
3. **A subdomain and DNS**, e.g. `staging.odos.market` and
   `staging-api.odos.market`, both A records to the VPS, with certificates.
4. **Its own environment variables**, specifically:
   - Paystack and KutanaPay **test** keys, so no real money moves
   - A Brevo setup that cannot email real customers — a dedicated sender, or
     disabled sending
   - Separate Cloudinary folder or account
   - Separate `SECRET_KEY`, so a staging token is useless in production
5. **Resource headroom** on the VPS for a second API, worker, and web app.

Until all five exist, `staging` is a review branch only. Do not describe it
as an environment in documentation or to collaborators.
