#!/usr/bin/env bash
# check-sync-status.sh — verifica falhas de sync ADW relacionadas a LI hoje
# Retorna JSON: {"failed_syncs": [...], "sync_alert": bool}
set -euo pipefail

LOG_DIR="/home/fabioisensee/evonexus/ADWs/logs"
TODAY=$(date +%Y-%m-%d)
LOG_FILE="${LOG_DIR}/${TODAY}.jsonl"

if [ ! -f "$LOG_FILE" ]; then
    echo '{"failed_syncs": [], "sync_alert": false, "note": "log not found"}'
    exit 0
fi

python3 - <<'PYEOF'
import json
import sys
from pathlib import Path
from datetime import date

log_file = Path(f"/home/fabioisensee/evonexus/ADWs/logs/{date.today()}.jsonl")

if not log_file.exists():
    print(json.dumps({"failed_syncs": [], "sync_alert": False, "note": "log not found"}))
    sys.exit(0)

failed = []
for line in log_file.read_text().splitlines():
    line = line.strip()
    if not line:
        continue
    try:
        entry = json.loads(line)
    except json.JSONDecodeError:
        continue
    run = entry.get("run", "")
    returncode = entry.get("returncode")
    if "LI" in run and returncode is not None and returncode != 0:
        failed.append({
            "run": run,
            "timestamp": entry.get("timestamp", ""),
            "returncode": returncode,
        })

result = {
    "failed_syncs": failed,
    "sync_alert": len(failed) > 0,
}
print(json.dumps(result))
PYEOF
