"""
li_ledger.py — Loader, validador, consulta e persistência do ledger li_pagador_vs_cliente.yaml

PROPÓSITO
---------
Este módulo é chamado ANTES do harness de conciliação (reconcile_harness.py) para
pre-checar se um pagador desconhecido já tem decisão registrada no ledger.
É apenas uma CAMADA DE DICA: a conciliação real sempre reconferirá status ao vivo.

USO RÁPIDO
----------
    from li_ledger import load_ledger, lookup, normalizar_nome, upsert_resolution

    data = load_ledger()
    registro = lookup(data, "THIAGO CERQUEIRA SANTOS")
    if registro:
        print(registro["cliente_real"])

    # Persistência atômica de nova decisão (só após confirmação do Fabio):
    upsert_resolution(None, "NOVO PAGADOR XPTO", {
        "nome_extrato": "NOVO PAGADOR XPTO",
        "cliente_real": "Cliente Y",
        "tipo_relacao": "pagador_por_cliente",
        "sentido": "credito",
        "confianca": "alta",
    })

LINT (standalone)
-----------------
    python li_ledger.py
    # Imprime OK ou lista de erros.
"""

import unicodedata
import re
import os
import tempfile
from datetime import date
from pathlib import Path
from typing import Optional

# Tenta importar yaml; instrui instalação se não encontrar
try:
    import yaml
except ImportError:
    raise ImportError(
        "PyYAML não instalado. Execute: pip install pyyaml  ou  uv add pyyaml"
    )


# Caminho padrão do ledger
# O script fica em: .claude/skills/fin-li-conciliacao-mensal/scripts/li_ledger.py
# A raiz do projeto fica 5 níveis acima (scripts → fin-li-conciliacao-mensal → skills → .claude → evonexus)
# Mas .claude é um diretório oculto dentro de evonexus, então:
# scripts(1) → fin-li-conciliacao-mensal(2) → skills(3) → .claude(4) → evonexus(5)
_SCRIPT_DIR = Path(__file__).resolve().parent   # .../scripts/
_PROJECT_ROOT = _SCRIPT_DIR.parents[3]          # sobe 4 níveis até evonexus/ (scripts→skill→skills→.claude→evonexus)
DEFAULT_LEDGER_PATH = _PROJECT_ROOT / "config" / "li_pagador_vs_cliente.yaml"

# Campos obrigatórios por registro
CAMPOS_OBRIGATORIOS = {
    "nome_extrato",
    "cliente_real",
    "tipo_relacao",
    "sentido",
    "origem",
    "data_decisao",
    "confianca",
}

VALORES_CONFIANCA = {"alta", "media", "baixa"}
VALORES_SENTIDO = {"credito", "debito", "ambos"}
VALORES_TIPO_RELACAO = {
    "pagador_por_cliente",
    "pagador_agregado",
    "intragrupo",
    "parceiro_externo",
    "acordo_parte_contraria",
}
VALORES_ORIGEM_PREFIXOS = ("seed-memoria", "decisao-fabio-", "historico-advbox")


# ---------------------------------------------------------------------------
# Normalização de nome
# ---------------------------------------------------------------------------

def normalizar_nome(nome: str) -> str:
    """
    Normaliza um nome para comparação: uppercase, sem acento, sem pontuação
    excessiva, espaços colapsados.

    Exemplos:
        "Thiago Cerqueira Santos" → "THIAGO CERQUEIRA SANTOS"
        "MOISÉS BOMFIM DA SILVA" → "MOISES BOMFIM DA SILVA"
        "PIX REM: HUBNEXXO CONSULTORIA" → "PIX REM HUBNEXXO CONSULTORIA"
    """
    if not isinstance(nome, str):
        return ""
    # Remove acentos
    nfkd = unicodedata.normalize("NFKD", nome)
    ascii_str = "".join(c for c in nfkd if not unicodedata.combining(c))
    # Uppercase
    upper = ascii_str.upper()
    # Colapsa espaços e remove alguns caracteres especiais (mantém alfanum + espaço)
    limpo = re.sub(r"[^A-Z0-9 ]", " ", upper)
    return re.sub(r"\s+", " ", limpo).strip()


# ---------------------------------------------------------------------------
# Carregamento
# ---------------------------------------------------------------------------

def load_ledger(path: Optional[str | Path] = None) -> dict:
    """
    Carrega o ledger YAML e devolve o dict com a chave 'registros'.

    Parâmetros
    ----------
    path : str | Path | None
        Caminho para o arquivo YAML. Usa DEFAULT_LEDGER_PATH se None.

    Retorna
    -------
    dict com estrutura completa do arquivo YAML.

    Levanta
    -------
    FileNotFoundError se o arquivo não existir.
    yaml.YAMLError se o YAML estiver mal formado.
    """
    p = Path(path) if path else DEFAULT_LEDGER_PATH
    if not p.exists():
        raise FileNotFoundError(f"Ledger não encontrado: {p}")
    with p.open(encoding="utf-8") as f:
        data = yaml.safe_load(f)
    if not isinstance(data, dict):
        raise ValueError(f"Ledger inválido: raiz deve ser um mapping YAML. Arquivo: {p}")
    return data


# ---------------------------------------------------------------------------
# Validação (lint)
# ---------------------------------------------------------------------------

def lint_ledger(data: dict) -> list[str]:
    """
    Valida o conteúdo do ledger e retorna lista de erros encontrados.
    Lista vazia = ledger OK.

    Validações realizadas
    ---------------------
    - Chave 'registros' presente e é um dict.
    - Campos obrigatórios presentes em cada registro.
    - Sem chaves duplicadas no dict (o próprio YAML/PyYAML trata isso como sobrescrita;
      detectamos via contagem depois de normalizar).
    - Valores de 'confianca', 'sentido' e 'tipo_relacao' válidos.
    - Valor de 'origem' começa com prefixo válido.
    - 'nome_extrato' é str ou lista de str não vazia.
    """
    erros: list[str] = []

    # Verifica chave raiz
    registros = data.get("registros")
    if registros is None:
        erros.append("FATAL: chave 'registros' ausente na raiz do YAML.")
        return erros
    if not isinstance(registros, dict):
        erros.append("FATAL: 'registros' deve ser um mapping (chave: valor).")
        return erros
    if len(registros) == 0:
        erros.append("AVISO: 'registros' está vazio.")
        return erros

    # Verifica chaves normalizadas — detecta duplicatas conceituais
    chaves_norm: dict[str, list[str]] = {}
    for chave in registros:
        n = normalizar_nome(str(chave))
        chaves_norm.setdefault(n, []).append(chave)
    for n, chaves in chaves_norm.items():
        if len(chaves) > 1:
            erros.append(
                f"DUPLICATA conceitual: chaves '{chaves}' normalizam para '{n}'."
            )

    # Valida cada registro
    for chave, reg in registros.items():
        prefixo = f"[{chave}]"

        if not isinstance(reg, dict):
            erros.append(f"{prefixo} registro deve ser um mapping, não {type(reg).__name__}.")
            continue

        # Campos obrigatórios
        for campo in CAMPOS_OBRIGATORIOS:
            if campo not in reg:
                erros.append(f"{prefixo} campo obrigatório ausente: '{campo}'.")

        # nome_extrato: str ou lista de str
        ne = reg.get("nome_extrato")
        if ne is not None:
            if isinstance(ne, str):
                if not ne.strip():
                    erros.append(f"{prefixo} 'nome_extrato' não pode ser string vazia.")
            elif isinstance(ne, list):
                if len(ne) == 0:
                    erros.append(f"{prefixo} 'nome_extrato' lista não pode ser vazia.")
                for i, item in enumerate(ne):
                    if not isinstance(item, str) or not item.strip():
                        erros.append(
                            f"{prefixo} 'nome_extrato[{i}]' deve ser string não vazia."
                        )
            else:
                erros.append(
                    f"{prefixo} 'nome_extrato' deve ser string ou lista de strings."
                )

        # confianca
        confianca = reg.get("confianca")
        if confianca is not None and confianca not in VALORES_CONFIANCA:
            erros.append(
                f"{prefixo} 'confianca' inválido: '{confianca}'. "
                f"Valores aceitos: {sorted(VALORES_CONFIANCA)}."
            )

        # sentido
        sentido = reg.get("sentido")
        if sentido is not None and sentido not in VALORES_SENTIDO:
            erros.append(
                f"{prefixo} 'sentido' inválido: '{sentido}'. "
                f"Valores aceitos: {sorted(VALORES_SENTIDO)}."
            )

        # tipo_relacao
        tipo = reg.get("tipo_relacao")
        if tipo is not None and tipo not in VALORES_TIPO_RELACAO:
            erros.append(
                f"{prefixo} 'tipo_relacao' inválido: '{tipo}'. "
                f"Valores aceitos: {sorted(VALORES_TIPO_RELACAO)}."
            )

        # origem
        origem = reg.get("origem", "")
        if origem and not any(origem.startswith(p) for p in VALORES_ORIGEM_PREFIXOS):
            erros.append(
                f"{prefixo} 'origem' inválido: '{origem}'. "
                f"Prefixos aceitos: {VALORES_ORIGEM_PREFIXOS}."
            )

        # data_decisao: formato AAAA-MM-DD
        data_dec = reg.get("data_decisao", "")
        if data_dec and not re.match(r"^\d{4}-\d{2}-\d{2}$", str(data_dec)):
            erros.append(
                f"{prefixo} 'data_decisao' deve estar no formato AAAA-MM-DD: '{data_dec}'."
            )

    return erros


# ---------------------------------------------------------------------------
# Consulta
# ---------------------------------------------------------------------------

def lookup(
    data: dict,
    pagador_norm: str,
    cpf_cnpj: Optional[str] = None,
) -> Optional[dict]:
    """
    Busca um registro no ledger por nome normalizado do pagador.

    Estratégia de match (em ordem):
    1. Chave exata do registro (normalizada) == pagador_norm normalizado.
    2. Qualquer string em 'nome_extrato' normalizada contém ou é contida por pagador_norm.

    Parâmetros
    ----------
    data       : dict retornado por load_ledger()
    pagador_norm : nome do pagador (normalizado ou não — esta função normaliza)
    cpf_cnpj   : opcional, para refinamento futuro (não usado na v1)

    Retorna
    -------
    dict do registro encontrado (com chave '_ledger_key' adicionada) ou None.
    """
    registros = data.get("registros", {})
    busca = normalizar_nome(pagador_norm)
    if not busca:
        return None

    # Passo 1: match por chave normalizada
    for chave, reg in registros.items():
        if normalizar_nome(str(chave)) == busca:
            return {**reg, "_ledger_key": chave}

    # Passo 2: match por nome_extrato (contém ou é contido)
    for chave, reg in registros.items():
        ne = reg.get("nome_extrato", [])
        if isinstance(ne, str):
            ne = [ne]
        for variante in ne:
            vn = normalizar_nome(variante)
            # match parcial bidirecional
            if vn in busca or busca in vn:
                return {**reg, "_ledger_key": chave}

    return None


# ---------------------------------------------------------------------------
# Utilidades de relatório
# ---------------------------------------------------------------------------

def resumo_ledger(data: dict) -> dict:
    """Retorna estatísticas rápidas do ledger."""
    registros = data.get("registros", {})
    total = len(registros)
    por_confianca: dict[str, int] = {}
    por_sentido: dict[str, int] = {}
    por_tipo: dict[str, int] = {}
    pendentes: list[str] = []

    for chave, reg in registros.items():
        if not isinstance(reg, dict):
            continue
        c = reg.get("confianca", "desconhecido")
        por_confianca[c] = por_confianca.get(c, 0) + 1
        s = reg.get("sentido", "desconhecido")
        por_sentido[s] = por_sentido.get(s, 0) + 1
        t = reg.get("tipo_relacao", "desconhecido")
        por_tipo[t] = por_tipo.get(t, 0) + 1
        if c == "baixa":
            pendentes.append(chave)

    return {
        "total": total,
        "por_confianca": por_confianca,
        "por_sentido": por_sentido,
        "por_tipo": por_tipo,
        "pendentes_baixa_confianca": pendentes,
    }


# ---------------------------------------------------------------------------
# Persistência atômica — upsert_resolution
# ---------------------------------------------------------------------------

def upsert_resolution(
    path: Optional[str | Path],
    chave_norm: str,
    registro: dict,
) -> None:
    """
    Persiste atomicamente uma decisão de identidade no ledger YAML.

    Comportamento
    -------------
    - NOVO registro: cria a entrada sob `chave_norm` com os campos fornecidos
      + carimbos automáticos `origem`, `data_decisao`.
    - REGISTRO EXISTENTE: atualiza os campos escalares; preserva a `observacao`
      anterior anexando-a em `historico_observacoes` (nunca sobrescreve cego).
    - Carimba `origem="decisao-fabio-AAAA-MM-DD"` (data de hoje).
    - Roda `lint_ledger` ANTES de gravar. Se inválido, levanta ValueError e
      NÃO grava — o ledger real permanece intacto.
    - Escrita ATÔMICA: write temp no mesmo diretório + os.replace.

    Parâmetros
    ----------
    path       : caminho do arquivo YAML (None → DEFAULT_LEDGER_PATH).
    chave_norm : chave do registro (será normalizada com normalizar_nome).
    registro   : dict com os campos a gravar/atualizar. Campos obrigatórios
                 ausentes serão reportados pelo lint antes de gravar.

    Levanta
    -------
    ValueError  se o ledger resultante falhar no lint.
    FileNotFoundError se o arquivo base não existir.
    yaml.YAMLError se o YAML base estiver corrompido.

    ATENÇÃO: chamar APENAS após confirmação explícita do Fabio.
    Nunca chamar para decisões automáticas não confirmadas.
    Gate: .claude/rules/report-audit.md
    """
    p = Path(path) if path else DEFAULT_LEDGER_PATH

    # Carrega estado atual
    data = load_ledger(p)
    registros = data.setdefault("registros", {})

    # Normaliza a chave
    chave = normalizar_nome(chave_norm)
    if not chave:
        raise ValueError(f"chave_norm inválida (vazia após normalização): {chave_norm!r}")

    # Carimbo automático de origem e data
    hoje = date.today().isoformat()  # AAAA-MM-DD
    registro = dict(registro)  # cópia para não mutar o original
    registro["origem"] = f"decisao-fabio-{hoje}"
    registro["data_decisao"] = hoje

    # --- Localiza chave existente (comparação normalizada) ---
    chave_existente = None
    for k in registros:
        if normalizar_nome(str(k)) == chave:
            chave_existente = k
            break

    if chave_existente is not None:
        # UPDATE: preserva historico_observacoes
        existente = dict(registros[chave_existente])
        obs_anterior = existente.get("observacao", "").strip()
        if obs_anterior:
            historico = existente.get("historico_observacoes", [])
            if isinstance(historico, str):
                historico = [historico]
            historico = list(historico)
            historico.append(f"[{existente.get('data_decisao', '?')}] {obs_anterior}")
            registro["historico_observacoes"] = historico
        # Mescla: campos do registro novo prevalecem sobre o existente
        merged = {**existente, **registro}
        registros[chave_existente] = merged
    else:
        # INSERT
        registros[chave] = registro

    # --- Lint ANTES de gravar ---
    erros = lint_ledger(data)
    if erros:
        raise ValueError(
            f"upsert_resolution abortado — ledger resultante inválido "
            f"({len(erros)} erro(s)):\n" + "\n".join(f"  - {e}" for e in erros)
        )

    # --- Escrita atômica ---
    # Serializa com PyYAML allow_unicode para não escapar acentos
    conteudo = yaml.dump(
        data,
        allow_unicode=True,
        default_flow_style=False,
        sort_keys=False,
        indent=2,
    )
    # Escreve em arquivo temporário no mesmo diretório, depois substitui atomicamente
    dir_ = p.parent
    fd, tmp_path = tempfile.mkstemp(dir=dir_, suffix=".yaml.tmp", prefix=".ledger_")
    try:
        os.write(fd, conteudo.encode("utf-8"))
        os.close(fd)
        os.replace(tmp_path, p)  # atômico em Linux/macOS
    except Exception:
        # Garante remoção do temp em caso de falha
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------
# Entry point — lint standalone
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import sys

    print(f"Carregando ledger: {DEFAULT_LEDGER_PATH}")
    try:
        data = load_ledger()
    except (FileNotFoundError, ValueError, yaml.YAMLError) as e:
        print(f"ERRO ao carregar: {e}")
        sys.exit(1)

    erros = lint_ledger(data)

    if erros:
        print(f"\n=== LINT: {len(erros)} erro(s) encontrado(s) ===")
        for e in erros:
            print(f"  - {e}")
        sys.exit(1)
    else:
        r = resumo_ledger(data)
        print(f"\n=== LINT OK ===")
        print(f"  Total de registros : {r['total']}")
        print(f"  Por confiança      : {r['por_confianca']}")
        print(f"  Por sentido        : {r['por_sentido']}")
        print(f"  Por tipo_relacao   : {r['por_tipo']}")
        if r["pendentes_baixa_confianca"]:
            print(f"\n  ⚠ PENDENTES (confianca=baixa):")
            for p in r["pendentes_baixa_confianca"]:
                obs = data["registros"][p].get("observacao", "")
                primeira_linha = obs.strip().split("\n")[0] if obs else ""
                print(f"    - {p}: {primeira_linha}")
        sys.exit(0)
