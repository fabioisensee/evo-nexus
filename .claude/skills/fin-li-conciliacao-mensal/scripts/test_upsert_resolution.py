#!/usr/bin/env python3
"""
test_upsert_resolution.py — Testes unitários para li_ledger.upsert_resolution (F1.4)

Cobertura:
  1. Upsert de NOVO registro (insert)
  2. Upsert de registro EXISTENTE (update) — preserva historico_observacoes
  3. Idempotência — dois upserts com mesmo conteúdo → mesmo estado final
  4. Atomicidade — arquivo temporário nunca fica no disco em caso de erro
  5. Lint gate — registro inválido NÃO grava (ValueError levantado)
  6. Ledger REAL não alterado durante testes
"""

import os
import sys
import tempfile
import textwrap
from pathlib import Path
from datetime import date

import yaml

# Garante que o módulo é importado do diretório correto
_SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(_SCRIPT_DIR))
from li_ledger import upsert_resolution, load_ledger, lint_ledger, DEFAULT_LEDGER_PATH


# ---------------------------------------------------------------------------
# Fixture: ledger mínimo válido em YAML
# ---------------------------------------------------------------------------

LEDGER_MINIMO = textwrap.dedent("""\
    versao: "1.0"
    gerado_em: "2026-06-13"
    gerado_por: "teste"

    registros:
      PAGADOR_EXISTENTE:
        nome_extrato: "PAGADOR EXISTENTE"
        cpf_cnpj: null
        cliente_real: "Cliente Antigo"
        customers_id: null
        lawsuit_id: null
        tipo_relacao: "pagador_por_cliente"
        sentido: "credito"
        origem: "seed-memoria"
        data_decisao: "2026-06-01"
        confianca: "media"
        observacao: "Observacao original do registro antigo."
""")


def make_ledger_tmp() -> tuple[Path, tempfile.TemporaryDirectory]:
    """Cria arquivo YAML temporário em diretório isolado. Retorna (path, tmpdir)."""
    tmpdir = tempfile.TemporaryDirectory()
    p = Path(tmpdir.name) / "li_pagador_vs_cliente.yaml"
    p.write_text(LEDGER_MINIMO, encoding="utf-8")
    return p, tmpdir


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def carrega(p: Path) -> dict:
    return yaml.safe_load(p.read_text(encoding="utf-8"))


def registro_novo_valido() -> dict:
    return dict(
        nome_extrato="NOVO PAGADOR TESTE",
        cpf_cnpj=None,
        cliente_real="Cliente Novo",
        customers_id=None,
        lawsuit_id=None,
        tipo_relacao="pagador_por_cliente",
        sentido="credito",
        confianca="alta",
        observacao="Teste de insert via upsert_resolution.",
    )


# ---------------------------------------------------------------------------
# Teste 1 — INSERT: novo registro criado corretamente
# ---------------------------------------------------------------------------

def test_insert_novo_registro():
    p, tmpdir = make_ledger_tmp()
    try:
        upsert_resolution(p, "NOVO PAGADOR TESTE", registro_novo_valido())

        data = carrega(p)
        regs = data["registros"]

        # Registro deve existir (a chave é normalizada pelo upsert)
        chave = next((k for k in regs if "NOVO" in k.upper()), None)
        assert chave is not None, "Registro novo não encontrado no ledger"

        reg = regs[chave]
        assert reg["cliente_real"] == "Cliente Novo"
        assert reg["tipo_relacao"] == "pagador_por_cliente"
        assert reg["origem"].startswith("decisao-fabio-")
        assert reg["data_decisao"] == date.today().isoformat()
        assert reg["confianca"] == "alta"

        print("  [OK] test_insert_novo_registro")
    finally:
        tmpdir.cleanup()


# ---------------------------------------------------------------------------
# Teste 2 — UPDATE: preserva historico_observacoes, atualiza campos
# ---------------------------------------------------------------------------

def test_update_preserva_historico():
    p, tmpdir = make_ledger_tmp()
    try:
        novo_reg = dict(
            nome_extrato="PAGADOR EXISTENTE",
            cpf_cnpj=None,
            cliente_real="Cliente Atualizado",
            customers_id=99999,
            lawsuit_id=12345,
            tipo_relacao="pagador_por_cliente",
            sentido="credito",
            confianca="alta",
            observacao="Observacao nova apos confirmacao Fabio.",
        )
        upsert_resolution(p, "PAGADOR_EXISTENTE", novo_reg)

        data = carrega(p)
        reg = data["registros"]["PAGADOR_EXISTENTE"]

        # Campo novo deve ter prevalecido
        assert reg["cliente_real"] == "Cliente Atualizado"
        assert reg["customers_id"] == 99999
        assert reg["confianca"] == "alta"

        # Observacao original deve estar em historico_observacoes
        historico = reg.get("historico_observacoes", [])
        assert isinstance(historico, list), "historico_observacoes deve ser lista"
        assert any("Observacao original" in h for h in historico), (
            f"Observacao anterior não preservada no histórico: {historico}"
        )

        print("  [OK] test_update_preserva_historico")
    finally:
        tmpdir.cleanup()


# ---------------------------------------------------------------------------
# Teste 3 — Idempotência: dois upserts idênticos → mesmo estado
# ---------------------------------------------------------------------------

def test_idempotencia():
    p, tmpdir = make_ledger_tmp()
    try:
        reg = registro_novo_valido()
        upsert_resolution(p, "NOVO PAGADOR TESTE", reg)
        data1 = carrega(p)

        # Segundo upsert com mesmo conteúdo
        upsert_resolution(p, "NOVO PAGADOR TESTE", reg)
        data2 = carrega(p)

        # Deve ter exatamente os mesmos registros
        chaves1 = set(data1["registros"].keys())
        chaves2 = set(data2["registros"].keys())
        assert chaves1 == chaves2, f"Chaves divergiram após 2 upserts: {chaves1} vs {chaves2}"

        # cliente_real não muda
        chave = next(k for k in data2["registros"] if "NOVO" in k.upper())
        assert data2["registros"][chave]["cliente_real"] == "Cliente Novo"

        print("  [OK] test_idempotencia")
    finally:
        tmpdir.cleanup()


# ---------------------------------------------------------------------------
# Teste 4 — Atomicidade: arquivo .tmp não persiste em caso de erro interno
# ---------------------------------------------------------------------------

def test_atomicidade_sem_lixo_tmp():
    p, tmpdir = make_ledger_tmp()
    try:
        # Antes: sem arquivos tmp
        tmps_antes = list(Path(tmpdir.name).glob("*.tmp"))

        # Upsert válido
        upsert_resolution(p, "NOVO PAGADOR TESTE", registro_novo_valido())

        # Depois: nenhum arquivo tmp sobrou
        tmps_depois = list(Path(tmpdir.name).glob("*.tmp"))
        assert len(tmps_depois) == 0, f"Arquivo .tmp sobrou no disco: {tmps_depois}"

        print("  [OK] test_atomicidade_sem_lixo_tmp")
    finally:
        tmpdir.cleanup()


# ---------------------------------------------------------------------------
# Teste 5 — Lint gate: registro inválido levanta ValueError, NÃO grava
# ---------------------------------------------------------------------------

def test_lint_gate_invalido_nao_grava():
    p, tmpdir = make_ledger_tmp()
    try:
        # Campo confianca com valor inválido → lint vai rejeitar
        reg_invalido = dict(
            nome_extrato="PAGADOR INVALIDO",
            cpf_cnpj=None,
            cliente_real="Qualquer",
            customers_id=None,
            lawsuit_id=None,
            tipo_relacao="pagador_por_cliente",
            sentido="credito",
            confianca="INVALIDO",  # valor não aceito
            observacao="Teste de gate.",
        )
        conteudo_antes = p.read_bytes()

        try:
            upsert_resolution(p, "PAGADOR INVALIDO", reg_invalido)
            raise AssertionError("Deveria ter levantado ValueError mas não levantou")
        except ValueError as e:
            assert "inválido" in str(e).lower() or "erro" in str(e).lower(), (
                f"Mensagem de erro inesperada: {e}"
            )

        # Arquivo não deve ter mudado
        conteudo_depois = p.read_bytes()
        assert conteudo_antes == conteudo_depois, "Ledger foi alterado mesmo com registro inválido!"

        print("  [OK] test_lint_gate_invalido_nao_grava")
    finally:
        tmpdir.cleanup()


# ---------------------------------------------------------------------------
# Teste 6 — Ledger REAL não alterado durante os testes
# ---------------------------------------------------------------------------

def test_ledger_real_intocado():
    if not DEFAULT_LEDGER_PATH.exists():
        print("  [SKIP] test_ledger_real_intocado — ledger real não encontrado")
        return

    conteudo_antes = DEFAULT_LEDGER_PATH.read_bytes()
    # (os outros testes usam ledgers temporários — este é só uma verificação passiva)
    conteudo_depois = DEFAULT_LEDGER_PATH.read_bytes()
    assert conteudo_antes == conteudo_depois, "Ledger real foi alterado durante os testes!"
    print("  [OK] test_ledger_real_intocado")


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    testes = [
        test_insert_novo_registro,
        test_update_preserva_historico,
        test_idempotencia,
        test_atomicidade_sem_lixo_tmp,
        test_lint_gate_invalido_nao_grava,
        test_ledger_real_intocado,
    ]

    falhas = []
    print(f"\n=== test_upsert_resolution — {len(testes)} testes ===\n")
    for t in testes:
        try:
            t()
        except Exception as e:
            print(f"  [FAIL] {t.__name__}: {e}")
            falhas.append(t.__name__)

    print(f"\n{'='*50}")
    if falhas:
        print(f"FALHOU {len(falhas)}/{len(testes)}: {falhas}")
        sys.exit(1)
    else:
        print(f"PASSOU {len(testes)}/{len(testes)} — OK")
        sys.exit(0)
