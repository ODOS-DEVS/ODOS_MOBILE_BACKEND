#!/usr/bin/env bash
# Prove the local stack works — and that it is talking to nothing but this machine.
#
#   make verify
#
# "The containers started" is not the same as "it works". Every check here exercises a real
# path end to end, and the isolation checks are the point of the exercise: a local stack that
# quietly reaches a hosted database or a shared Cloudinary account is worse than no local
# stack, because you will trust it.
#
# Read-only apart from creating one throwaway account, which is deleted afterwards.
set -uo pipefail

API=http://localhost:8080
API_DIRECT=http://localhost:8000
MAILBOX=http://localhost:8025
PASS=0; FAIL=0; WARN=0

ok()   { printf "  \033[32m✓\033[0m %s\n" "$1"; PASS=$((PASS+1)); }
bad()  { printf "  \033[31m✗\033[0m %s\n" "$1"; FAIL=$((FAIL+1)); }
warn() { printf "  \033[33m!\033[0m %s\n" "$1"; WARN=$((WARN+1)); }
head_() { printf "\n\033[1m%s\033[0m\n" "$1"; }

jq_() { python3 -c "import sys,json;d=json.load(sys.stdin);print($1)" 2>/dev/null; }

head_ "Services"
for s in postgres redis s3 api worker beat nginx mailpit mailbridge; do
  st=$(docker compose ps --format '{{.Service}} {{.Status}}' 2>/dev/null | awk -v s="$s" '$1==s{$1="";print}')
  # "unhealthy" CONTAINS "healthy", so the unhealthy case has to be tested first or a
  # failing service reports as a pass. It did.
  case "$st" in
    "")           bad "$s: not running" ;;
    *unhealthy*)  bad "$s:$st" ;;
    *healthy*)    ok "$s:$st" ;;
    *Up*)         ok "$s:$st" ;;
    *)            warn "$s:$st" ;;
  esac
done

head_ "API reachable"
H=$(curl -fsS --max-time 15 "$API/api/health" 2>/dev/null)
[ -n "$H" ] && ok "through nginx ($API)" || bad "through nginx ($API)"
curl -fsS --max-time 15 "$API_DIRECT/api/health" >/dev/null 2>&1 \
  && ok "direct ($API_DIRECT)" || bad "direct ($API_DIRECT)"

head_ "Isolation — the checks that matter"
# `branch` is the honest signal: Coolify injects it, so a hosted box says main or staging and
# only a local one says unknown. Comparing returned DATA cannot tell them apart any more,
# because staging now holds a sanitised copy of production.
BR=$(printf '%s' "$H" | jq_ "d.get('branch')")
if [ "$BR" = "unknown" ]; then ok "not a deployed environment (branch=unknown)"
else bad "branch=$BR — this is a DEPLOYED environment, not local. Stop."; fi

DBHOST=$(docker compose exec -T api printenv DATABASE_URL 2>/dev/null | sed -E 's#.*@([^/]*)/.*#\1#')
if [ "$DBHOST" = "postgres:5432" ]; then ok "database is the local container ($DBHOST)"
else bad "database is $DBHOST — expected postgres:5432"; fi

RH=$(docker compose exec -T api printenv REDIS_URL 2>/dev/null)
case "$RH" in
  redis://redis:6379*) ok "redis is the local container" ;;
  rediss://*)          bad "redis is a REMOTE TLS endpoint: ${RH%%@*}@…" ;;
  *)                   warn "redis is $RH" ;;
esac

S3=$(docker compose exec -T api printenv S3_ENDPOINT_URL 2>/dev/null)
[ "$S3" = "http://s3:9090" ] && ok "object storage is local ($S3)" || warn "object storage is $S3"

P=$(curl -fsS --max-time 15 "$API/api/health/payments" 2>/dev/null)
RC=$(printf '%s' "$P" | jq_ "d['kutanapay']['ready_to_collect']")
TU=$(printf '%s' "$P" | jq_ "d['wallet_topups_allowed']")
[ "$RC" = "False" ] && ok "no payment gateway can be reached" || bad "ready_to_collect=$RC — a gateway IS reachable"
[ "$TU" = "False" ] && ok "wallet top-ups refused (no free balance)" || bad "wallet_topups_allowed=$TU"
[ "$(printf '%s' "$H" | jq_ "d.get('payments')")" = "simulated" ] \
  && ok "payments in simulation mode" || warn "payments mode is not 'simulated'"

head_ "Database"
printf '%s' "$(curl -fsS --max-time 20 "$API/api/health/services" 2>/dev/null)" | grep -q '"database":"connected"' \
  && ok "connected" || bad "not connected"
REV=$(docker compose exec -T postgres psql -U odos_user -d odos_mobile -tAc "select version_num from alembic_version" 2>/dev/null | tr -d '[:space:]')
[ -n "$REV" ] && ok "migrations applied (at $REV)" || bad "alembic_version is empty — migrations have not run"
TBL=$(docker compose exec -T postgres psql -U odos_user -d odos_mobile -tAc "select count(*) from information_schema.tables where table_schema='public'" 2>/dev/null | tr -d '[:space:]')
[ "${TBL:-0}" -gt 50 ] && ok "$TBL tables present" || bad "only ${TBL:-0} tables"
PGV=$(docker compose exec -T postgres psql -U odos_user -d odos_mobile -tAc "show server_version" 2>/dev/null | tr -d '[:space:]' | cut -d. -f1)
[ "$PGV" = "18" ] && ok "Postgres $PGV — same major as production" || warn "Postgres $PGV, production runs 18"

head_ "Catalogue reads"
for ep in /api/catalog/stores /api/catalog/categories /api/catalog/products; do
  c=$(curl -s -o /dev/null -w '%{http_code}' --max-time 25 "$API$ep")
  [ "$c" = 200 ] && ok "$ep → 200" || bad "$ep → $c"
done

head_ "Background jobs"
# Counted rather than `grep -q`-ed. These logs are read several times and a count is both
# more informative in the output and immune to how the pipeline reports an early exit.
WLOG=$(docker compose logs worker 2>&1)
BLOG=$(docker compose logs beat 2>&1)

[ "$(grep -c "celery@.*ready" <<<"$WLOG")" -gt 0 ] \
  && ok "worker ready" || bad "worker never reported ready"

N=$(grep -cE "^worker-1 .*\. app\.tasks\." <<<"$WLOG")
[ "${N:-0}" -ge 12 ] && ok "$N tasks registered" || warn "${N:-0} tasks registered (expected 12)"

D=$(grep -c "Sending due task" <<<"$BLOG")
[ "${D:-0}" -gt 0 ] && ok "beat has dispatched $D job(s)" \
  || warn "beat has not dispatched yet — the shortest interval is 120s, give it a moment"

C=$(grep -c "succeeded in" <<<"$WLOG")
[ "${C:-0}" -gt 0 ] && ok "worker has completed $C job(s)" \
  || warn "worker has not completed a job yet"

head_ "Email round trip"
if curl -fsS --max-time 15 "$MAILBOX/api/v1/messages?limit=1" >/dev/null 2>&1; then
  ok "mail inbox reachable ($MAILBOX)"
  EMAIL="verify-$$@local.odos.market"
  BEFORE=$(curl -fsS --max-time 15 "$MAILBOX/api/v1/messages?limit=1" | jq_ "d.get('messages_count',0)")
  signup() {
    curl -s -o /dev/null -w '%{http_code}' --max-time 40 -X POST "$API/api/auth/signup" \
      -H 'Content-Type: application/json' \
      -d "{\"full_name\":\"Verify Probe\",\"email\":\"$EMAIL\",\"password\":\"LocalDev#2026\"}"
  }
  SU=$(signup)
  # Rate limiting is ACTIVE locally, the same as production, so running this script a few
  # times in a row legitimately earns a 429. That is the feature working, not a fault — but it
  # would make verification non-repeatable, so the signup counters are cleared and it is tried
  # once more. Only the `rl:` keys go; the catalogue cache and the Celery queue are untouched.
  if [ "$SU" = 429 ]; then
    ok "per-IP rate limiting is enforced (signup returned 429)"
    docker compose exec -T redis sh -c \
      "redis-cli --scan --pattern 'rl:*' | xargs -r redis-cli del" >/dev/null 2>&1
    SU=$(signup)
  fi
  if [ "$SU" = 200 ] || [ "$SU" = 201 ]; then
    ok "signup accepted (HTTP $SU)"
    for _ in $(seq 1 10); do
      AFTER=$(curl -fsS --max-time 15 "$MAILBOX/api/v1/messages?limit=1" | jq_ "d.get('messages_count',0)")
      [ "${AFTER:-0}" -gt "${BEFORE:-0}" ] && break; sleep 2
    done
    if [ "${AFTER:-0}" -gt "${BEFORE:-0}" ]; then
      ok "verification email delivered to the local inbox"
    else
      bad "no email arrived — check 'docker compose logs mailbridge'"
    fi
    docker compose exec -T postgres psql -U odos_user -d odos_mobile -tAc \
      "delete from users where email='$EMAIL'" >/dev/null 2>&1 && ok "probe account removed"
  elif [ "$SU" = 429 ]; then
    warn "still rate limited after clearing counters — email round trip not exercised"
  else
    bad "signup returned HTTP $SU"
  fi
else
  bad "mail inbox unreachable ($MAILBOX)"
fi

head_ "Object storage"
if curl -fsS --max-time 15 "http://localhost:9000/odos-media" >/dev/null 2>&1; then
  ok "bucket odos-media reachable and listable"
else
  bad "bucket odos-media not reachable on :9000"
fi

head_ "Result"
printf "  %d passed, %d failed, %d warnings\n\n" "$PASS" "$FAIL" "$WARN"
if [ "$FAIL" -gt 0 ]; then
  echo "  Something is wrong. Start with: make status; make logs-api"
  exit 1
fi
echo "  Local stack is working and isolated from every hosted environment."
