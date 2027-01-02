#!/usr/bin/env bash
# CI testi: kurulum + kayıt + yedek (S3) + Render'dan taşıma. GERÇEK SUNUCUDA ÇALIŞTIRMA (verileri siler).
source "$(dirname "$0")/lib.sh"
[[ "${CI:-}" == true ]] || die "yalnızca CI içindir"
[[ "$(env_get DOMAIN)" == localhost ]] || die "DOMAIN=localhost olmalı"

web() { curl -sk --noproxy '*' --connect-to "$1:443:127.0.0.1:18443" "https://$1$2" "${@:3}"; }
code() { web "$1" "$2" -o /dev/null -w '%{http_code}'; }
check() { [[ "$2" == "$3" ]] && echo "ok   $1" || die "$1: beklenen '$3', gelen '$2'"; }
# CI makinesinde 80/443 dolu olabilir
export HTTP_PORT=18080 HTTPS_PORT=18443
J='Content-Type: application/json'
export BACKUP_DIR=/tmp/jm-backups
rm -rf "$BACKUP_DIR"

bash "$DEPLOY_DIR/update.sh" >/dev/null
for _ in $(seq 1 30); do [[ "$(code app.localhost /login/ || true)" == 200 ]] && break; sleep 1; done
check "panel" "$(code app.localhost /login/)" 200
check "olmayan sayfa" "$(code app.localhost /yok)" 404
check "ana alan adı → /lp/" "$(web localhost / -o /dev/null -w '%{redirect_url}')" "https://app.localhost/lp/"
check "api" "$(web api.localhost / | grep -c '"tesseract":true')" 1
check "panel API adresi" "$(dc exec -T web sh -c 'grep -rl https://api.localhost /srv/panel | wc -l' | awk '{print ($1>0)}')" 1
check "CORS" "$(web api.localhost / -H 'Origin: https://app.localhost' -D - -o /dev/null | tr -d '\r' | sed -n 's/^access-control-allow-origin: //Ip')" https://app.localhost

signup() { web api.localhost /api/v1/auth/signup -H "$J" -d "{\"email\":\"$1\",\"password\":\"Deneme-12345-x\"}"; }
token="$(signup a@example.com | python3 -c 'import json,sys; print(json.load(sys.stdin)["token"])')"
web api.localhost /api/v1/entries -H "$J" -H "Authorization: Bearer $token" \
  -d '{"date":"2027-01-02","kind":"exp","store":"テスト","amount":1100,"rate":10,"category":"消耗品費"}' >/dev/null
check "kayıt" "$(sql -c 'SELECT count(*) FROM entries')" 1
dc exec -T bot sh -c 'echo gorsel > receipts/deneme.jpg'

# S3 yerine geçen depo
docker rm -f jm-s3 >/dev/null 2>&1 || true
docker run -d --name jm-s3 -p 127.0.0.1:9100:8080 --entrypoint sh rclone/rclone:1 \
  -c 'mkdir -p /data/yedek && exec rclone serve s3 --auth-key any,any --addr :8080 /data' >/dev/null
for _ in $(seq 1 40); do curl -s --noproxy '*' -o /dev/null http://127.0.0.1:9100/ && break; sleep 1; done
sleep 3
sed -i -e 's|^BACKUP_S3_ENDPOINT=.*|BACKUP_S3_ENDPOINT=http://127.0.0.1:9100|' -e 's|^BACKUP_S3_BUCKET=.*|BACKUP_S3_BUCKET=yedek|' \
  -e 's|^BACKUP_S3_ACCESS_KEY=.*|BACKUP_S3_ACCESS_KEY=any|' -e 's|^BACKUP_S3_SECRET_KEY=.*|BACKUP_S3_SECRET_KEY=any|' "$ENV_FILE"
bash "$DEPLOY_DIR/backup.sh"
bash "$DEPLOY_DIR/backup.sh"   # ikinci çalıştırma (depo zaten var)
export RESTIC_REPOSITORY=s3:http://127.0.0.1:9100/yedek AWS_ACCESS_KEY_ID=any AWS_SECRET_ACCESS_KEY=any RESTIC_PASSWORD
RESTIC_PASSWORD="$(env_get RESTIC_PASSWORD)"
rm -rf /tmp/jm-restore
restic restore -q latest --target /tmp/jm-restore
check "uzak yedekte görsel" "$(find /tmp/jm-restore -name deneme.jpg -exec cat {} +)" gorsel
check "uzak yedekte döküm" "$(grep -c 'a@example.com' "$(find /tmp/jm-restore -name tegaru.sql)")" 1

dump="$(ls "$BACKUP_DIR"/tegaru-*.sql.gz | tail -n 1)"
if bash "$DEPLOY_DIR/restore.sh" "$dump" 2>/dev/null; then die "dolu veritabanının üzerine yazdı"; fi
check "dolu veritabanı korunur" "$(sql -c 'SELECT count(*) FROM entries')" 1

# Yeni sunucu: veritabanı boş, kayıtlar "Render"da (PostgreSQL 16)
docker rm -f jm-render >/dev/null 2>&1 || true
docker run -d --name jm-render --network japonyamuhasebe_default -e POSTGRES_PASSWORD=x -e POSTGRES_DB=r postgres:16 >/dev/null
for _ in $(seq 1 40); do docker exec jm-render pg_isready -h 127.0.0.1 -U postgres -q && break; sleep 1; done
gzip -dc "$dump" | grep -v -e '^SET transaction_timeout' -e '^\\\(un\)\?restrict' | docker exec -i jm-render psql -qU postgres r -v ON_ERROR_STOP=1 >/dev/null
dc stop bot
DB=postgres sql -c "DROP DATABASE tegaru" -c "CREATE DATABASE tegaru"
dc up -d --wait bot
check "boş başlangıç" "$(sql -c 'SELECT count(*) FROM accounts')" 0
RENDER_URL=postgresql://postgres:x@jm-render:5432/r bash "$DEPLOY_DIR/import-render.sh"
check "taşınan kayıt" "$(sql -c 'SELECT store || amount FROM entries')" テスト1100
check "eski hesapla giriş" "$(web api.localhost /api/v1/auth/login -H "$J" -d '{"email":"a@example.com","password":"Deneme-12345-x"}' -o /dev/null -w '%{http_code}')" 200
check "görsel yayından sonra duruyor" "$(dc up -d --force-recreate --wait bot >/dev/null 2>&1; dc exec -T bot cat receipts/deneme.jpg)" gorsel
docker rm -f jm-render jm-s3 >/dev/null
echo "TÜM KONTROLLER GEÇTİ"
