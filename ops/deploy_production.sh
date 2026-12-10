#!/bin/bash
# =============================================================================
# Karnex Orbit — production deploy (backend + frontend) with verification
# -----------------------------------------------------------------------------
# Run from Git Bash on your PC (one line):
#   ssh -i /c/Users/Pavan.Sanap/Downloads/karnex-app.pem ubuntu@3.110.174.227 'bash -s' \
#       < /f/AI-Interview-Model-B-V2/ops/deploy_production.sh
#
# Options (put them before bash -s, e.g.  'SKIP_BACKUP=1 bash -s'):
#   CHECK_ONLY=1   change nothing — only run the checks (step 7) on what is live now
#   SKIP_BACKUP=1  migrate even when the database backup could not be taken
#   SKIP_FRONTEND_BUILD=1  do not rebuild the dashboard (only when dist/ is already current)
#
# What it does:
#   1. Pre-flight: paths, disk space, services, production settings
#   2. Pulls the latest main from GitHub into both repos (local edits saved to a patch first)
#   3. pip install -r requirements.txt
#   4. Database backup (pg_dump) when migrations are pending, then alembic upgrade head
#   5. Builds the dashboard (npm ci && npm run build)
#   6. Rolling restart of the app + nginx config test + nginx restart
#   7. Verifies: health, database (both stores + migration head), S3 round trip,
#      nginx, dashboard, careers page — prints PASS / FAIL and the rollback commands
# Safe to run twice.
# =============================================================================
set -uo pipefail
ROOT=/srv/karnex/app
BE=$ROOT/AI-Interview-Model-B-V2
FE_DEFAULT=$ROOT/AI-Interview-Model-F-V2
VENV=/srv/karnex/venv/bin/python
ENVFILE=/etc/karnex/karnex.env
BACKUPS=/srv/karnex/backups
STAMP=$(date +%Y%m%d-%H%M%S)
BRANCH=main
FAIL=0; WARN=0
ok()   { printf '  \033[32mPASS\033[0m  %s\n' "$1"; }
bad()  { printf '  \033[31mFAIL\033[0m  %s\n' "$1"; FAIL=1; }
warn() { printf '  \033[33mWARN\033[0m  %s\n' "$1"; WARN=1; }
info() { printf '  ....  %s\n' "$1"; }
die()  { bad "$1"; echo; printf '\033[31m  STOPPED before changing anything further — send this output to Claude.\033[0m\n'; exit 1; }

# Load the app's environment the way systemd does (KEY='value' lines) + the live DB password.
load_env() {
  set -a
  if [ -r "$ENVFILE" ]; then . "$ENVFILE"; else eval "$(sudo cat "$ENVFILE")"; fi
  set +a
  if [ -x /usr/local/bin/karnex-dbpass ]; then
    local P; P="$(/usr/local/bin/karnex-dbpass 2>/dev/null || true)"
    [ -n "$P" ] && export DB_PASSWORD="$P"
  fi
}
# git runs as the repo's owner so files never become root-owned
G() { local o; o=$(stat -c %U "$1"); sudo -u "$o" git -c safe.directory='*' -C "$1" "${@:2}"; }
py() { (cd "$BE/backend" && sudo -E "$VENV" "$@"); }

echo "================ 1/7  Pre-flight ================"
[ -d "$BE/backend" ] && ok "backend at $BE" || die "backend not found at $BE"
[ -x "$VENV" ] && ok "python venv $VENV" || die "venv not found at $VENV"
sudo test -r "$ENVFILE" && ok "settings file $ENVFILE" || die "$ENVFILE not readable"
load_env
FE="${FRONTEND_DIR:-}"; FE="${FE%/frontend}"; [ -d "$FE" ] || FE=$FE_DEFAULT
[ -d "$FE/frontend" ] && ok "frontend at $FE" || die "frontend repo not found (FRONTEND_DIR / $FE_DEFAULT)"
FREE=$(df -Pm /srv | awk 'NR==2{print $4}')
[ "${FREE:-0}" -ge 2048 ] && ok "disk: ${FREE} MB free" || warn "disk: only ${FREE} MB free on /srv"
APP_UNITS=""
for U in $(systemctl list-units --type=service --all --no-legend 'karnex*' | awk '{print $1}'); do
  systemctl show -p ExecStart "$U" | grep -q -E 'karnex-run|uvicorn' && APP_UNITS="$APP_UNITS $U"
done; APP_UNITS="${APP_UNITS# }"
[ -n "$APP_UNITS" ] && ok "app services: $APP_UNITS" || warn "no karnex*.service units found"
command -v nginx >/dev/null && ok "nginx installed" || bad "nginx not installed"

echo "---- production settings (reported, never changed by this script) ----"
[ "${KARNEX_ENV:-}" = "production" ] && ok "KARNEX_ENV=production" || bad "KARNEX_ENV is '${KARNEX_ENV:-unset}' — must be production"
AS="${AUTH_SECRET:-}"; [ "${#AS}" -ge 32 ] && ok "AUTH_SECRET set (${#AS} chars)" || bad "AUTH_SECRET missing or under 32 chars"
[ -n "${CORS_ALLOW_ORIGINS:-}" ] && ok "CORS_ALLOW_ORIGINS=${CORS_ALLOW_ORIGINS}" || bad "CORS_ALLOW_ORIGINS unset — any IPv4 origin is accepted"
case "${PUBLIC_BASE_URL:-}" in
  https://192.168.*|https://10.*|https://172.*|https://localhost*|http://*) bad "PUBLIC_BASE_URL=${PUBLIC_BASE_URL} — invite / careers links need a public https address";;
  https://*) ok "PUBLIC_BASE_URL=${PUBLIC_BASE_URL}";;
  *) warn "PUBLIC_BASE_URL unset — Settings ▸ Email & links ▸ Public base URL must hold the public address";;
esac
[ "${ALLOW_PUBLIC_HR_REGISTRATION:-false}" = "false" ] && ok "public HR registration off" || bad "ALLOW_PUBLIC_HR_REGISTRATION=${ALLOW_PUBLIC_HR_REGISTRATION}"
[ -z "${INTERVIEW_ALLOW_MOBILE:-}" ] && ok "INTERVIEW_ALLOW_MOBILE unset (templates decide phones)" || warn "INTERVIEW_ALLOW_MOBILE=${INTERVIEW_ALLOW_MOBILE} lets every interview run on a phone"
[ "${UVICORN_WORKERS:-1}" = "1" ] && ok "one worker per process" || bad "UVICORN_WORKERS=${UVICORN_WORKERS} — interview sessions live in process memory"
[ -n "${MEDIA_S3_BUCKET:-${AWS_S3_BUCKET:-}}" ] && ok "S3 bucket named: ${MEDIA_S3_BUCKET:-$AWS_S3_BUCKET}" || bad "no MEDIA_S3_BUCKET — recordings would be stored on the server disk"
[ -n "${OPENAI_API_KEY:-}" ] && ok "OpenAI key set" || warn "OPENAI_API_KEY not in $ENVFILE (may be set per purpose)"
[ -z "${CRM_AI_L1_MODEL:-}" ] && ok "CRM_AI_L1_MODEL removed" || warn "CRM_AI_L1_MODEL is still set — no longer read, remove it when convenient"
if [ -n "${MS_GRAPH_TENANT_ID:-}" ] && [ -n "${MS_GRAPH_CLIENT_ID:-}" ] && [ -n "${MS_GRAPH_CLIENT_SECRET:-}" ]; then ok "OneDrive (MS_GRAPH_*) set"
else warn "MS_GRAPH_TENANT_ID / _CLIENT_ID / _CLIENT_SECRET not set — training library from OneDrive stays off"; fi
if [ -r /etc/karnex/worker2.env ] || sudo test -r /etc/karnex/worker2.env; then
  sudo grep -q 'INTERVIEW_RECOVERY_WORKER=false' /etc/karnex/worker2.env && ok "worker2: recovery worker off" || warn "worker2.env has no INTERVIEW_RECOVERY_WORKER=false"
fi

OLD_BE=$(G "$BE" rev-parse --short HEAD 2>/dev/null || echo "?")
OLD_FE=$(G "$FE" rev-parse --short HEAD 2>/dev/null || echo "?")
info "live now: backend $OLD_BE · frontend $OLD_FE"

if [ "${CHECK_ONLY:-0}" != "1" ]; then
echo "================ 2/7  Pull latest from GitHub ================"
sudo mkdir -p "$BACKUPS"
for R in "$BE" "$FE"; do
  N=$(basename "$R")
  G "$R" remote -v | head -1 | sed 's/^/  ....  /'
  if ! G "$R" fetch --prune origin "$BRANCH" 2>&1 | sed 's/^/        /'; then die "$N: cannot reach GitHub from the server — check its deploy key / token"; fi
  if [ -n "$(G "$R" status --porcelain --untracked-files=no)" ]; then
    G "$R" diff | sudo tee "$BACKUPS/$N-local-$STAMP.patch" >/dev/null
    warn "$N: server had local edits — saved to $BACKUPS/$N-local-$STAMP.patch, then replaced"
  fi
  G "$R" branch -f "predeploy-$STAMP" HEAD >/dev/null 2>&1
  G "$R" checkout -q "$BRANCH" 2>/dev/null || G "$R" checkout -q -B "$BRANCH" "origin/$BRANCH"
  G "$R" reset -q --hard "origin/$BRANCH" && ok "$N now at $(G "$R" log --oneline -1)" || die "$N: reset to origin/$BRANCH failed"
done
NEW_BE=$(G "$BE" rev-parse --short HEAD); NEW_FE=$(G "$FE" rev-parse --short HEAD)

echo "================ 3/7  Python packages ================"
if sudo "$VENV" -m pip install -q -r "$(ls "$BE/backend/requirements.txt" "$BE/requirements.txt" 2>/dev/null | head -1)" 2>&1 | grep -v notice | tail -3 | sed 's/^/        /'; [ "${PIPESTATUS[0]}" = 0 ]; then ok "requirements installed"; else bad "pip install failed"; fi
sudo "$VENV" -m py_compile "$BE/backend/main.py" && ok "main.py compiles" || die "main.py does not compile"

echo "================ 4/7  Database backup + migrations ================"
CUR=$(py -m alembic current 2>/dev/null | grep -oE '^[0-9a-z_]+' | head -1)
HEAD=$(py -m alembic heads 2>/dev/null | grep -oE '^[0-9a-z_]+' | head -1)
info "migration current=${CUR:-?} head=${HEAD:-?}"
[ -n "$HEAD" ] || die "alembic cannot read the migration chain (database settings?)"
if [ "$CUR" != "$HEAD" ]; then
  DSN=$(py -c "import crm_db; print(crm_db.crm_database_url())" 2>/dev/null | tail -1)
  DUMP="$BACKUPS/karnex-predeploy-$STAMP.dump"
  PGERR=$(mktemp)   # never a fixed /tmp name: a file left by another user cannot be overwritten
  if command -v pg_dump >/dev/null && [ -n "$DSN" ] && sudo bash -c "pg_dump --format=custom --no-owner --file='$DUMP' '${DSN/postgresql+psycopg2/postgresql}'" 2>"$PGERR"; then
    ok "database backed up: $DUMP ($(sudo du -h "$DUMP" | cut -f1))"
  elif [ "${SKIP_BACKUP:-0}" = "1" ]; then
    warn "database backup FAILED ($(head -c 200 "$PGERR" 2>/dev/null)) — continuing because SKIP_BACKUP=1"
  else
    die "database backup failed ($(head -c 300 "$PGERR" 2>/dev/null || echo 'pg_dump missing')). Take an RDS snapshot in the AWS console, then re-run with SKIP_BACKUP=1"
  fi
  if command -v karnex-alembic >/dev/null; then sudo karnex-alembic upgrade head 2>&1 | tail -15 | sed 's/^/        /'
  else py -m alembic upgrade head 2>&1 | tail -15 | sed 's/^/        /'; fi
  CUR=$(py -m alembic current 2>/dev/null | grep -oE '^[0-9a-z_]+' | head -1)
  [ "$CUR" = "$HEAD" ] && ok "database migrated to $HEAD" || die "migration did not reach $HEAD (now ${CUR:-?}) — app NOT restarted"
else
  ok "database already at $HEAD — nothing to migrate"
fi

echo "================ 5/7  Dashboard build ================"
if [ "${SKIP_FRONTEND_BUILD:-0}" = "1" ]; then warn "dashboard build skipped (SKIP_FRONTEND_BUILD=1)"
elif ! command -v npm >/dev/null; then bad "npm not installed — the dashboard cannot be built on the server"
else
  OWNER=$(stat -c %U "$FE/frontend/admin-dashboard")
  if sudo -u "$OWNER" bash -c "cd '$FE/frontend/admin-dashboard' && npm ci --no-audit --no-fund --loglevel=error && npm run build" > /tmp/fe-build-$STAMP.log 2>&1; then
    ok "dashboard built ($(ls "$FE/frontend/admin-dashboard/dist/assets/" | grep -m1 -E '^index-.*\.js$'))"
  else
    tail -20 /tmp/fe-build-$STAMP.log | sed 's/^/        /'; die "dashboard build failed — app NOT restarted (log /tmp/fe-build-$STAMP.log)"
  fi
fi

echo "================ 6/7  Restart app + nginx ================"
if command -v karnex-rolling-restart >/dev/null; then sudo karnex-rolling-restart 2>&1 | tail -10 | sed 's/^/        /'
else for U in $APP_UNITS; do sudo systemctl restart "$U"; done; fi
sleep 8
for U in $APP_UNITS; do systemctl is-active --quiet "$U" && ok "$U running" || bad "$U is NOT running (journalctl -u $U -n 80)"; done
NGINX_T="$(mktemp)"
if sudo nginx -t 2>"$NGINX_T"; then ok "nginx config valid"; sudo systemctl restart nginx && ok "nginx restarted" || bad "nginx restart failed"
else sed 's/^/        /' "$NGINX_T"; bad "nginx config INVALID — nginx left running on its old config"; fi
rm -f "$NGINX_T"
fi  # CHECK_ONLY

echo "================ 7/7  Verify ================"
sleep 4
PORTS=$(sudo ss -ltnp 2>/dev/null | awk '/python|uvicorn/ {split($4,a,":"); print a[length(a)]}' | sort -u | tr '\n' ' ')
[ -n "$PORTS" ] || PORTS=2020
for P in $PORTS; do
  R=$(curl -s -m 20 "http://127.0.0.1:$P/readyz")
  [ -n "$R" ] && ok "app :$P answers" || bad "app :$P does not answer /readyz"
  echo "$R" | grep -q '"status": *"ready"' || warn "app :$P reports degraded: $(echo "$R" | head -c 300)"
  echo "$R" | grep -q '"database_connected": *true' && ok "app :$P database connected" || bad "app :$P database NOT connected"
  echo "$R" | grep -q '"database_backend": *"postgresql"' && ok "app :$P on PostgreSQL" || bad "app :$P is NOT on PostgreSQL"
done

py - <<'PY'
import os, sys, time, uuid
G="\033[32mPASS\033[0m"; R="\033[31mFAIL\033[0m"; Y="\033[33mWARN\033[0m"
bad=False
def say(t, m): print(f"  {t}  {m}")
# CRM database
try:
    import crm_db
    from sqlalchemy import text
    with crm_db.get_engine().connect() as c:
        c.execute(text("SELECT 1"))
        ver = c.execute(text("SELECT version_num FROM alembic_version")).scalar()
        users = c.execute(text("SELECT count(*) FROM employees")).scalar()
    say(G, f"CRM database: connected, migration {ver}, {users} employees on record")
except Exception as e:
    bad=True; say(R, f"CRM database: {type(e).__name__}: {str(e)[:200]}")
# Interview store (logins / reports)
try:
    from auth_db import default_db_target, _connect_postgres, _is_postgres
    t = default_db_target()
    if _is_postgres(t):
        with _connect_postgres(str(t)) as conn, conn.cursor() as cur:
            cur.execute("SELECT 1"); cur.fetchone()
        say(G, "Interview store: PostgreSQL connected")
    else:
        bad=True; say(R, "Interview store is SQLite — DB settings not picked up")
except Exception as e:
    bad=True; say(R, f"Interview store: {type(e).__name__}: {str(e)[:200]}")
# S3: a real write / read / delete through the app's own driver
try:
    from services import media_storage as ms
    h = ms.storage_health()
    if h.get("backend") != "s3":
        bad=True; say(R, f"S3: app would store media LOCALLY — {h.get('detail')}")
    else:
        st = ms.get_storage()
        key = f"_deploycheck/{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}.txt"
        body = b"karnex deploy check"
        st.put(key, body, content_type="text/plain")
        ok_read = st.get(key) == body
        url = st.url(key, ttl_s=60)
        st.delete(key)
        gone = not st.exists(key)
        if ok_read and gone and url:
            say(G, f"S3: write / read / signed URL / delete OK (bucket {h.get('bucket')}, prefix {h.get('prefix')}, class {h.get('storage_class')})")
        else:
            bad=True; say(R, f"S3: round trip incomplete (read={ok_read}, deleted={gone})")
except Exception as e:
    bad=True; say(R, f"S3: {type(e).__name__}: {str(e)[:200]}")
sys.exit(1 if bad else 0)
PY
[ $? -eq 0 ] || FAIL=1

code() { curl -sk -o /dev/null -m 20 -w '%{http_code}' "$@"; }
HOSTNAME_PUB=$(echo "${PUBLIC_BASE_URL:-}" | sed -E 's#^https?://##; s#/.*##')
if [ -n "$HOSTNAME_PUB" ]; then
  C=$(code --resolve "$HOSTNAME_PUB:443:127.0.0.1" "https://$HOSTNAME_PUB/healthz"); [ "$C" = 200 ] && ok "nginx https → app (/healthz 200)" || bad "nginx https /healthz answered $C"
  C=$(code --resolve "$HOSTNAME_PUB:443:127.0.0.1" "https://$HOSTNAME_PUB/admin/"); [ "$C" = 200 ] && ok "dashboard /admin/ 200" || bad "dashboard /admin/ answered $C"
  C=$(code --resolve "$HOSTNAME_PUB:443:127.0.0.1" "https://$HOSTNAME_PUB/careers"); [ "$C" = 200 ] && ok "careers page 200" || warn "careers page answered $C"
  C=$(code --resolve "$HOSTNAME_PUB:443:127.0.0.1" "https://$HOSTNAME_PUB/api/me"); [ "$C" = 401 ] && ok "API locked without a login (/api/me 401)" || warn "/api/me without a login answered $C"
  EXP=$(echo | openssl s_client -servername "$HOSTNAME_PUB" -connect 127.0.0.1:443 2>/dev/null | openssl x509 -noout -enddate 2>/dev/null | cut -d= -f2)
  [ -n "$EXP" ] && ok "TLS certificate valid until $EXP" || warn "could not read the TLS certificate"
else
  C=$(code http://127.0.0.1/healthz); [ "$C" = 200 ] || C=$(code https://127.0.0.1/healthz)
  [ "$C" = 200 ] && ok "nginx → app (/healthz 200)" || warn "nginx /healthz answered $C (set PUBLIC_BASE_URL for a full check)"
fi
ERRS=$(sudo journalctl -u 'karnex*' --since "-3 min" --no-pager 2>/dev/null | grep -c -E 'Traceback|ERROR' || true)
[ "${ERRS:-0}" = 0 ] && ok "no errors in the app log since the restart" || warn "$ERRS error lines in the app log since the restart (journalctl -u 'karnex*' --since '-5 min')"

echo "======================================================================"
if [ "${CHECK_ONLY:-0}" != "1" ]; then
  echo "  Deployed: backend $OLD_BE → ${NEW_BE:-?} · frontend $OLD_FE → ${NEW_FE:-?}"
  echo "  Roll back the CODE (migrations stay — they only add):"
  echo "    sudo git -C $BE reset --hard predeploy-$STAMP && sudo git -C $FE reset --hard predeploy-$STAMP"
  echo "    (cd $FE/frontend/admin-dashboard && npm run build) && sudo karnex-rolling-restart && sudo systemctl restart nginx"
fi
if [ "$FAIL" = 0 ]; then
  printf '\033[32m  ALL CHECKS PASSED%s\033[0m\n' "$( [ "$WARN" = 1 ] && echo ' (see the WARN lines)')"
else
  printf '\033[31m  ONE OR MORE CHECKS FAILED — send this whole output to Claude.\033[0m\n'
fi
echo "======================================================================"
exit $FAIL
