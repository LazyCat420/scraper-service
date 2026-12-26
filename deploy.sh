#!/bin/bash
# ============================================================
# Scraper Service — Build & Deploy to Synology NAS
#
# Thin wrapper — all logic lives in deploy-kit/lib.sh
# ============================================================

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
# The main checkout is <sun>/agents/scraper-service; a worktree sits deeper, so ask git for it.
GIT_COMMON_DIR="$(git -C "$SCRIPT_DIR" rev-parse --git-common-dir)" || {
  echo "deploy.sh: git cannot find the main checkout of ${SCRIPT_DIR}; nothing deployed." >&2
  exit 1
}
MAIN_CHECKOUT="$(cd "$SCRIPT_DIR" && cd "$GIT_COMMON_DIR/.." && pwd)"
SUN_ROOT="$(cd "${MAIN_CHECKOUT}/../.." && pwd)"
IMAGE_NAME="scraper-service"
DISPLAY_NAME="🕸️ Scraper Service"

PRE_BUILD() {
  local CENTRAL_ENV="${DEPLOY_KIT_DIR}/.env.deploy"
  if [ -f "$CENTRAL_ENV" ]; then
    set -a; source "$CENTRAL_ENV"; set +a
    info "Loaded deploy-kit/.env.deploy"
  fi

  # ── Stage scraper source from trading-service (single source of truth) ──
  # The scraper logic lives in trading-service/app/scraper; we copy ONLY that
  # subtree (plus app.utils.text_utils and app.lib.llm_json). The trading engine
  # is deliberately NOT shipped, so this image stays a lean, domain-agnostic
  # scraper. app/ is gitignored and regenerated on every build.
  local TS="${SUN_ROOT}/finance/trading/trading-service"
  [ -d "${TS}/app/scraper" ] || fail "trading-service/app/scraper not found at ${TS} — clone repos as siblings"
  [ -f "${TS}/app/lib/llm_json.py" ] || fail "trading-service/app/lib/llm_json.py not found at ${TS} — pull trading-service master"

  step "Staging scraper source from trading-service/app/scraper"
  rm -rf "${SCRIPT_DIR}/app" "${SCRIPT_DIR}/lazycat"
  mkdir -p "${SCRIPT_DIR}/app/scraper" "${SCRIPT_DIR}/app/utils" "${SCRIPT_DIR}/app/lib"
  : > "${SCRIPT_DIR}/app/__init__.py"
  cp -r "${TS}/app/scraper/." "${SCRIPT_DIR}/app/scraper/"
  # app.utils.text_utils and app.lib.llm_json are the ONLY modules outside
  # app/scraper that the subtree may import (enforced by trading-service's
  # tests/unit/test_scraper_subtree_import_closure.py — STAGED_MODULES). If
  # you add a cp line here, add the module to STAGED_MODULES in that test.
  cp "${TS}/app/utils/text_utils.py" "${SCRIPT_DIR}/app/utils/text_utils.py"
  : > "${SCRIPT_DIR}/app/utils/__init__.py"
  cp "${TS}/app/lib/llm_json.py" "${SCRIPT_DIR}/app/lib/llm_json.py"
  : > "${SCRIPT_DIR}/app/lib/__init__.py"
  # Drop compiled caches so they can't shadow fresh source in the image
  find "${SCRIPT_DIR}/app" -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true
  find "${SCRIPT_DIR}/app" -name '*.pyc' -delete 2>/dev/null || true
  ok "scraper source staged (app/scraper + app/utils/text_utils + app/lib/llm_json)"

  # ── Drift: say which commit is being shipped, and prove the source is clean ──
  # The staged tree is gitignored, so nothing here would otherwise notice that
  # the image is behind trading-service. Measured 2026-09-06: app/scraper matched
  # the last build byte-for-byte while text_utils.py was 66 lines behind, and no
  # signal existed anywhere. Stamp the SOURCE repo's sha, not this repo's — the
  # code being shipped is trading-service's.
  local TS_SHA TS_DIRTY
  TS_SHA=$(git -C "$TS" rev-parse --short HEAD 2>/dev/null || echo unknown)
  TS_DIRTY=$(git -C "$TS" status --porcelain -- app/scraper app/utils/text_utils.py app/lib/llm_json.py 2>/dev/null)
  if [ -n "$TS_DIRTY" ]; then
    warn "trading-service has UNCOMMITTED scraper changes — this image will contain code that is in no commit:"
    echo "$TS_DIRTY" | sed 's/^/    /'
  fi
  BUILD_ARGS="${BUILD_ARGS} --build-arg GIT_SHA=${TS_SHA} --build-arg BUILD_TIME=$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  info "Shipping trading-service@${TS_SHA} (verify with: curl -s http://10.0.0.16:8001/health | jq .build)"
}

EXTRA_SSH_SYNC() {
  info "Appending environment overrides to remote .env..."
  ssh "$DEPLOY_SSH_HOST" "echo 'YOUTUBE_COOKIES_FILE=/app/cookies.txt' >> '${DEPLOY_COMPOSE_DIR}/.env'"

  # Inject financial news API keys from vault-service master env
  info "Injecting financial news API keys from vault-service..."
  local VAULT_ENV="${DEPLOY_COMPOSE_ROOT}/vault-service/env/.env"
  local NEWS_KEYS="FINNHUB_API_KEY MARKETAUX_API_KEY NEWSAPI_API_KEY ALPHAVANTAGE_API_KEY POLYGON_API_KEY MASSIVE_API_KEY GNEWS_API_KEY CURRENTS_API_KEY THENEWSAPI_KEY WORLDNEWSAPI_KEY STOCKDATA_API_KEY"
  for KEY in $NEWS_KEYS; do
    ssh "$DEPLOY_SSH_HOST" "grep -q '^${KEY}=' '${VAULT_ENV}' 2>/dev/null && grep '^${KEY}=' '${VAULT_ENV}' >> '${DEPLOY_COMPOSE_DIR}/.env'" 2>/dev/null || true
  done
  ok "Financial news API keys injected"

  # Shared scraper-service API key (mode 0600 on NAS, never printed).
  # Callers MUST read ${DEPLOY_COMPOSE_ROOT}/scraper-service/scraper-api.key and
  # be deployed with it before scraper-service enforces it (see OPERATIONS.md).
  # Pre-provision the file explicitly rather than generating an unknown key mid-deploy.
  info "Injecting SCRAPER_API_KEY from NAS key file..."
  ssh "$DEPLOY_SSH_HOST" "set -e; k='${DEPLOY_COMPOSE_DIR}/scraper-api.key'; f='${DEPLOY_COMPOSE_DIR}/.env'; [ -s \"\$k\" ] || { echo 'ERROR: missing or empty scraper-api.key — provision key & deploy callers first (see OPERATIONS.md)' >&2; exit 1; }; chmod 600 \"\$k\"; val=\$(tr -d '\r\n' < \"\$k\"); printf '%s' \"\$val\" | grep -qE '^[A-Za-z0-9._~+/-]{16,}=*\$' || { echo 'ERROR: scraper-api.key malformed or too short' >&2; exit 1; }; umask 077; touch \"\$f\"; rc=0; grep -vE '^(SCRAPER_API_KEY|SCRAPER_ALLOW_UNAUTHENTICATED)=' \"\$f\" > \"\${f}.tmp\" || rc=\$?; if [ \"\$rc\" -gt 1 ]; then rm -f \"\${f}.tmp\"; exit \"\$rc\"; fi; printf 'SCRAPER_API_KEY=%s\n' \"\$val\" >> \"\${f}.tmp\"; mv \"\${f}.tmp\" \"\$f\"; chmod 600 \"\$f\"" \
    || fail "SCRAPER_API_KEY sync failed"
  ok "SCRAPER_API_KEY synced (auth enforced)"

  # searxng/settings.yml and limiter.toml are bind-mounted into the sidecar and
  # used to be copied to the NAS by hand once (2026-09-21), so repo changes
  # never reached them. SearXNG reads them only at start, so restart the sidecar
  # when either changed.
  info "Syncing searxng/settings.yml and limiter.toml..."
  local SX_DIR="${DEPLOY_COMPOSE_DIR}/searxng"
  local SX_BEFORE SX_AFTER SX_LIM_BEFORE SX_LIM_AFTER
  SX_BEFORE=$(ssh "$DEPLOY_SSH_HOST" "sha256sum '${SX_DIR}/settings.yml' 2>/dev/null | cut -d' ' -f1" || true)
  SX_LIM_BEFORE=$(ssh "$DEPLOY_SSH_HOST" "sha256sum '${SX_DIR}/limiter.toml' 2>/dev/null | cut -d' ' -f1" || true)
  ssh "$DEPLOY_SSH_HOST" "mkdir -p '${SX_DIR}'"
  cat "${SCRIPT_DIR}/searxng/settings.yml" | ssh "$DEPLOY_SSH_HOST" "cat > '${SX_DIR}/settings.yml'"
  cat "${SCRIPT_DIR}/searxng/limiter.toml" | ssh "$DEPLOY_SSH_HOST" "cat > '${SX_DIR}/limiter.toml'"
  SX_AFTER=$(ssh "$DEPLOY_SSH_HOST" "sha256sum '${SX_DIR}/settings.yml' 2>/dev/null | cut -d' ' -f1")
  SX_LIM_AFTER=$(ssh "$DEPLOY_SSH_HOST" "sha256sum '${SX_DIR}/limiter.toml' 2>/dev/null | cut -d' ' -f1")
  if [ "$SX_BEFORE" != "$SX_AFTER" ] || [ "$SX_LIM_BEFORE" != "$SX_LIM_AFTER" ]; then
    ssh "$DEPLOY_SSH_HOST" "sudo ${DEPLOY_DOCKER_BIN:-/usr/local/bin/docker} restart searxng" >/dev/null 2>&1 \
      && ok "searxng config changed; sidecar restarted" \
      || warn "searxng config changed but the sidecar did not restart; run: docker restart searxng"
  else
    ok "searxng config unchanged"
  fi

  info "Syncing cookies.txt..."
  # Touch it remotely so Docker Compose doesn't create a directory if it's missing
  ssh "$DEPLOY_SSH_HOST" "touch '${DEPLOY_COMPOSE_DIR}/cookies.txt'"
  if [ -s "${SCRIPT_DIR}/cookies.txt" ]; then
    cat "${SCRIPT_DIR}/cookies.txt" | ssh "$DEPLOY_SSH_HOST" "cat > '${DEPLOY_COMPOSE_DIR}/cookies.txt'"
    ok "cookies.txt synced"
  else
    warn "cookies.txt is missing or empty. Age-restricted videos will still fail."
  fi
}

source "${SUN_ROOT}/deploy-kit/lib.sh"
