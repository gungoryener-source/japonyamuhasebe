#!/usr/bin/env bash
# Gece yedeği: veritabanı dökümü (sunucuda son 7) + görseller → şifreli olarak R2 (restic).
# Elle: sudo bash deploy/backup.sh
source "$(dirname "$0")/lib.sh"
need_root
need_env

alert() {
  echo "$1" >&2
  local key to from
  key="$(env_get MAIL_API_KEY)"; to="$(env_get ALERT_EMAIL)"; from="$(env_get MAIL_FROM)"
  [[ -n "$key" && -n "$to" && -n "$from" ]] || return 0
  # anahtar komut satırında görünmesin diye başlık stdin'den okunur
  python3 -c 'import json,sys; print(json.dumps({"from":sys.argv[1],"to":[sys.argv[2]],"subject":"japonyamuhasebe yedek uyarisi","text":sys.argv[3]}))' \
    "$from" "$to" "$1" >"$tmp/mail.json"
  curl -fsS -m 20 -o /dev/null -H @- -H 'Content-Type: application/json' -d @"$tmp/mail.json" \
    https://api.resend.com/emails <<<"Authorization: Bearer $key" || echo "uyarı e-postası gönderilemedi" >&2
}
tmp="$(mktemp -d)"
partial=""
finish() {
  local rc=$?
  trap - EXIT
  [[ -z "$partial" ]] || rm -f -- "$partial"
  if [[ $rc -ne 0 ]]; then alert "Gece yedeği BAŞARISIZ. Sunucuda bak: journalctl -u japonyamuhasebe-backup" || true; fi
  rm -rf -- "$tmp"
  exit "$rc"
}
trap finish EXIT

dir="${BACKUP_DIR:-/var/backups/japonyamuhasebe}"
install -d -m 700 "$dir"
out="$dir/tegaru-$(TZ=Asia/Tokyo date +%Y%m%d-%H%M%S).sql.gz"
partial="$out.partial"
dc exec -T db pg_dump -U tegaru -d tegaru --no-owner --no-privileges | gzip >"$partial"
# kesik döküm yedek sayılmaz
[[ "$(gzip -dc "$partial" | tail -n 8)" == *"PostgreSQL database dump complete"* ]] || die "döküm tamamlanmamış"
mv -- "$partial" "$out"; partial=""
find "$dir" -maxdepth 1 -name 'tegaru-*.sql.gz' -printf '%T@ %p\n' | sort -rn | tail -n +8 | cut -d' ' -f2- | xargs -r -d '\n' rm -f --
echo "sunucu yedeği: $out"

endpoint="$(env_get BACKUP_S3_ENDPOINT)"
if [[ -z "$endpoint" ]]; then
  echo "UYARI: BACKUP_S3_* boş; yedek yalnızca bu sunucuda. Disk bozulursa kaybolur." >&2
  exit 0
fi
export RESTIC_REPOSITORY RESTIC_PASSWORD AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY
RESTIC_REPOSITORY="s3:${endpoint%/}/$(env_get BACKUP_S3_BUCKET)"
RESTIC_PASSWORD="$(env_get RESTIC_PASSWORD)"
AWS_ACCESS_KEY_ID="$(env_get BACKUP_S3_ACCESS_KEY)"
AWS_SECRET_ACCESS_KEY="$(env_get BACKUP_S3_SECRET_KEY)"
[[ -n "$RESTIC_PASSWORD" ]] || die "RESTIC_PASSWORD boş"

restic() { timeout 3h /usr/bin/env restic "$@"; }   # ağ takılırsa sonsuza kadar bekleme

# sıkıştırılmamış kopya: restic yalnızca değişen parçaları gönderir
install -d -m 700 /var/lib/japonyamuhasebe
gzip -dc "$out" >/var/lib/japonyamuhasebe/tegaru.sql
receipts="$(docker volume inspect -f '{{.Mountpoint}}' japonyamuhasebe_receipts)"
restic cat config >/dev/null 2>&1 || restic init
restic backup -q --host sakura --tag gece /var/lib/japonyamuhasebe/tegaru.sql "$receipts"
restic forget -q --host sakura --tag gece --group-by host --keep-daily 14 --keep-weekly 8 --keep-monthly 24 --prune
bytes="$(restic stats --mode raw-data --json | python3 -c 'import json,sys; print(json.load(sys.stdin)["total_size"])')"
echo "uzak yedek tamam: $((bytes / 1000000)) MB"
warn="$(env_get BACKUP_WARN_GB)"
if ((bytes > ${warn:-8} * 1000000000)); then
  alert "Yedek alanı ${warn:-8} GB'ı geçti ($((bytes / 1000000)) MB). R2'nin ücretsiz sınırı 10 GB."
fi
