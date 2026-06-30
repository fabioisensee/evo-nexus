"""li-evo-health — system heartbeat para Evo CRM (li-prod audit, C3).

DEPRECATED (parcial) 2026-06-29: Evolution Go removido — LI usa Meta API oficial.
Probe "go" (evo.lopesisensee.com) e check_filter_keys_regression() foram removidos
porque dependiam exclusivamente do Evolution Go.

Probes restantes (VPS Hostinger LI):
- CRM API: https://api.lopesisensee.com  → liveness GET /health (200)
- CRM App: https://crm.lopesisensee.com  → liveness GET / (200)

Sem LLM (agent: system, max_turns: 0). Python puro. Sem dependência de
Claude CLI — máxima resiliência para guard-rail externo.

Estratégia:
- Probe a cada execução do heartbeat (default 15 min via wake_triggers)
- Status considerado UP = HTTP code < 500 (200, 401, 404, 406 todos provam que
  o servidor responde). Status DOWN = timeout, conexão recusada, ou 5xx.
- Estado persistido em dashboard/data/li_evo_health_state.json:
  consecutive_fail_crm, last_alert_ts
- Alerta Telegram disparado quando consecutive_fail >= FAIL_THRESHOLD (2) E
  o último alerta foi enviado há > ALERT_COOLDOWN_SECONDS (1800s = 30min)
- Idempotente: alertas repetidos suprimidos no cooldown
- Recovery: quando ambos sobem após estarem fail, manda 1 mensagem de recovery

Retorna dict compatível com heartbeat_runner.step8_persist:
  {status, alerts, checked, latencies, errors}
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Reaproveita Telegram + env loading do meta_watchdog
from meta_watchdog import _load_env_var, _send_telegram

WORKSPACE = Path(__file__).resolve().parent.parent.parent
STATE_FILE = WORKSPACE / "dashboard" / "data" / "li_evo_health_state.json"

PROBE_TIMEOUT_SECONDS = int(os.environ.get("LI_EVO_HEALTH_TIMEOUT", "10"))
FAIL_THRESHOLD = int(os.environ.get("LI_EVO_HEALTH_FAIL_THRESHOLD", "2"))
ALERT_COOLDOWN_SECONDS = int(os.environ.get("LI_EVO_HEALTH_ALERT_COOLDOWN", "1800"))
USER_AGENT = "EvoNexus-li-evo-health/1.0"

# Targets — apenas CRM (Evolution Go removido em 29/06/2026).
# Paths escolhidos via probe externo (2026-05-28 audit follow-up):
# - api.lopesisensee.com/health → 200 (Rails custom health endpoint)
# - crm.lopesisensee.com/ → 200 (SPA index)
TARGETS = [
    {"id": "crm-api",  "name": "Evo CRM API (LI)", "url": "https://api.lopesisensee.com/health"},
    {"id": "crm-app",  "name": "Evo CRM App (LI)", "url": "https://crm.lopesisensee.com/"},
]


def _load_state() -> dict[str, Any]:
    if not STATE_FILE.exists():
        return {"consecutive_fail": {}, "last_alert_ts": 0, "last_down_ids": []}
    try:
        return json.loads(STATE_FILE.read_text())
    except (json.JSONDecodeError, OSError):
        return {"consecutive_fail": {}, "last_alert_ts": 0, "last_down_ids": []}


def _save_state(state: dict[str, Any]) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2))
    tmp.replace(STATE_FILE)


def _probe(url: str) -> dict[str, Any]:
    """GET sem auth. UP = HTTP code < 500. Retorna dict com result."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT}, method="GET")
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=PROBE_TIMEOUT_SECONDS) as resp:
            ms = int((time.monotonic() - t0) * 1000)
            return {"up": True, "status": resp.status, "ms": ms, "error": None}
    except urllib.error.HTTPError as e:
        ms = int((time.monotonic() - t0) * 1000)
        # 4xx ainda significa "servidor respondeu" → UP
        # 5xx significa "servidor doente" → DOWN
        up = e.code < 500
        return {"up": up, "status": e.code, "ms": ms,
                "error": None if up else f"HTTP {e.code}"}
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        ms = int((time.monotonic() - t0) * 1000)
        reason = getattr(e, "reason", str(e))
        return {"up": False, "status": None, "ms": ms, "error": str(reason)}


def _format_alert(failures: list[dict[str, Any]]) -> str:
    lines = ["🚨 *li-evo-health: instância down*", ""]
    for f in failures:
        lines.append(
            f"• *{f['name']}* — `{f['url']}`\n"
            f"  consecutive_fail: {f['consecutive_fail']} · "
            f"last_status: {f['probe']['status']} · "
            f"latency: {f['probe']['ms']}ms · "
            f"err: `{f['probe']['error'] or '-'}`"
        )
    lines.append("")
    lines.append(f"_check at {datetime.now(timezone.utc).isoformat(timespec='seconds')}_")
    return "\n".join(lines)


def _format_recovery(recovered: list[str]) -> str:
    return (
        f"✅ *li-evo-health: recovery*\n\n"
        f"Instâncias voltaram após falha: {', '.join(recovered)}\n\n"
        f"_check at {datetime.now(timezone.utc).isoformat(timespec='seconds')}_"
    )


def run_watcher() -> dict[str, Any]:
    """Entry point invocado pelo heartbeat_runner._run_system_heartbeat."""
    state = _load_state()
    consecutive = state.get("consecutive_fail", {})
    last_alert_ts = state.get("last_alert_ts", 0)
    prev_down = set(state.get("last_down_ids", []))

    checked: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    now_ts = int(time.time())

    for target in TARGETS:
        probe = _probe(target["url"])
        tid = target["id"]
        if probe["up"]:
            consecutive[tid] = 0
        else:
            consecutive[tid] = consecutive.get(tid, 0) + 1

        entry = {
            "id": tid,
            "name": target["name"],
            "url": target["url"],
            "consecutive_fail": consecutive[tid],
            "probe": probe,
        }
        checked.append(entry)
        if not probe["up"] and consecutive[tid] >= FAIL_THRESHOLD:
            failures.append(entry)

    # Alerta com cooldown
    alerts_sent: list[str] = []
    cooldown_elapsed = (now_ts - last_alert_ts) >= ALERT_COOLDOWN_SECONDS
    if failures and cooldown_elapsed:
        msg = _format_alert(failures)
        if _send_telegram(msg):
            last_alert_ts = now_ts
            alerts_sent.append("down")

    # Recovery: ids que estavam down e agora estão up
    currently_down_ids = {f["id"] for f in failures}
    recovered_ids = prev_down - currently_down_ids
    if recovered_ids and not failures:
        recovered_names = [t["name"] for t in TARGETS if t["id"] in recovered_ids]
        if _send_telegram(_format_recovery(recovered_names)):
            alerts_sent.append("recovery")

    state.update({
        "consecutive_fail": consecutive,
        "last_alert_ts": last_alert_ts,
        "last_down_ids": list(currently_down_ids),
        "last_check_ts": now_ts,
    })
    _save_state(state)

    status = "fail" if failures else "ok"
    return {
        "status": status,
        "checked": checked,
        "alerts": alerts_sent,
        "summary": (
            f"{len([c for c in checked if c['probe']['up']])}/{len(checked)} UP, "
            f"{len(failures)} failure(s)"
        ),
    }


if __name__ == "__main__":
    # CLI manual para teste/debug
    print(json.dumps(run_watcher(), indent=2, default=str))
