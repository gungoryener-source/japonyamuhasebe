#!/usr/bin/env bash
# Render'daki kayıtları (jsaas-db) bu sunucuya kopyalar. Render'daki veriyi değiştirmez.
# Kullanım: sudo bash deploy/import-render.sh   → adresi sorar (ekranda görünmez)
source "$(dirname "$0")/lib.sh"
need_root
need_env
if [[ -z "${RENDER_URL:-}" ]]; then
  echo "Render → jsaas-db → Connect → External Database URL'yi yapıştır ve Enter'a bas (ekranda görünmez):"
  read -rs RENDER_URL
fi
[[ "$RENDER_URL" == postgres*://* ]] || die "adres postgresql:// ile başlamalı"
export RENDER_URL

dc up -d --wait db
dir="${BACKUP_DIR:-/var/backups/japonyamuhasebe}"
install -d -m 700 "$dir"
# Ad "tegaru-" ile başlamaz: gece temizliği bu dosyayı silmez.
out="$dir/render-$(TZ=Asia/Tokyo date +%Y%m%d-%H%M%S).sql.gz"
dc exec -T -e RENDER_URL db sh -c 'pg_dump --dbname="$RENDER_URL" --no-owner --no-privileges' | gzip >"$out" \
  || { rm -f -- "$out"; die "Render veritabanına bağlanılamadı; bu sunucuda bir şey değişmedi"; }
unset RENDER_URL
echo "Render dökümü: $out"
bash "$DEPLOY_DIR/restore.sh" "$out"
