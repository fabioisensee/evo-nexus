#!/usr/bin/env bash
# check-advbox-transacoes.sh — transações AdvBox com date_due hoje sem date_payment
# Retorna JSON: {"transacoes_pendentes": [...], "count": N} ou {"transacoes_pendentes": [], "error": "..."}
set -euo pipefail

CONTAINER="controller_li-web-1"
TODAY=$(date +%Y-%m-%d)

RESULT=$(docker exec "$CONTAINER" python /app/manage.py shell -c "
import json
from django.utils.timezone import now
from datetime import date

today = date.today()

try:
    from finances.models import AdvboxTransaction
    qs = AdvboxTransaction.objects.filter(
        date_due=today,
        date_payment__isnull=True
    )
    items = []
    for t in qs:
        items.append({
            'id': t.id,
            'amount': str(t.amount),
            'date_due': t.date_due.isoformat() if t.date_due else '',
        })
    print(json.dumps({'transacoes_pendentes': items, 'count': len(items)}))
except Exception as e:
    print(json.dumps({'transacoes_pendentes': [], 'error': str(e)}))
" 2>&1) || {
    echo '{"transacoes_pendentes": [], "error": "DB unavailable"}'
    exit 0
}

# Verifica se o output é JSON válido
if echo "$RESULT" | python3 -c "import json,sys; json.load(sys.stdin)" 2>/dev/null; then
    echo "$RESULT"
else
    echo '{"transacoes_pendentes": [], "error": "DB unavailable"}'
fi
