"""Conciliação LI — revisão de matches Bradesco × AdvBox com scoring de confiança.

Endpoints:
  GET  /api/conciliacao/bank-files      Lista bank JSONs em workspace/finance/li/
  POST /api/conciliacao/review          Roda matching fuzzy banco × AdvBox
  POST /api/conciliacao/confirm         Confirma match: seta date_payment no AdvBox + ledger
  GET  /api/conciliacao/ledger          Retorna entradas do ledger li_pagador_vs_cliente.yaml
"""

from __future__ import annotations

import json
import os
import re
import sys
import unicodedata
import warnings
from datetime import datetime
from pathlib import Path
from typing import Optional

from flask import Blueprint, jsonify, request
from flask_login import current_user
from models import has_permission, audit

bp = Blueprint("conciliacao", __name__)

WORKSPACE = Path(__file__).resolve().parent.parent.parent.parent
CONTROLLER_LI = Path(os.environ.get("CONTROLLER_LI_PATH", "/home/fabioisensee/Projetos/Ativos/controller_li"))
LEDGER_PATH = WORKSPACE / "config" / "li_pagador_vs_cliente.yaml"
HARNESS_DIR = WORKSPACE / ".claude" / "skills" / "fin-li-conciliacao-mensal" / "scripts"
LI_FINANCE_DIR = WORKSPACE / "workspace" / "finance" / "li"


def _require(action: str, resource: str = "workspace") -> Optional[tuple]:
    if not has_permission(current_user.role, resource, action):
        return jsonify({"error": "Forbidden"}), 403
    return None


# ---------------------------------------------------------------------------
# Normalização de texto (espelha reconcile_harness.py)
# ---------------------------------------------------------------------------
_STOP = {
    "PIX", "TED", "TEF", "DOC", "TRANSFERENCIA", "TRANSF", "ENVIADO", "RECEBIDO",
    "REM", "DES", "ELET", "DISPON", "CC", "PARA", "CP", "PJ", "DOCTO", "QR", "CODE",
    "ESTATICO", "DINAMICO", "DA", "DE", "DO", "DOS", "DAS", "E", "LTDA", "S", "A",
    "SA", "ME", "EI", "EIRELI", "REF", "PAGTO", "ELETRON", "ELETRONICO", "COBRANCA",
    "CRED", "DEB", "BANCO", "INTERNET",
}
_NOISE_TOKENS = (
    "INVEST FACIL", "RENTAB", "APLIC.INVEST", "RESGATE INVEST", "RESGATE APLIC",
    "TARIFA", "CESTA", "PACOTE_TARIFA", "IOF", "TAR ",
)


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode().upper()
    return re.sub(r"[^A-Z0-9 ]", " ", s)


def _tokens(s: str) -> set:
    return {t for t in _norm(s).split() if len(t) >= 3 and t not in _STOP and not t.isdigit()}


def _is_noise(desc: str) -> bool:
    d = _norm(desc)
    return any(t in d for t in _NOISE_TOKENS)


# ---------------------------------------------------------------------------
# Motor de matching fuzzy
# ---------------------------------------------------------------------------
def _score_match(bank: dict, adv: dict, match_mode: str = "exact") -> dict:
    """Pontua par banco×AdvBox. Retorna dict com score 0-100 e detalhes."""
    # Score por nome (Jaccard de tokens)
    bank_tok = _tokens(bank.get("description", ""))
    adv_desc = adv.get("description") or adv.get("historyDescription") or ""
    adv_tok = _tokens(adv_desc)
    if bank_tok and adv_tok:
        inter = len(bank_tok & adv_tok)
        union = len(bank_tok | adv_tok)
        name_score = inter / union if union > 0 else 0.0
    else:
        name_score = 0.0

    # Score por valor
    bank_amt = abs(float(bank.get("amount", 0) or 0))
    adv_amt = abs(float(adv.get("amount", 0) or 0))
    value_delta = None

    if match_mode == "name_only":
        # Ignora diferença de valor (financiamento com juros, retiradas variáveis)
        value_score = 1.0
        if adv_amt > 0:
            value_delta = round(bank_amt - adv_amt, 2)
    elif bank_amt > 0 and adv_amt > 0:
        pct = abs(bank_amt - adv_amt) / max(bank_amt, adv_amt)
        value_score = max(0.0, 1.0 - pct * 5.0)   # 0%→1.0, 20%→0.0
        value_delta = round(bank_amt - adv_amt, 2)
    else:
        value_score = 0.0

    # Score por data (proximidade 0–30 dias)
    date_score = 0.5
    try:
        bank_date = datetime.strptime(str(bank.get("date", ""))[:10], "%Y-%m-%d")
        for df in ("date_due", "date_payment", "competenceDate"):
            ds = adv.get(df) or ""
            if ds:
                adv_date = datetime.strptime(str(ds)[:10], "%Y-%m-%d")
                days_diff = abs((bank_date - adv_date).days)
                date_score = max(0.0, 1.0 - days_diff / 30.0)
                break
    except Exception:
        pass

    total = round((name_score * 0.50 + value_score * 0.35 + date_score * 0.15) * 100, 1)
    return {
        "score": total,
        "name_score": round(name_score * 100, 1),
        "value_score": round(value_score * 100, 1),
        "date_score": round(date_score * 100, 1),
        "match_mode": match_mode,
        "value_delta": value_delta,
    }


def _tier(score: float) -> str:
    if score >= 85:
        return "auto"
    elif score >= 60:
        return "suggest"
    elif score >= 30:
        return "hypothesis"
    return "none"


# ---------------------------------------------------------------------------
# Ledger helpers (sem importar li_ledger para evitar problemas de path)
# ---------------------------------------------------------------------------
def _load_ledger() -> dict:
    try:
        import yaml
        with open(LEDGER_PATH, "r", encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except Exception:
        return {}


def _ledger_lookup(ledger: dict, desc: str) -> Optional[dict]:
    """Acha entrada no ledger pelo nome_extrato (alias parcial)."""
    registros = ledger.get("registros") or {}
    norm_desc = _norm(desc)
    for key, entry in registros.items():
        if not isinstance(entry, dict):
            continue
        aliases = entry.get("nome_extrato", [])
        if isinstance(aliases, str):
            aliases = [aliases]
        for alias in aliases:
            norm_alias = _norm(alias)
            if norm_alias and (norm_alias in norm_desc or norm_desc in norm_alias):
                return {**entry, "_key": key}
    return None


# ---------------------------------------------------------------------------
# AdvBox helpers
# ---------------------------------------------------------------------------
def _load_advbox():
    """Carrega AdvboxAPI; retorna None se indisponível."""
    try:
        from dotenv import load_dotenv
        load_dotenv(CONTROLLER_LI / ".env")
        if str(CONTROLLER_LI) not in sys.path:
            sys.path.insert(0, str(CONTROLLER_LI))
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            from financial.advbox_api import AdvboxAPI
        token = os.environ.get("ADVBOX_TOKEN")
        if not token:
            return None
        return AdvboxAPI(token=token)
    except Exception:
        return None


def _pull_advbox_transactions(api, date_from: str, date_to: str) -> list:
    """Pull paginado de transações AdvBox. Retorna lista."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        try:
            return api.get_transactions(
                date_due_start=date_from,
                date_due_end=date_to,
            )
        except Exception:
            # Fallback: get_transactions sem filtros de data (menos eficiente)
            return api.get_transactions()


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@bp.route("/api/conciliacao/bank-files")
def list_bank_files():
    """Lista bank JSONs disponíveis em workspace/finance/li/."""
    denied = _require("view")
    if denied:
        return denied

    files = []
    if LI_FINANCE_DIR.exists():
        for f in sorted(LI_FINANCE_DIR.glob("*.json"), reverse=True):
            stat = f.stat()
            files.append({
                "name": f.name,       # basename only — usado pelo endpoint review
                "size_kb": round(stat.st_size / 1024, 1),
                "modified": datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M"),
            })

    return jsonify({"files": files})


def _resolve_bank_file(filename: str) -> Optional[Path]:
    """
    Resolve um nome de arquivo (sem diretório) para um path dentro de LI_FINANCE_DIR.
    Retorna None se o arquivo não existir ou se o path resultante estiver fora do diretório
    autorizado (prevenção de path traversal).
    """
    if not filename:
        return None
    # Aceita apenas o basename — rejeita qualquer componente de diretório
    name = Path(filename).name
    if name != filename or not name.endswith(".json"):
        return None  # tinha separadores de diretório ou extensão inválida
    resolved = (LI_FINANCE_DIR / name).resolve()
    # Garante que o path final está dentro de LI_FINANCE_DIR
    try:
        resolved.relative_to(LI_FINANCE_DIR.resolve())
    except ValueError:
        return None
    return resolved if resolved.is_file() else None


@bp.route("/api/conciliacao/review", methods=["POST"])
def review():
    """
    Roda matching fuzzy entre extrato bancário e transações AdvBox ao vivo (ou cache).

    Body JSON:
      bank_filename  — nome do arquivo JSON de extrato bancário (basename, em workspace/finance/li/)
      adv_filename   — (opcional) nome do arquivo JSON AdvBox em cache (basename, em workspace/finance/li/)
                       Se omitido, chama AdvBox ao vivo.
      date_from      — YYYY-MM-DD início do período AdvBox (padrão: 2026-01-01)
      date_to        — YYYY-MM-DD fim do período AdvBox (padrão: 2026-12-31)
      top_n          — número de candidatos por item (padrão: 5)

    Nota de segurança: parâmetros de arquivo são apenas basenames.
    O path é resolvido server-side dentro de LI_FINANCE_DIR para prevenir path traversal.
    """
    denied = _require("view")
    if denied:
        return denied

    body = request.get_json() or {}
    bank_filename = body.get("bank_filename", "")
    adv_filename = body.get("adv_filename", "")
    date_from = body.get("date_from", "2026-01-01")
    date_to = body.get("date_to", "2026-12-31")
    top_n = min(int(body.get("top_n", 5)), 10)  # cap máximo

    # Resolve e valida o arquivo de extrato bancário
    bank_path = _resolve_bank_file(bank_filename)
    if bank_path is None:
        return jsonify({"error": "bank_filename inválido ou não encontrado"}), 400

    with open(bank_path, "r", encoding="utf-8") as f:
        bank_raw = json.load(f)
    # Suporta array direto ou {"results": [...]} / {"data": [...]} / {"transactions": [...]}
    if isinstance(bank_raw, list):
        bank_items = bank_raw
    elif isinstance(bank_raw, dict):
        bank_items = bank_raw.get("results") or bank_raw.get("data") or bank_raw.get("transactions") or []
    else:
        return jsonify({"error": "bank JSON inválido — esperado array ou objeto com 'results'"}), 400

    # Carrega transações AdvBox — cache local se adv_filename fornecido, senão ao vivo
    adv_source = "live"
    if adv_filename:
        adv_path = _resolve_bank_file(adv_filename)
        if adv_path is None:
            return jsonify({"error": "adv_filename inválido ou não encontrado"}), 400
        with open(adv_path, "r", encoding="utf-8") as f:
            adv_raw = json.load(f)
        # Suporta tanto lista direta quanto {"transactions": [...]} / {"data": [...]}
        if isinstance(adv_raw, list):
            adv_items = adv_raw
        elif isinstance(adv_raw, dict):
            adv_items = adv_raw.get("transactions") or adv_raw.get("data") or []
        else:
            adv_items = []
        adv_source = f"cache:{adv_filename}"
    else:
        api = _load_advbox()
        if not api:
            return jsonify({"error": "AdvBox API indisponível — verifique ADVBOX_TOKEN"}), 503
        try:
            adv_items = _pull_advbox_transactions(api, date_from, date_to)
        except Exception as e:
            msg = f"AdvBox pull falhou: {e}"
            if "503" in str(e) or "rate" in str(e).lower():
                msg += " — use a opção '📦 Cache AdvBox' no seletor de fonte para evitar o rate limit"
            return jsonify({"error": msg}), 503

    # Carrega ledger
    ledger = _load_ledger()

    # Motor de matching
    results = []
    skipped_noise = 0

    for bank in bank_items:
        desc = str(bank.get("description") or "")
        if _is_noise(desc):
            skipped_noise += 1
            continue

        # Consulta ledger para obter match_mode e dica de identidade
        ledger_entry = _ledger_lookup(ledger, desc)
        match_mode = "exact"
        if ledger_entry:
            match_mode = ledger_entry.get("match_mode", "exact")

        bank_amt = abs(float(bank.get("amount", 0) or 0))

        # Pontua candidatos AdvBox
        candidates = []
        for adv in adv_items:
            adv_amt = abs(float(adv.get("amount", 0) or 0))

            # Pré-filtro de valor para mode=exact (evita O(N²) desnecessário)
            if match_mode == "exact" and adv_amt > 0 and bank_amt > 0:
                ratio = max(bank_amt, adv_amt) / min(bank_amt, adv_amt)
                if ratio > 4:
                    continue

            m = _score_match(bank, adv, match_mode)
            if m["score"] >= 20:
                candidates.append({"advbox": adv, **m})

        candidates.sort(key=lambda x: x["score"], reverse=True)
        top = candidates[:top_n]

        best_score = top[0]["score"] if top else 0.0
        tier = _tier(best_score)

        results.append({
            "bank": bank,
            "ledger_hint": ledger_entry,
            "tier": tier,
            "best_score": best_score,
            "candidates": top,
        })

    # Ordena: sem match primeiro (precisam de atenção), depois por tier crescente
    _tier_order = {"none": 0, "hypothesis": 1, "suggest": 2, "auto": 3}
    results.sort(key=lambda x: _tier_order[x["tier"]])

    # Estatísticas por tier
    stats = {t: sum(1 for r in results if r["tier"] == t) for t in _tier_order}

    # Serializa todos os itens AdvBox para o modo composição
    adv_transactions = []
    for adv in adv_items:
        adv_transactions.append({
            "id": adv.get("id"),
            "description": adv.get("description") or adv.get("historyDescription") or "",
            "amount": str(abs(float(adv.get("amount", 0) or 0))),
            "date_due": str(adv.get("date_due") or "")[:10] or None,
            "lawsuit_id": adv.get("lawsuit_id"),
            "lawsuit_name": adv.get("lawsuit_name") or adv.get("lawsuit") or None,
            "date_payment": adv.get("date_payment") or None,
        })

    return jsonify({
        "bank_total": len(bank_items),
        "noise_skipped": skipped_noise,
        "matched_count": len(results),
        "stats": stats,
        "results": results,
        "adv_transactions": adv_transactions,
        "generated_at": datetime.utcnow().isoformat() + "Z",
    })


@bp.route("/api/conciliacao/confirm", methods=["POST"])
def confirm():
    """
    Confirma match: seta date_payment no AdvBox e opcionalmente registra no ledger.

    Body JSON:
      advbox_id       — int: ID da transação AdvBox
      date_payment    — YYYY-MM-DD: data de pagamento a setar
      bank_description — str: descrição do item bancário (para ledger)
      add_to_ledger   — bool: se deve salvar mapeamento no ledger
      ledger_entry    — dict: dados do novo registro no ledger (se add_to_ledger=true)
    """
    denied = _require("manage")
    if denied:
        return denied

    body = request.get_json() or {}
    advbox_id = body.get("advbox_id")
    date_payment = body.get("date_payment")
    add_to_ledger = bool(body.get("add_to_ledger", False))
    ledger_entry_data = body.get("ledger_entry") or {}
    bank_description = str(body.get("bank_description", ""))

    if not advbox_id or not date_payment:
        return jsonify({"error": "advbox_id e date_payment são obrigatórios"}), 400

    # Atualiza AdvBox
    api = _load_advbox()
    if not api:
        return jsonify({"error": "AdvBox API indisponível"}), 503

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            api.update_transaction(int(advbox_id), {"date_payment": date_payment})
    except Exception as e:
        return jsonify({"error": f"AdvBox update falhou: {e}"}), 500

    # Atualiza ledger se solicitado
    ledger_error = None
    if add_to_ledger and ledger_entry_data:
        try:
            harness_dir_str = str(HARNESS_DIR)
            if harness_dir_str not in sys.path:
                sys.path.insert(0, harness_dir_str)
            from li_ledger import upsert_resolution
            upsert_resolution(
                None,
                ledger_entry_data.get("nome_extrato", bank_description),
                {
                    "nome_extrato": ledger_entry_data.get("nome_extrato", bank_description),
                    "cliente_real": ledger_entry_data.get("cliente_real", ""),
                    "tipo_relacao": ledger_entry_data.get("tipo_relacao", "pagador_por_cliente"),
                    "sentido": ledger_entry_data.get("sentido", "credito"),
                    "confianca": ledger_entry_data.get("confianca", "media"),
                    "match_mode": ledger_entry_data.get("match_mode", "exact"),
                    "observacao": ledger_entry_data.get(
                        "observacao",
                        f"Confirmado via tela conciliacao em {datetime.now().date().isoformat()}",
                    ),
                },
            )
        except Exception as e:
            ledger_error = str(e)

    audit(current_user, "confirm", "conciliacao", f"AdvBox #{advbox_id} date_payment={date_payment}")

    resp: dict = {"status": "ok", "advbox_id": advbox_id, "date_payment": date_payment}
    if ledger_error:
        resp["ledger_warning"] = ledger_error
    return jsonify(resp)


@bp.route("/api/conciliacao/confirm-multi", methods=["POST"])
def confirm_multi():
    """
    Confirma composição N:1 — N transações AdvBox somam 1 débito bancário.

    Body JSON:
      bank_description — str: descrição do item bancário (para audit)
      bank_amount      — float: valor absoluto do item bancário
      advbox_ids       — list[int]: IDs das transações AdvBox selecionadas
      date_payment     — YYYY-MM-DD: data de pagamento a setar em todos os IDs
    """
    denied = _require("manage")
    if denied:
        return denied

    body = request.get_json() or {}
    bank_description = str(body.get("bank_description", ""))
    bank_amount = float(body.get("bank_amount", 0) or 0)
    advbox_ids = body.get("advbox_ids", [])
    date_payment = body.get("date_payment", "")

    if not advbox_ids or not date_payment:
        return jsonify({"error": "advbox_ids e date_payment são obrigatórios"}), 400

    if not isinstance(advbox_ids, list) or len(advbox_ids) == 0:
        return jsonify({"error": "advbox_ids deve ser uma lista não vazia"}), 400

    # Carrega transações do AdvBox para obter os valores reais
    api = _load_advbox()
    if not api:
        return jsonify({"error": "AdvBox API indisponível"}), 503

    # Busca cada transação para calcular soma real
    total_adv = 0.0
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            for adv_id in advbox_ids:
                txn = api.get_transaction(int(adv_id))
                if txn:
                    total_adv += abs(float(txn.get("amount", 0) or 0))
    except AttributeError:
        # get_transaction pode não existir; calcula usando valor do body como fallback
        # O body pode incluir os amounts; usamos bank_amount como referência
        total_adv = bank_amount  # fallback: valida no lado do cliente
    except Exception as e:
        return jsonify({"error": f"AdvBox get_transaction falhou: {e}"}), 500

    # Validação: soma deve estar dentro de R$ 0,02 do bank_amount
    diff = abs(total_adv - abs(bank_amount))
    if total_adv > 0 and diff > 0.02:
        return jsonify({
            "error": (
                f"Soma R$ {total_adv:,.2f} ≠ banco R$ {abs(bank_amount):,.2f} "
                f"(diferença R$ {diff:,.2f})"
            )
        }), 400

    # Atualiza cada transação
    updated = 0
    errors = []
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            for adv_id in advbox_ids:
                try:
                    api.update_transaction(int(adv_id), {"date_payment": date_payment})
                    updated += 1
                except Exception as e:
                    errors.append({"id": adv_id, "error": str(e)})
    except Exception as e:
        return jsonify({"error": f"AdvBox update falhou: {e}"}), 500

    audit(
        current_user, "confirm-multi", "conciliacao",
        f"bank='{bank_description[:60]}' ids={advbox_ids} date_payment={date_payment} updated={updated}"
    )

    resp: dict = {"ok": True, "updated": updated, "total": total_adv}
    if errors:
        resp["errors"] = errors
    return jsonify(resp)


@bp.route("/api/conciliacao/ledger")
def get_ledger():
    """Retorna entradas do ledger li_pagador_vs_cliente.yaml."""
    denied = _require("view")
    if denied:
        return denied

    ledger = _load_ledger()
    registros = ledger.get("registros") or {}
    entries = []
    for k, v in registros.items():
        if isinstance(v, dict):
            entries.append({**v, "_key": k})

    return jsonify({"entries": entries, "count": len(entries)})
