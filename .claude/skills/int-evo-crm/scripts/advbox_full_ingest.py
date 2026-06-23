#!/usr/bin/env python3
"""
ETL AdvBox → Evo CRM: ingestão completa de contatos + processos vinculados.

Fase A: Pagina /customers (AdvBox) → upsert contatos no CRM.
         Match por: custom_attributes.advbox_customer_id > phone_number > email
         Cria se ausente; atualiza se encontrado.
         Grava: name, phone_number (E.164), email, custom_attributes
         (advbox_customer_id, origem=advbox), label 'cliente-advbox'.

Fase B: Pagina /lawsuits (AdvBox) → monta dicionário {lawsuit_id: detalhes}.
         Para cada contato CRM com lawsuits no AdvBox, grava:
         - custom_attributes.qtd_processos
         - nota consolidada com nº processo, tipo, grupo, fase, responsável, status

Modo sombra (--shadow):
         Lê API + mirror PG em paralelo; compara métricas de paridade.
         NÃO escreve no CRM nem em nenhum banco. Observação pura.
         Salva relatório em daily-logs/advbox_shadow_paridade_YYYY-MM-DD.json.
         GAPs esperados (cellphone ausente, campos humanizados) são documentados,
         não tratados como bug (serão corrigidos na Fase 3.2).

Throttle: ≤25 GET/min AdvBox (1 req / 2.4s).
Checkpoint: JSONL em daily-logs/advbox_ingest_checkpoint_YYYY-MM-DD.jsonl
            Resume automático: pula customers já processados.

Rate limit budget (500 GET/dia por rota):
  /customers: ceil(945/100) = 10 páginas = 10 GETs
  /lawsuits:  ceil(1735/100) = 18 páginas = 18 GETs  (uma vez, pré-carregado)
  Total AdvBox: ~28 GETs de paginação + GET individuais só se checkpoint reuse
  CRM: sem limite documentado

Uso:
  python3 advbox_full_ingest.py              # execução real completa
  python3 advbox_full_ingest.py --dry-run    # sem escrita no CRM
  python3 advbox_full_ingest.py --limit 10   # processar só N customers
  python3 advbox_full_ingest.py --resume     # retomar de checkpoint existente
  python3 advbox_full_ingest.py --shadow     # modo sombra: compara mirror vs API, sem escrita
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, date, timezone
from pathlib import Path

import requests  # AdvBox requer requests.Session (Cloudflare)
try:
    import psycopg  # psycopg v3 — disponível no .venv do evonexus
    _PSYCOPG_AVAILABLE = True
except ImportError:
    psycopg = None  # type: ignore[assignment]
    _PSYCOPG_AVAILABLE = False

# ── Paths ─────────────────────────────────────────────────────────────────────
HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[3]  # .claude/skills/int-evo-crm/scripts → evonexus root
ADVBOX_SCRIPT = REPO_ROOT / ".claude/skills/int-advbox/scripts/advbox_query.py"
DAILY_LOGS_DIR = REPO_ROOT / "daily-logs"
TODAY = date.today().isoformat()
CHECKPOINT_FILE = DAILY_LOGS_DIR / f"advbox_ingest_checkpoint_{TODAY}.jsonl"
CHECKPOINT_FILE_DRYRUN = DAILY_LOGS_DIR / f"advbox_ingest_checkpoint_{TODAY}.dryrun.jsonl"

# ── Logging ───────────────────────────────────────────────────────────────────
_log = logging.getLogger("advbox-full-ingest")
if not _log.handlers:
    _h = logging.StreamHandler(sys.stderr)
    _h.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    ))
    _log.addHandler(_h)
    _log.setLevel(os.environ.get("INGEST_LOG_LEVEL", "INFO").upper())
    _log.propagate = False


# ── Env ───────────────────────────────────────────────────────────────────────
def _load_dotenv():
    env_path = REPO_ROOT / ".env"
    if not env_path.exists():
        return
    with open(env_path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value


_load_dotenv()


def _require_env(*keys):
    missing = [k for k in keys if not os.environ.get(k)]
    if missing:
        _log.error("Missing env vars: %s", ", ".join(missing))
        sys.exit(1)


# ── Counters ──────────────────────────────────────────────────────────────────
class Stats:
    def __init__(self):
        self.customers_total = 0
        self.contacts_created = 0
        self.contacts_updated = 0
        self.contacts_skipped = 0
        self.contacts_error = 0
        self.lawsuits_linked = 0
        self.lawsuits_orphan = 0  # lawsuit sem customer no CRM
        self.notes_created = 0
        self.notes_skipped = 0   # já tinha nota AdvBox
        self.api_calls_advbox = 0
        self.api_calls_crm = 0
        # item 0.1 — structured fields
        self.attrs_cpf_written = 0   # cpf_cnpj gravado (PF/PJ)
        self.attrs_tipo_set = 0      # tipo_pessoa gravado (PF/PJ)
        self.attrs_grupo_set = 0     # grupo_atuacao gravado

    def report(self):
        return {
            "customers_total": self.customers_total,
            "contacts_created": self.contacts_created,
            "contacts_updated": self.contacts_updated,
            "contacts_skipped": self.contacts_skipped,
            "contacts_error": self.contacts_error,
            "lawsuits_linked": self.lawsuits_linked,
            "lawsuits_orphan": self.lawsuits_orphan,
            "notes_created": self.notes_created,
            "notes_skipped": self.notes_skipped,
            "api_calls_advbox": self.api_calls_advbox,
            "api_calls_crm": self.api_calls_crm,
            "attrs_cpf_written": self.attrs_cpf_written,
            "attrs_tipo_set": self.attrs_tipo_set,
            "attrs_grupo_set": self.attrs_grupo_set,
        }


stats = Stats()

# ── AdvBox API ────────────────────────────────────────────────────────────────
ADVBOX_BASE = "https://app.advbox.com.br/api/v1"
ADVBOX_THROTTLE_INTERVAL = 60.0 / 25  # 25 req/min (safe below 30 limit)
_advbox_last_call = 0.0
_advbox_session = requests.Session()


def _advbox_wait():
    global _advbox_last_call
    elapsed = time.time() - _advbox_last_call
    if elapsed < ADVBOX_THROTTLE_INTERVAL:
        time.sleep(ADVBOX_THROTTLE_INTERVAL - elapsed)
    _advbox_last_call = time.time()


def advbox_get(path: str, params: dict | None = None, retries: int = 3) -> dict | list | None:
    token = os.environ["ADVBOX_TOKEN"]
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token}",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AdvboxETL/1.0",
    }
    for attempt in range(retries):
        _advbox_wait()
        stats.api_calls_advbox += 1
        try:
            resp = _advbox_session.get(
                f"{ADVBOX_BASE}{path}",
                headers=headers,
                params=params,
                timeout=30,
            )
        except requests.RequestException as e:
            _log.warning("advbox network error attempt=%d path=%s: %s", attempt + 1, path, e)
            if attempt < retries - 1:
                time.sleep(5 * (attempt + 1))
                continue
            return None

        if resp.status_code == 429:
            wait = 60
            _log.warning("advbox 429 rate limit — aguardando %ds (attempt=%d)", wait, attempt + 1)
            time.sleep(wait)
            continue
        if resp.status_code in (401, 403):
            _log.error("advbox auth error %d on %s", resp.status_code, path)
            sys.exit(4)
        if not resp.ok:
            _log.warning("advbox error %d on %s (attempt=%d): %s",
                         resp.status_code, path, attempt + 1, resp.text[:200])
            if attempt < retries - 1:
                time.sleep(5 * (attempt + 1))
                continue
            return None

        try:
            return resp.json()
        except ValueError:
            return resp.text

    return None


def advbox_paginate(path: str, extra_params: dict | None = None, limit: int = 100) -> list:
    """Fetch all pages from an AdvBox paginated endpoint."""
    items = []
    offset = 0
    while True:
        params = {"limit": limit, "offset": offset}
        if extra_params:
            params.update(extra_params)
        result = advbox_get(path, params=params)
        if result is None:
            _log.error("advbox_paginate: null response for %s offset=%d", path, offset)
            break
        batch = result.get("data", []) if isinstance(result, dict) else result
        if not isinstance(batch, list):
            batch = []
        items.extend(batch)
        total = result.get("totalCount", 0) if isinstance(result, dict) else 0
        _log.info("advbox_paginate %s: got %d/%d (offset=%d)", path, len(items), total, offset)
        if len(batch) < limit or len(items) >= total:
            break
        offset += limit
    return items


# ── CRM API ───────────────────────────────────────────────────────────────────
CRM_TIMEOUT = int(os.environ.get("EVO_CRM_HTTP_TIMEOUT", "30"))
CRM_MAX_RETRIES = int(os.environ.get("EVO_CRM_HTTP_RETRIES", "3"))
CRM_USER_AGENT = "EvoNexus-AdvBoxIngest/1.0"
_CRM_RETRYABLE = {500, 502, 503, 504}


def _crm_auth_headers() -> dict:
    """Prefer permanent api-access-token (hyphen header, nginx-safe) over JWT Bearer."""
    api_token = os.environ.get("EVO_CRM_API_TOKEN")
    if api_token:
        return {"api-access-token": api_token}
    return {"Authorization": f"Bearer {os.environ['EVO_CRM_TOKEN']}"}


def crm_request(method: str, path: str, body: dict | None = None,
                params: dict | None = None) -> dict:
    base_url = os.environ["EVO_CRM_URL"].rstrip("/")
    url = f"{base_url}/api/v1/{path}"
    if params:
        clean = {k: v for k, v in params.items() if v is not None}
        if clean:
            url += "?" + urllib.parse.urlencode(clean)
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": CRM_USER_AGENT,
    }
    headers.update(_crm_auth_headers())
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    attempt = 0
    while True:
        attempt += 1
        stats.api_calls_crm += 1
        t0 = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=CRM_TIMEOUT) as resp:
                raw = resp.read()
                _log.debug("crm ok method=%s path=%s status=%d ms=%d",
                           method, path, resp.status,
                           int((time.monotonic() - t0) * 1000))
                return json.loads(raw) if raw else {"success": True}
        except urllib.error.HTTPError as e:
            try:
                err = json.loads(e.read())
            except Exception:
                err = {"message": e.reason}
            ms = int((time.monotonic() - t0) * 1000)
            if e.code in _CRM_RETRYABLE and attempt < CRM_MAX_RETRIES:
                backoff = 2 ** (attempt - 1)
                _log.warning("crm retry status=%d attempt=%d/%d backoff=%ds path=%s",
                             e.code, attempt, CRM_MAX_RETRIES, backoff, path)
                time.sleep(backoff)
                continue
            _log.error("crm error %d on %s ms=%d: %s", e.code, path, ms, json.dumps(err)[:300])
            raise RuntimeError(f"CRM {e.code} on {method} {path}: {err}") from e
        except (urllib.error.URLError, TimeoutError) as e:
            if attempt < CRM_MAX_RETRIES:
                backoff = 2 ** (attempt - 1)
                _log.warning("crm network retry attempt=%d/%d path=%s: %s",
                             attempt, CRM_MAX_RETRIES, path, e)
                time.sleep(backoff)
                continue
            raise RuntimeError(f"CRM network error on {method} {path}: {e}") from e


# ── CRM helpers ───────────────────────────────────────────────────────────────
def crm_search_by_advbox_id(advbox_id: int) -> dict | None:
    """Find CRM contact by identifier=advbox:<id> using /contacts/filter.

    The `identifier` field is a native Chatwoot field, filterable via the
    filter endpoint (unlike custom_attributes which return 422). This is the
    primary dedup key — stamped on creation and update.
    """
    identifier = f"advbox:{advbox_id}"
    try:
        body = {
            "payload": [
                {
                    "attribute_key": "identifier",
                    "filter_operator": "equal_to",
                    "values": [identifier],
                    "query_operator": None,
                }
            ]
        }
        resp = crm_request("POST", "contacts/filter", body=body)
        # /contacts/filter returns {success, data: [...]} (list directly)
        contacts = resp.get("data", [])
        if isinstance(contacts, dict):
            contacts = contacts.get("payload", [])
        return contacts[0] if contacts else None
    except Exception as e:
        _log.debug("crm filter by identifier failed: %s", e)
        return None


def crm_search_by_phone(phone_e164: str) -> dict | None:
    """Search CRM contact by phone number."""
    if not phone_e164:
        return None
    try:
        resp = crm_request("GET", "contacts/search", params={"q": phone_e164, "page": 1})
        payload = resp.get("data", {})
        if isinstance(payload, dict):
            contacts = payload.get("payload", [])
        else:
            contacts = []
        # Match exact phone
        for c in contacts:
            if c.get("phone_number") == phone_e164:
                return c
        return None
    except Exception as e:
        _log.debug("crm search by phone failed: %s", e)
        return None


def crm_search_by_email(email: str) -> dict | None:
    """Search CRM contact by email."""
    if not email:
        return None
    try:
        resp = crm_request("GET", "contacts/search", params={"q": email, "page": 1})
        payload = resp.get("data", {})
        contacts = payload.get("payload", []) if isinstance(payload, dict) else []
        for c in contacts:
            if c.get("email", "").lower() == email.lower():
                return c
        return None
    except Exception as e:
        _log.debug("crm search by email failed: %s", e)
        return None


def crm_find_contact(advbox_id: int, phone_e164: str | None, email: str | None) -> dict | None:
    """Find CRM contact by advbox_id > phone > email."""
    contact = crm_search_by_advbox_id(advbox_id)
    if contact:
        _log.debug("found by advbox_id=%d crm_id=%s", advbox_id, contact.get("id"))
        return contact
    if phone_e164:
        contact = crm_search_by_phone(phone_e164)
        if contact:
            _log.debug("found by phone=%s crm_id=%s", phone_e164, contact.get("id"))
            return contact
    if email:
        contact = crm_search_by_email(email)
        if contact:
            _log.debug("found by email=%s crm_id=%s", email, contact.get("id"))
            return contact
    return None


def _extract_crm_id(resp: dict) -> str | None:
    """Extract contact id from various CRM response shapes.

    Known shapes:
    - POST /contacts → {success, data: {contact: {id, ...}, ...}}
    - PUT /contacts/:id → {success, data: {id, ...}}
    - GET /contacts/:id → {id, ...} or {success, data: {id, ...}}
    """
    if not resp:
        return None
    # Shape: {data: {contact: {id}}}
    data = resp.get("data")
    if isinstance(data, dict):
        contact = data.get("contact")
        if isinstance(contact, dict) and contact.get("id"):
            return str(contact["id"])
        if data.get("id"):
            return str(data["id"])
    # Shape: top-level id
    if resp.get("id"):
        return str(resp["id"])
    return None


def crm_create_contact(name: str, phone_e164: str | None, email: str | None,
                       advbox_id: int, extra_attrs: dict | None = None) -> dict | None:
    """Create a new CRM contact with identifier=advbox:<id> for dedup.

    extra_attrs: optional structured fields (cpf_cnpj, tipo_pessoa, grupo_atuacao).
    """
    custom_attrs: dict = {
        "advbox_customer_id": str(advbox_id),
        "origem": "advbox",
    }
    if extra_attrs:
        custom_attrs.update(extra_attrs)
    body: dict = {
        "name": name or f"AdvBox #{advbox_id}",
        "identifier": f"advbox:{advbox_id}",
        "custom_attributes": custom_attrs,
    }
    if phone_e164:
        body["phone_number"] = phone_e164
    if email:
        body["email"] = email
    try:
        resp = crm_request("POST", "contacts", body=body)
        return resp
    except Exception as e:
        _log.error("crm create contact failed name=%s advbox_id=%d: %s", name, advbox_id, e)
        return None


def crm_update_contact(contact_id: int | str, name: str, phone_e164: str | None,
                       email: str | None, advbox_id: int,
                       extra_attrs: dict | None = None) -> dict | None:
    """Update existing CRM contact with AdvBox data.

    extra_attrs: optional structured fields (cpf_cnpj, tipo_pessoa, grupo_atuacao).
    Callers are responsible for the protection logic (don't overwrite manual edits).
    """
    custom_attrs: dict = {
        "advbox_customer_id": str(advbox_id),
        "origem": "advbox",
    }
    if extra_attrs:
        custom_attrs.update(extra_attrs)
    body: dict = {
        "name": name or f"AdvBox #{advbox_id}",
        "identifier": f"advbox:{advbox_id}",
        "custom_attributes": custom_attrs,
    }
    if phone_e164:
        body["phone_number"] = phone_e164
    if email:
        body["email"] = email
    try:
        resp = crm_request("PUT", f"contacts/{contact_id}", body=body)
        return resp
    except Exception as e:
        _log.error("crm update contact failed id=%s advbox_id=%d: %s", contact_id, advbox_id, e)
        return None


def crm_add_label(contact_id: int | str, label: str) -> bool:
    """Add a label to a CRM contact (non-destructive — merges)."""
    try:
        # Get existing labels first
        resp = crm_request("GET", f"contacts/{contact_id}/labels")
        existing = set()
        payload = resp.get("payload") or resp.get("data", {})
        if isinstance(payload, dict):
            existing = set(payload.get("payload", []))
        elif isinstance(payload, list):
            existing = set(payload)
        existing.add(label)
        crm_request("POST", f"contacts/{contact_id}/labels", body={"labels": list(existing)})
        return True
    except Exception as e:
        _log.warning("crm add label failed id=%s label=%s: %s", contact_id, label, e)
        return False


def crm_has_advbox_note(contact_id: int | str) -> bool:
    """Check if the contact already has an AdvBox processes note.

    /contacts/:id/notes returns a list directly (not wrapped in data:).
    """
    try:
        resp = crm_request("GET", f"contacts/{contact_id}/notes")
        # Response is a list directly
        if isinstance(resp, list):
            notes = resp
        elif isinstance(resp, dict):
            # Fallback: might be wrapped
            notes = resp.get("data", [])
            if isinstance(notes, dict):
                notes = notes.get("payload", [])
        else:
            notes = []
        for n in (notes if isinstance(notes, list) else []):
            if "**AdvBox — Processos**" in (n.get("content") or ""):
                return True
    except Exception:
        pass
    return False


def crm_add_note(contact_id: int | str, content: str) -> bool:
    """Add a note to a CRM contact."""
    try:
        crm_request("POST", f"contacts/{contact_id}/notes", body={"content": content})
        return True
    except Exception as e:
        _log.warning("crm add note failed id=%s: %s", contact_id, e)
        return False


def crm_update_custom_attributes(contact_id: int | str, attrs: dict) -> bool:
    """Update custom_attributes on a contact."""
    try:
        crm_request("PUT", f"contacts/{contact_id}", body={"custom_attributes": attrs})
        return True
    except Exception as e:
        _log.warning("crm update attrs failed id=%s: %s", contact_id, e)
        return False


# ── Phone normalization ───────────────────────────────────────────────────────
def normalize_phone_e164(phone: str | None) -> str | None:
    if not phone:
        return None
    digits = re.sub(r"\D", "", phone)
    if not digits:
        return None
    if digits.startswith("55") and len(digits) >= 12:
        return "+" + digits
    if len(digits) in (10, 11):
        return "+55" + digits
    # Unknown format — return as-is with + prefix if reasonable length
    if len(digits) >= 8:
        return "+" + digits
    return None


# ── Identification / grupos helpers ──────────────────────────────────────────
def _classify_identification(identification: str | None) -> tuple[str | None, str]:
    """Parse AdvBox 'identification' → (digits_only, tipo_pessoa).

    Returns:
        ('...', 'PF')          11-digit CPF
        ('...', 'PJ')          14-digit CNPJ
        (None, 'desconhecido') blank or unrecognized length

    CPF/CNPJ stored as raw digits — formatting chars stripped.
    The value is NEVER logged at INFO level; callers log 'set'/'none' instead.
    """
    if not identification:
        return None, "desconhecido"
    digits = re.sub(r"\D", "", identification)
    if len(digits) == 11:
        return digits, "PF"
    if len(digits) == 14:
        return digits, "PJ"
    return None, "desconhecido"


def _collect_grupos(lawsuits: list[dict]) -> list[str]:
    """Return ordered unique 'group' values from lawsuit dicts (blanks skipped)."""
    seen: set[str] = set()
    result: list[str] = []
    for ls in lawsuits:
        g = (ls.get("group") or "").strip()
        if g and g not in seen:
            seen.add(g)
            result.append(g)
    return result


# ── Checkpoint ───────────────────────────────────────────────────────────────
def load_checkpoint(dry_run: bool = False) -> set[int]:
    """Load set of already-processed advbox_customer_ids from checkpoint."""
    processed = set()
    cp = CHECKPOINT_FILE_DRYRUN if dry_run else CHECKPOINT_FILE
    if cp.exists():
        with open(cp) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                    if entry.get("advbox_id"):
                        processed.add(int(entry["advbox_id"]))
                except (json.JSONDecodeError, ValueError):
                    pass
        _log.info("checkpoint loaded: %d already processed", len(processed))
    return processed


def save_checkpoint(advbox_id: int, crm_id: str | int, action: str, dry_run: bool = False):
    """Append a checkpoint entry."""
    DAILY_LOGS_DIR.mkdir(parents=True, exist_ok=True)
    cp = CHECKPOINT_FILE_DRYRUN if dry_run else CHECKPOINT_FILE
    entry = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "advbox_id": advbox_id,
        "crm_id": str(crm_id),
        "action": action,
    }
    with open(cp, "a") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


# ── Process note builder ──────────────────────────────────────────────────────
def build_lawsuit_note(lawsuits_details: list[dict]) -> str:
    """Build a consolidated note with lawsuit details for a contact."""
    lines = [f"**AdvBox — Processos** ({len(lawsuits_details)} total)\n"]
    for i, ls in enumerate(lawsuits_details[:20], 1):  # cap at 20 per note
        num = ls.get("process_number") or f"ID {ls.get('id', '?')}"
        responsible = ls.get("responsible") or "N/D"
        tipo = ls.get("type") or ""
        grupo = ls.get("group") or ""
        stage = ls.get("stage") or ""
        status = "ENCERRADO" if ls.get("status_closure") else "ATIVO"
        lines.append(
            f"{i}. **{num}** — {status}\n"
            f"   Tipo: {tipo}\n"
            f"   Grupo: {grupo}\n"
            f"   Fase: {stage}\n"
            f"   Responsável: {responsible}"
        )
    if len(lawsuits_details) > 20:
        lines.append(f"\n... e mais {len(lawsuits_details) - 20} processo(s) (ver AdvBox)")
    return "\n".join(lines)


# ── Mirror PG — camada de leitura (Fase 3.1) ─────────────────────────────────
def _mirror_connect():
    """Abre conexão psycopg ao mirror usando ADVBOX_MIRROR_DSN (read-only).

    Levanta RuntimeError com mensagem clara se falhar.
    """
    if not _PSYCOPG_AVAILABLE:
        raise RuntimeError(
            "psycopg não disponível. Execute com o venv do evonexus: "
            ".venv/bin/python3 advbox_full_ingest.py --shadow"
        )
    dsn = os.environ.get("ADVBOX_MIRROR_DSN")
    if not dsn:
        raise RuntimeError("ADVBOX_MIRROR_DSN não definido no .env")
    try:
        conn = psycopg.connect(dsn)
        return conn
    except Exception as e:
        raise RuntimeError(f"Falha ao conectar ao mirror PG: {e}") from e


def mirror_load_customers() -> list[dict]:
    """Carrega customers do advbox_mirror.advbox_customers.

    Retorna lista de dicts com campos: advbox_id, name, identification,
    email, phone, cellphone (Fase 3.2), synced_at.
    """
    with _mirror_connect() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT advbox_id, name, identification, email, phone, cellphone, synced_at
                FROM advbox_mirror.advbox_customers
                ORDER BY advbox_id
            """)
            rows = cur.fetchall()
            cols = [desc.name for desc in cur.description]
    return [dict(zip(cols, row)) for row in rows]


def mirror_load_customer_lawsuits() -> dict[int, list[dict]]:
    """Carrega vínculo customer↔processo via JOIN no mirror.

    Âncora: advbox_id (estável, 100% presente).
    Retorna: {customer_advbox_id → [lawsuit_dicts]}

    Fase 3.2: inclui campos humanizados (lawsuit_group→group, lawsuit_type→type,
    stage, responsible, status_closure) para eliminar fallback à API.
    """
    with _mirror_connect() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT
                    lc.customer_advbox_id,
                    l.advbox_id          AS lawsuit_advbox_id,
                    l.process_number,
                    l.status,
                    l.lawsuit_group      AS "group",
                    l.lawsuit_type       AS "type",
                    l.stage,
                    l.responsible,
                    l.status_closure
                FROM advbox_mirror.advbox_lawsuit_customers lc
                JOIN advbox_mirror.advbox_lawsuits l
                    ON l.advbox_id = lc.lawsuit_advbox_id
                ORDER BY lc.customer_advbox_id, l.advbox_id
            """)
            rows = cur.fetchall()
            cols = [desc.name for desc in cur.description]

    customer_lawsuits: dict[int, list[dict]] = {}
    for row in rows:
        r = dict(zip(cols, row))
        cid = r["customer_advbox_id"]
        customer_lawsuits.setdefault(cid, []).append(r)
    return customer_lawsuits


def mirror_get_freshness() -> str | None:
    """Retorna o timestamp do último sync do mirror (max synced_at de customers).

    Usado para informar o frescor dos dados no relatório de paridade.
    """
    try:
        with _mirror_connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT max(synced_at) FROM advbox_mirror.advbox_customers"
                )
                row = cur.fetchone()
                if row and row[0]:
                    return row[0].isoformat()
    except Exception:
        pass
    return None


# ── Modo sombra — comparação mirror vs API (Fase 3.1) ────────────────────────
def run_shadow() -> dict:
    """Modo sombra: compara mirror PG vs API AdvBox SEM escrever nada.

    Carrega ambas as fontes, compara métricas-chave e salva relatório
    de paridade em daily-logs/advbox_shadow_paridade_YYYY-MM-DD.json.

    GAPs esperados (documentados, não são bugs):
      GAP-1: cellphone ausente no mirror (só phone, ~2%) → taxa E.164 diverge
      GAP-2: campos humanizados ausentes (group, type, stage, responsible) →
             grupos e nota divergem; fallback à API supre na Fase 3.3
    """
    _require_env("ADVBOX_TOKEN")
    DAILY_LOGS_DIR.mkdir(parents=True, exist_ok=True)

    _log.info("=== MODO SOMBRA — comparação mirror vs API (sem escrita) ===")
    t_start = time.time()

    # ── 1. Carregar lado API ──────────────────────────────────────────────────
    _log.info("[shadow] Carregando customers da API AdvBox...")
    api_customers = advbox_paginate("/customers")
    _log.info("[shadow] %d customers carregados da API", len(api_customers))

    _log.info("[shadow] Carregando lawsuits da API AdvBox...")
    api_lawsuits_raw = advbox_paginate("/lawsuits")
    _log.info("[shadow] %d lawsuits carregados da API", len(api_lawsuits_raw))

    # Monta vínculos pelo lado API
    api_customer_lawsuits: dict[int, list[dict]] = {}
    for ls in api_lawsuits_raw:
        for cust in ls.get("customers", []):
            cid = cust.get("customer_id")
            if cid:
                api_customer_lawsuits.setdefault(cid, []).append(ls)

    # Métricas API
    api_customer_ids = {c["id"] for c in api_customers if c.get("id")}
    api_linked = sum(
        len(v) for k, v in api_customer_lawsuits.items() if k in api_customer_ids
    )
    api_orphan = sum(
        len(v) for k, v in api_customer_lawsuits.items() if k not in api_customer_ids
    )
    # Taxa de telefone E.164 pelo lado API
    api_phone_e164_count = sum(
        1 for c in api_customers
        if normalize_phone_e164(c.get("cellphone") or c.get("phone"))
    )
    # Grupos pelo lado API
    api_grupos_set = 0
    for c in api_customers:
        cid = c.get("id")
        if cid:
            grupos = _collect_grupos(api_customer_lawsuits.get(cid, []))
            if grupos:
                api_grupos_set += 1

    _log.info(
        "[shadow] API — customers=%d linked=%d orphan=%d phone_e164=%d grupos_set=%d",
        len(api_customers), api_linked, api_orphan, api_phone_e164_count, api_grupos_set,
    )

    # ── 2. Carregar lado mirror ───────────────────────────────────────────────
    _log.info("[shadow] Carregando customers do mirror PG...")
    try:
        mirror_customers = mirror_load_customers()
    except RuntimeError as e:
        _log.error("[shadow] Falha ao carregar mirror customers: %s", e)
        raise

    _log.info("[shadow] %d customers carregados do mirror", len(mirror_customers))

    _log.info("[shadow] Carregando vínculos customer↔processo do mirror PG...")
    try:
        mirror_cl = mirror_load_customer_lawsuits()
    except RuntimeError as e:
        _log.error("[shadow] Falha ao carregar mirror lawsuits: %s", e)
        raise

    mirror_freshness = mirror_get_freshness()

    # Métricas mirror
    mirror_customer_ids = {c["advbox_id"] for c in mirror_customers}
    mirror_linked = sum(
        len(v) for k, v in mirror_cl.items() if k in mirror_customer_ids
    )
    mirror_orphan = sum(
        len(v) for k, v in mirror_cl.items() if k not in mirror_customer_ids
    )
    # Taxa de telefone E.164 pelo lado mirror
    # Fase 3.2: mirror agora tem 'cellphone' (GAP-1 corrigido); usa cellphone or phone
    mirror_phone_e164_count = sum(
        1 for c in mirror_customers
        if normalize_phone_e164(c.get("cellphone") or c.get("phone"))
    )
    # Grupos pelo lado mirror
    # Fase 3.2: mirror agora tem 'group' (via alias "group" na query, coluna lawsuit_group)
    mirror_grupos_set = sum(
        1 for cid in mirror_customer_ids
        if _collect_grupos(mirror_cl.get(cid, []))  # 'group' agora disponível (GAP-2 corrigido)
    )

    _log.info(
        "[shadow] MIRROR — customers=%d linked=%d orphan=%d phone_e164=%d grupos_set=%d",
        len(mirror_customers), mirror_linked, mirror_orphan,
        mirror_phone_e164_count, mirror_grupos_set,
    )

    # ── 3. Calcular divergências ──────────────────────────────────────────────
    def _divergencia(val_mirror: int | float, val_api: int | float, label: str) -> dict:
        diff_abs = val_mirror - val_api
        pct = (diff_abs / val_api * 100) if val_api else 0.0
        return {
            "metrica": label,
            "valor_mirror": val_mirror,
            "valor_api": val_api,
            "divergencia_absoluta": diff_abs,
            "divergencia_pct": round(pct, 2),
        }

    metricas = [
        _divergencia(len(mirror_customers), len(api_customers), "customers_total"),
        _divergencia(mirror_linked, api_linked, "lawsuits_linked"),
        _divergencia(mirror_orphan, api_orphan, "lawsuits_orphan"),
        _divergencia(mirror_phone_e164_count, api_phone_e164_count, "phone_e164"),
        _divergencia(mirror_grupos_set, api_grupos_set, "attrs_grupo_set"),
    ]

    # Classificar cada métrica: GAP esperado vs divergência inesperada
    # Fase 3.2: GAP-1 (cellphone) e GAP-2 (group) foram corrigidos no ETL e mirror.
    # Agora phone_e164 e attrs_grupo_set devem convergir; se divergirem, é DIVERGENCIA_INESPERADA.
    GAPS_ESPERADOS = {
        "lawsuits_orphan": (
            "GAP-3: semântica diferente. No ingest, 'orphan' = lawsuits de customers que "
            "falharam no CRM (contacts_error). No mirror, 'orphan' = vínculos para customers "
            "ausentes em advbox_customers — como o mirror é consistente (FK), sempre 0. "
            "Mirror=0 é correto; a métrica compara conceitos distintos."
        ),
    }
    BASELINE_22_06 = {
        "customers_total": 952,  # contacts criados+atualizados no run 22/06
        "lawsuits_linked": 2332,
        "lawsuits_orphan": 1403,
        "attrs_grupo_set": 912,
    }

    divergencias_inesperadas: list[str] = []
    for m in metricas:
        key = m["metrica"]
        if key in GAPS_ESPERADOS:
            m["classificacao"] = "GAP_ESPERADO"
            m["nota"] = GAPS_ESPERADOS[key]
        else:
            # Verificar se está dentro de tolerância vs baseline API 22/06
            baseline = BASELINE_22_06.get(key)
            if baseline is not None:
                diff_vs_baseline = abs(m["valor_api"] - baseline)
                pct_vs_baseline = diff_vs_baseline / baseline * 100 if baseline else 0
                m["baseline_api_2206"] = baseline
                m["diff_vs_baseline"] = diff_vs_baseline
                m["pct_vs_baseline"] = round(pct_vs_baseline, 2)

            if abs(m["divergencia_pct"]) > 1.0:
                m["classificacao"] = "DIVERGENCIA_INESPERADA"
                divergencias_inesperadas.append(
                    f"{key}: mirror={m['valor_mirror']} vs api={m['valor_api']} ({m['divergencia_pct']:.1f}%)"
                )
            else:
                m["classificacao"] = "OK"

    elapsed = int(time.time() - t_start)

    # ── 4. Montar relatório ───────────────────────────────────────────────────
    relatorio = {
        "modo": "shadow",
        "data_hora": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "elapsed_seconds": elapsed,
        "mirror_freshness": mirror_freshness,
        "api_calls_advbox": stats.api_calls_advbox,
        "paridade": metricas,
        "divergencias_inesperadas": divergencias_inesperadas,
        "veredicto": "BLOQUEADO" if divergencias_inesperadas else "PARIDADE_OK",
        "nota_veredicto": (
            "Divergências inesperadas detectadas — corte da API (Fase 3.3) BLOQUEADO até resolver."
            if divergencias_inesperadas
            else "Sem divergências inesperadas. GAPs esperados documentados. "
                 "Paridade mirror≈API confirmada para métricas estruturais."
        ),
        "gaps_esperados": [
            {
                "id": "GAP-1",
                "descricao": "cellphone ausente no mirror (só phone, ~2%)",
                "impacto": "Taxa de telefone E.164 divergia; fallback à API supria na Fase 3.3",
                "resolucao": "RESOLVIDO em Fase 3.2: ETL captura cellphone; mirror tem ~20% preenchido (a cobertura da API em si). Paridade telefone agora deve convergir.",
            },
            {
                "id": "GAP-2",
                "descricao": "Campos humanizados ausentes no mirror (group, type, stage, responsible)",
                "impacto": "attrs_grupo_set=0 no mirror; nota consolidada sem detalhes; fallback à API supria",
                "resolucao": "RESOLVIDO em Fase 3.2: ETL captura lawsuit_group/lawsuit_type/stage/responsible/status_closure. Mirror tem 100% preenchido. Paridade grupos deve convergir.",
            },
            {
                "id": "GAP-3",
                "descricao": "Semântica diferente para lawsuits_orphan",
                "impacto": (
                    "No ingest, 'orphan'=lawsuits de customers que falharam no CRM. "
                    "No mirror, 'orphan'=vínculos sem customer em advbox_customers — "
                    "sempre 0 pois FK garante consistência. Conceitos distintos, não divergência real."
                ),
                "resolucao": "Não requer ação. Mirror consistente (FK), ingest usa conceito CRM-dependente.",
            },
        ],
    }

    # ── 5. Salvar relatório ───────────────────────────────────────────────────
    shadow_file = DAILY_LOGS_DIR / f"advbox_shadow_paridade_{TODAY}.json"
    with open(shadow_file, "w") as f:
        json.dump(relatorio, f, indent=2, ensure_ascii=False)
    _log.info("[shadow] Relatório salvo: %s", shadow_file)

    # ── 6. Resumo no stdout ───────────────────────────────────────────────────
    _log.info("=== SOMBRA CONCLUÍDA em %ds — veredicto: %s ===", elapsed, relatorio["veredicto"])
    if divergencias_inesperadas:
        _log.error("[shadow] DIVERGÊNCIAS INESPERADAS detectadas:")
        for d in divergencias_inesperadas:
            _log.error("  !! %s", d)
    else:
        _log.info("[shadow] Sem divergências inesperadas — GAPs 1 e 2 são esperados.")

    return relatorio


# ── Main ETL ──────────────────────────────────────────────────────────────────
def run_ingest(dry_run: bool = False, limit: int | None = None, resume: bool = True):
    _require_env("ADVBOX_TOKEN", "EVO_CRM_URL")
    # Either permanent token or JWT is acceptable
    if not os.environ.get("EVO_CRM_API_TOKEN") and not os.environ.get("EVO_CRM_TOKEN"):
        _log.error("Missing env var: EVO_CRM_API_TOKEN or EVO_CRM_TOKEN (at least one required)")
        sys.exit(1)
    DAILY_LOGS_DIR.mkdir(parents=True, exist_ok=True)

    _log.info(
        "=== AdvBox → CRM ingest START dry_run=%s limit=%s resume=%s ===",
        dry_run, limit, resume,
    )
    t_start = time.time()

    # ── Pre-load: checkpoint ────────────────────────────────────────────────
    processed_ids: set[int] = load_checkpoint(dry_run) if resume else set()

    # ── Pre-load: all lawsuits (one sweep, ~18 GETs for 1735 lawsuits) ─────
    _log.info("Fase 0: carregando todos os lawsuits do AdvBox...")
    all_lawsuits = advbox_paginate("/lawsuits")
    _log.info("  %d lawsuits carregados", len(all_lawsuits))

    # Build lookup: customer_id → list of lawsuit dicts
    customer_lawsuits: dict[int, list[dict]] = {}
    for ls in all_lawsuits:
        ls_id = ls.get("id")
        for cust in ls.get("customers", []):
            cid = cust.get("customer_id")
            if cid:
                customer_lawsuits.setdefault(cid, []).append(ls)

    _log.info("  %d customers têm lawsuits mapeados", len(customer_lawsuits))

    # ── Fase A: customers ────────────────────────────────────────────────────
    _log.info("Fase A: carregando customers do AdvBox e upserting contatos no CRM...")
    all_customers = advbox_paginate("/customers")
    stats.customers_total = len(all_customers)
    _log.info("  %d customers no AdvBox", stats.customers_total)

    if limit:
        all_customers = all_customers[:limit]
        _log.info("  Limitando a %d customers (--limit)", limit)

    # Map: advbox_customer_id → CRM contact_id (for Fase B)
    advbox_to_crm: dict[int, str | int] = {}

    for idx, customer in enumerate(all_customers):
        advbox_id = customer.get("id")
        if not advbox_id:
            _log.warning("customer sem id (offset=%d), pulando", idx)
            continue

        if advbox_id in processed_ids:
            _log.debug("skip (checkpoint) advbox_id=%d", advbox_id)
            # Still need to build the advbox_to_crm map for phase B
            if dry_run:
                advbox_to_crm[advbox_id] = f"dry-run-{advbox_id}"   # espelha o caminho de criação
            else:
                phone_e164 = normalize_phone_e164(customer.get("cellphone") or customer.get("phone"))
                email = customer.get("email")
                existing = crm_find_contact(advbox_id, phone_e164, email)
                if existing:
                    crm_id = existing.get("id")
                    if crm_id:
                        advbox_to_crm[advbox_id] = crm_id
            stats.contacts_skipped += 1
            continue

        name = (customer.get("name") or "").strip()
        phone_raw = customer.get("cellphone") or customer.get("phone")
        phone_e164 = normalize_phone_e164(phone_raw)
        email = (customer.get("email") or "").strip() or None

        # ── Structured fields (item 0.1) ────────────────────────────────────
        identification = customer.get("identification") or ""
        cpf_digits, tipo_pessoa = _classify_identification(identification)
        grupos = _collect_grupos(customer_lawsuits.get(advbox_id, []))

        _log.info(
            "[%d/%d] advbox_id=%d name=%r phone=%s email=%s tipo=%s grupos=%s cpf=%s",
            idx + 1, len(all_customers), advbox_id,
            name[:40] if name else "", phone_e164, email,
            tipo_pessoa, grupos, "set" if cpf_digits else "none",
        )

        if dry_run:
            _log.info(
                "  [dry-run] would upsert advbox_id=%d tipo=%s grupos=%s cpf=%s",
                advbox_id, tipo_pessoa, grupos, "would_set" if cpf_digits else "none",
            )
            advbox_to_crm[advbox_id] = f"dry-run-{advbox_id}"
            save_checkpoint(advbox_id, f"dry-run-{advbox_id}", "dry-run", dry_run=True)
            processed_ids.add(advbox_id)
            stats.contacts_created += 1  # counted as "would create" in dry-run
            if cpf_digits:
                stats.attrs_cpf_written += 1
            if tipo_pessoa != "desconhecido":
                stats.attrs_tipo_set += 1
            if grupos:
                stats.attrs_grupo_set += 1
            continue

        try:
            existing = crm_find_contact(advbox_id, phone_e164, email)

            if existing:
                crm_id = existing.get("id")
                # ── Protection: never overwrite manually-set structured fields ──
                existing_attrs = existing.get("custom_attributes") or {}
                extra_attrs: dict = {}
                if tipo_pessoa != "desconhecido":
                    if not (existing_attrs.get("tipo_pessoa") or "").strip():
                        extra_attrs["tipo_pessoa"] = tipo_pessoa
                if cpf_digits:
                    if not (existing_attrs.get("cpf_cnpj") or "").strip():
                        extra_attrs["cpf_cnpj"] = cpf_digits
                if grupos:
                    existing_grupos = existing_attrs.get("grupo_atuacao") or []
                    if not existing_grupos:
                        extra_attrs["grupo_atuacao"] = grupos

                result = crm_update_contact(
                    crm_id, name, phone_e164, email, advbox_id,
                    extra_attrs=extra_attrs or None,
                )
                if result:
                    advbox_to_crm[advbox_id] = crm_id
                    crm_add_label(crm_id, "cliente-advbox")
                    save_checkpoint(advbox_id, crm_id, "updated", dry_run=dry_run)
                    processed_ids.add(advbox_id)
                    stats.contacts_updated += 1
                    if "cpf_cnpj" in extra_attrs:
                        stats.attrs_cpf_written += 1
                    if "tipo_pessoa" in extra_attrs:
                        stats.attrs_tipo_set += 1
                    if "grupo_atuacao" in extra_attrs:
                        stats.attrs_grupo_set += 1
                    _log.info(
                        "  updated crm_id=%s tipo=%s grupos=%s cpf=%s",
                        crm_id, tipo_pessoa, grupos,
                        "gravado" if "cpf_cnpj" in extra_attrs else "skip(já_existe)",
                    )
                else:
                    stats.contacts_error += 1
            else:
                # New contact — write all structured fields freely (no existing data to protect)
                extra_attrs = {}
                if tipo_pessoa != "desconhecido":
                    extra_attrs["tipo_pessoa"] = tipo_pessoa
                if cpf_digits:
                    extra_attrs["cpf_cnpj"] = cpf_digits
                if grupos:
                    extra_attrs["grupo_atuacao"] = grupos

                result = crm_create_contact(
                    name, phone_e164, email, advbox_id,
                    extra_attrs=extra_attrs or None,
                )
                if result:
                    crm_id = _extract_crm_id(result)
                    if crm_id:
                        advbox_to_crm[advbox_id] = crm_id
                        crm_add_label(crm_id, "cliente-advbox")
                        save_checkpoint(advbox_id, crm_id, "created", dry_run=dry_run)
                        processed_ids.add(advbox_id)
                        stats.contacts_created += 1
                        if cpf_digits:
                            stats.attrs_cpf_written += 1
                        if tipo_pessoa != "desconhecido":
                            stats.attrs_tipo_set += 1
                        if grupos:
                            stats.attrs_grupo_set += 1
                        _log.info(
                            "  created crm_id=%s tipo=%s grupos=%s cpf=%s",
                            crm_id, tipo_pessoa, grupos,
                            "gravado" if cpf_digits else "none",
                        )
                    else:
                        _log.warning("  create returned no id: %s", str(result)[:200])
                        stats.contacts_error += 1
                else:
                    stats.contacts_error += 1

        except Exception as e:
            _log.error("  ERRO ao processar advbox_id=%d: %s", advbox_id, e)
            stats.contacts_error += 1

    # ── Fase B: lawsuits → notas nos contatos ────────────────────────────────
    _log.info("Fase B: vinculando processos aos contatos no CRM...")

    for advbox_id, crm_id in advbox_to_crm.items():
        lawsuits = customer_lawsuits.get(advbox_id, [])
        if not lawsuits:
            continue

        stats.lawsuits_linked += len(lawsuits)

        if dry_run:
            _log.info(
                "  [dry-run] crm_id=%s advbox_id=%d → %d processo(s)",
                crm_id, advbox_id, len(lawsuits),
            )
            stats.notes_created += 1
            continue

        try:
            # Update qtd_processos in custom_attributes
            crm_update_custom_attributes(crm_id, {
                "advbox_customer_id": str(advbox_id),
                "origem": "advbox",
                "qtd_processos": len(lawsuits),
            })

            # Check if note already exists
            if crm_has_advbox_note(crm_id):
                _log.debug("  nota AdvBox já existe crm_id=%s — pulando", crm_id)
                stats.notes_skipped += 1
                continue

            # Build and post note
            note_content = build_lawsuit_note(lawsuits)
            if crm_add_note(crm_id, note_content):
                stats.notes_created += 1
                _log.info("  nota criada crm_id=%s lawsuits=%d", crm_id, len(lawsuits))
            else:
                _log.warning("  falha ao criar nota crm_id=%s", crm_id)

        except Exception as e:
            _log.error("  ERRO ao vincular processos crm_id=%s advbox_id=%d: %s", crm_id, advbox_id, e)

    # Orphan lawsuits (lawsuit has customers not found in CRM map)
    for advbox_id, lawsuits in customer_lawsuits.items():
        if advbox_id not in advbox_to_crm:
            stats.lawsuits_orphan += len(lawsuits)

    # ── Final report ──────────────────────────────────────────────────────────
    elapsed = int(time.time() - t_start)
    report = {
        "proveniencia": {
            "fonte": "AdvBox /customers + /lawsuits",
            "data_hora": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
            "dry_run": dry_run,
            "elapsed_seconds": elapsed,
        },
        "stats": stats.report(),
    }

    _log.info("=== AdvBox → CRM ingest DONE elapsed=%ds ===", elapsed)
    _log.info("Resumo: %s", json.dumps(stats.report(), ensure_ascii=False))

    # Write report to daily-logs
    log_file = DAILY_LOGS_DIR / f"advbox_ingest_{TODAY}{'_dryrun' if dry_run else ''}.json"
    with open(log_file, "w") as f:
        json.dump(report, f, indent=2, ensure_ascii=False)
    _log.info("Relatório gravado: %s", log_file)

    return report


# ── CLI ───────────────────────────────────────────────────────────────────────
def main():
    p = argparse.ArgumentParser(description="ETL AdvBox → Evo CRM: ingestão completa")
    p.add_argument("--dry-run", action="store_true", help="Sem escrita no CRM")
    p.add_argument("--limit", type=int, default=None, help="Processar só N customers")
    p.add_argument(
        "--no-resume", dest="resume", action="store_false",
        help="Ignorar checkpoint e re-processar tudo",
    )
    p.add_argument(
        "--shadow", action="store_true",
        help=(
            "Modo sombra (Fase 3.1): compara mirror PG vs API AdvBox. "
            "NÃO escreve no CRM nem em nenhum banco. Observação pura. "
            "Exige ADVBOX_MIRROR_DSN no .env e psycopg disponível."
        ),
    )
    args = p.parse_args()

    if args.shadow:
        report = run_shadow()
    else:
        report = run_ingest(dry_run=args.dry_run, limit=args.limit, resume=args.resume)
    print(json.dumps(report, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
