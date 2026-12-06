# Contributing to ODOS

## Before you start

ODOS is four repositories that deploy independently. The branching and
release rules are the same across all of them, and live in one place so they
cannot drift:

- [Git workflow](https://github.com/ODOS-DEVS/ODOS_MOBILE_BACKEND/blob/main/docs/GIT_WORKFLOW.md)
- [Deployment](https://github.com/ODOS-DEVS/ODOS_MOBILE_BACKEND/blob/main/docs/DEPLOYMENT.md)
- [Release process](https://github.com/ODOS-DEVS/ODOS_MOBILE_BACKEND/blob/main/docs/RELEASE_PROCESS.md)

## The short version

```
git switch develop && git pull
git switch -c feature/what-it-does
# build it
# ruff check app
# pytest -q
git push -u origin feature/what-it-does
# open a PR into develop
```

**`main` is production.** Never commit to it directly.

## Branch names

`feature/` · `bugfix/` · `hotfix/` · `release/` · `chore/`

Name the change, not the ticket: `feature/service-bookings`, not
`feature/odos-412`.

## Commit messages

[Conventional Commits](https://www.conventionalcommits.org):

```
feat: add service booking calendar
fix: stop the reset token working twice
docs: document the release process
refactor: split the vendor dashboard view
test: cover expired-card display
chore: update dependencies
perf: cache the homepage product query
security: require a live code to verify an email
```

Write the subject so it completes "this commit will…". Then use the body for
the part that matters: **why**, and anything surprising. A reviewer can read
the diff; they cannot read your reasoning.

Avoid `update`, `fixes`, `changes`, `wip`.

## Checks

Run these before pushing. CI runs the same ones:

```
ruff check app
pytest -q
```

## Pull requests

Fill in the template honestly — especially migrations, API changes and
breaking changes. The mobile app is a deployed client that cannot be updated
on demand, so an API change is a compatibility question every time.

If you could not test something, say so in the PR. An untested area that is
flagged is a known risk; an untested area that is not is a surprise.

## Reviews

Small PRs get reviewed; 2,000-line PRs get skimmed. Split when you can.

With one maintainer, self-merging after green CI is fine. Do not let that
become a habit of skipping the PR — the description and the diff are the
record of why something changed.

## Security

Do not open a public issue. Use a
[private security advisory](https://github.com/ODOS-DEVS/ODOS_MOBILE_BACKEND/security/advisories/new).
