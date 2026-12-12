#!/usr/bin/env bash
set -euo pipefail

HOST="${1:-pi}"

echo "Registering AeroFuel IQ inside n890gf-home container on ${HOST}..."
ssh "${HOST}" "docker exec -i n890gf-home python3 -" <<'PY'
import json
import os
import tempfile

apps_path = "/data/apps.json"
entry = {
    "id": "fuel",
    "name": "AeroFuel IQ",
    "url": "https://fuel.n890gf.com",
    "description": "US airport avgas fuel price radar, FBO lookup, and route fuel optimizer.",
    "icon": "compass",
    "health_url": "http://127.0.0.1:5009/api/health",
    "admin_url": "http://127.0.0.1:5009/api/admin",
    "auth_mode": "public",
}

with open(apps_path, "r", encoding="utf-8") as f:
    data = json.load(f)

public_list = data.setdefault("public", [])
existing = next((item for item in public_list if item.get("id") == "fuel"), None)
if existing is not None:
    existing.update(entry)
    action = "updated"
else:
    public_list.append(entry)
    action = "added"

parent = os.path.dirname(apps_path)
fd, tmp_path = tempfile.mkstemp(prefix=".apps.", suffix=".json", dir=parent)
try:
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    os.chmod(tmp_path, 0o600)
    os.replace(tmp_path, apps_path)
except Exception:
    if os.path.exists(tmp_path):
        os.unlink(tmp_path)
    raise

print(f"AeroFuel IQ {action} in {apps_path}.")
PY

echo "Verifying https://n890gf.com/api/public..."
curl -fsS "https://n890gf.com/api/public" | grep -q '"id": *"fuel"'
echo "Verified: AeroFuel IQ is live on https://n890gf.com!"
