#!/usr/bin/env bash
# check-prazos-fatais.sh — prazos fatais nas próximas 48h via PostgreSQL
# Retorna JSON: {"prazos": [...], "count": N} ou {"prazos": [], "error": "..."}
set -euo pipefail

CONTAINER="controller_li-web-1"
NOW_UTC=$(date -u +"%Y-%m-%d %H:%M:%S")

RESULT=$(docker exec "$CONTAINER" python /app/manage.py shell -c "
import json
from django.utils import timezone
from datetime import timedelta
from tasks.models import Task

now = timezone.now()
deadline_end = now + timedelta(hours=48)

tasks = Task.objects.filter(
    date_deadline__gte=now,
    date_deadline__lte=deadline_end,
    completed_at__isnull=True
).select_related('lawsuit')

items = []
for t in tasks:
    items.append({
        'id': t.id,
        'titulo': t.title or '',
        'processo': t.lawsuit.number if t.lawsuit else '',
        'deadline_iso': t.date_deadline.isoformat() if t.date_deadline else '',
    })

print(json.dumps({'prazos': items, 'count': len(items)}))
" 2>&1) || {
    echo '{"prazos": [], "error": "DB unavailable"}'
    exit 0
}

# Verifica se o output é JSON válido
if echo "$RESULT" | python3 -c "import json,sys; json.load(sys.stdin)" 2>/dev/null; then
    echo "$RESULT"
else
    echo '{"prazos": [], "error": "DB unavailable"}'
fi
