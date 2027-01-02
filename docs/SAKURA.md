# Sakura VPS kurulumu

Sunucu: Sakura VPS 4G, 石狩, Ubuntu 26.04, SSD 400 GB, IP `153.120.3.87`. Alan adı: `japonyadan.com`.

| Adres | İçerik |
|---|---|
| `app.japonyadan.com` | Panel (statik) |
| `api.japonyadan.com` | Bot/API (LINE, Stripe webhook'ları) |
| `japonyadan.com`, `www` | Tanıtım sayfasına yönlendirir (`app…/lp/`) |

`deploy/docker-compose.yml` üç servis çalıştırır: `db` (PostgreSQL 18, dışarıya kapalı), `bot`, `web` (Caddy: panel + HTTPS).
Veritabanı ve fiş görselleri Docker birimlerinde durur, yayınlarda silinmez.

## 1. İlk kurulum

Sakura panelinde önce **パケットフィルター設定**'nde Web (TCP 80/443) ve SSH (TCP 22) izinli olmalı, sonra sunucu açılır (電源操作 → 起動する).

```bash
ssh ubuntu@153.120.3.87
sudo apt-get update && sudo apt-get install -y git
sudo git clone https://github.com/gungoryener-source/japonyamuhasebe /opt/japonyamuhasebe
cd /opt/japonyamuhasebe
sudo bash deploy/setup.sh      # Docker, güvenlik duvarı, fail2ban, güncellemeler, gece yedeği zamanlayıcısı
sudo nano deploy/.env          # anahtarlar; sohbete veya depoya yazma
sudo bash deploy/update.sh     # derler ve çalıştırır (ilk sefer birkaç dakika)
```

`deploy/.env` içindeki **RESTIC_PASSWORD**'ün bir kopyasını sunucu dışında sakla. Kaybolursa uzak yedekler açılamaz.

## 2. Render'daki kayıtları taşıma

Panelde yeni hesap **açmadan önce** yapılır; betik dolu veritabanının üzerine yazmaz.

```bash
sudo bash deploy/import-render.sh    # Render → jsaas-db → Connect → External Database URL'yi sorar
```

Render'daki veri değişmez. Aynı e-posta ve şifreyle giriş yapılır. Taşımadan sonra Render'a yeni kayıt girme.
Render'ın yerel diskindeki fiş görselleri bu yolla gelmez.

## 3. LINE'ı geçirme

`.env`'e `LINE_CHANNEL_SECRET` ve `LINE_CHANNEL_ACCESS_TOKEN` girilip `update.sh` çalıştıktan sonra
LINE Developers → Webhook URL: `https://api.japonyadan.com/callback` → Verify. Ardından fiş göndererek dene.
Stripe açılırsa webhook: `https://api.japonyadan.com/api/v1/billing/webhook`.
Her şey çalışınca Render servislerini ürün sahibi kapatır.

## 4. Güncelleme

```bash
cd /opt/japonyamuhasebe && sudo bash deploy/update.sh --pull   # önce yedek alır
```

Render'daki gibi otomatik yayın yoktur; `main`'deki değişiklik bu komutla sunucuya gelir.

## 5. Yedek

Her gece 03:30'da (Japonya): sunucuda son 7 döküm (`/var/backups/japonyamuhasebe`), R2'de şifreli 14 günlük + 8 haftalık + 24 aylık kopya.
`BACKUP_S3_*` boşsa yedek **yalnızca sunucuda** kalır. `MAIL_API_KEY`, `MAIL_FROM` ve `ALERT_EMAIL` doluysa hata olunca ve
`BACKUP_WARN_GB` aşılınca e-posta gelir.

```bash
sudo bash deploy/backup.sh                             # elle yedek
systemctl list-timers japonyamuhasebe-backup.timer     # sıradaki zaman
journalctl -u japonyamuhasebe-backup -n 50             # son sonuç
sudo bash deploy/restore.sh <dosya>.sql.gz             # yalnızca boş kuruluma geri yükler
```

R2'den geri alma: `RESTIC_REPOSITORY=s3:<endpoint>/<bucket>`, `RESTIC_PASSWORD`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`
tanımlanıp `restic restore latest --target /tmp/geri`.

## 6. Başka web siteleri

`deploy/sites/ornek.caddy.example`. Yalnızca statik siteler. WordPress gibi sık saldırı alan yazılımları muhasebe verisiyle
aynı sunucuya kurma; ayrı bir küçük VPS kullan.
