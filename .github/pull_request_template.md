## What this changes

<!-- One or two sentences. What is different after this merges? -->

## Why

<!-- The problem, not the solution. If it fixes an issue, link it: Fixes #123 -->

## How it was tested

<!-- What you actually ran, and what it showed. "Tested locally" is not an
     answer. If you could not test something, say which part and why. -->

- [ ] Automated checks pass locally
- [ ] Tested by hand in a browser / on a device
- [ ] Tested at mobile width where there is UI

## Risk

- [ ] **Database migration** — reversible? tested down and up?
- [ ] **API change** — does the mobile app read this endpoint?
- [ ] **Breaking change** — what breaks, and for whom?
- [ ] **Security** — auth, permissions, secrets, payment data
- [ ] **Deployment** — new environment variable, or a specific deploy order?

<!-- Tick only what applies. An honest "yes, this is a breaking API change"
     is far cheaper here than in production. -->

## Screenshots

<!-- For UI changes. Before and after, at desktop and mobile width. -->

## Checklist

- [ ] Branch is named `feature/…`, `bugfix/…`, `hotfix/…`, `release/…` or `chore/…`
- [ ] Commits follow Conventional Commits (`feat:`, `fix:`, `docs:`, …)
- [ ] No secrets, keys or real credentials in the diff
- [ ] Targets the right branch (`develop` normally; `main` only for releases and hotfixes)
