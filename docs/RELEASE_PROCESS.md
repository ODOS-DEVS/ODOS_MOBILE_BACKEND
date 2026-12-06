# Release process

ODOS uses [Semantic Versioning](https://semver.org): `vMAJOR.MINOR.PATCH`.

| Change | Bump | Example |
|---|---|---|
| Breaking API change, or anything the mobile app must be updated for | MAJOR | `v2.0.0` |
| New feature, backwards compatible | MINOR | `v1.1.0` |
| Bug fix only | PATCH | `v1.0.1` |

"Breaking" means breaking for a **client**, not for us. The mobile app in the
wild cannot be updated on demand — removing a response field or tightening a
validation rule is a major change even if the code diff is one line.

## Releasing

1. **Cut the branch** from `develop`:
   ```
   git switch develop && git pull
   git switch -c release/v1.1.0
   ```

2. **Fix only release blockers on it.** No new features. Anything else goes
   to `develop` and waits for the next one.

3. **Merge into `staging`** and test the system as a whole — not just the
   new feature. The common failure is two changes that each work alone.

4. **Merge into `main`** and deploy from the Coolify dashboard.

5. **Verify the deploy before tagging.** A tag is a claim that this version
   ran:
   ```
   curl -s -o /dev/null -w "%{http_code}\n" https://appbe.odos.market/api/health
   curl -s -o /dev/null -w "%{http_code}\n" https://appbe.odos.market/api/catalog/stores
   ```
   The second matters more — it touches the database, and it is what caught
   both previous schema outages.

6. **Tag only then**, annotated so the message travels with it:
   ```
   git tag -a v1.1.0 -m "Service bookings, address map picker"
   git push origin v1.1.0
   ```

7. **Merge `main` back into `develop`**, or release commits are stranded and
   the next release silently reverts them.

8. **Write the GitHub release** against the tag.

## Release notes

Cover what changed for someone who has to operate or use it:

- New features
- Fixes
- **Database migrations** — and whether they are reversible
- **Breaking changes** — what breaks, for whom, and what they must do
- **New environment variables** — these are the usual cause of a failed deploy
- Security fixes

Skip anything with nothing to say. An empty heading is noise.

## What not to do

**Do not tag code that has not been deployed and verified.** A tag that was
never live is worse than no tag — it is a lie you will trust later during an
incident.

**Do not release while a hotfix is mid-flight.** Land the hotfix on `main`,
merge it back into `develop`, then cut the release — otherwise the release
overwrites the fix.

## Existing tags

`pre-author-rewrite-backup` exists in three repos. It is a **backup marker,
not a release** — ignore it when looking for version history. There are no
version tags yet; `v1.0.0` should be the first, cut from whatever is on
`main` once you are ready to call it released.
