#!/bin/sh
set -e

echo "=== Hearth Background Scheduler Worker ==="

python -c "
import os, time, socket
from urllib.parse import urlparse
db = os.getenv('DATABASE_URL', '')
if db.startswith(('postgres://', 'postgresql://')):
    u = urlparse(db)
    host = u.hostname or 'hearth-postgres'
    port = int(u.port or 5432)
    for _ in range(30):
        try:
            with socket.create_connection((host, port), timeout=2):
                break
        except OSError:
            time.sleep(2)
"

echo "[Worker] Waiting for migrations..."
for i in $(seq 1 30); do
    if python manage.py migrate --check >/dev/null 2>&1; then
        break
    fi
    sleep 3
done

exec python manage.py run_scheduler
