#!/usr/bin/env bash
# Programı kurar veya günceller. Veritabanına ve görsellere dokunmaz. Kullanım: sudo bash deploy/update.sh [--pull]
source "$(dirname "$0")/lib.sh"
need_root
need_env

repo="$(dirname "$DEPLOY_DIR")"
if [[ "${1:-}" == "--pull" ]]; then
  # Güncellemeden önce yedek al (çalışan kurulum varsa)
  if [[ -n "$(dc ps -q --status running db 2>/dev/null)" ]]; then bash "$DEPLOY_DIR/backup.sh"; fi
  git -c safe.directory="$repo" -C "$repo" pull --ff-only
fi
export GIT_COMMIT
GIT_COMMIT="$(git -c safe.directory="$repo" -C "$repo" rev-parse HEAD 2>/dev/null || true)"

dc build
dc up -d --wait --wait-timeout 180 db bot
dc up -d web
dc exec -T web caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile >/dev/null 2>&1 \
  || die "Caddyfile veya deploy/sites içindeki bir dosya hatalı: docker logs japonyamuhasebe-web-1"
dc exec -T web caddy reload --config /etc/caddy/Caddyfile --adapter caddyfile >/dev/null 2>&1 || true
docker image prune -f >/dev/null

dc ps
echo
echo "Program çalışıyor: https://app.$(env_get DOMAIN)  (ilk açılışta sertifika 1 dakika sürebilir)"
