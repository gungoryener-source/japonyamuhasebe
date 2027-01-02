#!/usr/bin/env bash
# Bir .sql.gz dökümünü BOŞ kuruluma geri yükler. Kullanıcı hesabı olan veritabanının üzerine yazmaz.
# Kullanım: sudo bash deploy/restore.sh /var/backups/japonyamuhasebe/tegaru-….sql.gz
source "$(dirname "$0")/lib.sh"
need_root
need_env
file="${1:-}"
[[ -f "$file" ]] || die "dosya yok: $file"
[[ "$(gzip -dc "$file" | tail -n 8)" == *"PostgreSQL database dump complete"* ]] || die "döküm kesik veya bozuk"

dc up -d --wait db
count_of() { # tablo yoksa 0
  if [[ "$(sql -c "SELECT to_regclass('public.$1') IS NOT NULL")" == t ]]; then sql -c "SELECT count(*) FROM $1"; else echo 0; fi
}
for t in accounts entries invoices; do
  n="$(count_of "$t")"
  [[ "$n" == 0 ]] || die "$t tablosunda $n kayıt var. Dolu veritabanının üzerine yazılmaz."
done

# Önce ayrı bir veritabanına yükle; hata olursa mevcut kuruluma hiç dokunulmaz.
DB=postgres sql -c "DROP DATABASE IF EXISTS tegaru_restore" -c "CREATE DATABASE tegaru_restore"
gzip -dc "$file" | DB=tegaru_restore sql --single-transaction -f - >/dev/null
dc stop bot
DB=postgres sql -c "DROP DATABASE tegaru" -c "ALTER DATABASE tegaru_restore RENAME TO tegaru"
dc up -d --wait --wait-timeout 180 bot

for t in accounts entries invoices bank_tx; do printf '%-10s %s\n' "$t" "$(count_of "$t")"; done
echo "Geri yükleme tamam."
