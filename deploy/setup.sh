#!/usr/bin/env bash
# Boş Ubuntu sunucusunu bir kez hazırlar. Yeniden çalıştırmak zararsızdır. Kullanım: sudo bash deploy/setup.sh
source "$(dirname "$0")/lib.sh"
need_root

export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q docker.io docker-compose-v2 docker-buildx git curl openssl ufw fail2ban restic python3 unattended-upgrades
systemctl enable --now docker

# Panel derlemesi 4 GB RAM'de sıkışmasın
if [[ -z "$(swapon --show --noheadings)" ]]; then
  fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile >/dev/null && swapon /swapfile
  grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >>/etc/fstab
fi

# Güvenlik duvarı: SSH + web. SSH önce açılır ki bağlantı kopmasın.
ufw allow OpenSSH >/dev/null
ufw allow 80/tcp >/dev/null
ufw allow 443/tcp >/dev/null
ufw --force enable >/dev/null

# SSH parola denemelerini engelle
cat >/etc/fail2ban/jail.d/sshd.local <<'J'
[sshd]
enabled = true
maxretry = 5
findtime = 10m
bantime = 1h
J
systemctl enable fail2ban >/dev/null 2>&1
systemctl restart fail2ban

# Güvenlik güncellemeleri kendiliğinden kurulsun
cat >/etc/apt/apt.conf.d/20auto-upgrades <<'J'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
J

install -d -m 755 /srv/sites

[[ -f "$ENV_FILE" ]] || install -m 600 "$DEPLOY_DIR/.env.example" "$ENV_FILE"
for k in POSTGRES_PASSWORD ADMIN_KEY WHATSAPP_VERIFY_TOKEN RESTIC_PASSWORD; do
  [[ -n "$(env_get "$k")" ]] || sed -i "s/^$k=.*/$k=$(openssl rand -hex 24)/" "$ENV_FILE"
done

# Gece yedeği: her gün 03:30 (Japonya)
cat >/etc/systemd/system/japonyamuhasebe-backup.service <<J
[Unit]
Description=japonyamuhasebe gece yedegi
After=docker.service network-online.target
Wants=network-online.target
[Service]
Type=oneshot
ExecStart=/usr/bin/env bash "$DEPLOY_DIR/backup.sh"
J
cat >/etc/systemd/system/japonyamuhasebe-backup.timer <<'J'
[Unit]
Description=japonyamuhasebe gece yedegi
[Timer]
OnCalendar=*-*-* 03:30:00 Asia/Tokyo
Persistent=true
[Install]
WantedBy=timers.target
J
systemctl daemon-reload
systemctl enable --now japonyamuhasebe-backup.timer

echo
echo "Sunucu hazır. Sıradaki: sudo nano $ENV_FILE  →  sudo bash $DEPLOY_DIR/update.sh"
