#!/usr/bin/env python3
"""
advbox_etl.py — ETL AdvBox -> PostgreSQL (schema advbox_mirror) | Escritório Lopes & Isensee
Autor: Dex (agente de dados/BI). controller_li / 15-06-2026.

PIPELINE: Extract (API AdvBox v1, paginado) -> Transform (puro) -> Load (UPSERT idempotente).

Entidades: customers, lawsuits, posts (+ post_users via users[]), transactions.
Destino:   advbox_mirror.{advbox_customers, advbox_lawsuits, advbox_posts,
                            advbox_post_users, advbox_transactions}

USO:
  PY=/home/fabioisensee/Projetos/Ativos/controller_li/.venv/bin/python   # tem requests+psycopg
  $PY advbox_etl.py --selftest                 # testes de transform offline (sem API/DB)
  $PY advbox_etl.py --dry-run --entity customers --limit-pages 1   # preview (sem gravar)
  $PY advbox_etl.py --entity all               # carga completa (UPSERT) — re-rodável
  $PY advbox_etl.py --entity transactions --tx-competence-start 06/2026 --tx-competence-end 06/2026

Env: ADVBOX_TOKEN (obrigatório p/ extrair) | ADVBOX_MIRROR_DSN (opcional, default abaixo).

NOTA cross-source: alimentado SÓ pela API, o espelho é fonte ÚNICA (tudo source_band='live');
o dedup por hash é rede de segurança, NÃO a correção dos ~40% do banco legado
(aquele inflava porque misturava migração + API na MESMA tabela). Ver [C]ETL.md.
"""
import argparse
import hashlib
import os
import re
import sys
import time
from datetime import datetime, date, timezone, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

import requests

try:
    import psycopg
except ModuleNotFoundError:
    psycopg = None  # só necessário no load; --selftest/--dry-run rodam sem psycopg

# ───────────────────────────── config ─────────────────────────────
BASE_URL = "https://app.advbox.com.br/api/v1"
SCHEMA = "advbox_mirror"
DEFAULT_DSN = "postgresql://controller:controller_dev_2026@127.0.0.1:5433/controller_li"
GET_RPM = 25                 # margem sob o limite oficial 30/min (o app controller_li também consome a API)
PAGE_SIZE = 100              # paginação (máx recomendado)
HARD_PAGE_CAP = 1000         # trava anti-loop (100k linhas)
BR_TZ = timezone(timedelta(hours=-3))   # America/Sao_Paulo/Bahia (sem horário de verão desde 2019)
CATEGORIA_PARCERIA = 34   # category_id de parcerias — vencimento obrigatório no dia 05

USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AdvboxController/2.0"  # User-Agent obrigatório (WAF)

# Alertas ETL acumulados durante a fase de transform; gravados em etl_alertas no load.
_pending_alertas: list[dict] = []


def _load_dotenv():
    """Carrega o primeiro .env subindo a árvore a partir deste arquivo (não sobrescreve env já setado)."""
    for parent in Path(__file__).resolve().parents:
        env = parent / ".env"
        if env.exists():
            for line in env.read_text().splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k, v = k.strip(), v.strip().strip('"').strip("'")
                if k and k not in os.environ:
                    os.environ[k] = v
            return


_load_dotenv()


# ───────────────────────────── extract ─────────────────────────────
class _Pacer:
    def __init__(self, rpm):
        self.interval = 60.0 / rpm if rpm > 0 else 0
        self.last = 0.0

    def wait(self):
        if self.interval <= 0:
            return
        gap = time.time() - self.last
        if gap < self.interval:
            time.sleep(self.interval - gap)
        self.last = time.time()


class AdvboxExtractor:
    """Cliente paginado da API AdvBox v1 (Session + User-Agent + pacer 30/min)."""

    def __init__(self, token=None):
        self.token = token or os.environ.get("ADVBOX_TOKEN")
        if not self.token:
            sys.exit("ERRO: ADVBOX_TOKEN não definido (env ou .env). Gere em AdvBox > Configurações > Integrações e API.")
        self.s = requests.Session()
        self.pacer = _Pacer(GET_RPM)

    def _get(self, path, params, _retries=4):
        self.pacer.wait()
        r = self.s.get(f"{BASE_URL}{path}", params=params, timeout=30, headers={
            "Accept": "application/json",
            "Authorization": f"Bearer {self.token}",
            "User-Agent": USER_AGENT,
        })
        if r.status_code == 429:
            if _retries > 0:
                wait_s = int(r.headers.get("Retry-After") or 60)
                print(f"  · 429 rate limit — aguardando {wait_s}s e repetindo (restam {_retries})…",
                      file=sys.stderr, flush=True)
                time.sleep(wait_s)
                return self._get(path, params, _retries - 1)
            sys.exit("AdvBox 429 persistente após retries — pare e rode mais tarde.")
        if r.status_code == 401:
            sys.exit("AdvBox 401 — ADVBOX_TOKEN inválido/expirado.")
        if r.status_code == 403:
            sys.exit(f"AdvBox 403 (Cloudflare WAF). User-Agent/Session faltando? Body: {r.text[:300]}")
        r.raise_for_status()
        return r.json() if r.text else {}

    def paginate(self, path, params=None, limit_pages=None):
        """Itera por todas as páginas. Para quando uma página vem com < PAGE_SIZE itens
        (robusto contra totalCount super-reportado da AdvBox)."""
        params = dict(params or {})
        offset, pages = 0, 0
        while True:
            page = self._get(path, {**params, "limit": PAGE_SIZE, "offset": offset})
            data = page.get("data", page) if isinstance(page, dict) else page
            data = data or []
            for item in data:
                yield item
            pages += 1
            if len(data) < PAGE_SIZE or pages >= HARD_PAGE_CAP:
                break
            if limit_pages and pages >= limit_pages:
                break
            offset += PAGE_SIZE


# ───────────────────────────── transform (puro) ─────────────────────────────
def parse_amount_br(v):
    """'82,80'->82.80 ; '1.234,56'->1234.56 ; '-50,00'->-50.00 ; None->None.
    Remove ponto de milhar ANTES de trocar vírgula por ponto (replace simples quebraria milhar)."""
    if v is None or v == "":
        return None
    if isinstance(v, (int, float, Decimal)):
        return Decimal(str(v))
    s = str(v).strip()
    if "," in s:                       # vírgula é o decimal -> ponto é milhar
        s = s.replace(".", "").replace(",", ".")
    try:
        return Decimal(s)
    except InvalidOperation:
        return None


def parse_date(v):
    """'YYYY-MM-DD' ou datetime string -> date. None se vazio/ inválido."""
    if not v:
        return None
    s = str(v).strip().replace("T", " ")
    try:
        return datetime.strptime(s[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def parse_ts(v):
    """'YYYY-MM-DD HH:MM:SS' (ou ISO) -> datetime aware (-03 se naive). None se vazio."""
    if not v:
        return None
    s = str(v).strip().replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(s[:19] if len(s) >= 19 else s, fmt)
            return dt.replace(tzinfo=BR_TZ)
        except ValueError:
            continue
    return None


def clean(v):
    if v is None:
        return None
    s = str(v).strip()
    return s or None


def norm_state(v):
    s = clean(v)
    return s[:2].upper() if s else None


def tx_hash(date_payment, amount, description, categories_id, cost_centers_id):
    """Chave de negócio ESTÁVEL cross-source. DEVE casar com o COMMENT do schema e o [C]README.md."""
    key = "|".join([
        date_payment.isoformat() if isinstance(date_payment, date) else "",
        f"{amount:.2f}" if amount is not None else "",
        (description or "").strip().lower(),
        str(categories_id) if categories_id not in (None, "") else "",
        str(cost_centers_id) if cost_centers_id not in (None, "") else "",
    ])
    return hashlib.md5(key.encode("utf-8")).hexdigest()


def _lawsuit_id_from_post(rec):
    """posts trazem lawsuits_id direto e/ou lawsuit{} como dict."""
    if rec.get("lawsuits_id"):
        return rec["lawsuits_id"]
    law = rec.get("lawsuit")
    if isinstance(law, dict):
        return law.get("id")
    return None


# row builders -> dict de colunas (None onde ausente)
def build_customer(r):
    return {
        "advbox_id": r["id"], "name": clean(r.get("name")) or "(sem nome)",
        "identification": clean(r.get("identification")), "email": clean(r.get("email")),
        "phone": clean(r.get("phone")),
        # Fase 3.2: cellphone é o campo primário para matching E.164 (priorizado sobre phone no ingest CRM)
        "cellphone": clean(r.get("cellphone")),
        "city": clean(r.get("city")),
        "state": norm_state(r.get("state")), "birthdate": parse_date(r.get("birthdate")),
        "created_at": parse_ts(r.get("created_at")),
    }


def _primary_customer_id(r):
    """Retorna o customer_id do 1º elemento de customers[] (parte principal — convenção, não verdade jurídica).
    None se a lista estiver vazia ou o campo ausente. Corrige D-a: r.get('customers_id') era inexistente."""
    custs = r.get("customers") or []
    return custs[0].get("customer_id") if custs else None


def build_lawsuit(r):
    # status_closure: timestamp de encerramento (string "YYYY-MM-DD HH:MM:SS") ou null se ativo.
    # NÃO é booleano — é a data/hora do encerramento. parse_ts converte para TIMESTAMPTZ.
    # type_lawsuit_id (sem 's') é o campo correto na API; type_lawsuits_id é o campo legado do schema.
    return {
        "advbox_id": r["id"], "process_number": clean(r.get("process_number")),
        "protocol_number": clean(r.get("protocol_number")),
        # customers_id = parte principal (customers[0]) — best-effort; junção é a fonte canônica.
        # Corrige D-a: campo 'customers_id' não existe na raiz do registro de /lawsuits.
        "customers_id": _primary_customer_id(r),
        "users_id": r.get("users_id"), "status": clean(r.get("status")),
        "stages_id": r.get("stages_id"),
        # type_lawsuits_id: ID numérico legado (mantido para compatibilidade)
        "type_lawsuits_id": r.get("type_lawsuits_id") or r.get("type_lawsuit_id"),
        "competence": clean(r.get("competence")), "notes": clean(r.get("notes")),
        "created_at": parse_ts(r.get("created_at")),
        # Fase 3.2 — campos humanizados para o ingest CRM (GAP 2)
        "lawsuit_group": clean(r.get("group")),        # "CÍVEL", "ADMINISTRATIVO", etc.
        "lawsuit_type":  clean(r.get("type")),         # tipo humanizado longo
        "stage":         clean(r.get("stage")),        # fase processual humanizada
        "responsible":   clean(r.get("responsible")),  # nome do responsável
        "status_closure": parse_ts(r.get("status_closure")),  # NULL=ativo, timestamp=encerrado
    }


def build_lawsuit_customers(r):
    """Explode customers[] em linhas da junção (lawsuit_advbox_id, customer_advbox_id, is_primary).
    is_primary = True apenas para o 1º item (convenção, não verdade jurídica).
    Deduplica por customer_id (mesmo padrão de build_post_users)."""
    out, seen = [], set()
    for i, c in enumerate(r.get("customers") or []):
        cid = c.get("customer_id")
        if cid is None or cid in seen:
            continue
        seen.add(cid)
        out.append({
            "lawsuit_advbox_id": r["id"],
            "customer_advbox_id": cid,
            "is_primary": i == 0,
        })
    return out


def build_post(r):
    return {
        "advbox_id": r["id"], "task": clean(r.get("task")),
        "date_deadline": parse_date(r.get("date_deadline")),
        "date_start": parse_date(r.get("date")), "created_at": parse_ts(r.get("created_at")),
        "reward": parse_amount_br(r.get("reward")), "notes": clean(r.get("notes")),
        "local": clean(r.get("local")), "lawsuits_id": _lawsuit_id_from_post(r),
    }


def build_post_users(r):
    """Explode users[] em linhas (post_id, user_id, ...). important/urgent são POR USUÁRIO."""
    out = []
    for u in (r.get("users") or []):
        uid = u.get("user_id")
        if uid is None:
            continue
        out.append({
            "post_id": r["id"], "user_id": uid, "name": clean(u.get("name")),
            "completed": parse_ts(u.get("completed")),
            "important": bool(u.get("important")) if u.get("important") is not None else None,
            "urgent": bool(u.get("urgent")) if u.get("urgent") is not None else None,
        })
    return out


def build_transaction(r):
    """Retorna (row|None, motivo_descarte|None). Descarta linhas que violariam o schema (entry_type/amount)."""
    et = clean(r.get("entry_type"))
    if et not in ("income", "expense"):
        return None, "entry_type ausente/inválido"
    amount = parse_amount_br(r.get("amount"))
    if amount is None or amount <= 0:
        return None, "amount nulo/<=0"
    date_payment = parse_date(r.get("date_payment"))
    desc = clean(r.get("description"))
    # V8: truncar descrições > 150 chars (API quirk → HTTP 500 no PUT posterior)
    if desc and len(desc) > 150:
        desc = desc[:147] + "..."
    # V9: substituir × U+00D7 (API quirk → HTTP 500 no PUT posterior)
    if desc and "×" in desc:
        desc = desc.replace("×", "x")
    cat = r.get("categories_id")
    cc = r.get("cost_centers_id")
    date_due = parse_date(r.get("date_due"))
    row = {
        "advbox_id": r["id"], "hash": tx_hash(date_payment, amount, desc, cat, cc),
        "entry_type": et, "amount_text": clean(r.get("amount")), "amount": amount,
        "date_due": date_due, "date_payment": date_payment,
        "description": desc, "categories_id": cat, "cost_centers_id": cc,
        "customers_id": r.get("customers_id"), "lawsuits_id": r.get("lawsuits_id") or r.get("lawsuit_id"),
        "competence": clean(r.get("competence")), "departments_id": r.get("departments_id"),
        "created_at": parse_ts(r.get("created_at")),
    }
    # Alerta ETL: parceria (cat=34) com dia de vencimento diferente de 05.
    # Validação do MÊS correto (deve ser M+1 do recebimento) fica na skill
    # fin-li-apuracao-folha-mensal — aqui monitoramos apenas o DIA.
    if cat == CATEGORIA_PARCERIA and date_due and date_due.day != 5:
        _pending_alertas.append({
            "advbox_id": r["id"],
            "tipo": "PARCERIA_DIA_IRREGULAR",
            "detalhe": (
                f"cat=34, date_due={date_due.isoformat()}, dia={date_due.day} "
                f"(esperado 05 — regra: parceria vence dia 05 do mês seguinte ao recebimento)"
            ),
        })
    return row, None


# ───────────────────────────── load (UPSERT) ─────────────────────────────
COLS = {
    "advbox_customers": ["advbox_id", "name", "identification", "email", "phone", "cellphone", "city", "state", "birthdate", "created_at"],
    "advbox_lawsuits": ["advbox_id", "process_number", "protocol_number", "customers_id", "users_id", "status", "stages_id", "type_lawsuits_id", "competence", "notes", "created_at", "lawsuit_group", "lawsuit_type", "stage", "responsible", "status_closure"],
    "advbox_lawsuit_customers": ["lawsuit_advbox_id", "customer_advbox_id", "is_primary"],
    "advbox_posts": ["advbox_id", "task", "date_deadline", "date_start", "created_at", "reward", "notes", "local", "lawsuits_id"],
    "advbox_post_users": ["post_id", "user_id", "name", "completed", "important", "urgent"],
    "advbox_transactions": ["advbox_id", "hash", "entry_type", "amount_text", "amount", "date_due", "date_payment", "description", "categories_id", "cost_centers_id", "customers_id", "lawsuits_id", "competence", "departments_id", "created_at"],
}
CONFLICT = {
    "advbox_customers": ["advbox_id"], "advbox_lawsuits": ["advbox_id"],
    "advbox_lawsuit_customers": ["lawsuit_advbox_id", "customer_advbox_id"],
    "advbox_posts": ["advbox_id"], "advbox_post_users": ["post_id", "user_id"],
    "advbox_transactions": ["advbox_id"],
}


def _flush_etl_alertas(cur) -> int:
    """Grava alertas acumulados em advbox_mirror.etl_alertas. Limpa a lista global. Retorna count."""
    global _pending_alertas
    if not _pending_alertas:
        return 0
    cur.executemany(
        "INSERT INTO advbox_mirror.etl_alertas (advbox_id, tipo, detalhe) VALUES (%s, %s, %s)",
        [(a["advbox_id"], a["tipo"], a["detalhe"]) for a in _pending_alertas],
    )
    n = len(_pending_alertas)
    _pending_alertas = []
    return n


def _upsert(cur, table, rows):
    if not rows:
        return 0
    cols = COLS[table]
    conflict = CONFLICT[table]
    ph = "(" + ", ".join(["%s"] * len(cols)) + ")"
    setlist = ", ".join(f"{c}=EXCLUDED.{c}" for c in cols if c not in conflict) + ", synced_at=now()"
    sql = (f"INSERT INTO {SCHEMA}.{table} ({', '.join(cols)}) VALUES {ph} "
           f"ON CONFLICT ({', '.join(conflict)}) DO UPDATE SET {setlist}")
    cur.executemany(sql, [tuple(r.get(c) for c in cols) for r in rows])
    return len(rows)


def _existing_ids(cur, table, col="advbox_id"):
    cur.execute(f"SELECT {col} FROM {SCHEMA}.{table}")
    return {row[0] for row in cur.fetchall()}


def _nullify_orphans(rows, fk_col, valid_ids):
    """Anula FK que não existe no pai (espelho de fonte externa pode ter referência órfã)."""
    n = 0
    for r in rows:
        if r.get(fk_col) is not None and r[fk_col] not in valid_ids:
            r[fk_col] = None
            n += 1
    return n


# ───────────────────────────── orchestration ─────────────────────────────
def log(msg):
    print(msg, flush=True)


def run(entities, dsn, dry_run=False, limit_pages=None, tx_filters=None, extra_filters=None):
    ext = AdvboxExtractor()
    extra_filters = extra_filters or {}
    summary = {}

    def collect(path, builder, params=None):
        raw = list(ext.paginate(path, params=params, limit_pages=limit_pages))
        rows = [builder(r) for r in raw]
        return raw, rows

    conn = None
    if not dry_run:
        if psycopg is None:
            sys.exit("ERRO: psycopg não instalado neste interpretador. Use o venv do controller_li.")
        conn = psycopg.connect(dsn)

    try:
        cust_ids, law_ids = set(), set()

        if "customers" in entities:
            log("• customers: extraindo…")
            raw, rows = collect("/customers", build_customer, extra_filters.get("customers"))
            log(f"  {len(rows)} clientes")
            if not dry_run:
                with conn.cursor() as cur:
                    _upsert(cur, "advbox_customers", rows)
                conn.commit()
            summary["customers"] = len(rows)

        if "lawsuits" in entities:
            log("• lawsuits: extraindo…")
            raw, rows = collect("/lawsuits", build_lawsuit, extra_filters.get("lawsuits"))
            if not dry_run:
                with conn.cursor() as cur:
                    cust_ids = _existing_ids(cur, "advbox_customers")
                    norf = _nullify_orphans(rows, "customers_id", cust_ids)
                    _upsert(cur, "advbox_lawsuits", rows)
                    # Patch 3: carregar junção N:N processo↔cliente.
                    # cust_ids já lido acima — não re-query (refinamento #3).
                    # customers_id escalar é best-effort; a junção é a fonte canônica do vínculo.
                    links = [lk for ls in raw for lk in build_lawsuit_customers(ls)]
                    valid = [lk for lk in links if lk["customer_advbox_id"] in cust_ids]
                    orf_links = len(links) - len(valid)
                    _upsert(cur, "advbox_lawsuit_customers", valid)
                conn.commit()
                if norf:
                    log(f"  ⚠ {norf} processo(s) com customers_id órfão -> NULL")
                if orf_links:
                    log(f"  ⚠ {orf_links} vínculo(s) processo↔cliente órfão estrutural (cliente não espelhado) — descartados")
                summary["lawsuit_customers"] = len(valid)
            log(f"  {len(rows)} processos")
            summary["lawsuits"] = len(rows)

        if "posts" in entities:
            log("• posts: extraindo…")
            raw = list(ext.paginate("/posts", params=extra_filters.get("posts"), limit_pages=limit_pages))
            posts = [build_post(r) for r in raw]
            pusers = [pu for r in raw for pu in build_post_users(r)]
            if not dry_run:
                with conn.cursor() as cur:
                    law_ids = _existing_ids(cur, "advbox_lawsuits")
                    norf = _nullify_orphans(posts, "lawsuits_id", law_ids)
                    _upsert(cur, "advbox_posts", posts)
                    _upsert(cur, "advbox_post_users", pusers)
                conn.commit()
                if norf:
                    log(f"  ⚠ {norf} tarefa(s) com lawsuits_id órfão -> NULL")
            log(f"  {len(posts)} tarefas, {len(pusers)} responsáveis (post_users)")
            summary["posts"] = len(posts)
            summary["post_users"] = len(pusers)

        if "transactions" in entities:
            log("• transactions: extraindo…")
            params = dict(extra_filters.get("transactions") or {})
            params.update(tx_filters or {})
            raw = list(ext.paginate("/transactions", params=params, limit_pages=limit_pages))
            _pending_alertas.clear()   # garantir lista limpa antes do transform
            rows, dropped = [], {}
            for r in raw:
                row, reason = build_transaction(r)
                if row:
                    rows.append(row)
                else:
                    dropped[reason] = dropped.get(reason, 0) + 1
            if not dry_run:
                with conn.cursor() as cur:
                    cust_ids = _existing_ids(cur, "advbox_customers")
                    law_ids = _existing_ids(cur, "advbox_lawsuits")
                    n1 = _nullify_orphans(rows, "customers_id", cust_ids)
                    n2 = _nullify_orphans(rows, "lawsuits_id", law_ids)
                    _upsert(cur, "advbox_transactions", rows)
                    n_alertas = _flush_etl_alertas(cur)
                conn.commit()
                if n1 or n2:
                    log(f"  ⚠ órfãos anulados: customers_id={n1}, lawsuits_id={n2}")
                if n_alertas:
                    log(f"  ⚠ {n_alertas} alerta(s) ETL gravado(s) em etl_alertas (PARCERIA_DIA_IRREGULAR)")
            log(f"  {len(rows)} transações carregadas" + (f" | DESCARTADAS: {dropped}" if dropped else ""))
            summary["transactions"] = len(rows)
            if dropped:
                summary["transactions_dropped"] = dropped

        # validação pós-carga
        if not dry_run:
            validate(conn)
    finally:
        if conn:
            conn.close()

    stamp = datetime.now(BR_TZ).strftime("%d/%m/%Y %H:%M")
    log("\n" + "=" * 60)
    log(f"RESUMO ETL — {stamp} (-03) | fonte: API AdvBox v1 | destino: {SCHEMA}")
    for k, v in summary.items():
        log(f"  {k}: {v}")
    if dry_run:
        log("  (DRY-RUN — nada foi gravado)")
    log("=" * 60)
    return summary


def validate(conn):
    """Gate de qualidade pós-carga: contagens, nulos críticos, dedup, frescor."""
    log("\n— validação pós-carga —")
    checks = [
        ("advbox_customers",  "SELECT count(*), count(*) FILTER (WHERE name IS NULL) FROM {s}.advbox_customers"),
        ("advbox_lawsuits",   "SELECT count(*), 0 FROM {s}.advbox_lawsuits"),
        ("advbox_posts",      "SELECT count(*), 0 FROM {s}.advbox_posts"),
        ("advbox_post_users", "SELECT count(*), count(*) FILTER (WHERE user_id IS NULL) FROM {s}.advbox_post_users"),
        ("advbox_transactions","SELECT count(*), count(*) FILTER (WHERE entry_type IS NULL OR amount IS NULL OR hash IS NULL) FROM {s}.advbox_transactions"),
    ]
    with conn.cursor() as cur:
        for name, q in checks:
            cur.execute(q.format(s=SCHEMA))
            total, bad = cur.fetchone()
            flag = "  ⚠ NULOS CRÍTICOS" if bad else ""
            log(f"  {name}: {total} linhas, {bad} nulos críticos{flag}")
        # dedup: hash duplicado (esperado 0 numa carga só-API)
        cur.execute(f"SELECT count(*)-count(DISTINCT hash) FROM {SCHEMA}.advbox_transactions")
        dup = cur.fetchone()[0]
        log(f"  transactions: {dup} hash(es) duplicado(s) " + ("⚠ (dedup nas queries cobre)" if dup else "(fonte única OK)"))


# ───────────────────────────── self-test (offline) ─────────────────────────────
def selftest():
    f = []
    def ck(cond, msg):
        f.append((cond, msg)); print(("  ok " if cond else "  FALHOU ") + msg)

    ck(parse_amount_br("82,80") == Decimal("82.80"), "amount '82,80' -> 82.80")
    ck(parse_amount_br("1.234,56") == Decimal("1234.56"), "amount milhar '1.234,56' -> 1234.56")
    ck(parse_amount_br("1.000.000,00") == Decimal("1000000.00"), "amount '1.000.000,00' -> 1000000.00")
    ck(parse_amount_br("-50,00") == Decimal("-50.00"), "amount negativo '-50,00' -> -50.00")
    ck(parse_amount_br(None) is None and parse_amount_br("") is None, "amount None/'' -> None")
    ck(parse_date("2026-06-20") == date(2026, 6, 20), "date 'YYYY-MM-DD'")
    ck(parse_date("2026-06-20 10:00:00") == date(2026, 6, 20), "date a partir de datetime string")
    ck(parse_date(None) is None, "date None -> None")
    ts = parse_ts("2025-12-18 17:27:50")
    ck(ts is not None and ts.year == 2025 and ts.utcoffset() == timedelta(hours=-3), "ts aware -03")
    ck(parse_ts(None) is None, "ts None -> None (pendente)")
    h1 = tx_hash(date(2026, 6, 10), Decimal("100.00"), "Honorario X", 34, 33715)
    h2 = tx_hash(date(2026, 6, 10), Decimal("100.00"), "  HONORARIO x ", 34, 33715)  # strip+lower iguala
    h3 = tx_hash(date(2026, 6, 10), Decimal("100.00"), "Honorario Y", 34, 33715)
    ck(h1 == h2, "hash estável (strip/lower na description)")
    ck(h1 != h3, "hash sensível à description")
    post = {"id": 900002, "task": "Contestacao", "date": "2026-06-01", "date_deadline": "2026-06-20",
            "reward": "30,00", "lawsuit": {"id": 700001}, "users": [
                {"user_id": 145428, "name": "Fabio", "completed": None, "urgent": True, "important": False},
                {"user_id": 222, "name": "Outro", "completed": "2026-06-10 09:00:00"}]}
    p = build_post(post)
    ck(p["lawsuits_id"] == 700001 and p["reward"] == Decimal("30.00"), "post: lawsuit dict + reward")
    pus = build_post_users(post)
    ck(len(pus) == 2 and pus[0]["completed"] is None and pus[0]["urgent"] is True, "post_users: split + completed/urgent por usuário")
    txok, _ = build_transaction({"id": 150000, "entry_type": "income", "amount": "100,00",
                                 "date_payment": "2026-06-10", "description": "X", "categories_id": 34, "cost_centers_id": 33715})
    ck(txok and txok["amount"] == Decimal("100.00") and len(txok["hash"]) == 32, "transaction válida -> row + hash")
    bad, reason = build_transaction({"id": 1, "entry_type": None, "amount": "10,00"})
    ck(bad is None and "entry_type" in reason, "transaction sem entry_type -> descartada")
    bad2, reason2 = build_transaction({"id": 2, "entry_type": "income", "amount": "0,00"})
    ck(bad2 is None and "amount" in reason2, "transaction amount<=0 -> descartada")

    # build_lawsuit_customers
    lawsuit_2cust = {"id": 999001, "customers": [
        {"customer_id": 100}, {"customer_id": 200}, {"customer_id": 100}  # 100 duplicado -> dedup
    ]}
    lc = build_lawsuit_customers(lawsuit_2cust)
    ck(len(lc) == 2, "lawsuit_customers: 3 entradas (1 dup) -> 2 linhas dedupadas")
    ck(lc[0]["is_primary"] is True and lc[1]["is_primary"] is False, "lawsuit_customers: is_primary só no 1º")
    ck(lc[0]["customer_advbox_id"] == 100 and lc[1]["customer_advbox_id"] == 200, "lawsuit_customers: customer_ids corretos")
    lawsuit_empty = {"id": 999002, "customers": []}
    lc_empty = build_lawsuit_customers(lawsuit_empty)
    ck(lc_empty == [], "lawsuit_customers: customers[] vazio -> []")
    lawsuit_none = {"id": 999003}
    ck(build_lawsuit_customers(lawsuit_none) == [], "lawsuit_customers: campo customers ausente -> []")
    # _primary_customer_id
    ck(_primary_customer_id({"customers": [{"customer_id": 42}]}) == 42, "_primary_customer_id: retorna id do 1º")
    ck(_primary_customer_id({"customers": []}) is None, "_primary_customer_id: lista vazia -> None")
    ck(_primary_customer_id({}) is None, "_primary_customer_id: campo ausente -> None")

    nfail = sum(1 for c, _ in f if not c)
    print(f"\n{'TODOS PASSARAM' if not nfail else str(nfail) + ' FALHA(S)'} — {len(f)} checks")
    sys.exit(1 if nfail else 0)


# ───────────────────────────── CLI ─────────────────────────────
def main():
    ap = argparse.ArgumentParser(description="ETL AdvBox -> advbox_mirror (PostgreSQL)")
    ap.add_argument("--entity", default="all",
                    help="all | csv de: customers,lawsuits,posts,transactions")
    ap.add_argument("--dsn", default=os.environ.get("ADVBOX_MIRROR_DSN", DEFAULT_DSN))
    ap.add_argument("--dry-run", action="store_true", help="extrai+transforma, NÃO grava")
    ap.add_argument("--limit-pages", type=int, help="máx de páginas por entidade (teste/preview)")
    ap.add_argument("--selftest", action="store_true", help="testes de transform offline e sai")
    # janelas opcionais (incremental). Omitir = carga completa.
    ap.add_argument("--tx-competence-start", help="MM/AAAA")
    ap.add_argument("--tx-competence-end", help="MM/AAAA")
    ap.add_argument("--tx-date-payment-start", help="YYYY-MM-DD")
    ap.add_argument("--tx-date-payment-end", help="YYYY-MM-DD")
    ap.add_argument("--created-start", help="YYYY-MM-DD (customers/lawsuits/posts)")
    ap.add_argument("--created-end", help="YYYY-MM-DD")
    args = ap.parse_args()

    if args.selftest:
        print("— self-test (offline) —")
        selftest()

    entities = (["customers", "lawsuits", "posts", "transactions"] if args.entity == "all"
                else [e.strip() for e in args.entity.split(",") if e.strip()])

    tx_filters = {}
    if args.tx_competence_start and args.tx_competence_end:
        tx_filters["competence_start"] = args.tx_competence_start
        tx_filters["competence_end"] = args.tx_competence_end
    if args.tx_date_payment_start and args.tx_date_payment_end:
        tx_filters["date_payment_start"] = args.tx_date_payment_start
        tx_filters["date_payment_end"] = args.tx_date_payment_end

    extra = {}
    if args.created_start and args.created_end:
        win = {"created_start": args.created_start, "created_end": args.created_end}
        extra = {"customers": dict(win), "lawsuits": dict(win), "posts": dict(win)}

    run(entities, args.dsn, dry_run=args.dry_run, limit_pages=args.limit_pages,
        tx_filters=tx_filters or None, extra_filters=extra or None)


if __name__ == "__main__":
    main()
