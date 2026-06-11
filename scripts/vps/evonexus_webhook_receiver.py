#!/usr/bin/env python3
"""
evonexus_webhook_receiver.py — Receptor de webhook conversation_created do Evo CRM (v2).

Bind: 127.0.0.1:8910
Auth: header X-Webhook-Secret: <WEBHOOK_SECRET> (preferencial — não vaza em log).
      Fallback retrocompatível: ?secret=<WEBHOOK_SECRET> na query string.
      Rejeita 401 se ausente/inválido. Comparação em tempo constante.
Processamento: async em thread — responde 200 imediato, identifica depois.

Fluxo por conversa nova (conversation_created):
  1. Extrai contato do payload (meta.sender)
  2. Idempotência: ignora se label gerenciado já existe na conversa
  3. Identificação em 3 classes contra o espelho local no CRM (ZERO chamadas AdvBox):
       FORTE    → (a) contato já tem advbox_customer_id  OU
                  (b) phone E.164 exato (testa +/-9 dígito BR) no espelho OU
                  (c) email exato (case-insensitive) no espelho
       TENTATIVO → nome com igualdade normalizada completa (sem acento, upper, strip);
                   homônimos → não casa
       NENHUM   → nada casou
  4. Ações por classe:
       FORTE    → label cliente-advbox + pipeline Clientes/Ativo + copia advbox_customer_id
       TENTATIVO → label cliente-advbox-sugerido + nota PRIVADA "possível cliente — confirmar identidade";
                   SEM dados processuais (veto Lex/OAB — Art. 11 LGPD)
       NENHUM   → label cliente-novo + pipeline Captação/Novo Lead + aviso LGPD

Deps: Python 3.6+, requests (pip3 install requests)

Env vars (em /opt/evo-crm-hooks/.env):
  WEBHOOK_SECRET    — gerado com openssl rand -hex 32
  EVO_CRM_API_TOKEN — token permanente do CRM (header api-access-token)
  (ADVBOX_TOKEN removido — receptor não fala com AdvBox)
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import re
import sys
import threading
import unicodedata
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
CRM_INTERNAL_URL  = "http://127.0.0.1:3030"

# ── Pipeline / stage IDs ──────────────────────────────────────────────────────
# Clientes — Escritório LI
PIPELINE_CLIENTES    = "ee784d8b-26bd-4e3b-b566-b9920739fad4"
STAGE_ATIVO          = "634f9302-7aed-4655-bb0b-8418df68a430"   # Ativo (pos 4)

# Captação Comercial — Escritório LI
PIPELINE_CAPTACAO    = "f113a9f0-d064-4abf-a7c3-41e0f47e8559"
STAGE_NOVO_LEAD      = "134fe2fc-f512-4971-9041-a71e80ec7dcb"   # Novo Lead (pos 1)

# ── Labels gerenciados pelo receptor ─────────────────────────────────────────
# "cliente-advbox-sugerido" substituiu "cliente-advbox-revisar" (ADR v2.1, 2026-06-10)
MANAGED_LABELS = {"cliente-advbox", "cliente-advbox-sugerido", "cliente-novo"}

# ── Texto LGPD (capturado da rule antes de desativar) ─────────────────────────
LGPD_TEXT = (
    "⚠️ *Aviso de Privacidade (LGPD)*\n\n"
    "Olá! Para dar continuidade ao seu atendimento, informamos que seus dados "
    "(nome, contato e informações fornecidas) serão utilizados exclusivamente "
    "para fins de triagem e contato jurídico pelo escritório Lopes & Isensee "
    "Advogados, em conformidade com a Lei 13.709/2018 (LGPD).\n\n"
    "Ao continuar, você consente com o uso dessas informações para este fim. "
    "Dúvidas? Acesse nossa política de privacidade ou solicite mais informações."
)

# ── HTTP session compartilhada ────────────────────────────────────────────────

try:
    import requests as _req
    _SESSION: _req.Session | None = _req.Session()
except ImportError:
    _SESSION = None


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


def crm_get_contact(contact_id: str) -> dict:
    """Retorna o dict do contato (data ou payload)."""
    r = _crm("GET", f"contacts/{contact_id}")
    if isinstance(r, dict):
        return r.get("data", r.get("payload", {})) or {}
    return {}


def crm_get_contact_labels(contact_id: str) -> list[str]:
    contact = crm_get_contact(contact_id)
    labels = contact.get("labels", [])
    if isinstance(labels, list):
        # este fork retorna [{name, color}] — campo é "name", não "title"
        result = []
        for lbl in labels:
            if isinstance(lbl, dict):
                result.append(lbl.get("name") or lbl.get("title") or "")
            elif isinstance(lbl, str):
                result.append(lbl)
        return [l for l in result if l]
    return []


def crm_set_contact_labels(contact_id: str, labels: list[str]) -> dict:
    return _crm("POST", f"contacts/{contact_id}/labels", {"labels": labels})


def crm_update_contact_custom_attr(contact_id: str, attrs: dict) -> dict:
    """Atualiza custom_attributes do contato via PATCH."""
    return _crm("PATCH", f"contacts/{contact_id}", {"custom_attributes": attrs})


def crm_send_conversation_message(conversation_id: str, content: str) -> dict:
    """Envia mensagem outbound na conversa (type=outgoing)."""
    return _crm("POST", f"conversations/{conversation_id}/messages", {
        "content": content,
        "message_type": "outgoing",
        "private": False,
    })


def crm_send_private_note(conversation_id: str, content: str) -> dict:
    """Envia nota privada na conversa (visível só para agentes, não para o cliente)."""
    return _crm("POST", f"conversations/{conversation_id}/messages", {
        "content": content,
        "message_type": "outgoing",
        "private": True,
    })


def crm_ensure_label(label_title: str) -> None:
    """Cria a label no CRM se ainda não existir. Falha silenciosa (não bloqueia fluxo)."""
    try:
        r = _crm("POST", "labels", {"title": label_title})
        if isinstance(r, dict) and r.get("error"):
            # 422 = já existe — OK
            if r.get("error") != 422:
                log.debug("ensure_label '%s': %s", label_title, r)
    except Exception as exc:
        log.debug("ensure_label '%s' exception: %s", label_title, exc)


def crm_pipeline_add(pipeline_id: str, conversation_id: str, stage_id: str) -> dict:
    r = _crm("POST", f"pipelines/{pipeline_id}/pipeline_items", {
        "type": "conversation",
        "item_id": conversation_id,
        "pipeline_stage_id": stage_id,
    })
    if isinstance(r, dict):
        err = r.get("error")
        if err == "BUSINESS_RULE_VIOLATION":
            return {"idempotent": True}
        if isinstance(err, int) and "BUSINESS_RULE_VIOLATION" in r.get("body", ""):
            return {"idempotent": True}
    return r


# ── Normalização de texto para match de nome ─────────────────────────────────

def _normalize_name(name: str) -> str:
    """Strip, upper, collapse spaces, remove acentos (sem unaccent SQL)."""
    nfkd = unicodedata.normalize("NFKD", name)
    ascii_str = "".join(c for c in nfkd if not unicodedata.combining(c))
    return " ".join(ascii_str.upper().split())


# ── Variantes de phone E.164 (cobertura do 9º dígito BR) ─────────────────────

def _phone_variants(phone: str) -> list[str]:
    """
    Dado um phone E.164 (ex: +5571987654321 ou +557187654321),
    retorna lista de variantes a testar no espelho:
      - o próprio phone
      - versão com 9 adicionado (se 13 dígitos: +55 DD XXXXXXXX → +55 DD 9XXXXXXXX)
      - versão sem 9 (se 14 dígitos: +55 DD 9XXXXXXXX → +55 DD XXXXXXXX)
    """
    if not phone:
        return []
    digits = re.sub(r"\D", "", phone)
    variants = {phone}  # sempre testa o original E.164

    # BR: começa com 55, DDD 2 dígitos
    if digits.startswith("55") and len(digits) >= 12:
        country = "55"
        rest = digits[2:]   # DDD + número
        ddd = rest[:2]
        num = rest[2:]

        if len(num) == 8:
            # sem 9 → adicionar 9
            variants.add(f"+{country}{ddd}9{num}")
        elif len(num) == 9 and num.startswith("9"):
            # com 9 → versão sem
            variants.add(f"+{country}{ddd}{num[1:]}")

    return list(variants)


# ── Match contra espelho local no CRM ────────────────────────────────────────

def _extract_contacts_from_search(r: dict) -> list[dict]:
    """
    Extrai lista de contatos da resposta do search.
    Este fork retorna {"success":true,"data":[...]} — lista direta em data.
    """
    if not isinstance(r, dict):
        return []
    data = r.get("data", r.get("payload", []))
    if isinstance(data, list):
        return [c for c in data if isinstance(c, dict)]
    if isinstance(data, dict):
        inner = data.get("contacts", data.get("data", []))
        return [c for c in inner if isinstance(c, dict)]
    return []


def _search_mirror_by_phone(phone: str) -> dict | None:
    """Busca no espelho CRM por phone_number exato (testa variantes BR)."""
    for variant in _phone_variants(phone):
        r = _crm("GET", f"contacts/search?q={urllib.parse.quote(variant)}&include_contacts=true")
        for c in _extract_contacts_from_search(r):
            ident = c.get("identifier") or ""
            if ident.startswith("advbox:") and c.get("phone_number", "") == variant:
                return c
    return None


def _search_mirror_by_email(email: str) -> dict | None:
    """Busca no espelho CRM por email exato (case-insensitive)."""
    if not email or "@" not in email:
        return None
    r = _crm("GET", f"contacts/search?q={urllib.parse.quote(email)}&include_contacts=true")
    for c in _extract_contacts_from_search(r):
        ident = c.get("identifier") or ""
        if ident.startswith("advbox:") and (c.get("email") or "").lower() == email.lower():
            return c
    return None


def _search_mirror_by_name(name: str) -> dict | None:
    """
    Busca no espelho por nome com igualdade normalizada completa.
    Retorna None se zero ou 2+ candidatos (homônimos).
    NUNCA usa substring — apenas igualdade exata normalizada.
    """
    if not name or len(name.strip()) < 3:
        return None
    normalized_input = _normalize_name(name)
    r = _crm("GET", f"contacts/search?q={urllib.parse.quote(name)}&include_contacts=true")
    candidates = []
    if isinstance(r, dict):
        payload = r.get("payload", r.get("data", {}))
        contacts = payload if isinstance(payload, list) else payload.get("contacts", [])
        for c in contacts:
            if not c.get("identifier", "").startswith("advbox:"):
                continue
            if _normalize_name(c.get("name", "")) == normalized_input:
                candidates.append(c)
    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1:
        log.info("[mirror] nome '%s' tem %d homônimos — TENTATIVO sem vínculo",
                 normalized_input, len(candidates))
        return None  # homônimos: retorna None mas a chamadora sabe que houve match tentativo
    return None


def _has_homonims(name: str) -> bool:
    """Verifica se há mais de um candidato para o nome normalizado."""
    if not name or len(name.strip()) < 3:
        return False
    normalized_input = _normalize_name(name)
    r = _crm("GET", f"contacts/search?q={urllib.parse.quote(name)}&include_contacts=true")
    count = 0
    if isinstance(r, dict):
        payload = r.get("payload", r.get("data", {}))
        contacts = payload if isinstance(payload, list) else payload.get("contacts", [])
        for c in contacts:
            if not c.get("identifier", "").startswith("advbox:"):
                continue
            if _normalize_name(c.get("name", "")) == normalized_input:
                count += 1
    return count > 1


class MatchResult:
    FORTE     = "FORTE"
    TENTATIVO = "TENTATIVO"
    NENHUM    = "NENHUM"


def identify_contact(contact_id: str, phone: str, email: str, name: str,
                     conv_display_id: str) -> tuple[str, dict | None]:
    """
    Tenta identificar o contato contra o espelho local no CRM.
    Retorna (classe, mirror_contact_or_None).

    Ordem de verificação FORTE:
      1. contato já tem advbox_customer_id → FORTE imediato
      2. phone E.164 no espelho (com variante 9)
      3. email no espelho

    TENTATIVO: nome normalizado completo, sem homônimos.
    NENHUM: fallback.
    """
    # 1. Contato já tem advbox_customer_id (campo custom_attributes)
    contact = crm_get_contact(contact_id)
    ca = contact.get("custom_attributes") or {}
    if ca.get("advbox_customer_id"):
        log.info("[conv %s] FORTE via advbox_customer_id existente=%s",
                 conv_display_id, ca["advbox_customer_id"])
        return MatchResult.FORTE, contact

    # 2. Phone
    if phone:
        mirror = _search_mirror_by_phone(phone)
        if mirror:
            log.info("[conv %s] FORTE via phone → espelho contact_id=%s",
                     conv_display_id, mirror.get("id"))
            return MatchResult.FORTE, mirror

    # 3. Email
    if email:
        mirror = _search_mirror_by_email(email)
        if mirror:
            log.info("[conv %s] FORTE via email → espelho contact_id=%s",
                     conv_display_id, mirror.get("id"))
            return MatchResult.FORTE, mirror

    # 4. Nome (TENTATIVO)
    if name:
        normalized = _normalize_name(name)
        r = _crm("GET", f"contacts/search?q={urllib.parse.quote(name)}&include_contacts=true")
        candidates = []
        for c in _extract_contacts_from_search(r):
            ident = c.get("identifier") or ""
            if not ident.startswith("advbox:"):
                continue
            if _normalize_name(c.get("name", "")) == normalized:
                candidates.append(c)
        if len(candidates) == 1:
            log.info("[conv %s] TENTATIVO via nome normalizado '%s' → espelho contact_id=%s",
                     conv_display_id, normalized, candidates[0].get("id"))
            return MatchResult.TENTATIVO, candidates[0]
        if len(candidates) > 1:
            log.info("[conv %s] TENTATIVO bloqueado — %d homônimos para '%s'",
                     conv_display_id, len(candidates), normalized)
            # homônimos → NENHUM (não pode assumir)

    log.info("[conv %s] NENHUM match no espelho", conv_display_id)
    return MatchResult.NENHUM, None


# ── enrichment ────────────────────────────────────────────────────────────────

def enrich_contact(contact_id: str, conversation_id: str, name: str, phone: str,
                   email: str, conv_display_id: str) -> None:
    log.info("[conv %s] enriquecimento contact_id=%s", conv_display_id, contact_id)

    # Idempotência: checar labels gerenciados já na conversa
    current_labels = set(crm_get_contact_labels(contact_id))
    if current_labels & MANAGED_LABELS:
        log.info("[conv %s] idempotente — label gerenciado já existe: %s",
                 conv_display_id, current_labels & MANAGED_LABELS)
        return

    # Identificação
    match_class, mirror = identify_contact(contact_id, phone, email, name, conv_display_id)

    new_labels = current_labels - {"novo-contato"}

    if match_class == MatchResult.FORTE:
        new_labels.add("cliente-advbox")
        crm_set_contact_labels(contact_id, list(new_labels))

        # Copiar advbox_customer_id para o contato da conversa se ainda não tem
        _copy_advbox_id(contact_id, mirror, conv_display_id)

        # Pipeline: Clientes / Ativo
        r = crm_pipeline_add(PIPELINE_CLIENTES, conversation_id, STAGE_ATIVO)
        _log_pipeline(conv_display_id, "Clientes/Ativo", r)

    elif match_class == MatchResult.TENTATIVO:
        # Garante que a label existe no CRM (idempotente — 422 se já existe)
        crm_ensure_label("cliente-advbox-sugerido")

        new_labels.add("cliente-advbox-sugerido")
        crm_set_contact_labels(contact_id, list(new_labels))

        # Nota PRIVADA — sem dados processuais (veto Lex/OAB, Art. 11 LGPD)
        note = (
            "Possível cliente AdvBox — match por nome normalizado, sem chave forte. "
            "Confirmar identidade (2º fator: telefone ou e-mail) antes de vincular processo."
        )
        r_note = crm_send_private_note(conversation_id, note)
        if isinstance(r_note, dict) and r_note.get("error"):
            log.warning("[conv %s] falha ao enviar nota privada TENTATIVO: %s",
                        conv_display_id, r_note)
        else:
            log.info("[conv %s] nota privada TENTATIVO enviada", conv_display_id)

        # Pipeline: Captação / Novo Lead (mesmo fluxo do NENHUM — aguarda triagem)
        r = crm_pipeline_add(PIPELINE_CAPTACAO, conversation_id, STAGE_NOVO_LEAD)
        _log_pipeline(conv_display_id, "Captação/Novo Lead", r)

    else:  # NENHUM
        new_labels.add("cliente-novo")
        crm_set_contact_labels(contact_id, list(new_labels))

        # Pipeline: Captação / Novo Lead
        r = crm_pipeline_add(PIPELINE_CAPTACAO, conversation_id, STAGE_NOVO_LEAD)
        _log_pipeline(conv_display_id, "Captação/Novo Lead", r)

        # Aviso LGPD na conversa
        r2 = crm_send_conversation_message(conversation_id, LGPD_TEXT)
        if r2.get("error"):
            log.error("[conv %s] falha ao enviar LGPD: %s", conv_display_id, r2)
        else:
            log.info("[conv %s] LGPD enviado", conv_display_id)

    log.info("[conv %s] class=%s labels=%s", conv_display_id, match_class, sorted(new_labels))


def _copy_advbox_id(contact_id: str, mirror: dict | None, conv_display_id: str) -> None:
    """Copia advbox_customer_id do espelho para o contato da conversa se ausente."""
    if not mirror:
        return
    mirror_ca = mirror.get("custom_attributes") or {}
    advbox_id = mirror_ca.get("advbox_customer_id")
    if not advbox_id:
        # tenta via identifier
        ident = mirror.get("identifier", "")
        if ident.startswith("advbox:"):
            advbox_id = ident.split(":", 1)[1]
    if not advbox_id:
        return
    # só grava se o contato da conversa ainda não tem
    if mirror.get("id") == contact_id:
        return  # é o mesmo contato — já tem
    contact = crm_get_contact(contact_id)
    ca = contact.get("custom_attributes") or {}
    if ca.get("advbox_customer_id"):
        return
    r = crm_update_contact_custom_attr(contact_id, {
        **ca,
        "advbox_customer_id": advbox_id,
        "origem": "advbox",
    })
    if r.get("error"):
        log.warning("[conv %s] falha ao copiar advbox_customer_id: %s", conv_display_id, r)
    else:
        log.info("[conv %s] advbox_customer_id=%s copiado para contact_id=%s",
                 conv_display_id, advbox_id, contact_id)


def _log_pipeline(conv_display_id: str, stage_name: str, r: dict) -> None:
    if r.get("idempotent"):
        log.info("[conv %s] pipeline: já existia em %s", conv_display_id, stage_name)
    elif r.get("error"):
        log.error("[conv %s] pipeline: erro %s → %s", conv_display_id, stage_name, r)
    else:
        log.info("[conv %s] pipeline: adicionado em %s", conv_display_id, stage_name)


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
    for var in ("WEBHOOK_SECRET", "EVO_CRM_API_TOKEN"):
        if not os.environ.get(var):
            log.error("variável %s não definida", var)
            ok = False
    return ok


if __name__ == "__main__":
    if not _check_env():
        sys.exit(1)

    host, port = "127.0.0.1", 8910
    server = HTTPServer((host, port), WebhookHandler)
    log.info("Webhook receiver v2 iniciado em %s:%d", host, port)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("Encerrando.")
        server.server_close()
