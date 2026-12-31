#!/usr/bin/env bash
# Deploy ultra/ (jackbase.me/leakscan, VPS :6767). Usage: deploy/push_ultra.sh <ssh-host>
# Refuses while a scan runs or waits: the queue lives in memory and a restart drops it.
set -euo pipefail
H="${1:?usage: deploy/push_ultra.sh <ssh-host>}"
R="${ULTRA_DIR:-/root/leakstream}"
cd "$(dirname "$0")/../ultra"

ssh "$H" "curl -sf http://127.0.0.1:6767/api/sessions" | python3 -c '
import json, sys
busy = [s["slug"] for s in json.load(sys.stdin) if s["state"] != "done"]
sys.exit("scans active, not deploying: " + ", ".join(busy) if busy else 0)'

echo "== backup"
ssh "$H" "set -e; test -f $R/.env; mkdir -p $R-backups; f=$R-backups/leakstream-\$(date -u +%Y%m%dT%H%M%SZ).tgz
  tar czf \$f --exclude='.env*' -C $R .; echo \"backup \$f\""

echo "== rsync + build"
rsync -az --exclude '.env*' --exclude __pycache__/ --exclude webscans/ --exclude .live_sessions/ --exclude exports/ \
  --exclude campaigns/ --exclude fixtures/ --exclude slugs_cache.json ./ "$H:$R/"
ssh "$H" "cd $R && LEAKSTREAM_PORT=6767 LIVE_TOKEN= MAX_LIVE_SCANS=20 docker compose -p leakstream up -d --build"

for _ in $(seq 1 30); do
  s="$(ssh "$H" "docker inspect -f '{{.State.Health.Status}}' leakstream-app" 2>/dev/null || true)"
  [ "$s" = healthy ] && break; sleep 3
done
echo "health: ${s:-unknown}"
[ "${s:-}" = healthy ]
c="$(ssh "$H" "curl -s -o /dev/null -w '%{http_code}' 'http://127.0.0.1:6767/asset?p=.env'")"
[ "$c" = 404 ] || { echo "/asset serves .env ($c)" >&2; exit 1; }
echo "deployed. rollback: tar xzf the backup above in $R, then the same docker compose command"
