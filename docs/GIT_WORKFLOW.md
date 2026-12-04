# Git workflow

This is the canonical copy for all four ODOS repositories. They are separate
repos with the same workflow; keeping one copy means it cannot drift between
them.

| Repository | Contains |
|---|---|
| `ODOS_MOBILE_BACKEND` | FastAPI API, database migrations, Celery jobs |
| `web_odos` | Shopper website and vendor dashboard (Next.js) |
| `ODOS_ADMIN` | Admin dashboard (Vite + React) |
| `ODOS_MOBILE_CLIENT` | Mobile app (Expo) |

## Permanent branches

| Branch | What it is | Deploys to |
|---|---|---|
| `main` | Production. What real users are running. | Live, via Coolify |
| `staging` | Integration testing before release. | Nothing yet — see DEPLOYMENT.md |
| `develop` | Where day-to-day work lands. | Nothing |

**`main` is production.** Not a branch called `production` — Coolify builds
from `main`, and a `production` branch that deployed nothing would be a lie
about which code is live. If the deploy is ever repointed, rename then, and
change this table in the same commit.

Never commit directly to `main`.

## Temporary branches

| Prefix | From | Into | For |
|---|---|---|---|
| `feature/` | `develop` | `develop` | New functionality |
| `bugfix/` | `develop` | `develop` | A fix that can wait for the next release |
| `hotfix/` | `main` | `main`, then back to `staging` and `develop` | Production is broken now |
| `release/` | `develop` | `main`, then back to `develop` | Preparing a version |
| `chore/` | `develop` | `develop` | Dependencies, CI, tooling, cleanup |

Name the thing, not the ticket: `feature/service-bookings`, not
`feature/odos-412`. Someone reading `git branch -r` in six months should be
able to tell what each one was.

Delete temporary branches once merged. Branches that sit for months become
traps — `web_odos` had five stale ones, each 37–75 commits behind `main`,
and branching from any of them would have silently dropped weeks of work.

## The normal path

```
feature/* ──▶ develop ──▶ staging ──▶ release/* ──▶ main
```

1. `git switch develop && git pull`
2. `git switch -c feature/thing`
3. Build it. Run the checks locally — CI runs the same ones, and finding out
   here is faster than finding out in a pull request.
4. Push, open a PR into `develop`.
5. Merge when CI is green.
6. When a batch is ready: merge `develop` into `staging`, test the whole
   system together.
7. Cut `release/vX.Y.Z` from `develop`, finish it, merge into `main`, tag.
8. Merge `main` back into `develop` so the release commits are not stranded.

## Hotfixes

```
main ──▶ hotfix/* ──▶ main ──▶ (also into staging and develop)
```

A hotfix branches from `main`, not `develop` — `develop` contains unreleased
work you do not want to ship while fixing a live incident.

**Merge it back into `staging` and `develop` immediately.** A hotfix that
only lands on `main` gets overwritten by the next release, and the bug
returns. This is the single most common way a fixed bug comes back.

## Merge strategy

Squash feature and bugfix branches into `develop` — one commit per change
keeps history readable.

Merge release and hotfix branches with a real merge commit, so the branch
point stays visible and the release can be reasoned about later.

Never force-push a permanent branch.
