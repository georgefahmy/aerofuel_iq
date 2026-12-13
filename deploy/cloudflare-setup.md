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
