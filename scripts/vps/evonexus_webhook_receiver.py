#!/usr/bin/env python3
"""
evonexus_webhook_receiver.py — Receptor de webhook conversation_created do Evo CRM.

Bind: 127.0.0.1:8910
Auth: header X-Webhook-Secret: <WEBHOOK_SECRET> (preferencial — não vaza em log).
      Fallback retrocompatível: ?secret=<WEBHOOK_SECRET> na query string.
      Rejeita 401 se ausente/inválido. Comparação em tempo constante.
Processamento: async em thread — responde 200 imediato, enriquece depois.

Fluxo por conversa nova:
  1. Extrai contato do payload (meta.sender)
  2. Idempotência: ignora se label cliente-advbox ou cliente-novo já existe
  3. Busca no AdvBox (fone → nome → email)
  4. Achou → label cliente-advbox + nota de perfil
  5. Não achou → label cliente-novo
  6. Adiciona conversa ao pipeline (R3/R4):
       cliente-advbox → estágio "Ativo"      (stage_id 634f9302-7aed-4655-bb0b-8418df68a430)
       cliente-novo   → estágio "Novo Contato" (stage_id f7b8f2a8-6130-465d-a26f-cde97331e22c)
     Idempotência: API retorna BUSINESS_RULE_VIOLATION se já existe — absorve sem erro.

Deps: Python 3.6+, requests (pip3 install requests)

Env vars (em /opt/evo-crm-hooks/.env):
  WEBHOOK_SECRET    — gerado com openssl rand -hex 32
  EVO_CRM_API_TOKEN — token permanente do CRM (header api-access-token)
  ADVBOX_TOKEN      — token da API AdvBox
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import re
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

# ── logging ───────────────────────────────────────────────────────────────────

LOG_FILE = "/var/log/evonexus-webhook.log"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(LOG_FILE),
    ],
)
log = logging.getLogger("webhook")


# ── env ───────────────────────────────────────────────────────────────────────

def _load_dotenv(path: str = "/opt/evo-crm-hooks/.env") -> None:
    p = Path(path)
    if not p.exists():
        return
    with open(p) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip().strip('"').strip("'")
            if k and k not in os.environ:
                os.environ[k] = v


_load_dotenv()

WEBHOOK_SECRET    = os.environ.get("WEBHOOK_SECRET", "")
EVO_CRM_API_TOKEN = os.environ.get("EVO_CRM_API_TOKEN", "")
ADVBOX_TOKEN      = os.environ.get("ADVBOX_TOKEN", "")
CRM_INTERNAL_URL  = "http://127.0.0.1:3030"

# IDs do pipeline "Clientes — Escritório LI"
PIPELINE_ID          = "ee784d8b-26bd-4e3b-b566-b9920739fad4"
STAGE_ATIVO          = "634f9302-7aed-4655-bb0b-8418df68a430"
STAGE_NOVO_CONTATO   = "f7b8f2a8-6130-465d-a26f-cde97331e22c"

# ── HTTP session compartilhada ────────────────────────────────────────────────

try:
    import requests as _req
    _SESSION: _req.Session | None = _req.Session()
except ImportError:
    _SESSION = None


# ── AdvBox client ─────────────────────────────────────────────────────────────

ADVBOX_BASE = "https://app.advbox.com.br/api/v1"
_RATE_SLEEP  = 2.1  # conservador: 30 req/min → 2s/req


def _advbox_get(path: str, params: dict | None = None) -> dict | list | None:
    if _SESSION is None:
        log.error("requests não instalado — AdvBox indisponível")
        return None
    headers = {"Authorization": f"Bearer {ADVBOX_TOKEN}"}
    try:
        r = _SESSION.get(f"{ADVBOX_BASE}/{path}", params=params, headers=headers, timeout=30)
        if r.status_code == 429:
            log.warning("AdvBox rate limit — aguardando 15s")
            time.sleep(15)
            r = _SESSION.get(f"{ADVBOX_BASE}/{path}", params=params, headers=headers, timeout=30)
        if r.ok:
            return r.json()
        log.warning("AdvBox %s → %s", path, r.status_code)
        return None
    except Exception as exc:
        log.error("AdvBox request error: %s", exc)
        return None


def _normalize_phone(phone: str) -> list[str]:
    digits = re.sub(r"\D", "", phone or "")
    variants = [digits]
    if digits.startswith("55") and len(digits) > 10:
        variants.append(digits[2:])
    elif len(digits) in (10, 11):
        variants.append("55" + digits)
    return [v for v in variants if len(v) >= 8]


def advbox_find_customer(phone: str = "", name: str = "", email: str = "") -> dict | None:
    """Busca cliente no AdvBox: fone → nome → email. Retorna dict ou None."""
    # 1. Por telefone
    if phone:
        for variant in _normalize_phone(phone):
            time.sleep(_RATE_SLEEP)
            r = _advbox_get("customers", params={"cellphone": variant, "limit": 5})
            data: list = []
            if isinstance(r, dict):
                data = r.get("data", [])
            elif isinstance(r, list):
                data = r
            if data:
                return data[0]

    # 2. Por nome (pelo menos 2 palavras para evitar falsos positivos)
    if name:
        words = name.strip().split()
        for n in range(min(3, len(words)), 0, -1):
            search = " ".join(words[:n])
            if len(search) < 3:
                continue
            time.sleep(_RATE_SLEEP)
            r = _advbox_get("customers", params={"name": search, "limit": 10})
            data = []
            if isinstance(r, dict):
                data = r.get("data", [])
            elif isinstance(r, list):
                data = r
            for c in data:
                rname = c.get("name", "").upper()
                if any(w.upper() in rname for w in words if len(w) > 3):
                    return c

    # 3. Por email
    if email and "@" in email:
        time.sleep(_RATE_SLEEP)
        r = _advbox_get("customers", params={"limit": 100})
        data = []
        if isinstance(r, dict):
            data = r.get("data", [])
        elif isinstance(r, list):
            data = r
        for c in data:
            if c.get("email", "").lower() == email.lower():
                return c

    return None


def _build_note(customer: dict) -> str:
    lines = ["**AdvBox — dados encontrados**\n"]
    lines.append(f"- **ID AdvBox:** {customer.get('id','')}")
    lines.append(f"- **Nome:** {customer.get('name','')}")
    if customer.get("identification"):
        lines.append(f"- **CPF/CNPJ:** {customer['identification']}")
    if customer.get("cellphone"):
        lines.append(f"- **Celular:** {customer['cellphone']}")
    if customer.get("phone"):
        lines.append(f"- **Telefone:** {customer['phone']}")
    if customer.get("email"):
        lines.append(f"- **Email:** {customer['email']}")
    if customer.get("occupation"):
        lines.append(f"- **Profissão:** {customer['occupation']}")
    if customer.get("birthdate"):
        lines.append(f"- **Nascimento:** {customer['birthdate']}")
    if customer.get("city"):
        lines.append(f"- **Cidade:** {customer['city']}/{customer.get('state','')}")
    if customer.get("notes"):
        lines.append(f"- **Obs:** {customer['notes']}")
    return "\n".join(lines)


# ── CRM client (interno, header com hífen) ────────────────────────────────────

def _crm(method: str, path: str, body: dict | None = None) -> dict:
    headers = {"api-access-token": EVO_CRM_API_TOKEN, "Content-Type": "application/json"}
    url = f"{CRM_INTERNAL_URL}/api/v1/{path}"

    if _SESSION is not None:
        try:
            if method == "GET":
                r = _SESSION.get(url, headers=headers, timeout=15)
            else:
                r = _SESSION.request(method, url, json=body, headers=headers, timeout=15)
            if r.ok:
                return r.json() if r.content else {}
            return {"error": r.status_code, "body": r.text[:300]}
        except Exception as exc:
            return {"error": str(exc)}
    else:
        import urllib.request as _u
        data = json.dumps(body).encode() if body else None
        req = _u.Request(url, data=data, method=method, headers=headers)
        try:
            with _u.urlopen(req) as r:
                raw = r.read()
                return json.loads(raw) if raw else {}
        except Exception as exc:
            return {"error": str(exc)}


def crm_get_contact_labels(contact_id: str) -> list[str]:
    r = _crm("GET", f"contacts/{contact_id}/labels")
    if isinstance(r, dict):
        payload = r.get("payload", r.get("data", {}).get("payload", []))
        if isinstance(payload, list):
            return payload
    return []


def crm_set_contact_labels(contact_id: str, labels: list[str]) -> dict:
    return _crm("POST", f"contacts/{contact_id}/labels", {"labels": labels})


def crm_add_contact_note(contact_id: str, content: str) -> dict:
    return _crm("POST", f"contacts/{contact_id}/notes", {"content": content})


def crm_pipeline_add(conversation_id: str, stage_id: str) -> dict:
    """Adiciona conversa ao pipeline no estágio indicado. Idempotente: absorve BUSINESS_RULE_VIOLATION."""
    r = _crm("POST", f"pipelines/{PIPELINE_ID}/pipeline_items", {
        "type": "conversation",
        "item_id": conversation_id,
        "pipeline_stage_id": stage_id,
    })
    # Se já existe item ativo no pipeline a API retorna BUSINESS_RULE_VIOLATION — não é erro
    if isinstance(r, dict) and r.get("error") == "BUSINESS_RULE_VIOLATION":
        log.info("[pipeline] conversa %s já tem item ativo — idempotente", conversation_id)
        return {"idempotent": True}
    return r


def crm_pipeline_check(conversation_id: str) -> bool:
    """Retorna True se a conversa já tem pipeline_item ativo."""
    r = _crm("GET", f"pipelines/by_conversation/{conversation_id}")
    if isinstance(r, dict):
        data = r.get("data", r.get("payload", {}))
        if data and isinstance(data, dict) and data.get("id"):
            return True
        if data and isinstance(data, list) and len(data) > 0:
            return True
    return False


# ── enrichment ────────────────────────────────────────────────────────────────

ENRICH_LABELS = {"cliente-advbox", "cliente-novo"}


def enrich_contact(contact_id: str, conversation_id: str, name: str, phone: str,
                   email: str, conv_display_id: str) -> None:
    log.info("[conv %s] iniciando enriquecimento contact_id=%s name=%r phone=%r",
             conv_display_id, contact_id, name, phone)

    # Idempotência: checar labels existentes
    current = set(crm_get_contact_labels(contact_id))
    already_enriched = bool(current & ENRICH_LABELS)

    if not already_enriched:
        customer = advbox_find_customer(phone=phone, name=name, email=email)
        new_labels = current - {"novo-contato"}

        if customer:
            new_labels.add("cliente-advbox")
            note = _build_note(customer)
            log.info("[conv %s] AdvBox encontrou: %s (id=%s)", conv_display_id,
                     customer.get("name"), customer.get("id"))
            crm_add_contact_note(contact_id, note)
            crm_set_contact_labels(contact_id, list(new_labels))
            log.info("[conv %s] nota adicionada + labels: %s", conv_display_id, sorted(new_labels))
            label_resultado = "cliente-advbox"
        else:
            new_labels.add("cliente-novo")
            log.info("[conv %s] não encontrado no AdvBox — cliente-novo", conv_display_id)
            crm_set_contact_labels(contact_id, list(new_labels))
            log.info("[conv %s] labels: %s", conv_display_id, sorted(new_labels))
            label_resultado = "cliente-novo"
    else:
        log.info("[conv %s] idempotência: label já existe %s", conv_display_id,
                 current & ENRICH_LABELS)
        # Determina resultado para pipeline mesmo em caso idempotente
        label_resultado = "cliente-advbox" if "cliente-advbox" in current else "cliente-novo"

    # R3/R4: adicionar ao pipeline
    _add_to_pipeline(conversation_id, label_resultado, conv_display_id)


def _add_to_pipeline(conversation_id: str, label_resultado: str, conv_display_id: str) -> None:
    """Adiciona a conversa ao pipeline no estágio correto. Idempotente."""
    if label_resultado == "cliente-advbox":
        stage_id = STAGE_ATIVO
        stage_name = "Ativo"
    else:
        stage_id = STAGE_NOVO_CONTATO
        stage_name = "Novo Contato"

    log.info("[conv %s] adicionando ao pipeline — estágio %s", conv_display_id, stage_name)
    r = crm_pipeline_add(conversation_id, stage_id)

    if r.get("idempotent"):
        log.info("[conv %s] pipeline: item já existia — sem alteração", conv_display_id)
    elif r.get("error"):
        log.error("[conv %s] pipeline: erro ao adicionar — %s", conv_display_id, r)
    else:
        log.info("[conv %s] pipeline: adicionado com sucesso ao estágio %s", conv_display_id, stage_name)


# ── HTTP handler ──────────────────────────────────────────────────────────────

class WebhookHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):  # silencia log de acesso padrão do stdlib
        pass

    def _send(self, code: int, body: str = "") -> None:
        data = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self._send(200, "ok")

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != "/webhooks/evonexus":
            self._send(404, "not found")
            return

        # Auth: prefer the X-Webhook-Secret header (keeps the secret OUT of the URL
        # and therefore out of nginx/proxy access logs). The ?secret=... query string
        # remains accepted for backward compatibility until the sender is migrated.
        # Comparison is constant-time to avoid timing oracles.
        header_secret = self.headers.get("X-Webhook-Secret", "")
        qs = urllib.parse.parse_qs(parsed.query)
        query_secret = qs.get("secret", [""])[0]
        provided = header_secret or query_secret
        if not WEBHOOK_SECRET or not hmac.compare_digest(provided, WEBHOOK_SECRET):
            log.warning("401 secret inválido de %s", self.client_address[0])
            self._send(401, "unauthorized")
            return

        try:
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length) if length else b""
            payload = json.loads(body) if body else {}
        except Exception as exc:
            log.error("erro ao ler payload: %s", exc)
            self._send(400, "bad request")
            return

        # Responde 200 imediato antes de processar
        self._send(200, "ok")

        # Processar async
        threading.Thread(target=self._process, args=(payload,), daemon=True).start()

    def _process(self, payload: dict) -> None:
        event = payload.get("event", "")
        if event != "conversation_created":
            log.debug("evento ignorado: %s", event)
            return

        conv_id         = str(payload.get("id", ""))
        conv_display_id = str(payload.get("display_id", conv_id or "?"))
        meta            = payload.get("meta", {})
        sender          = meta.get("sender", {})

        contact_id = str(sender.get("id", ""))
        name  = sender.get("name", "") or ""
        phone = sender.get("phone_number", "") or ""
        email = sender.get("email", "") or ""

        if not contact_id or contact_id in ("", "0"):
            log.warning("[conv %s] sem contact_id no payload — ignorando", conv_display_id)
            return

        if not conv_id:
            log.warning("[conv %s] sem conversation id no payload — ignorando", conv_display_id)
            return

        try:
            enrich_contact(contact_id, conv_id, name, phone, email, conv_display_id)
        except Exception as exc:
            log.error("[conv %s] erro no enriquecimento: %s", conv_display_id, exc, exc_info=True)


# ── main ──────────────────────────────────────────────────────────────────────

def _check_env() -> bool:
    ok = True
    for var in ("WEBHOOK_SECRET", "EVO_CRM_API_TOKEN", "ADVBOX_TOKEN"):
        if not os.environ.get(var):
            log.error("variável %s não definida", var)
            ok = False
    return ok


if __name__ == "__main__":
    if not _check_env():
        sys.exit(1)

    host, port = "127.0.0.1", 8910
    server = HTTPServer((host, port), WebhookHandler)
    log.info("Webhook receiver iniciado em %s:%d", host, port)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("Encerrando.")
        server.server_close()
