# Hosting AeroFuel IQ at `fuel.n890gf.com` Behind Cloudflare

## Target Architecture

- **DNS Record**: Proxied `CNAME` `fuel.n890gf.com` → `<your-tunnel-id>.cfargotunnel.com`
- **Cloudflare Tunnel (`n890gf-home`)**: Public hostname `fuel.n890gf.com` → `http://127.0.0.1:5009` directly on the Pi (`auth_mode: "public"`).
- **Container (`aerofuel-iq`)**: Bound to `127.0.0.1:5009` with `./data:/app/data` mounted for OurAirports CSVs, `airports_summary.json`, unified SQLite database `aerofuel.db`, and `aerofuel.log`.
- **Admin Insights & Sync Auth**: `deploy/deploy-pi.sh` mounts `$HOME/Documents/n890gf-home/data/.proxy_secret` into `/app/.proxy_secret:ro`, enabling `/api/admin/*` in the `n890gf-home` Admin Insights dashboard and protecting `/api/ourairports/sync` and `/api/airnav/sync`.

## Deploy / Update on the Pi

From your Mac in the project directory:

```sh
./deploy/deploy-pi.sh
```

To register or update the app card on `https://n890gf.com`:

```sh
./deploy/register-homepage.sh
```

## Cloudflare Edge Caching (`/api/airports`)

By default, Cloudflare treats `/api/airports` as `DYNAMIC` because it has no static file extension, meaning first-time visitors wait for the Raspberry Pi tunnel even with `Cache-Control: public, max-age=60, stale-while-revalidate=300`.

To serve `/api/airports` directly from Cloudflare's edge cache in ~50 ms:

1. Open **Cloudflare Dashboard** → domain **`n890gf.com`** → **Caching** → **Cache Rules** → **Create rule**.
2. Rule name: `Cache AeroFuel Airports Summary`
3. When incoming requests match (**All**):
   - **Hostname** `equals` `fuel.n890gf.com`
   - **URI Path** `equals` `/api/airports`
   - **Query String** `is empty` *(keeps `?reload=1` uncached)*
4. Cache eligibility: **Eligible for cache**
5. **Edge TTL**: **Use cache-control header if present, bypass cache if not**
6. **Browser TTL**: **Respect origin TTL**
7. Save & Deploy. Verify with `curl -sSI https://fuel.n890gf.com/api/airports | grep -i cf-cache-status` (`MISS` on first request, `HIT` afterward).
