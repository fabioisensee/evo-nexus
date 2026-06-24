"""Contratos e Honorários — API REST para o PG controller_li.

Endpoints:
  POST   /api/contracts                             Cria contrato + parcelas
  GET    /api/contracts                             Lista contratos
  GET    /api/contracts/<contract_id>               Detalhe contrato + parcelas
  PATCH  /api/contracts/installments/<inst_id>      Atualiza parcela (confirmar recebimento)
  GET    /api/contracts/cashflow?period=YYYY-MM     Projeção de caixa
  GET    /api/contracts/overdue                     Inadimplência ativa
  GET    /api/contracts/summary?month=YYYY-MM       Resumo mensal por tipo
  GET    /api/contracts/nf-pending                  Fila NFS-e
"""

from __future__ import annotations

import contextlib
import os
from datetime import date, datetime, timezone
from typing import Optional

import psycopg2
import psycopg2.extras
from flask import Blueprint, jsonify, request
from flask_login import current_user
from models import has_permission, audit

bp = Blueprint("contracts", __name__)

# ---------------------------------------------------------------------------
# Helpers de conexão PG
# ---------------------------------------------------------------------------

def _li_ro_dsn() -> str:
    """DSN read-only (controller_ro) — para leituras e endpoints do Flux."""
    return os.environ.get(
        "ADVBOX_MIRROR_DSN",
        "postgresql://controller_ro:@127.0.0.1:5433/controller_li",
    )


def _li_rw_dsn() -> str:
    """DSN read-write (controller_app) — para INSERT/UPDATE em contract_installment."""
    return os.environ.get(
        "CONTROLLER_LI_DSN",
        "postgresql://controller_app:@127.0.0.1:5433/controller_li",
    )


@contextlib.contextmanager
def get_li_ro():
    """Context manager — conexão ao PG controller_li para leituras de contratos.

    Usa controller_app (RW) porque controller_ro não tem permissão sobre as
    views v_contract_cashflow / v_contract_nf_pending nem sobre contracts_contract.
    Força search_path=public (as tabelas/views de contrato estão em public).
    """
    conn = psycopg2.connect(
        _li_rw_dsn(),
        connect_timeout=10,
        cursor_factory=psycopg2.extras.RealDictCursor,
        options="-c search_path=public",
    )
    try:
        yield conn
    finally:
        conn.close()


@contextlib.contextmanager
def get_li_rw():
    """Context manager — conexão read-write ao PG controller_li."""
    conn = psycopg2.connect(
        _li_rw_dsn(),
        connect_timeout=10,
        cursor_factory=psycopg2.extras.RealDictCursor,
        options="-c search_path=public",
    )
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Auth helpers
# ---------------------------------------------------------------------------

def _require(action: str) -> Optional[tuple]:
    # Usa "workspace" como recurso — padrão dos endpoints LI (conciliacao, etc.)
    # Roles com workspace:[view|manage] têm acesso a contratos e honorários.
    if not has_permission(current_user.role, "workspace", action):
        return jsonify({"error": "Forbidden"}), 403
    return None


def _proveniencia(fonte: str) -> dict:
    """Carimbo report-audit obrigatório em todo endpoint de leitura."""
    return {
        "data_verificacao": datetime.now(timezone.utc).strftime("%d/%m/%Y %H:%M"),
        "fonte": fonte,
        "idade_dados": "ao_vivo",
    }


# ---------------------------------------------------------------------------
# CRUD — Contratos
# ---------------------------------------------------------------------------

@bp.route("/api/contracts", methods=["POST"])
def create_contract():
    """Cria contrato + parcelas no PG controller_li.

    Validação bloqueante: soma(valor_parcela) == valor_total.
    """
    denied = _require("manage")
    if denied:
        return denied

    data = request.get_json() or {}
    lawsuit_id = data.get("lawsuit_id")
    tipo_honorario = data.get("tipo_honorario")
    valor_total = data.get("valor_total")
    parcelas = data.get("parcelas", [])

    # Validações básicas de presença
    if not tipo_honorario:
        return jsonify({"error": "tipo_honorario é obrigatório"}), 400
    if valor_total is None:
        return jsonify({"error": "valor_total é obrigatório"}), 400
    if not parcelas:
        return jsonify({"error": "parcelas é obrigatório e não pode ser vazio"}), 400

    TIPOS_VALIDOS = {"inicial", "mensal", "exito", "sucumbencia", "consultoria"}
    if tipo_honorario not in TIPOS_VALIDOS:
        return jsonify({"error": f"tipo_honorario deve ser um de: {sorted(TIPOS_VALIDOS)}"}), 400

    # Validação bloqueante: fechamento do contrato
    soma = sum(float(p.get("valor_parcela", 0)) for p in parcelas)
    if round(soma, 2) != round(float(valor_total), 2):
        return jsonify({
            "error": "validacao_fechamento",
            "mensagem": f"Soma das parcelas ({soma:.2f}) != valor_total ({float(valor_total):.2f})",
        }), 400

    try:
        with get_li_rw() as conn:
            cur = conn.cursor()

            # Insere o contrato em contracts_contract
            # contract_type mapeia tipo_honorario; lawsuit_id pode ser null
            cur.execute(
                """
                INSERT INTO contracts_contract (
                    contract_type, status, total_value,
                    success_base, nf_regime, nfse_service_code,
                    scope, adjustment_index, adjustment_frequency,
                    renewal_type, renewal_notice_days, area, notes,
                    skip_next_adjustment, adjustment_clause,
                    lawsuit_id, created_at, updated_at
                ) VALUES (
                    %s, 'ativo', %s,
                    'liquido', 'simples', '0601',
                    '', 'NONE', 'NONE',
                    'nenhuma', 30, 'honorarios', '',
                    false, '',
                    %s, NOW(), NOW()
                ) RETURNING id, contract_type, status, total_value, lawsuit_id, created_at
                """,
                (tipo_honorario, float(valor_total), lawsuit_id),
            )
            contract = dict(cur.fetchone())
            contract_id = contract["id"]

            # Insere as parcelas
            inserted_parcelas = []
            for p in parcelas:
                cur.execute(
                    """
                    INSERT INTO contract_installment (
                        contract_id, numero_parcela, tipo,
                        valor_parcela, data_vencimento, status,
                        is_honorario, repasse_cliente,
                        created_at, updated_at
                    ) VALUES (
                        %s, %s, %s,
                        %s, %s, 'previsto',
                        %s, %s,
                        NOW(), NOW()
                    ) RETURNING id, contract_id, numero_parcela, tipo,
                               valor_parcela, data_vencimento, status,
                               is_honorario, repasse_cliente
                    """,
                    (
                        contract_id,
                        int(p["numero_parcela"]),
                        p.get("tipo", "parcela"),
                        float(p["valor_parcela"]),
                        p["data_vencimento"],
                        bool(p.get("is_honorario", True)),
                        float(p["repasse_cliente"]) if p.get("repasse_cliente") is not None else None,
                    ),
                )
                inserted_parcelas.append(_serialize(dict(cur.fetchone())))

            # Serializar datas do contrato
            contract = _serialize(contract)

    except psycopg2.Error as exc:
        return jsonify({"error": "db_error", "detail": str(exc)}), 500

    audit(current_user, "execute", "contracts", f"created contract {contract_id}")
    return jsonify({"contract": contract, "parcelas": inserted_parcelas}), 201


@bp.route("/api/contracts")
def list_contracts():
    denied = _require("view")
    if denied:
        return denied

    lawsuit_id = request.args.get("lawsuit_id", type=int)
    status = request.args.get("status")
    limit = min(int(request.args.get("limit", 50)), 500)

    conditions = []
    params = []
    if lawsuit_id is not None:
        conditions.append("cc.lawsuit_id = %s")
        params.append(lawsuit_id)
    if status:
        conditions.append("cc.status = %s")
        params.append(status)

    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""

    sql = f"""
        SELECT
            cc.id, cc.contract_type, cc.status, cc.total_value,
            cc.lawsuit_id, cc.created_at, cc.updated_at,
            COUNT(ci.id) AS total_parcelas,
            COUNT(CASE WHEN ci.status = 'recebido' THEN 1 END) AS parcelas_recebidas,
            COUNT(CASE WHEN ci.status = 'previsto' AND ci.data_vencimento < CURRENT_DATE THEN 1 END) AS parcelas_atrasadas
        FROM contracts_contract cc
        LEFT JOIN contract_installment ci ON ci.contract_id = cc.id
        {where}
        GROUP BY cc.id
        ORDER BY cc.created_at DESC
        LIMIT %s
    """
    params.append(limit)

    try:
        with get_li_ro() as conn:
            cur = conn.cursor()
            cur.execute(sql, params)
            rows = [_serialize(dict(r)) for r in cur.fetchall()]
    except psycopg2.Error as exc:
        return jsonify({"error": "db_error", "detail": str(exc)}), 500

    return jsonify({"contracts": rows, "total": len(rows), "limit": limit})


@bp.route("/api/contracts/<int:contract_id>")
def get_contract(contract_id: int):
    denied = _require("view")
    if denied:
        return denied

    try:
        with get_li_ro() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT * FROM contracts_contract WHERE id = %s",
                (contract_id,),
            )
            row = cur.fetchone()
            if not row:
                return jsonify({"error": "not_found"}), 404
            contract = _serialize(dict(row))

            cur.execute(
                """
                SELECT id, contract_id, numero_parcela, tipo,
                       valor_parcela, data_vencimento, status,
                       data_recebimento, nf_numero, is_honorario, repasse_cliente,
                       created_at, updated_at
                FROM contract_installment
                WHERE contract_id = %s
                ORDER BY numero_parcela
                """,
                (contract_id,),
            )
            parcelas = [_serialize(dict(r)) for r in cur.fetchall()]
    except psycopg2.Error as exc:
        return jsonify({"error": "db_error", "detail": str(exc)}), 500

    return jsonify({"contract": contract, "parcelas": parcelas})


@bp.route("/api/contracts/installments/<int:installment_id>", methods=["PATCH"])
def update_installment(installment_id: int):
    """Atualiza parcela — confirmar recebimento, NF, repasse."""
    denied = _require("manage")
    if denied:
        return denied

    data = request.get_json() or {}
    allowed = {"status", "data_recebimento", "nf_numero", "repasse_cliente"}
    if not any(k in data for k in allowed):
        return jsonify({"error": f"Pelo menos um campo de {allowed} é obrigatório"}), 400

    # Validação: status só pode ser 'recebido'
    if "status" in data and data["status"] != "recebido":
        return jsonify({"error": "status só pode ser alterado para 'recebido'"}), 400

    # Quando status='recebido', data_recebimento é obrigatória
    if data.get("status") == "recebido" and not data.get("data_recebimento"):
        return jsonify({"error": "data_recebimento é obrigatória quando status='recebido'"}), 400

    set_clauses = []
    params = []

    if "status" in data:
        set_clauses.append("status = %s")
        params.append(data["status"])
    if "data_recebimento" in data:
        set_clauses.append("data_recebimento = %s")
        params.append(data["data_recebimento"])
    if "nf_numero" in data:
        set_clauses.append("nf_numero = %s")
        params.append(data["nf_numero"] or None)
    if "repasse_cliente" in data:
        set_clauses.append("repasse_cliente = %s")
        params.append(float(data["repasse_cliente"]) if data["repasse_cliente"] is not None else None)

    set_clauses.append("updated_at = NOW()")
    params.append(installment_id)

    sql = f"UPDATE contract_installment SET {', '.join(set_clauses)} WHERE id = %s RETURNING *"

    try:
        with get_li_rw() as conn:
            cur = conn.cursor()
            cur.execute(sql, params)
            row = cur.fetchone()
            if not row:
                return jsonify({"error": "not_found"}), 404
            result = _serialize(dict(row))
    except psycopg2.Error as exc:
        return jsonify({"error": "db_error", "detail": str(exc)}), 500

    audit(current_user, "execute", "contracts", f"updated installment {installment_id}")
    return jsonify(result)


# ---------------------------------------------------------------------------
# Endpoints read-only do Flux
# ---------------------------------------------------------------------------

@bp.route("/api/contracts/cashflow")
def cashflow():
    """Projeção de caixa por período (YYYY-MM). Lê v_contract_cashflow."""
    denied = _require("view")
    if denied:
        return denied

    period = request.args.get("period", date.today().strftime("%Y-%m"))
    try:
        year, month = int(period[:4]), int(period[5:7])
    except (ValueError, IndexError):
        return jsonify({"error": "period deve ter formato YYYY-MM"}), 400

    sql = """
        SELECT *
        FROM v_contract_cashflow
        WHERE date_trunc('month', data_vencimento) = date_trunc('month', TO_DATE(%s, 'YYYY-MM'))
        ORDER BY data_vencimento
    """

    try:
        with get_li_ro() as conn:
            cur = conn.cursor()
            cur.execute(sql, (period,))
            parcelas = [_serialize(dict(r)) for r in cur.fetchall()]
    except psycopg2.Error as exc:
        return jsonify({"error": "db_error", "detail": str(exc)}), 500

    total_previsto = sum(
        float(p["valor_parcela"])
        for p in parcelas
        if p.get("status_efetivo") == "previsto"
    )
    total_atrasado = sum(
        float(p["valor_parcela"])
        for p in parcelas
        if p.get("status_efetivo") == "atrasado"
    )

    return jsonify({
        "period": period,
        "total_previsto": round(total_previsto, 2),
        "total_atrasado": round(total_atrasado, 2),
        "count": len(parcelas),
        "parcelas": parcelas,
        "proveniencia": _proveniencia("controller_li PG / v_contract_cashflow"),
    })


@bp.route("/api/contracts/overdue")
def overdue():
    """Inadimplência ativa — parcelas com status_efetivo='atrasado', ordenadas por data_vencimento ASC."""
    denied = _require("view")
    if denied:
        return denied

    sql = """
        SELECT *, CURRENT_DATE - data_vencimento AS dias_atraso
        FROM v_contract_cashflow
        WHERE status_efetivo = 'atrasado'
        ORDER BY data_vencimento ASC
    """

    try:
        with get_li_ro() as conn:
            cur = conn.cursor()
            cur.execute(sql)
            parcelas = [_serialize(dict(r)) for r in cur.fetchall()]
    except psycopg2.Error as exc:
        return jsonify({"error": "db_error", "detail": str(exc)}), 500

    total_atrasado = sum(float(p["valor_parcela"]) for p in parcelas)

    return jsonify({
        "total_atrasado": round(total_atrasado, 2),
        "count": len(parcelas),
        "parcelas": parcelas,
        "proveniencia": _proveniencia("controller_li PG / v_contract_cashflow WHERE status_efetivo='atrasado'"),
    })


@bp.route("/api/contracts/summary")
def summary():
    """Resumo mensal por tipo de honorário."""
    denied = _require("view")
    if denied:
        return denied

    month = request.args.get("month", date.today().strftime("%Y-%m"))
    try:
        int(month[:4]), int(month[5:7])
    except (ValueError, IndexError):
        return jsonify({"error": "month deve ter formato YYYY-MM"}), 400

    # Honorários recebidos no mês (status='recebido' + data_recebimento no período)
    sql_recebidos = """
        SELECT
            cc.contract_type AS tipo_honorario,
            SUM(ci.valor_parcela) AS honorarios_recebidos,
            COUNT(ci.id) AS count_recebidos
        FROM contract_installment ci
        JOIN contracts_contract cc ON cc.id = ci.contract_id
        WHERE ci.status = 'recebido'
          AND date_trunc('month', ci.data_recebimento) = date_trunc('month', TO_DATE(%s, 'YYYY-MM'))
          AND ci.is_honorario = true
        GROUP BY cc.contract_type
    """

    # Honorários previstos no mês (status != 'recebido' + data_vencimento no período)
    sql_previstos = """
        SELECT
            cc.contract_type AS tipo_honorario,
            SUM(ci.valor_parcela) AS honorarios_previstos
        FROM v_contract_cashflow ci
        JOIN contracts_contract cc ON cc.id = ci.contract_id
        WHERE date_trunc('month', ci.data_vencimento) = date_trunc('month', TO_DATE(%s, 'YYYY-MM'))
          AND ci.is_honorario = true
        GROUP BY cc.contract_type
    """

    # NFs pendentes (fila NFS-e)
    sql_nf = """
        SELECT COUNT(*) AS nfs_pendentes,
               SUM(base_tributavel) AS total_base_tributavel
        FROM v_contract_nf_pending
        WHERE date_trunc('month', data_recebimento) = date_trunc('month', TO_DATE(%s, 'YYYY-MM'))
    """

    # Repasses devidos no mês
    sql_repasse = """
        SELECT SUM(repasse_cliente) AS total_a_repassar
        FROM contract_installment
        WHERE status = 'recebido'
          AND date_trunc('month', data_recebimento) = date_trunc('month', TO_DATE(%s, 'YYYY-MM'))
          AND repasse_cliente IS NOT NULL
    """

    try:
        with get_li_ro() as conn:
            cur = conn.cursor()

            cur.execute(sql_recebidos, (month,))
            recebidos_rows = {r["tipo_honorario"]: dict(r) for r in cur.fetchall()}

            cur.execute(sql_previstos, (month,))
            previstos_rows = {r["tipo_honorario"]: dict(r) for r in cur.fetchall()}

            cur.execute(sql_nf, (month,))
            nf_row = dict(cur.fetchone() or {})

            cur.execute(sql_repasse, (month,))
            repasse_row = dict(cur.fetchone() or {})
    except psycopg2.Error as exc:
        return jsonify({"error": "db_error", "detail": str(exc)}), 500

    # Merge por tipo
    tipos = set(list(recebidos_rows.keys()) + list(previstos_rows.keys()))
    por_tipo = []
    for t in sorted(tipos):
        por_tipo.append({
            "tipo_honorario": t,
            "honorarios_recebidos": float(recebidos_rows.get(t, {}).get("honorarios_recebidos") or 0),
            "honorarios_previstos": float(previstos_rows.get(t, {}).get("honorarios_previstos") or 0),
        })

    return jsonify({
        "month": month,
        "por_tipo": por_tipo,
        "total_honorarios_recebidos": sum(p["honorarios_recebidos"] for p in por_tipo),
        "total_honorarios_previstos": sum(p["honorarios_previstos"] for p in por_tipo),
        "total_a_repassar": float(repasse_row.get("total_a_repassar") or 0),
        "nfs_pendentes": int(nf_row.get("nfs_pendentes") or 0),
        "total_base_tributavel_nf": float(nf_row.get("total_base_tributavel") or 0),
        "proveniencia": _proveniencia("controller_li PG / contract_installment + v_contract_nf_pending"),
    })


@bp.route("/api/contracts/nf-pending")
def nf_pending():
    """Fila NFS-e — parcelas recebidas sem NF emitida, com base tributável calculada."""
    denied = _require("view")
    if denied:
        return denied

    try:
        with get_li_ro() as conn:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT id, contract_id, lawsuit_id, numero_parcela,
                       valor_parcela, base_tributavel,
                       data_recebimento, nf_numero, repasse_cliente
                FROM v_contract_nf_pending
                ORDER BY data_recebimento ASC
                """
            )
            parcelas = [_serialize(dict(r)) for r in cur.fetchall()]

            # Total base tributável — aliased para acesso por nome com RealDictCursor
            cur.execute(
                "SELECT COUNT(*) AS cnt, SUM(base_tributavel) AS total FROM v_contract_nf_pending"
            )
            agg = cur.fetchone() or {}
    except psycopg2.Error as exc:
        return jsonify({"error": "db_error", "detail": str(exc)}), 500

    return jsonify({
        "count": int(agg.get("cnt") or 0),
        "total_base_tributavel": float(agg.get("total") or 0),
        "parcelas": parcelas,
        "proveniencia": _proveniencia("controller_li PG / v_contract_nf_pending"),
    })


# ---------------------------------------------------------------------------
# Utilitário de serialização (datas → string)
# ---------------------------------------------------------------------------

def _serialize(obj: dict) -> dict:
    """Converte date/datetime para ISO string para serialização JSON."""
    result = {}
    for k, v in obj.items():
        if isinstance(v, (date, datetime)):
            result[k] = v.isoformat()
        else:
            result[k] = v
    return result
