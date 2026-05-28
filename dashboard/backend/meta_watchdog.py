"""Meta-watchdog — guard-rail independente de AI.

Verifica se cada automação habilitada (heartbeats + rotinas) disparou dentro da
janela esperada. Envia alerta Telegram quando detecta gap. Não depende de Claude
CLI — Python puro para máxima resiliência.

Usado como system heartbeat (agent: system) no heartbeat_runner.
Expõe: run_watcher() → dict com 'status', 'alerts', 'checked'
"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

WORKSPACE = Path(__file__).resolve().parent.parent.parent
DB_PATH = WORKSPACE / "dashboard" / "data" / "evonexus.db"
ADW_LOGS_DIR = WORKSPACE / "ADWs" / "logs"

# ── Telegram ──────────────────────────────────────────────────────────────────

def _send_telegram(message: str) -> bool:
    """Envia mensagem Telegram ao Fabio. Retorna True se ok."""
    try:
        import requests  # type: ignore
        token = os.environ.get("TELEGRAM_BOT_TOKEN") or _load_env_var("TELEGRAM_BOT_TOKEN")
        chat_id = os.environ.get("TELEGRAM_CHAT_ID") or _load_env_var("TELEGRAM_CHAT_ID")
        if not token or not chat_id:
            print("[meta_watchdog] Telegram não configurado (sem TELEGRAM_BOT_TOKEN/CHAT_ID)", flush=True)
            return False
        resp = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": message, "parse_mode": "Markdown"},
            timeout=10,
        )
        return resp.status_code == 200
    except Exception as exc:
        print(f"[meta_watchdog] Telegram falhou: {exc}", flush=True)
        return False


def _load_env_var(key: str) -> str | None:
    """Carrega variável do .env se não estiver no ambiente."""
    env_file = WORKSPACE / ".env"
    if not env_file.exists():
        return None
    for line in env_file.read_text().splitlines():
        line = line.strip()
        if line.startswith(f"{key}=") and not line.startswith("#"):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    return None


# ── Verificação de heartbeats ─────────────────────────────────────────────────

def _check_heartbeats() -> list[dict[str, Any]]:
    """Verifica se cada heartbeat enabled rodou dentro de 2x o intervalo."""
    alerts: list[dict[str, Any]] = []
    now = datetime.now(timezone.utc)

    try:
        conn = sqlite3.connect(str(DB_PATH), timeout=10)
        conn.row_factory = sqlite3.Row
        heartbeats = conn.execute(
            "SELECT id, interval_seconds, enabled FROM heartbeats WHERE enabled = 1"
        ).fetchall()

        for hb in heartbeats:
            hb_id = hb["id"]
            interval_s = hb["interval_seconds"]
            grace = timedelta(seconds=interval_s * 2)  # tolerância = 2x o intervalo

            last_run = conn.execute(
                "SELECT started_at, status FROM heartbeat_runs "
                "WHERE heartbeat_id = ? ORDER BY started_at DESC LIMIT 1",
                (hb_id,),
            ).fetchone()

            if not last_run:
                alerts.append({
                    "type": "heartbeat",
                    "id": hb_id,
                    "severity": "alta",
                    "msg": f"Heartbeat `{hb_id}` nunca rodou desde que foi habilitado.",
                })
                continue

            last_ts_str = last_run["started_at"]
            last_ts = datetime.fromisoformat(last_ts_str.replace("Z", "+00:00"))
            gap = now - last_ts
            expected_max = grace

            if gap > expected_max:
                hours = round(gap.total_seconds() / 3600, 1)
                alerts.append({
                    "type": "heartbeat",
                    "id": hb_id,
                    "severity": "alta",
                    "msg": (
                        f"Heartbeat `{hb_id}` não roda há {hours}h "
                        f"(intervalo esperado: {interval_s // 3600}h, "
                        f"status último: {last_run['status']})."
                    ),
                })

        conn.close()
    except Exception as exc:
        alerts.append({
            "type": "error",
            "id": "heartbeat-check",
            "severity": "media",
            "msg": f"Erro ao checar heartbeats: {exc}",
        })

    return alerts


# ── Verificação de rotinas diárias ────────────────────────────────────────────

def _check_daily_routines() -> list[dict[str, Any]]:
    """Verifica se as rotinas daily habilitadas rodaram hoje."""
    alerts: list[dict[str, Any]] = []
    today = datetime.now().strftime("%Y-%m-%d")
    log_file = ADW_LOGS_DIR / f"{today}.jsonl"

    # Carregar config de rotinas
    routines_yaml = WORKSPACE / "config" / "routines.yaml"
    if not routines_yaml.exists():
        return alerts

    try:
        import yaml  # type: ignore
        with open(routines_yaml) as f:
            config = yaml.safe_load(f)
    except Exception as exc:
        alerts.append({
            "type": "error",
            "id": "routines-yaml",
            "severity": "media",
            "msg": f"Erro ao ler config/routines.yaml: {exc}",
        })
        return alerts

    # Routines que rodaram hoje (do log JSONL)
    ran_today: set[str] = set()
    if log_file.exists():
        for line in log_file.read_text().splitlines():
            if line.strip():
                try:
                    entry = json.loads(line)
                    run_name = entry.get("run", "")
                    rc = entry.get("returncode", -1)
                    if rc == 0:
                        ran_today.add(run_name)
                except Exception:
                    pass

    now = datetime.now()

    # Checar rotinas daily habilitadas
    for r in (config.get("daily") or []):
        if not r.get("enabled", True):
            continue
        name = r.get("name", r.get("script", "?"))
        # Rotinas com interval (não têm horário fixo) — pular
        if r.get("interval"):
            continue  # intervalo-based, não diárias fixas

        # Só alertar se o horário programado já passou — evita falsos positivos
        scheduled_time = r.get("time")
        if scheduled_time:
            try:
                h, m = map(int, scheduled_time.split(":"))
                scheduled_dt = now.replace(hour=h, minute=m, second=0, microsecond=0)
                if now < scheduled_dt:
                    continue  # Horário ainda não chegou — não é falha
            except (ValueError, AttributeError):
                pass  # Formato inválido — verificar mesmo assim

        if name not in ran_today:
            alerts.append({
                "type": "routine",
                "id": name,
                "severity": "alta",
                "msg": f"Rotina diária `{name}` não rodou hoje ({today}) — horário programado: {scheduled_time or 'indefinido'}.",
            })

    return alerts


# ── Verificação de logs ADVBOX (heurística sem Django) ────────────────────────

def _check_advbox_sync() -> list[dict[str, Any]]:
    """Verifica freshness do sync ADVBOX via docker exec no container apscheduler.

    Usa docker exec para consultar o PostgreSQL de dentro do container, evitando
    expor credenciais no ambiente EvoNexus. Fallback para SQLite legado se o
    container não estiver disponível (advbox_master.db sunset em ADR-011/012).
    """
    import json
    import subprocess

    alerts: list[dict[str, Any]] = []
    thresholds = {
        "last_sync_tasks": 3,      # dias
        "last_sync_lawsuits": 3,
        "last_sync_customers": 7,
        "last_sync_movements": 7,
    }

    meta: dict[str, str] = {}

    # Caminho canônico: consultar PostgreSQL via docker exec no apscheduler
    CONTAINER = "controller_li-apscheduler-1"
    script = (
        "from database.dal import _use_postgres, _pg_session; "
        "from sqlalchemy import text; import json; "
        "rows = []; "
        "use_pg = _use_postgres(); "
        "rows = [(r[0], r[1]) for r in _pg_session().__enter__().execute(text(\"SELECT key, value FROM meta WHERE key LIKE 'last_sync_%'\")).fetchall()] if use_pg else []; "
        "print(json.dumps(dict(rows)))"
    )
    # Versão mais simples e robusta
    script = """
import json
from database.dal import _use_postgres, _pg_session
from sqlalchemy import text
meta = {}
if _use_postgres():
    with _pg_session() as s:
        rows = s.execute(text("SELECT key, value FROM meta WHERE key LIKE 'last_sync_%'")).fetchall()
        meta = {r[0]: r[1] for r in rows}
print(json.dumps(meta))
"""
    try:
        result = subprocess.run(
            ["docker", "exec", "-w", "/app", CONTAINER, "python", "-c", script],
            capture_output=True, text=True, timeout=15,
        )
        if result.returncode == 0 and result.stdout.strip():
            # Pegar a última linha (ignora logs de conexão)
            last_line = [l for l in result.stdout.strip().splitlines() if l.strip().startswith("{")]
            if last_line:
                meta = json.loads(last_line[-1])
    except Exception as exc:
        # Fallback para SQLite legado
        db_path = Path("/home/fabioisensee/Projetos/Ativos/controller_li/advbox_master.db")
        if db_path.exists():
            try:
                conn = sqlite3.connect(str(db_path), timeout=5)
                rows = conn.execute("SELECT key, value FROM meta ORDER BY key").fetchall()
                meta = {k: v for k, v in rows}
                conn.close()
            except Exception:
                pass
        if not meta:
            alerts.append({
                "type": "error",
                "id": "advbox-check",
                "severity": "media",
                "msg": f"Erro ao checar meta ADVBOX (docker exec e sqlite fallback): {exc}",
            })
            return alerts

    today = datetime.now().date()
    for key, max_days in thresholds.items():
        val = meta.get(key, "")
        if not val:
            alerts.append({
                "type": "advbox",
                "id": key,
                "severity": "alta",
                "msg": f"ADVBOX sync `{key}` nunca registrado.",
            })
            continue
        try:
            last_date = datetime.fromisoformat(val[:10]).date()
            gap_days = (today - last_date).days
            if gap_days > max_days:
                alerts.append({
                    "type": "advbox",
                    "id": key,
                    "severity": "critica" if gap_days > 14 else "alta",
                    "msg": (
                        f"ADVBOX `{key}` defasado há {gap_days} dias "
                        f"(último: {last_date}, tolerância: {max_days}d)."
                    ),
                })
        except ValueError:
            pass

    return alerts


# ── Entry point ───────────────────────────────────────────────────────────────

def run_watcher() -> dict[str, Any]:
    """Ponto de entrada para o heartbeat_runner (system heartbeat)."""
    now_str = datetime.now().strftime("%d/%m/%Y %H:%M")
    print(f"[meta_watchdog] iniciando verificação às {now_str}", flush=True)

    all_alerts: list[dict] = []
    all_alerts.extend(_check_heartbeats())
    all_alerts.extend(_check_daily_routines())
    all_alerts.extend(_check_advbox_sync())

    criticas = [a for a in all_alerts if a.get("severity") == "critica"]
    altas    = [a for a in all_alerts if a.get("severity") == "alta"]
    total    = len(all_alerts)

    print(f"[meta_watchdog] {total} alertas: {len(criticas)} críticos, {len(altas)} altos", flush=True)

    if all_alerts:
        # Montar mensagem Telegram
        lines = [f"🚨 *Meta-Watchdog EvoNexus* — {now_str}\n"]
        if criticas:
            lines.append("*🔴 CRÍTICO*")
            for a in criticas:
                lines.append(f"• {a['msg']}")
        if altas:
            lines.append("\n*🟡 ALTO*")
            for a in altas:
                lines.append(f"• {a['msg']}")
        rest = [a for a in all_alerts if a.get("severity") not in ("critica", "alta")]
        if rest:
            lines.append(f"\n_+ {len(rest)} alerta(s) de severidade média_")
        lines.append(f"\n_Verificado {len(all_alerts)} item(s) | EvoNexus meta-watchdog_")

        msg = "\n".join(lines)
        sent = _send_telegram(msg)
        print(f"[meta_watchdog] Telegram {'enviado' if sent else 'falhou'}", flush=True)
    else:
        print("[meta_watchdog] Tudo OK — nenhum alerta", flush=True)

    return {
        "status": "ok" if not all_alerts else "alert",
        "alerts": all_alerts,
        "checked": {
            "heartbeats": len([a for a in all_alerts if a["type"] == "heartbeat"]),
            "routines": len([a for a in all_alerts if a["type"] == "routine"]),
            "advbox": len([a for a in all_alerts if a["type"] == "advbox"]),
        },
        "ts": datetime.now(timezone.utc).isoformat(),
    }


if __name__ == "__main__":
    result = run_watcher()
    print(json.dumps(result, indent=2, ensure_ascii=False))
