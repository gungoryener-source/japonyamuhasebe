# Ortak yardımcılar (source edilir).
set -euo pipefail
umask 077
DEPLOY_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENV_FILE="$DEPLOY_DIR/.env"

die() { echo "HATA: $*" >&2; exit 1; }
need_root() { [[ $EUID -eq 0 ]] || die "sudo ile çalıştır"; }
need_env() { [[ -f "$ENV_FILE" ]] || die "deploy/.env yok; önce: sudo bash deploy/setup.sh"; }
dc() { docker compose -f "$DEPLOY_DIR/docker-compose.yml" --env-file "$ENV_FILE" "$@"; }
# .env kabukta çalıştırılmaz; yalnızca istenen satır okunur
env_get() {
  local v
  v="$(sed -n "s/^$1=//p" "$ENV_FILE" | tail -n 1)"
  v="${v%$'\r'}"
  if [[ "$v" == \'*\' || "$v" == \"*\" ]]; then v="${v:1:${#v}-2}"; fi
  printf '%s' "$v"
}
sql() { dc exec -T db psql -U tegaru -d "${DB:-tegaru}" -v ON_ERROR_STOP=1 -qAt "$@"; }
