# Deploying Jhaytermax

The shop has two parts:

| Part | Repo | What it is |
|---|---|---|
| **Backend** (API, admin, payments, emails) | `jhaytermax-backend` | Django |
| **Frontend** (the shop and the admin dashboard) | `jhaytermax-frontend` | Next.js |

Suggested addresses (replace `example.com` with your domain):

- Shop: `https://example.com` (and `www.example.com`)
- Backend API: `https://api.example.com`

Pick **one** of the two setups below.

| | A. Namecheap shared hosting | B. Namecheap VPS |
|---|---|---|
| Backend | cPanel "Setup Python App" + MySQL | gunicorn + nginx + PostgreSQL |
| Frontend | Vercel (free), domain stays at Namecheap | Node.js + pm2 on the same VPS |
| Effort | Low | Medium (you manage a Linux server) |

---

## A. Namecheap shared hosting (cPanel)

Shared hosting runs the Django backend well. Running the Next.js frontend on
shared hosting is unreliable (memory/process limits), so the frontend goes on
Vercel's free plan and your Namecheap domain points at it.

### A1. Backend on cPanel

1. **Subdomain:** cPanel > Domains > create `api.example.com`.
2. **SSL:** cPanel > SSL/TLS Status > run AutoSSL so `api.example.com` has HTTPS.
3. **Database:** cPanel > MySQL Databases:
   - create a database (e.g. `cpaneluser_jhaytermax`),
   - create a user with a strong password,
   - add the user to the database with **All privileges**.
4. **Code:** cPanel > Git Version Control > Create > clone
   `https://github.com/Pheebemi/jhaytermax-backend.git` into e.g.
   `/home/cpaneluser/jhaytermax-backend` (outside `public_html`).
5. **Python app:** cPanel > Setup Python App > Create Application
   (note: creating the app replaces `passenger_wsgi.py` with a placeholder; restore the
   repo's version afterwards with `git checkout passenger_wsgi.py` or by re-uploading it):
   - Python version: **3.11** (or the newest offered, 3.10+),
   - Application root: `jhaytermax-backend`,
   - Application URL: `api.example.com`,
   - Application startup file: `passenger_wsgi.py`,
   - Application entry point: `application`.

   Save, then copy the "Enter to the virtual environment" command shown at the top.
6. **Install:** cPanel > Terminal (or SSH), paste that command, then:
   ```bash
   cd ~/jhaytermax-backend
   pip install -r requirements.txt
   cp env-sample.txt .env
   nano .env          # fill in: SECRET_KEY, ALLOWED_HOSTS, CSRF_TRUSTED_ORIGINS,
                      # FRONTEND_URL, CORS_ALLOWED_ORIGINS, DATABASE_URL (mysql://...),
                      # email settings, PRIVATE_MEDIA_ROOT, BACKUP_DIR
   python manage.py migrate
   python manage.py collectstatic --noinput
   python manage.py createsuperuser     # e.g. Kellymax
   python manage.py check --deploy
   ```
   Set `MEDIA_ROOT` to the API site's public folder (e.g. `/home/cpaneluser/api.example.com/media`)
   so the web server serves product photos directly (Django doesn't serve them when DEBUG is off).
   Set `PRIVATE_MEDIA_ROOT` and `BACKUP_DIR` to folders **outside** `public_html`,
   e.g. `/home/cpaneluser/jhaytermax-private` and `/home/cpaneluser/jhaytermax-backups`.
7. **Restart:** Setup Python App > Restart (or `touch tmp/restart.txt`).
8. **Check:** open `https://api.example.com/admin/` and sign in.

**If every URL gives LiteSpeed's 404/Forbidden page** (the app works from the terminal):
- Folders must be `755` and files `644` (`find ~/jhaytermax-backend -type d -exec chmod 755 {} +`
  and the same with `-type f` / `644`); keep `.env` at `600`. Group-writable `775`/`664`
  files (common after unzipping an upload) are refused.
- Newer versions of the Python selector write extra `Deny from env=!CL_SELECTOR_DIR_RULES`
  and `RewriteRule ^ - [F]` lines into the subdomain's `.htaccess`. Reduce the Passenger block to:
  ```apache
  # DO NOT REMOVE. CLOUDLINUX PASSENGER CONFIGURATION BEGIN
  PassengerAppRoot "/home/cpaneluser/jhaytermax-backend"
  PassengerBaseURI "/"
  PassengerPython "/home/cpaneluser/virtualenv/jhaytermax-backend/3.12/bin/python"
  # DO NOT REMOVE. CLOUDLINUX PASSENGER CONFIGURATION END
  ```
  then `touch ~/jhaytermax-backend/tmp/restart.txt`. Clicking Save/Restart in "Setup Python App"
  may rewrite the file, so check it again afterwards.

### A2. Frontend on Vercel

1. Sign in at vercel.com with GitHub, **Add New Project**, import `jhaytermax-frontend`.
2. Environment variables (Settings > Environment Variables):
   ```
   NEXT_PUBLIC_API_BASE=https://api.example.com
   NEXT_PUBLIC_SITE_URL=https://example.com
   NEXT_PUBLIC_CONTACT_PHONE=+234...
   NEXT_PUBLIC_CONTACT_WHATSAPP=234...        (digits only)
   NEXT_PUBLIC_CONTACT_EMAIL=hello@example.com
   NEXT_PUBLIC_CONTACT_ADDRESS=...
   ```
3. Deploy. Then Settings > Domains > add `example.com` and `www.example.com`.
   Vercel shows the DNS records to add.
4. **Namecheap DNS:** Domain List > Manage > Advanced DNS. Add the records Vercel
   asked for (usually an `A` record `@ -> 76.76.21.21` and a `CNAME` `www -> cname.vercel-dns.com`).
   Leave the `api` record pointing at your cPanel server.

---

## B. Namecheap VPS (Ubuntu)

```bash
sudo apt update && sudo apt install -y python3-venv python3-dev postgresql nginx certbot python3-certbot-nginx git
curl -fsSL https://deb.nodesource.com/setup_20.x | sudo -E bash - && sudo apt install -y nodejs
sudo npm i -g pm2
```

**Database:**
```bash
sudo -u postgres psql -c "CREATE USER jhaytermax WITH PASSWORD 'strong-password';"
sudo -u postgres psql -c "CREATE DATABASE jhaytermax OWNER jhaytermax;"
```

**Backend:**
```bash
sudo mkdir -p /srv && cd /srv
git clone https://github.com/Pheebemi/jhaytermax-backend.git && cd jhaytermax-backend
python3 -m venv venv && . venv/bin/activate
pip install -r requirements.txt
cp env-sample.txt .env && nano .env     # DATABASE_URL=postgres://jhaytermax:...@localhost:5432/jhaytermax
python manage.py migrate && python manage.py collectstatic --noinput && python manage.py createsuperuser
```

`/etc/systemd/system/jhaytermax.service`:
```ini
[Unit]
Description=Jhaytermax API
After=network.target

[Service]
WorkingDirectory=/srv/jhaytermax-backend
ExecStart=/srv/jhaytermax-backend/venv/bin/gunicorn config.wsgi:application --bind 127.0.0.1:8000 --workers 3
Restart=always
User=www-data

[Install]
WantedBy=multi-user.target
```
```bash
sudo chown -R www-data:www-data /srv/jhaytermax-backend
sudo systemctl enable --now jhaytermax
```

**Frontend:**
```bash
cd /srv && git clone https://github.com/Pheebemi/jhaytermax-frontend.git && cd jhaytermax-frontend
cp .env.example .env.production && nano .env.production
npx pnpm install && npx pnpm build
pm2 start "npx pnpm start -p 3000" --name jhaytermax-web && pm2 save && pm2 startup
```

**nginx** (`/etc/nginx/sites-available/jhaytermax`, then link into `sites-enabled`):
```nginx
server {
    server_name api.example.com;
    client_max_body_size 20M;
    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    }
}
server {
    server_name example.com www.example.com;
    location / {
        proxy_pass http://127.0.0.1:3000;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```
```bash
sudo nginx -t && sudo systemctl reload nginx
sudo certbot --nginx -d example.com -d www.example.com -d api.example.com
```
**Namecheap DNS:** `A` records for `@`, `www` and `api` pointing at the VPS IP.

---

## Scheduled jobs (both setups)

cPanel > Cron Jobs, or `crontab -e` on the VPS. Use the virtualenv's Python
(cPanel shows its path on the Python App page, e.g. `/home/cpaneluser/virtualenv/jhaytermax-backend/3.11/bin/python`):

```cron
# Cancel orders not paid within UNPAID_ORDER_HOURS (returns stock), every hour
0 * * * *  cd ~/jhaytermax-backend && /path/to/venv/python manage.py cancel_unpaid_orders >> ~/cron-cancel.log 2>&1
# Daily backup of all data + uploads at 02:30 (keeps the newest 14)
30 2 * * * cd ~/jhaytermax-backend && /path/to/venv/python manage.py backup_store >> ~/cron-backup.log 2>&1
```
Download a backup from `BACKUP_DIR` now and then and keep it somewhere off the server.

## Paystack (when you're ready)

1. Paystack dashboard > Settings > API Keys & Webhooks.
2. Put `PAYSTACK_SECRET_KEY` / `PAYSTACK_PUBLIC_KEY` in the backend `.env`, restart.
3. Webhook URL: `https://api.example.com/api/payments/paystack/webhook/`.
4. Card payment then switches from "Coming soon" to available at checkout.

## Updating the live site

```bash
cd ~/jhaytermax-backend && git pull
pip install -r requirements.txt && python manage.py migrate && python manage.py collectstatic --noinput
# then restart: cPanel Restart button / `touch tmp/restart.txt` / `sudo systemctl restart jhaytermax`
```
Vercel redeploys the frontend automatically when the GitHub branch updates.

## Go-live checklist

- [ ] Fresh production database (never upload the development `db.sqlite3`).
- [ ] `python manage.py check --deploy` shows no critical warnings.
- [ ] Superuser created; sign in at `https://example.com/admin/login`.
- [ ] Payment settings: bank account added (First Bank 2049221246, Jhaytermax Limited).
- [ ] Delivery areas: states, areas and fees set.
- [ ] Categories and real products with photos added.
- [ ] Test order end to end: place order, upload receipt, approve, confirm emails arrive.
- [ ] Password reset email arrives (`/forgot-password`).
- [ ] Contact details shown on `/contact` and in the footer.
- [ ] Terms, privacy and refund pages reviewed (ideally by a lawyer).
- [ ] Cron jobs added and their logs show success the next day.
- [ ] After a week of working HTTPS, raise `SECURE_HSTS_SECONDS` to `31536000`.
