# Deploying Chennai Serviceability on Hostinger

This guide takes the project from a zip file to a live HTTPS site on a Hostinger VPS.

**Application code is unchanged.** Everything added for Hostinger lives in the `hostinger/` folder, plus a generated `frontend/.env.production` that the deploy script creates. The serviceability rules, the 2 km threshold and every screen work exactly as before.

---

## 0. Which Hostinger plan

| Plan | Can host the full app? | Why |
|---|---|---|
| Shared web hosting | **Frontend only** | It can serve the static frontend when the API, database and Redis run elsewhere (for example, on Render). It cannot run this project's full backend stack. |
| **VPS (KVM) with Docker** | **Yes** | Full Linux server. The app runs as Docker containers. |

### 0.1 Shared hosting with a Render backend

For Hostinger shared hosting, build the frontend package on your PC and upload its contents. Keep the API on Render.

```powershell
powershell -ExecutionPolicy Bypass -File hostinger\build-shared-hosting.ps1 `
  -BackendApiUrl "https://YOUR-BACKEND.onrender.com/api/v1" `
  -GoogleBrowserKey "YOUR_RESTRICTED_BROWSER_KEY"
```

The script writes the generated site to `hostinger\shared-hosting-upload\`. Upload **the contents of that folder**, including the hidden `.htaccess`, to the Hostinger domain's document root. Set Render's backend `CORS_ORIGINS` to the exact HTTPS origin of the Hostinger site, and allow that origin in the browser key's HTTP referrer restriction.

After a frontend change, run the build command again and upload the new folder contents so Hostinger serves the updated bundle. Replacing the old asset files also avoids stale JavaScript being served by cache.

Size the VPS at least **4 vCPU, 8 GB RAM, 60 GB SSD**, as in `docs/05-deployment-runbook.md` section 1.1. A smaller plan can run a demo, but production needs the larger one.

Choose **Ubuntu 22.04 or 24.04**. If Hostinger offers a Docker template for the VPS, pick it. Otherwise install Docker in step 3.

---

## 1. Things to have ready

1. **A domain** you control (for example `serviceability.yourcompany.com`).
2. **Two Google Cloud API keys** in a dedicated production project:
   - **Server key** (`GOOGLE_MAPS_API_KEY`): enable Geocoding API, Places API (New) and Routes API. Set a daily quota cap. Do **not** add an HTTP-referrer restriction, because the calls come from the server.
   - **Browser key** (`VITE_GOOGLE_MAPS_API_KEY`): enable Maps JavaScript API only. Restrict it by HTTP referrer to `https://your-domain.com/*`. This key is visible in the browser by design, so the restriction matters.
3. **An SFTP or SSH client** such as FileZilla, or PowerShell's `scp`.

---

## 2. Create the VPS in hPanel

1. In hPanel, create a VPS with the plan and OS above.
2. Note the **IP address** and the **root password** (or add your SSH key).
3. Open the firewall for **22** (SSH), **80** (HTTP) and **443** (HTTPS). Do not open anything else. Postgres and Redis are not published publicly.

---

## 3. Point DNS at the server

In your DNS provider (Hostinger hPanel if the domain is there):

| Type | Name | Value |
|---|---|---|
| A | `serviceability` (or `@` for the root domain) | the VPS IP |

Wait until it resolves. From your PC:

```
nslookup serviceability.yourcompany.com
```

The result must show the VPS IP. **Do this before the first deploy.** The HTTPS certificate is issued only when DNS points to the server.

Connect over SSH and install Docker if your template did not include it:

```bash
ssh root@YOUR_VPS_IP
curl -fsSL https://get.docker.com | sh
docker compose version    # must print a version
sudo apt-get install -y unzip curl
```

---

## 4. Upload the project

On your PC, the upload package is **`chennai-serviceability-hostinger.zip`**. It contains the project without `.env`, `node_modules`, build output or the local demo database. It has no secrets.

Copy it to the server:

```powershell
scp chennai-serviceability-hostinger.zip root@YOUR_VPS_IP:/root/
```

On the server:

```bash
cd /root
unzip -q chennai-serviceability-hostinger.zip -d /opt
ls /opt/serviceability        # you should see docker-compose.yml and hostinger/
cd /opt/serviceability
```

(You can also upload the zip with SFTP and run the same `unzip` command.)

---

## 5. Configure `.env`

```bash
cp hostinger/.env.hostinger.example .env
chmod 600 .env
nano .env
```

Generate the secrets on the server:

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(64))"   # SECRET_KEY
python3 -c "import secrets; print(secrets.token_urlsafe(32))"   # POSTGRES_PASSWORD
```

Replace **every** line containing `REPLACE_`:

| Variable | Set to |
|---|---|
| `APP_DOMAIN` | your domain, e.g. `serviceability.yourcompany.com` (no `https://`) |
| `SECRET_KEY` | the 64-character value generated above |
| `CORS_ORIGINS` | `https://` plus your domain |
| `TRUSTED_HOSTS` | your domain, keeping `localhost,127.0.0.1` |
| `BOOTSTRAP_ADMIN_EMAIL` | your operations contact |
| `BOOTSTRAP_ADMIN_PASSWORD` | a strong password, 12+ characters. Change it after first login. |
| `POSTGRES_PASSWORD` | the 32-character value generated above |
| `GOOGLE_MAPS_API_KEY` | the server key |
| `VITE_GOOGLE_MAPS_API_KEY` | the browser key |

Do not edit the other lines unless you know why.

---

## 6. Deploy

From `/opt/serviceability`:

```bash
bash hostinger/deploy.sh
```

The script:

1. checks Docker and that `.env` has no placeholders and passes the production rules;
2. writes `frontend/.env.production` from your browser key;
3. builds the images (several minutes the first time);
4. starts PostgreSQL/PostGIS, Redis, the API, the frontend, nginx and Caddy;
5. waits until the API answers its health check, or prints the backend log and stops.

When it finishes, create the admin account and the warehouse. Run this **once**, after the first deploy:

```bash
docker compose -f docker-compose.yml -f hostinger/docker-compose.hostinger.yml exec backend python scripts/seed.py
```

This command deliberately does **not** add demo service locations. Load the real network later through the importer (section 4 of the runbook).

Open `https://your-domain.com` and sign in with `BOOTSTRAP_ADMIN_USERNAME` and the password you set.

---

## 7. Verify

| Check | Command | Expected |
|---|---|---|
| Site over HTTPS | open `https://your-domain.com` | login page, padlock shown |
| API health | `curl -fsS https://your-domain.com/health` | JSON with `"status":"ok"` |
| API docs are off | `curl -s -o /dev/null -w '%{http_code}\n' https://your-domain.com/api/v1/docs` | `404` |
| Metrics not public | `curl -s -o /dev/null -w '%{http_code}\n' https://your-domain.com/metrics` | `404` |
| Map shows | log in, open the dashboard | Google map loads (if blank, see troubleshooting) |
| Only 80/443 public | `ss -tlnp` on the server | 5432 and 6379 bound to 127.0.0.1 only |

---

## 8. Updating later

```bash
cd /opt/serviceability
bash scripts/backup.sh                     # back up the database first
# upload the new zip, unzip over the folder, keeping your .env
bash hostinger/deploy.sh
```

Do not delete the Docker volumes (`pgdata`, `caddydata`). `pgdata` holds the data. `caddydata` holds the certificates.

---

## 9. Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `deploy.sh` says placeholders remain | Edit `.env` and replace every `REPLACE_` value, then run it again. |
| `deploy.sh` says the backend did not become healthy | The log printed above names the cause. The most common is a weak `SECRET_KEY` or `POSTGRES_PASSWORD`, or a `$` in a password. |
| Browser shows a certificate error or the site does not load | DNS is not pointing at the VPS yet, or ports 80/443 are closed. Run `docker compose -f docker-compose.yml -f hostinger/docker-compose.hostinger.yml logs caddy`. |
| Login returns "Invalid host" or 400 | `TRUSTED_HOSTS` does not include the domain you are using (for example `www.`). Add it to `.env`, then `docker compose ... up -d`. |
| Map is blank or says the key is missing | `VITE_GOOGLE_MAPS_API_KEY` is wrong or its referrer restriction does not match `https://your-domain.com/*`. Fix it in Google Cloud, then run `bash hostinger/deploy.sh` again so the frontend rebuilds. |
| Route previews or geocoding fail | `GOOGLE_MAPS_API_KEY` is missing, the APIs are not enabled, or billing is off in Google Cloud. |
| Live dashboard updates do not appear | Check that the `redis` container is running: `docker compose ps`. |
| Server runs out of memory | Upgrade the VPS plan. Postgres and Redis use the most memory. |

Logs for any service: `docker compose -f docker-compose.yml -f hostinger/docker-compose.hostinger.yml logs -f backend`.

---

## Security reminders

- Never commit or share `.env`. It holds the database password, the secret key and the admin password.
- Keep SSH key-only if you can (`PasswordAuthentication no` in `/etc/ssh/sshd_config`).
- Set daily quota caps on both Google keys. Quotas are the only hard limit on spend.
- Change the bootstrap admin password after the first login.
