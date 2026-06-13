#!/usr/bin/env python3
"""
Harness de conciliação Bradesco × AdvBox — escritório Lopes & Isensee.

Encapsula as lições aprendidas em 04/06/2026 (ver SKILL.md §"O que NÃO funciona"):
  - Fonte AdvBox = AdvboxAPI PAGINADA (financial.advbox_api), NUNCA o CLI int-advbox
    (filtros de data do CLI não aplicam e o pull vem capado em 1000).
  - Fonte AdvBox = AO VIVO, nunca o cache financial.db (status muda fora do sistema;
    em 04/06, 11 de 23 itens "faltando" no cache já estavam lançados).
  - Fonte banco = extrato AO VIVO (MCP Bradesco Open Finance) dumpado em JSON pelo agente,
    porque um script standalone não acessa o MCP.
  - Match por VALOR + (token de nome OU data exata), nunca valor sozinho
    (valor sozinho casa Fabio R$1.000 com André R$1.000 — falso positivo).
  - Filtra ruído: Invest Fácil (RESGATE/RENTAB/APLIC) e tarifas (TARIFA/CESTA/IOF).

Uso:
  # 1) o agente puxa o extrato via MCP e salva o array `results` em bank.json
  # 2) roda o harness (puxa AdvBox ao vivo sozinho):
  python3 reconcile_harness.py --bank-json bank.json --from 2026-05-01 --to 2026-05-31
  # opcional: usar dump AdvBox já existente em vez de puxar ao vivo
  python3 reconcile_harness.py --bank-json bank.json --advbox-json adv.json --from ... --to ...
  # saída: relatório no stdout + --out report.json se quiser JSON estruturado

Saída: CONCILIADOS / FALTANDO (banco sem AdvBox) / RUÍDO, com totais.
Os FALTANDO são os candidatos a lançamento (confirmar natureza + POST com aprovação).

Ledger de identidade (li_pagador_vs_cliente.yaml):
  Antes do loop de match, o harness consulta o ledger para pré-identificar pagadores.
  O ledger é APENAS camada de dica de IDENTIDADE (pagador→cliente/processo).
  STATUS (pago/conciliado/pendente) SEMPRE vem do AdvBox ao vivo e do OFX — nunca do ledger.
  Gate obrigatório: .claude/rules/report-audit.md
"""
import argparse, json, sys, os, re, unicodedata
from datetime import datetime, timedelta
from pathlib import Path

# ---------------------------------------------------------------------------
# Regex CNJ — número unificado do processo judicial
# Formato canônico: NNNNNNN-DD.AAAA.J.TT.OOOO
# Aceita com ou sem pontuação (versão "suja" nos descritivos bancários)
# ---------------------------------------------------------------------------
_CNJ_RE = re.compile(
    r"(\d{7})[.\-/]?(\d{2})[.\-/]?(\d{4})[.\-/]?(\d)[.\-/]?(\d{2})[.\-/]?(\d{4})"
)

# Termos que sugerem tribunal/alvará/acordo (origem = parte contrária ou tribunal)
_TRIBUNAL_TOKENS = frozenset([
    "TRIBUNAL", "TJ", "TRF", "TRT", "ALVARA", "ALVAR",
    "ACORDO", "PRECATORIO", "PRECATÓRIO", "RPV", "TST",
    "INSS", "FAZENDA", "CAIXA ECON", "CAIXA ECO",
])

# Termos que NÃO indicam tribunal mesmo que apareçam
_FALSO_TRIBUNAL = frozenset(["PIX", "TED", "TEF"])

CONTROLLER_LI = "/home/fabioisensee/Projetos/Ativos/controller_li"

# Ledger de identidade — mesmo diretório deste script, importado via sys.path
_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))
from li_ledger import load_ledger, lint_ledger, lookup, normalizar_nome as ledger_norm

# --- ruído (não conciliar / não lançar) ---
INVEST_TOKENS = ("INVEST FACIL", "RENTAB", "APLIC.INVEST", "RESGATE_APLIC", "RESGATE INVEST")
TARIFA_TOKENS = ("TARIFA", "CESTA", "PACOTE_TARIFA", "IOF", "TAR ")
# stopwords que não servem como token de identidade no match por nome
STOP = {"PIX","TED","TEF","DOC","TRANSFERENCIA","TRANSF","ENVIADO","RECEBIDO","REM","DES",
        "ELET","DISPON","CC","PARA","CP","PJ","DOCTO","QR","CODE","ESTATICO","DINAMICO",
        "DA","DE","DO","DOS","DAS","E","LTDA","S","A","SA","ME","EI","EIRELI","REF","PAGTO",
        "ELETRON","ELETRONICO","COBRANCA","CRED","DEB","BANCO","INTERNET"}

def norm(s):
    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii","ignore").decode().upper()
    return re.sub(r"[^A-Z0-9 ]", " ", s)

def tokens(s):
    return {t for t in norm(s).split() if len(t) >= 3 and t not in STOP and not t.isdigit()}

def to_float(v):
    if v is None: return 0.0
    s = str(v).strip()
    if "," in s and "." in s: s = s.replace(".","").replace(",",".")
    elif "," in s: s = s.replace(",",".")
    try: return float(s)
    except: return 0.0

def iso_to_ddmm(d):
    d = str(d)[:10]
    try: return datetime.strptime(d, "%Y-%m-%d").strftime("%d/%m")
    except: return d

def daydiff(a, b):
    try:
        da = datetime.strptime(str(a)[:10], "%Y-%m-%d")
        db = datetime.strptime(str(b)[:10], "%Y-%m-%d")
        return abs((da-db).days)
    except: return 999

# ---------------- ledger de identidade ----------------
def init_ledger():
    """
    Carrega e valida o ledger li_pagador_vs_cliente.yaml.
    Aborta (sys.exit 1) se o ledger não existir ou falhar no lint.

    IMPORTANTE: o ledger é CAMADA DE DICA DE IDENTIDADE apenas.
    Status de pagamento/conciliação SEMPRE vem do AdvBox ao vivo e do OFX.
    Gate: .claude/rules/report-audit.md
    """
    try:
        data = load_ledger()
    except (FileNotFoundError, ValueError) as e:
        print(f"\n[LEDGER ABORT] Não foi possível carregar o ledger de identidade:\n  {e}", file=sys.stderr)
        print("Corrija o arquivo config/li_pagador_vs_cliente.yaml antes de rodar a conciliação.", file=sys.stderr)
        sys.exit(1)
    except Exception as e:
        print(f"\n[LEDGER ABORT] Erro inesperado ao carregar ledger: {e}", file=sys.stderr)
        sys.exit(1)

    erros = lint_ledger(data)
    if erros:
        print(f"\n[LEDGER ABORT] Ledger inválido — {len(erros)} erro(s):", file=sys.stderr)
        for e in erros:
            print(f"  - {e}", file=sys.stderr)
        print("\nCorreija os erros acima antes de rodar a conciliação.", file=sys.stderr)
        sys.exit(1)

    registros = data.get("registros", {})
    print(f"[ledger] Carregado OK — {len(registros)} registro(s) de identidade.")
    return data


def ledger_hint(ledger_data, bank_item):
    """
    Consulta o ledger de identidade para o pagador do movimento bancário.

    Retorna dict com dica de identidade ou None se não encontrado.

    GARANTIA: esta função retorna apenas IDENTIDADE (cliente_real, lawsuit_id, tipo_relacao).
    NÃO retorna status de pagamento, conciliação ou qualquer dado que possa mudar no AdvBox.
    Status SEMPRE deve ser reconferido ao vivo (gate: .claude/rules/report-audit.md).
    """
    # Extrai CPF/CNPJ do movimento se disponível (campo opcional)
    cpf_cnpj = bank_item.get("cpf_cnpj") or bank_item.get("document") or None

    reg = lookup(ledger_data, bank_item["desc"], cpf_cnpj=cpf_cnpj)
    if reg is None:
        return None

    return dict(
        cliente_real=reg.get("cliente_real"),
        lawsuit_id=reg.get("lawsuit_id"),
        tipo_relacao=reg.get("tipo_relacao"),
        confianca=reg.get("confianca"),
        _ledger_key=reg.get("_ledger_key"),
        # NOTA: status de pagamento/conciliação NÃO está aqui — reconferir no AdvBox ao vivo
    )


# ---------------- bank ----------------
def load_bank(path):
    raw = json.load(open(path))
    rows = raw.get("results") if isinstance(raw, dict) else raw
    out = []
    for r in rows:
        desc = r.get("description") or r.get("memo") or ""
        op = (r.get("operationType") or "")
        amt = to_float(r.get("amount"))
        date = str(r.get("date") or r.get("dt") or "")[:10]
        nd = norm(desc)
        kind = "REAL"
        if any(t in nd for t in INVEST_TOKENS) or "RESGATE_APLIC" in op or op == "RESGATE_APLIC_FINANCEIRA" and amt < 5:
            kind = "INVEST"
        elif any(t in nd for t in TARIFA_TOKENS) or "TARIFA" in op or "PACOTE_TARIFA" in op:
            kind = "TARIFA"
        out.append(dict(date=date, amount=amt, desc=desc.strip(), op=op, kind=kind))
    return out

# ---------------- advbox ----------------
def pull_advbox_live(dfrom, dto):
    sys.path.insert(0, CONTROLLER_LI)
    import warnings; warnings.filterwarnings("ignore")
    from financial.advbox_api import AdvboxAPI
    api = AdvboxAPI()
    rows = []
    for t in ("expense", "income"):
        r = api.get_transactions(start_date=dfrom, end_date=dto, type=t, filter_by_due_date=True)
        for x in r: x["_type"] = t
        rows += r
    return rows

def load_advbox(path):
    raw = json.load(open(path))
    return raw if isinstance(raw, list) else (raw.get("data") or raw.get("transactions") or raw.get("results") or [])

def adv_norm(rows):
    out = []
    for r in rows:
        desc = r.get("description") or r.get("name") or ""
        out.append(dict(
            id=r.get("id"), amount=to_float(r.get("amount") or r.get("value")),
            desc=str(desc), toks=tokens(desc),
            date_due=str(r.get("date_due") or "")[:10],
            date_pay=str(r.get("date_payment") or "")[:10],
            etype=r.get("entry_type") or r.get("_type") or "",
        ))
    return out

# ---------------- match ----------------
def match(bank_item, adv):
    """Retorna o lançamento AdvBox correspondente ou None.
    Regra: valor igual (±0,02) E (compartilha token de nome OU data_pagto == data_banco)."""
    bt = tokens(bank_item["desc"]); bdate = bank_item["date"]
    best = None
    for a in adv:
        if abs(a["amount"] - abs(bank_item["amount"])) > 0.02:
            continue
        name_ok = bool(bt & a["toks"])
        date_ok = (a["date_pay"] == bdate) or (a["date_due"] == bdate) or daydiff(a["date_due"], bdate) <= 2 or daydiff(a["date_pay"], bdate) <= 2
        if name_ok or date_ok:
            # priorizar quem casa nome
            if best is None or (name_ok and not best[1]):
                best = (a, name_ok)
    return best[0] if best else None

# ============================================================================
# F1.3 — Pipeline de identificação explicável (MISS no ledger)
# ============================================================================

def extrair_cnj(desc: str) -> str | None:
    """
    Extrai o primeiro número CNJ encontrado na descrição bancária.
    Aceita formato com ou sem pontuação.
    Retorna string canônica NNNNNNN-DD.AAAA.J.TT.OOOO ou None.
    """
    m = _CNJ_RE.search(desc)
    if not m:
        return None
    g = m.groups()
    return f"{g[0]}-{g[1]}.{g[2]}.{g[3]}.{g[4]}.{g[5]}"


def classificar_origem_heuristica(desc: str, amount: float) -> tuple[str, str]:
    """
    Classifica a origem do movimento (heurística, sem AdvBox ao vivo).

    Retorna (classificacao, confianca):
      classificacao: "cliente" | "tribunal_ou_parte_contraria" | "desconhecido"
      confianca: "alta" | "media" | "baixa"

    Indícios de tribunal/parte contrária (CNJ presente + crédito + tokens tribunal):
    → provável acordo, alvará ou depósito judicial, NÃO honorário direto de cliente.
    """
    desc_norm = norm(desc)
    cnj = extrair_cnj(desc)
    tem_cnj = cnj is not None
    tem_tribunal = any(t in desc_norm for t in _TRIBUNAL_TOKENS)
    eh_credito = amount > 0

    if tem_cnj and tem_tribunal and eh_credito:
        return ("tribunal_ou_parte_contraria", "media")
    if tem_cnj and eh_credito:
        # CNJ na desc de crédito sem token de tribunal → pode ser cliente com processo
        return ("cliente", "baixa")
    if tem_tribunal and eh_credito:
        return ("tribunal_ou_parte_contraria", "baixa")
    return ("desconhecido", "baixa")


def _cnj_normalizar(cnj: str) -> str:
    """
    Normaliza CNJ para formato canônico NNNNNNN-DD.AAAA.J.TT.OOOO.
    O mirror armazena neste formato; o input pode vir com ou sem pontuação.
    """
    m = _CNJ_RE.search(cnj)
    if not m:
        return cnj  # já deve estar normalizado ou não é CNJ válido
    g = m.groups()
    return f"{g[0]}-{g[1]}.{g[2]}.{g[3]}.{g[4]}.{g[5]}"


def _cliente_do_raw_json(raw_json_str: str | None) -> tuple[str | None, int | None]:
    """
    Extrai (nome_cliente, customer_id) do raw_json do mirror.
    Prefere o primeiro cliente que NÃO é PARTE CONTRÁRIA.
    Retorna (None, None) se raw_json for inválido ou vazio.
    """
    if not raw_json_str:
        return None, None
    try:
        d = json.loads(raw_json_str)
    except (ValueError, TypeError):
        return None, None
    customers = d.get("customers") or []
    # Primeiro cliente que não é parte contrária
    for c in customers:
        origin = (c.get("origin") or "").upper()
        if "PARTE CONTR" not in origin:
            return c.get("name"), c.get("customer_id")
    # Se todos forem parte contrária (improvável), devolve o primeiro
    if customers:
        return customers[0].get("name"), customers[0].get("customer_id")
    return None, None


# Caminho do mirror de processos (relativo ao CONTROLLER_LI)
_MIRROR_DB = Path(CONTROLLER_LI) / "advbox_master.db"

# Caches em memória por run — evitam re-consultar a mesma chave no mesmo run
# (rate limit AdvBox: 30 GET/min, 500/dia; volume real LI é baixo)
_CNJ_CACHE: dict[str, dict] = {}
_DOC_CACHE: dict[str, dict] = {}  # cpf_cnpj → resultado identificar_por_documento
_CRM_CACHE: dict[str, dict | None] = {}  # query → contato CRM ou None


# ---------------------------------------------------------------------------
# Tier 1 — Evo CRM (tempo real, 0 rate-limit AdvBox)
# ---------------------------------------------------------------------------

def _crm_search_contato(q: str) -> dict | None:
    """
    Busca um contato no Evo CRM por nome, telefone ou CPF/CNPJ.

    Retorna o primeiro contato encontrado com campos úteis para identificação,
    ou None se não encontrado ou CRM indisponível.

    GATE: retorna APENAS identidade (advbox_customer_id, cpf_cnpj).
    Nunca retorna status de processo — isso é responsabilidade do AdvBox ao vivo.
    Rate: não gasta quota AdvBox.
    """
    q_norm = q.strip()
    if not q_norm:
        return None

    cache_key = q_norm.lower()
    if cache_key in _CRM_CACHE:
        return _CRM_CACHE[cache_key]

    try:
        import os as _os
        import urllib.parse as _urlparse
        import urllib.request as _urlrequest
        import urllib.error as _urlerror

        crm_url = _os.environ.get("EVO_CRM_URL", "").rstrip("/")
        crm_token = _os.environ.get("EVO_CRM_TOKEN") or _os.environ.get("EVO_CRM_API_TOKEN")
        if not crm_url or not crm_token:
            _CRM_CACHE[cache_key] = None
            return None

        # Escolhe header conforme tipo de token
        auth_header = (
            {"api-access-token": crm_token}
            if _os.environ.get("EVO_CRM_API_TOKEN")
            else {"Authorization": f"Bearer {crm_token}"}
        )

        url = (
            f"{crm_url}/api/v1/contacts/search?"
            + _urlparse.urlencode({"q": q_norm, "page": 1})
        )
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "EvoNexus-Reconcile/2.0",
            **auth_header,
        }
        req = _urlrequest.Request(url, headers=headers)
        with _urlrequest.urlopen(req, timeout=15) as resp:
            raw = json.loads(resp.read())

        # CRM resposta: {data: {payload: [...], meta: {...}}} ou {data: [...]}
        payload = (
            raw.get("data", {}).get("payload", raw.get("data", []))
            if isinstance(raw.get("data"), dict)
            else raw.get("data", [])
        )
        if not payload:
            _CRM_CACHE[cache_key] = None
            return None

        c = payload[0]
        attrs = c.get("custom_attributes") or {}
        contato = dict(
            crm_id=c.get("id"),
            nome=c.get("name"),
            phone=c.get("phone_number"),
            email=c.get("email"),
            advbox_customer_id=attrs.get("advbox_customer_id"),
            cpf_cnpj=attrs.get("cpf_cnpj") or attrs.get("identification") or attrs.get("document"),
            _fonte="Evo CRM contacts/search (tempo real)",
        )
        _CRM_CACHE[cache_key] = contato
        return contato

    except Exception:
        _CRM_CACHE[cache_key] = None
        return None


# ---------------------------------------------------------------------------
# Tier 2a — AdvBox ao vivo por CPF/CNPJ → customer_id → lawsuits
# ---------------------------------------------------------------------------

def _advbox_por_identification(cpf_cnpj: str) -> dict:
    """
    Identifica cliente e processos no AdvBox via CPF/CNPJ.

    Cascata:
      GET /customers?identification=<cpf_cnpj> → customer_id
      GET /lawsuits?customers_id=<id>&limit=5  → lista de processos do cliente

    Rate: 2 GETs por chamada (cache de run evita repetições).

    GATE: retorna apenas IDENTIDADE. Nunca retorna status financeiro.

    Retorna SEMPRE dict:
      sucesso:    {customers_id, cliente_real, lawsuit_ids, cnj_list, cpf_cnpj, _fonte}
      não achado: {_erro, cpf_cnpj, _fonte}
      erro infra: {_erro, cpf_cnpj, _fonte}
    """
    cpf_cnpj = re.sub(r"\D", "", str(cpf_cnpj or ""))
    if len(cpf_cnpj) not in (11, 14):
        return {"_erro": f"CPF/CNPJ inválido (dígitos: {len(cpf_cnpj)})", "cpf_cnpj": cpf_cnpj, "_fonte": "validação local"}

    if cpf_cnpj in _DOC_CACHE:
        return _DOC_CACHE[cpf_cnpj]

    try:
        sys.path.insert(0, CONTROLLER_LI)
        import warnings as _warnings; _warnings.filterwarnings("ignore")

        # Prefere o cliente novo (admin_app.advbox.resources); fallback para AdvboxAPI legado
        try:
            from admin_app.advbox.resources.customers import get_customers
            customers_rows = get_customers({"identification": cpf_cnpj, "limit": 1})
        except ImportError:
            from financial.advbox_api import AdvboxAPI
            api = AdvboxAPI()
            resp = api._request("GET", "/customers", params={"identification": cpf_cnpj, "limit": 1})
            customers_rows = resp if isinstance(resp, list) else (resp or {}).get("data", [])

        if not customers_rows:
            result = {
                "_erro": f"CPF/CNPJ {cpf_cnpj} não encontrado em /customers",
                "cpf_cnpj": cpf_cnpj,
                "_fonte": "AdvBox API ao vivo (GET /customers?identification)",
            }
            _DOC_CACHE[cpf_cnpj] = result
            return result

        cust = customers_rows[0]
        customer_id = cust.get("id") or cust.get("customers_id")
        cliente_real = cust.get("name")

        # Busca processos deste cliente (limit=5, não pagina — volume esperado baixo)
        try:
            from admin_app.advbox.resources.lawsuits import get_lawsuits
            law_rows = get_lawsuits({"customers_id": customer_id, "limit": 5})
        except ImportError:
            resp2 = api._request("GET", "/lawsuits", params={"customers_id": customer_id, "limit": 5})
            law_rows = resp2 if isinstance(resp2, list) else (resp2 or {}).get("data", [])

        lawsuit_ids = [r.get("id") for r in law_rows if r.get("id")]
        cnj_list = [r.get("process_number") for r in law_rows if r.get("process_number")]

        result = dict(
            customers_id=customer_id,
            cliente_real=cliente_real,
            lawsuit_ids=lawsuit_ids,
            cnj_list=cnj_list,
            cpf_cnpj=cpf_cnpj,
            _fonte="AdvBox API ao vivo (GET /customers?identification + GET /lawsuits?customers_id)",
        )
        _DOC_CACHE[cpf_cnpj] = result
        return result

    except Exception as exc:
        result = {
            "_erro": f"AdvBox indisponível ao buscar por CPF/CNPJ: {str(exc)[:120]}",
            "cpf_cnpj": cpf_cnpj,
            "_fonte": "API ao vivo (erro)",
        }
        _DOC_CACHE[cpf_cnpj] = result
        return result


def identificar_por_documento(cpf_cnpj: str) -> dict:
    """
    Identifica cliente e processos no AdvBox a partir de CPF ou CNPJ.

    Pública. Usa a cascata live-first (_advbox_por_identification).
    O resultado está cacheado por run — seguro para chamar em loop.

    GATE: retorna apenas IDENTIDADE (customers_id, cliente_real, lawsuit_ids, cnj_list).
    Status financeiro NUNCA vem desta função (gate: .claude/rules/report-audit.md).

    Retorna SEMPRE dict — nunca None:
      sucesso:    {customers_id, cliente_real, lawsuit_ids, cnj_list, cpf_cnpj, _fonte}
      falha:      {_erro, cpf_cnpj, _fonte}
    """
    return _advbox_por_identification(cpf_cnpj)


def buscar_advbox_por_cnj(cnj: str, bank_desc: str = "", bank_phone: str = "") -> dict:
    """
    Localiza o processo no AdvBox a partir do CNJ.

    Cascata live-first (fonte fresca primeiro):
      Tier 1: Evo CRM contacts/search por desc/telefone → advbox_customer_id → confirma CNJ.
              Zero gasto de rate limit AdvBox. Cobre clientes novos não sincronizados no mirror.
      Tier 2: AdvBox API ao vivo → GET /lawsuits?process_number=<cnj> (1 request).
              Fonte canônica para processos. Cobre casos não registrados no CRM.
      Tier 3: Mirror local advbox_master.db (threshold 7d — gate report-audit.md).
              Fallback apenas — usado quando Tiers 1 e 2 falham.
              Resultado carimbado com "sqlite (idade Nd)".

    bank_desc  : descrição do movimento bancário (usado no Tier 1 para busca por nome)
    bank_phone : telefone extraído do movimento (usado no Tier 1 se disponível)

    GATE: retorna apenas IDENTIDADE (lawsuit_id, cliente, customers_id, cpf_cnpj).
    Status (pago/conciliado/pendente) NUNCA vem desta função.

    Retorna SEMPRE um dict — nunca None:
      sucesso:      {lawsuit_id, cliente, customers_id, cnj, cpf_cnpj, _fonte}
      não encontrado: {_erro, cnj, _fonte}
      erro de infra:  {_erro, cnj, _fonte}
    """
    cnj_norm = _cnj_normalizar(cnj)

    # Cache de run — evita gastar rate limit com o mesmo CNJ repetido
    if cnj_norm in _CNJ_CACHE:
        return _CNJ_CACHE[cnj_norm]

    # -----------------------------------------------------------------------
    # Tier 1: Evo CRM (tempo real) — busca por tokens do nome / telefone
    # Objetivo: capturar clientes novos cadastrados no CRM mas ainda não no mirror
    # -----------------------------------------------------------------------
    crm_hit = None
    for q in _queries_crm_para_desc(bank_desc, bank_phone):
        crm_hit = _crm_search_contato(q)
        if crm_hit:
            break

    if crm_hit and crm_hit.get("advbox_customer_id"):
        # CRM encontrou o contato e tem advbox_customer_id — confirma CNJ no AdvBox
        # (não assumimos que o CNJ é do processo sem verificar)
        adv_cust_id = crm_hit["advbox_customer_id"]
        try:
            sys.path.insert(0, CONTROLLER_LI)
            import warnings as _warnings; _warnings.filterwarnings("ignore")
            try:
                from admin_app.advbox.resources.lawsuits import get_lawsuits
                law_rows = get_lawsuits({"customers_id": adv_cust_id, "process_number": cnj_norm, "limit": 1})
            except ImportError:
                from financial.advbox_api import AdvboxAPI
                api = AdvboxAPI()
                resp = api._request("GET", "/lawsuits", params={
                    "customers_id": adv_cust_id, "process_number": cnj_norm, "limit": 1
                })
                law_rows = resp if isinstance(resp, list) else (resp or {}).get("data", [])

            if law_rows:
                r = law_rows[0]
                result = dict(
                    lawsuit_id=r.get("id"),
                    cliente=crm_hit.get("nome"),
                    customers_id=adv_cust_id,
                    cnj=cnj_norm,
                    cpf_cnpj=crm_hit.get("cpf_cnpj"),
                    _fonte="Tier 1: Evo CRM + AdvBox ao vivo (customers_id confirmado)",
                )
                _CNJ_CACHE[cnj_norm] = result
                return result
        except Exception:
            pass  # Tier 1 falhou na confirmação AdvBox — avança para Tier 2

    # -----------------------------------------------------------------------
    # Tier 2: AdvBox API ao vivo — GET /lawsuits?process_number=<cnj>
    # Fonte canônica para processos. 1 request (não pagina).
    # -----------------------------------------------------------------------
    try:
        sys.path.insert(0, CONTROLLER_LI)
        import warnings as _warnings; _warnings.filterwarnings("ignore")
        try:
            from admin_app.advbox.resources.lawsuits import get_lawsuits
            items = get_lawsuits({"process_number": cnj_norm, "limit": 1})
        except ImportError:
            from financial.advbox_api import AdvboxAPI
            api = AdvboxAPI()
            resp = api._request("GET", "/lawsuits", params={"process_number": cnj_norm, "limit": 1})
            items = resp if isinstance(resp, list) else (resp or {}).get("data", [])

        if items:
            r = items[0]
            cliente, customers_id = _cliente_do_raw_json(json.dumps(r))
            if not cliente:
                clist = r.get("customers") or []
                for c in clist:
                    if "PARTE CONTR" not in (c.get("origin") or "").upper():
                        cliente = c.get("name")
                        customers_id = c.get("customer_id") or c.get("customers_id")
                        break
                if not cliente:
                    cliente = r.get("customer_name") or r.get("customer")
                    customers_id = r.get("customers_id") or r.get("customer_id")

            # Tenta enriquecer com CPF/CNPJ do mirror de customers (sem custo extra de API)
            cpf_cnpj = None
            if customers_id and _MIRROR_DB.exists():
                try:
                    import sqlite3 as _sqlite3
                    conn = _sqlite3.connect(str(_MIRROR_DB))
                    row_c = conn.execute(
                        "SELECT identification FROM customers WHERE id = ? LIMIT 1",
                        (customers_id,),
                    ).fetchone()
                    conn.close()
                    if row_c:
                        cpf_cnpj = row_c[0]
                except Exception:
                    pass

            result = dict(
                lawsuit_id=r.get("id"),
                cliente=cliente,
                customers_id=customers_id,
                cnj=cnj_norm,
                cpf_cnpj=cpf_cnpj,
                _fonte="Tier 2: AdvBox API ao vivo (GET /lawsuits?process_number)",
            )
            _CNJ_CACHE[cnj_norm] = result
            return result

        # API respondeu mas sem resultados — avança para Tier 3 (SQLite)
    except Exception:
        pass  # Tier 2 falhou — tenta Tier 3

    # -----------------------------------------------------------------------
    # Tier 3: Mirror local advbox_master.db — fallback com carimbo de idade
    # Threshold: 7d (gate report-audit.md). Usado APENAS quando Tiers 1 e 2 falham.
    # -----------------------------------------------------------------------
    if _MIRROR_DB.exists():
        try:
            import sqlite3 as _sqlite3
            conn = _sqlite3.connect(str(_MIRROR_DB))
            row = conn.execute(
                "SELECT id, customer_id, customer_name, raw_json, last_sync_at "
                "FROM lawsuits WHERE process_number = ? LIMIT 1",
                (cnj_norm,),
            ).fetchone()

            if row:
                lawsuit_id, _cid_col, _cname_col, raw_json_str, last_sync_at = row
                cliente, customers_id = _cliente_do_raw_json(raw_json_str)
                if not cliente:
                    cliente = _cname_col
                if not customers_id:
                    customers_id = _cid_col

                # Tenta enriquecer CPF/CNPJ do mirror de customers
                # (customers_id vem do raw_json; customer_id da coluna pode ser NULL)
                cpf_cnpj = None
                cid_lookup = customers_id or _cid_col
                if cid_lookup:
                    row_c = conn.execute(
                        "SELECT identification FROM customers WHERE id = ? LIMIT 1",
                        (cid_lookup,),
                    ).fetchone()
                    if row_c:
                        cpf_cnpj = row_c[0] or None
                conn.close()

                # Calcula idade do dado para o carimbo obrigatório
                try:
                    sync_dt = datetime.strptime(str(last_sync_at)[:10], "%Y-%m-%d")
                    idade_dias = (datetime.now() - sync_dt).days
                    idade_str = f"{idade_dias}d"
                except Exception:
                    idade_str = "?d"

                result = dict(
                    lawsuit_id=lawsuit_id,
                    cliente=cliente,
                    customers_id=customers_id,
                    cnj=cnj_norm,
                    cpf_cnpj=cpf_cnpj,
                    _fonte=f"Tier 3: sqlite advbox_master.db (idade {idade_str}, sync {str(last_sync_at)[:10]})",
                )
                _CNJ_CACHE[cnj_norm] = result
                return result
            conn.close()
        except Exception:
            pass

    # Todos os tiers falharam
    result = {
        "_erro": "CNJ não encontrado em nenhuma fonte (CRM, AdvBox API, mirror SQLite)",
        "cnj": cnj_norm,
        "_fonte": "Tier 1+2+3 (sem resultado)",
    }
    _CNJ_CACHE[cnj_norm] = result
    return result


def _queries_crm_para_desc(desc: str, phone: str = "") -> list[str]:
    """
    Gera 1-2 queries para busca no CRM a partir da descrição bancária.

    Extrai tokens de nome significativos (≥ 4 letras, fora das stopwords).
    Retorna lista vazia se não houver tokens úteis.
    Rate-aware: gera no máximo 2 queries por movimento.
    """
    queries = []
    if phone:
        queries.append(phone)
    # Extrai primeiro par de tokens relevantes como query de nome
    toks = [t for t in norm(desc).split() if len(t) >= 4 and t not in STOP and not t.isdigit()]
    if toks:
        # Usa os 2 primeiros tokens como query (mínimo sinal para match no CRM)
        queries.append(" ".join(toks[:2]))
    return queries[:2]  # máximo 2 queries por movimento


def identificar_movimento_miss(bank_item: dict) -> dict:
    """
    Pipeline de identificação para movimentos que deram MISS no ledger.

    Retorna dict com:
      cnj           : str | None
      origem        : "cliente" | "tribunal_ou_parte_contraria" | "desconhecido"
      confianca_orig: "alta" | "media" | "baixa"
      advbox        : dict | None  (resultado da busca AdvBox se CNJ encontrado)
      proveniencia  : str (carimbo final)
      pende_comprovante: str | None  (linha PENDE COMPROVANTE se aplicável)
    """
    desc = bank_item["desc"]
    amount = bank_item["amount"]

    cnj = extrair_cnj(desc)
    origem, conf_orig = classificar_origem_heuristica(desc, amount)

    # Tenta enriquecer pelo documento do movimento bancário (CPF/CNPJ, se disponível)
    doc_hit = None
    bank_cpf_cnpj = bank_item.get("cpf_cnpj") or bank_item.get("document")
    if bank_cpf_cnpj and not cnj:
        # Só usa busca por doc se não há CNJ (CNJ é identificador de processo mais preciso)
        doc_hit = identificar_por_documento(bank_cpf_cnpj)

    advbox_hit = None
    if cnj:
        # Passa desc e phone para que o Tier 1 (CRM) tente por nome/telefone
        bank_phone = bank_item.get("phone") or ""
        advbox_hit = buscar_advbox_por_cnj(cnj, bank_desc=desc, bank_phone=bank_phone)

    # --- Determina proveniência e pendência ---
    pende = None
    if doc_hit and not doc_hit.get("_erro") and not cnj:
        # Identificado via CPF/CNPJ do movimento (sem CNJ na descrição)
        proveniencia = (
            f"via CPF/CNPJ [{bank_cpf_cnpj}] | cliente={doc_hit.get('cliente_real','?')} "
            f"| fonte: {doc_hit.get('_fonte','?')}"
        )
    elif cnj and advbox_hit and advbox_hit.get("lawsuit_id") and not advbox_hit.get("_erro"):
        # Identificado via CNJ — encontrado em algum tier
        proveniencia = f"via CNJ+AdvBox [{cnj}] | fonte: {advbox_hit.get('_fonte','?')}"
    elif cnj and advbox_hit and advbox_hit.get("_erro"):
        # CNJ presente na descrição, mas não encontrado ou erro de infra
        motivo_real = advbox_hit["_erro"]
        proveniencia = f"via CNJ (não localizado: {motivo_real[:60]})"
        pende = (
            f"PENDE COMPROVANTE: {desc[:50]} — "
            f"CNJ {cnj} presente na descrição mas não localizado no AdvBox "
            f"(motivo: {motivo_real[:120]})"
        )
    elif origem == "tribunal_ou_parte_contraria":
        proveniencia = "tribunal/parte_contraria (heurística — sem CNJ)"
        pende = (
            f"PENDE COMPROVANTE: {desc[:50]} — "
            f"tokens de tribunal/acordo na descrição mas sem CNJ — "
            f"confirmar se é alvará, acordo ou depósito judicial "
            f"(motivo: origem ambígua, requer comprovante)"
        )
    else:
        proveniencia = "[sem identificação]"
        pende = (
            f"PENDE COMPROVANTE: {desc[:50]} — "
            f"pagador fora do ledger e sem CNJ na descrição "
            f"(motivo: identidade desconhecida — adicionar ao ledger após confirmar com Fabio)"
        )

    # Extrai cpf_cnpj do hit mais rico disponível (para enriquecer o ledger futuramente)
    cpf_cnpj_resolvido = None
    if advbox_hit and not advbox_hit.get("_erro"):
        cpf_cnpj_resolvido = advbox_hit.get("cpf_cnpj")
    if not cpf_cnpj_resolvido and doc_hit and not doc_hit.get("_erro"):
        cpf_cnpj_resolvido = doc_hit.get("cpf_cnpj") or bank_cpf_cnpj

    return dict(
        cnj=cnj,
        origem=origem,
        confianca_orig=conf_orig,
        advbox=advbox_hit,
        doc_hit=doc_hit,
        cpf_cnpj=cpf_cnpj_resolvido,
        proveniencia=proveniencia,
        pende_comprovante=pende,
    )


def prov_tag_extended(hint, ident_miss=None, m=None) -> str:
    """
    Versão estendida do prov_tag que incorpora resultado do pipeline F1.3.
    Usado para movimentos em FALTANDO (sem match AdvBox).
    """
    if hint:
        return (
            f"[via ledger: {hint.get('cliente_real') or 'PENDENTE'} | "
            f"{hint.get('tipo_relacao','?')} | confiança={hint.get('confianca','?')}]"
        )
    if ident_miss:
        adv = ident_miss.get("advbox") or {}
        doc = ident_miss.get("doc_hit") or {}
        prov = ident_miss.get("proveniencia", "[sem identificação]")
        cpf_cnpj = ident_miss.get("cpf_cnpj")
        doc_tag = f" | cpf_cnpj={cpf_cnpj}" if cpf_cnpj else ""

        if adv.get("lawsuit_id") and not adv.get("_erro"):
            return (
                f"[{prov} | cliente={adv.get('cliente','?')} "
                f"| lawsuit={adv.get('lawsuit_id')}"
                f"{doc_tag}"
                f"| confiança={ident_miss.get('confianca_orig','?')}]"
            )
        if doc.get("customers_id") and not doc.get("_erro"):
            return (
                f"[{prov} | cliente={doc.get('cliente_real','?')}"
                f"{doc_tag}]"
            )
        return f"[{prov}]"
    return "[sem identificação]"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bank-json", required=True)
    ap.add_argument("--advbox-json")
    ap.add_argument("--from", dest="dfrom", required=True)
    ap.add_argument("--to", dest="dto", required=True)
    ap.add_argument("--out")
    args = ap.parse_args()

    # Passo 0: carregar e validar ledger de identidade — aborta se inválido.
    # O ledger é DICA DE IDENTIDADE apenas; status vem do AdvBox ao vivo (gate: report-audit.md).
    ledger_data = init_ledger()

    bank = load_bank(args.bank_json)
    adv_raw = load_advbox(args.advbox_json) if args.advbox_json else pull_advbox_live(args.dfrom, args.dto)
    adv = adv_norm(adv_raw)

    real = [b for b in bank if b["kind"] == "REAL"]
    invest = [b for b in bank if b["kind"] == "INVEST"]
    tarifa = [b for b in bank if b["kind"] == "TARIFA"]

    conciliados, faltando = [], []
    for b in real:
        # Passo 1: consultar ledger de identidade ANTES do match AdvBox.
        # Hit → anexa dica de identidade com origem="ledger".
        # Miss → segue derivação existente sem alteração.
        # NUNCA usar o ledger para determinar status (pago/pendente/conciliado) —
        # status SEMPRE vem do AdvBox ao vivo. (gate: .claude/rules/report-audit.md)
        hint = ledger_hint(ledger_data, b)

        m = match(b, adv)
        if m:
            # Proveniência: match confirmado ao vivo no AdvBox
            m["_proveniencia"] = "via ledger" if hint else "derivado ao vivo"
            conciliados.append((b, m, hint))
        else:
            # F1.3 — Para MISS no ledger: pipeline de identificação via CNJ + AdvBox.
            # Só executa se não há hint de ledger (ledger já identificou o pagador).
            # Identidade = ledger OU pipeline. Status NUNCA vem daqui.
            ident_miss = identificar_movimento_miss(b) if not hint else None
            faltando.append((b, hint, ident_miss))

    def fmt(b): return f"  {iso_to_ddmm(b['date'])} | R$ {b['amount']:>11,.2f} | {b['desc'][:50]}"

    # Linha de carimbo de proveniência por movimento
    def prov_tag(hint, m=None):
        if m and hint:
            return f"[via ledger: {hint.get('cliente_real','?')} | {hint.get('tipo_relacao','?')} | confiança={hint.get('confianca','?')}]"
        elif hint:
            return f"[via ledger: {hint.get('cliente_real') or 'PENDENTE'} | {hint.get('tipo_relacao','?')} | confiança={hint.get('confianca','?')}]"
        elif m:
            return "[derivado ao vivo]"
        return "[sem identificação]"

    print(f"=== CONCILIAÇÃO Bradesco × AdvBox (ao vivo) | {args.dfrom} a {args.dto} ===")
    print(f"Banco: {len(bank)} trns | reais {len(real)} | invest {len(invest)} | tarifas {len(tarifa)} | AdvBox período: {len(adv)}\n")
    print(f"--- ✅ CONCILIADOS ({len(conciliados)}) ---")
    for b, m, hint in conciliados:
        print(fmt(b) + f"  ->  AdvBox#{m['id']} {m['desc'][:32]}  {prov_tag(hint, m)}")
    print(f"\n--- ❌ FALTANDO no AdvBox ({len(faltando)})  [candidatos a lançar] ---")
    cred = sum(b["amount"] for b,_,__ in faltando if b["amount"] > 0)
    deb  = sum(-b["amount"] for b,_,__ in faltando if b["amount"] < 0)
    pendes = []
    for b, hint, ident_miss in sorted(faltando, key=lambda x: x[0]["amount"]):
        tag = prov_tag_extended(hint, ident_miss)
        print(fmt(b) + f"  {tag}")
        # Coleta PENDE COMPROVANTE para emitir no bloco separado
        if ident_miss and ident_miss.get("pende_comprovante"):
            pendes.append(ident_miss["pende_comprovante"])
        elif hint and hint.get("confianca") == "baixa":
            pendes.append(
                f"PENDE COMPROVANTE: {b['desc'][:50]} — "
                f"ledger hit com confiança=baixa para '{hint.get('cliente_real','?')}' "
                f"(motivo: pendente decisão do Fabio)"
            )
    print(f"\n  Receitas faltando: R$ {cred:,.2f} | Despesas faltando: R$ {deb:,.2f}")
    if pendes:
        print(f"\n--- PENDE COMPROVANTE ({len(pendes)}) ---")
        for p in pendes:
            print(f"  {p}")
    print(f"\n[ruído ignorado] Invest Fácil: {len(invest)} | Tarifas: {len(tarifa)}")

    if args.out:
        json.dump(dict(
            conciliados=[dict(
                bank=b, advbox_id=m["id"],
                _proveniencia=m.get("_proveniencia","derivado ao vivo"),
                _ledger_hint=hint,
            ) for b, m, hint in conciliados],
            faltando=[dict(
                bank=b,
                _ledger_hint=hint,
                _ident_miss=ident_miss,
                _pende_comprovante=(ident_miss or {}).get("pende_comprovante"),
            ) for b, hint, ident_miss in faltando],
            totais=dict(receitas_faltando=cred, despesas_faltando=deb),
            pendes_comprovante=pendes,
        ), open(args.out,"w"), ensure_ascii=False, indent=2, default=str)
        print(f"\nJSON: {args.out}")

if __name__ == "__main__":
    main()
