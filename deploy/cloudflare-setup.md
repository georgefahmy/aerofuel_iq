# Hosting & Hardening AvGas Map at `avgas-map.com` Behind Cloudflare

## Target Architecture

- **DNS Record**: Proxied `CNAME` `avgas-map.com` (and optional `www.avgas-map.com`) → `<your-tunnel-id>.cfargotunnel.com`
- **Cloudflare Tunnel (`n890gf-home`)**: Public hostname `avgas-map.com` → `http://127.0.0.1:5009` directly on the Pi (`auth_mode: "public"`).
- **Optional Legacy Redirect**: In Cloudflare (`n890gf.com` → **Rules** → **Redirect Rules**), add a `301` redirect from `fuel.n890gf.com/*` → `https://avgas-map.com/${1}` so old bookmarks continue working seamlessly.
- **Container (`aerofuel-iq`)**: Runs as non-root `appuser` (UID `1000`, GID `1000`) with `read_only: true`, `cap_drop: [ALL]`, `no-new-privileges`, `mem_limit: 512m`, and `pids_limit: 128`. Bound strictly to `127.0.0.1:5009` with `./data:/app/data` mounted for OurAirports CSVs, `airports_summary.json`, unified SQLite database `aerofuel.db`, and rotating `aerofuel.log`.
- **Proxy Headers & IP Trust**: Gunicorn trusts forwarded headers only from loopback and Docker bridge (`--forwarded-allow-ips="127.0.0.1,::1,172.16.0.0/12"`), and Flask uses `ProxyFix` plus trusted-proxy validation for `CF-Connecting-IP`. Because port `5009` is bound to `127.0.0.1`, all external requests arrive exclusively via Cloudflare Tunnel (where Cloudflare overwrites `CF-Connecting-IP`).
- **Admin Insights & Sync Auth**: `deploy/deploy-pi.sh` mounts `$HOME/Documents/n890gf-home/data/.proxy_secret` into `/app/.proxy_secret:ro`, enabling `/api/admin/*` in the `n890gf-home` Admin Insights dashboard and strictly protecting `/api/ourairports/sync`, `/api/faa-nasr/sync`, `/api/airnav/sync`, and `/api/airnav/warmer/run`.

## Deploy / Update on the Pi

From your Mac in the project directory:

```sh
./deploy/deploy-pi.sh
```

To register or update the app card on `https://n890gf.com`:

```sh
./deploy/register-homepage.sh
```

---

## Cloudflare Edge Caching (`/api/airports`, Airport Detail & History)

By default, Cloudflare treats JSON API routes as `DYNAMIC` because they have no static file extension, meaning first-time visitors wait for the Raspberry Pi tunnel even when Flask emits public `Cache-Control` headers. Cloudflare Free plan includes up to 10 Cache Rules.

### Rule 1: `Cache AeroFuel Airports Summary` (`/api/airports`)

> **Important**: Do **not** restrict this rule to `Query String is empty` — otherwise any random query parameter (e.g., `?t=...` or `?foo=bar`) bypasses Cloudflare's edge cache and forces the Pi origin to serve the ~3 MB catalog on every request. Instead, ignore all query strings in the cache key.

1. Open **Cloudflare Dashboard** → domain **`avgas-map.com`** → **Caching** → **Cache Rules** → **Create rule**.
2. Rule name: `Cache AeroFuel Airports Summary`
3. When incoming requests match (**All**):
   - **Hostname** `equals` `avgas-map.com`
   - **URI Path** `equals` `/api/airports`
4. **Cache eligibility**: **Eligible for cache**
5. **Edge TTL**: **Use cache-control header if present, bypass cache if not**
6. **Browser TTL**: **Respect origin TTL**
7. **Cache Key** → **Query String**: **Ignore query string** *(prevents `?t=...` / arbitrary-query cache-busting DoS against the Pi; use Cloudflare Purge Cache or wait 60 s for updates)*
8. Save & Deploy. Verify with:
   ```sh
   curl -sSI https://avgas-map.com/api/airports | grep -i cf-cache-status
   ```
   (`MISS` on first request, `HIT` afterward — including for `/api/airports?test=1`).

### Rule 2: `Cache Anonymous Airport Detail & History` (`/api/airport/*` & `/api/airports/*/history`)

Flask emits `Cache-Control: public, max-age=60, stale-while-revalidate=30` on anonymous `200` responses for `/api/airport/<icao>` and `/api/airports/<icao>/history`, and `Cache-Control: private, no-store` whenever a pilot is signed in (or has quarantined personal reports). Caching anonymous lookups at the Cloudflare edge absorbs scraper bursts and repeat inspector clicks before they hit the Pi tunnel:

1. Open **Caching** → **Cache Rules** → **Create rule**.
2. Rule name: `Cache Anonymous Airport Detail & History`
3. When incoming requests match (**Edit expression**):
   ```text
   (http.host eq "avgas-map.com") and (
     starts_with(http.request.uri.path, "/api/airport/") or
     (starts_with(http.request.uri.path, "/api/airports/") and ends_with(http.request.uri.path, "/history"))
   ) and not (http.cookie contains "session=")
   ```
4. **Cache eligibility**: **Eligible for cache**
5. **Edge TTL**: **Use cache-control header if present, bypass cache if not**
6. **Browser TTL**: **Respect origin TTL**
7. *(Optional)* Create a separate rule for `/api/airport/` alone with **Query String: Ignore query string** if you want to neutralize arbitrary `?foo=bar` busting on detail lookups while keeping default query-string cache keys on `/api/airports/*/history` (which varies by `?days=` and `?fuel_type=`).
8. Verify anonymous responses return `cf-cache-status: HIT` on the second request and signed-in responses (with `session=` cookie) return `cf-cache-status: DYNAMIC` and `cache-control: private, no-store`.

*(Note: Successful `GET /api/route/plan` responses also emit `Cache-Control: public, max-age=60` and are backed by an in-process 256-entry, 5-minute LRU cache on the origin.)*

---

## Cloudflare WAF & Edge Hardening Checklist

Apply all rules below under **Cloudflare Dashboard** → **`avgas-map.com`** → **Security**.

### 1. WAF Rate-Limiting Rules (**Security** → **WAF** → **Rate limiting rules**)

#### Cloudflare Free Plan (1 Rate Limiting Rule — Live Configuration)

Cloudflare Free includes **1 WAF Rate Limiting Rule** (10-second counting period, 10-second block duration). Because `/api/airnav*` is strictly admin-only and already blocked at the WAF (see Section 2), dedicate the single Free-plan rule to public auth, feedback, route-planning, and community write endpoints:

- **Rule name**: `AeroFuel Public Auth & Write Rate Limit`
- **Expression**:
  ```text
  (http.host eq "avgas-map.com") and (
    starts_with(http.request.uri.path, "/api/auth/") or
    http.request.uri.path eq "/api/feedback" or
    starts_with(http.request.uri.path, "/api/route/plan") or
    starts_with(http.request.uri.path, "/fbo/update/") or
    (starts_with(http.request.uri.path, "/api/airports/") and (
      ends_with(http.request.uri.path, "/report-price") or
      ends_with(http.request.uri.path, "/confirm-price") or
      ends_with(http.request.uri.path, "/fbo-comments")
    ))
  )
  ```
- **When rate exceeds**: **15 requests** per **10 seconds** (with the same **IP**) → **Block** (10 seconds).
- **App-side Defense in Depth (long-window & IPv6 `/64` enforcement)**: Flask backs this edge rule with IPv6 `/64`-normalized, SQLite-backed rate limits across auth/OTP/login lockout, feedback (+ content-hash dedup & bounded mail queue), price reports/confirmations, FBO comments, global outbound SMTP hourly/daily budgets (`smtp_outbound_log`), SQLite-backed scanner shield bans (`scanner_shield_state`), bounded LRU throttles on `/api/route/plan` (`30 req/min`) and `/api/airport/*` + `/history` (`120 req/min`, configurable via `AEROFUEL_DETAIL_RATE_LIMIT_PER_MIN`), and fail-closed Cloudflare Turnstile verification.

*(Optional Pro/Business upgrade: split into separate longer-window rules for `/api/auth/` at 10 req/min, community writes + `/api/feedback` at 10 req/5 min, `/api/route/plan` at 20 req/min, and `/fbo/update/` at 10 req/5 min.)*

### 2. Lock Down Admin & Maintenance Paths (Cloudflare Access + WAF)

- **Admin UI (`/admin/*` and `/api/admin/*`)**:
  - **Recommended**: Protect `avgas-map.com/admin*` and `avgas-map.com/api/admin*` with a **Cloudflare Zero Trust Access** Self-Hosted Application restricted to the owner's email/IdP.
  - **Alternative (if Admin Insights is only viewed via `n890gf-home`)**: `n890gf-home` queries `http://127.0.0.1:5009/api/admin` locally on the Pi (`deploy/register-homepage.sh`), so you can **Block** external requests to `/api/admin/*` at the Cloudflare WAF if you don't use `/admin/fbos` or admin Inspector refreshes over the public internet.
- **Maintenance, AirNav Proxy & Legacy Endpoints**: Create a **WAF Custom Rule** (`Block`) for `http.host eq "avgas-map.com"` matching:
  ```text
  (http.host eq "avgas-map.com") and (
    http.request.uri.path eq "/api/airnav" or
    starts_with(http.request.uri.path, "/api/airnav/") or
    http.request.uri.path in {
      "/api/ourairports/sync"
      "/api/faa-nasr/sync"
      "/api/fuel-prices"
    }
  )
  ```
  - This blocks `/api/airnav`, `/api/airnav/health`, `/api/airnav/sync`, `/api/airnav/warmer/run`, `/api/airnav/route`, `/api/ourairports/sync`, `/api/faa-nasr/sync`, and `/api/fuel-prices` at the Cloudflare edge.
  - Both `/api/airnav` and `/api/airnav/health` are strictly admin-only (`403` for non-admins in Flask) and are never called by public visitors. Trigger sync/warmer/health checks locally on the Pi via `127.0.0.1:5009` (or use `POST /api/admin/airports/<icao>/refresh` as a signed-in admin).

### 3. WAF Custom Rule: Block Recon & Scanner Paths at the Edge

Block common automated vulnerability and SPA/API config scanners before they traverse the Cloudflare Tunnel or pollute `aerofuel.log` (**Security** → **WAF** → **Custom rules** → **Create rule**):

- **Rule name**: `Block AeroFuel Recon & Scanner Probes`
- **Action**: **Block**
- **Expression**:
  ```text
  (http.host eq "avgas-map.com") and (
    starts_with(lower(http.request.uri.path), "/.env") or
    starts_with(lower(http.request.uri.path), "/.git") or
    starts_with(lower(http.request.uri.path), "/.vite/") or
    starts_with(lower(http.request.uri.path), "/wp-admin") or
    starts_with(lower(http.request.uri.path), "/wp-login") or
    starts_with(lower(http.request.uri.path), "/wp-content") or
    starts_with(lower(http.request.uri.path), "/phpmyadmin") or
    starts_with(lower(http.request.uri.path), "/actuator") or
    starts_with(lower(http.request.uri.path), "/config.") or
    starts_with(lower(http.request.uri.path), "/swagger") or
    lower(http.request.uri.path) in {
      "/api/config.json"
      "/api/env.js"
      "/openapi.json"
      "/swagger.json"
      "/v2/api-docs"
      "/v3/api-docs"
      "/api-docs"
      "/config.json"
      "/config.js"
      "/firebase-config.json"
      "/runtime-config.json"
      "/runtime-config.js"
      "/env.json"
      "/env.js"
      "/env-config.js"
      "/settings.json"
      "/package.json"
      "/asset-manifest.json"
      "/ngsw.json"
      "/llms.txt"
      "/.well-known/openid-configuration"
      "/.well-known/oauth-authorization-server"
      "/xmlrpc.php"
      "/server-status"
    } or
    ends_with(lower(http.request.uri.path), ".php") or
    ends_with(lower(http.request.uri.path), ".asp") or
    ends_with(lower(http.request.uri.path), ".aspx") or
    ends_with(lower(http.request.uri.path), ".jsp") or
    ends_with(lower(http.request.uri.path), ".sql") or
    ends_with(lower(http.request.uri.path), ".bak")
  )
  ```

### 4. Bot Protection, SSL/TLS & Security Headers

- **Security** → **Bots**:
  - Enable **Bot Fight Mode** (or **Super Bot Fight Mode** on Pro+) to curb automated scrapers and headless cloud scanners.
  - Enable **Block AI Bots / AI Scrapers and Crawlers** (available on Cloudflare Free) — Cloudflare blocks known AI training crawlers at the edge even if they ignore `/robots.txt`.
- **SSL/TLS** → **Edge Certificates**:
  - Enable **Always Use HTTPS**.
  - Set **Minimum TLS Version** to **TLS 1.2** and enable **TLS 1.3**.
  - Enable **Automatic HTTPS Rewrites**.
  - Enable **HTTP Strict Transport Security (HSTS)**: `Max-Age: 12 months (31536000)`, `Include subdomains`, `No-Sniff Header: On`.
- **Defense-in-Depth Headers**: Flask sets `Content-Security-Policy`, `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy`, `Permissions-Policy`, and `Strict-Transport-Security` directly; optionally mirror `X-Content-Type-Options` and `X-Frame-Options` in a Cloudflare **Response Header Transform Rule** for cached/error responses.

### 5. Cloudflare Turnstile Bot Verification (Public Write / Auth Endpoints)

AvGas Map supports fail-closed server-side Cloudflare Turnstile verification (`aerofuel/turnstile.py`) on its four public unauthenticated write/SMTP-triggering endpoints:
- `POST /api/auth/register` (`action="register"`)
- `POST /api/auth/forgot-password` (`action="forgot_password"`)
- `POST /api/feedback` (`action="feedback"`)
- `POST /api/airports/<icao>/confirm-price` (`action="confirm_price"`)

Configure these environment variables in `/media/georgefahmy/SSD1/apps/avgas_map/.env` on the Pi (mode `600`):

```dotenv
TURNSTILE_SITE_KEY=<your-production-turnstile-site-key>
TURNSTILE_SECRET=<your-production-turnstile-secret-key>
TURNSTILE_HOSTNAMES=avgas-map.com,www.avgas-map.com
```

- **Never include `localhost` or `127.0.0.1` in production `TURNSTILE_HOSTNAMES`.** Use a separate Cloudflare Turnstile test widget/keypair (or omit all `TURNSTILE_*` variables) for local development.
- Verification fails closed whenever `TURNSTILE_SECRET`, `TURNSTILE_SITE_KEY`, or `TURNSTILE_REQUIRED=true` is set: missing secrets, missing `TURNSTILE_HOSTNAMES`, action/hostname mismatches, replayed tokens, or upstream `siteverify` failures return HTTP `403` (`code: "turnstile_failed"`) before rate limits, DB writes, password hashing, or SMTP.
- Because Flask forwards the validated `CF-Connecting-IP` header as `remoteip`, Cloudflare Turnstile receives the true client IP behind the Cloudflare Tunnel.

---

## Pi Host Secrets & Permissions Checklist

Before or after deploying to the Raspberry Pi:

1. **Ensure strong secrets in `/media/georgefahmy/SSD1/apps/avgas_map/.env`** (mode `600`, stored on the mounted NVMe SSD rather than the SD card):
   - `AEROFUEL_SECRET_KEY` — 64-char random hex (`python3 -c "import secrets; print(secrets.token_hex(32))"`)
   - `AEROFUEL_COOKIE_SECURE=true`
   - `AEROFUEL_ADMIN_EMAILS=<owner-email>`
   - `AEROFUEL_PUBLIC_BASE_URL=https://avgas-map.com`
   - `TURNSTILE_SITE_KEY`, `TURNSTILE_SECRET`, `TURNSTILE_HOSTNAMES=avgas-map.com,www.avgas-map.com` *(production domains only — never `localhost` or `127.0.0.1`)*
2. **Verify `data/` ownership when migrating from an older root container**:
   - The container now runs as UID `1000` (`appuser`). If an earlier deployment created root-owned files in `/media/georgefahmy/SSD1/apps/avgas_map/data/`, run once on the Pi:
     ```sh
     sudo chown -R 1000:1000 /media/georgefahmy/SSD1/apps/avgas_map/data
     chmod 750 /media/georgefahmy/SSD1/apps/avgas_map/data
     chmod 600 /media/georgefahmy/SSD1/apps/avgas_map/.env /media/georgefahmy/SSD1/apps/avgas_map/data/aerofuel.db* /media/georgefahmy/SSD1/apps/avgas_map/data/aerofuel.log* /media/georgefahmy/SSD1/apps/avgas_map/data/.secret_key 2>/dev/null || true
     ```
3. **Verify no direct origin exposure**:
   - Confirm `docker compose ps` shows `127.0.0.1:5009->5009/tcp` (never `0.0.0.0:5009`) and `sudo ufw status` does not allow port `5009` from LAN/WAN.
4. **Daily Online SQLite Backups (SSD + FahmyCloud Mirror)**:
   - Install a daily cron entry (`crontab -e`) on the Pi so live WAL-mode `aerofuel.db` is snapshotted via `sqlite3.Connection.backup()`, verified with `PRAGMA quick_check`, gzipped, retained for 14 days on `/media/georgefahmy/SSD1/backups/avgas_map`, and mirrored to `/mnt/fahmycloud/Toshiba/backups/avgas_map`:
     ```cron
     15 3 * * * /bin/bash /media/georgefahmy/SSD1/apps/avgas_map/deploy/backup-db.sh >> /media/georgefahmy/SSD1/backups/avgas_map/backup.log 2>&1
     ```
