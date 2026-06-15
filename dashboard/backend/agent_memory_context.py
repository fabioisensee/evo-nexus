"""
agent_memory_context.py — injeção seletiva de memória de agente em heartbeats e rotinas ADW.

Lê arquivos marcados com `runtime: true` em .claude/agent-memory/{agent_slug}/.
Espelha o padrão de goal_context.py — mesma assinatura lógica, mesmo contrato de fallback.

Uso:
    from agent_memory_context import inject_into_prompt, load_runtime_memory

    # Em heartbeat_runner.py (step6):
    prompt, audit = inject_into_prompt("custom-jarvis", base_prompt)

    # Em ADWs (opt-in de 1 linha):
    from agent_memory_context import inject_runtime_memory
    PROMPT = inject_runtime_memory("custom-jarvis", PROMPT)
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

WORKSPACE = Path(__file__).resolve().parent.parent.parent
AGENT_MEMORY_DIR = WORKSPACE / ".claude" / "agent-memory"
MAX_CHARS_DEFAULT = 6000


def _parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Extract YAML frontmatter from markdown. Returns (meta_dict, body).

    Minimal parser — only handles flat key: value pairs.
    Does not depend on PyYAML to avoid adding a new dependency.
    """
    if not text.startswith("---"):
        return {}, text

    end = text.find("\n---", 3)
    if end == -1:
        return {}, text

    fm_block = text[3:end].strip()
    body = text[end + 4:].lstrip("\n")

    meta: dict[str, Any] = {}
    for line in fm_block.splitlines():
        if ":" not in line:
            continue
        key, _, val = line.partition(":")
        key = key.strip()
        val = val.strip()
        # Coerce booleans
        if val.lower() == "true":
            meta[key] = True
        elif val.lower() == "false":
            meta[key] = False
        else:
            meta[key] = val
    return meta, body


def load_runtime_files(agent_slug: str) -> list[tuple[Path, str]]:
    """Return list of (path, body) for files with runtime: true, sorted by mtime desc.

    Does NOT raise — returns empty list if directory is missing or any file fails.
    """
    _validate_agent_slug(agent_slug)
    memory_dir = AGENT_MEMORY_DIR / agent_slug
    if not memory_dir.exists():
        return []

    candidates: list[tuple[float, Path, str]] = []
    for fpath in memory_dir.glob("*.md"):
        try:
            raw = fpath.read_text(encoding="utf-8")
            meta, body = _parse_frontmatter(raw)
            if not meta.get("runtime"):
                continue
            mtime = fpath.stat().st_mtime
            candidates.append((mtime, fpath, body))
        except Exception as exc:
            log.warning("[agent_memory_context] skipping %s: %s", fpath, exc)

    # Most recently modified first
    candidates.sort(key=lambda t: t[0], reverse=True)
    return [(p, body) for _, p, body in candidates]


def inject_into_prompt(
    agent_slug: str,
    prompt: str,
    max_chars: int = MAX_CHARS_DEFAULT,
) -> tuple[str, dict[str, Any]]:
    """Inject runtime memory into a prompt.

    Returns:
        (enriched_prompt, audit_meta)

    audit_meta keys:
        injected (bool)
        files (list[str])  — relative paths of injected files
        chars (int)        — chars injected
        truncated (bool)
        reason (str | None)  — set only when injected=False

    Fallback: any Exception → returns (original_prompt, {injected: False, reason: str(e)}).
    """
    try:
        runtime_files = load_runtime_files(agent_slug)

        if not runtime_files:
            return prompt, {
                "injected": False,
                "reason": f"no runtime: true files in .claude/agent-memory/{agent_slug}/",
            }

        sections: list[str] = []
        total_chars = 0
        used_files: list[str] = []
        truncated = False

        for fpath, body in runtime_files:
            body = body.strip()
            if not body:
                continue
            # Budget check
            remaining = max_chars - total_chars
            if remaining <= 0:
                truncated = True
                log.warning(
                    "[agent_memory_context] WARNING: reached %d char limit before %s — truncating",
                    max_chars, fpath.name,
                )
                break
            if len(body) > remaining:
                body = body[:remaining]
                truncated = True
                log.warning(
                    "[agent_memory_context] WARNING: truncated %s to fit %d char limit",
                    fpath.name, max_chars,
                )
            sections.append(body)
            total_chars += len(body)
            # Store relative path for audit
            try:
                rel = str(fpath.relative_to(WORKSPACE))
            except ValueError:
                rel = fpath.name
            used_files.append(rel)
            if truncated:
                break

        if not sections:
            return prompt, {
                "injected": False,
                "reason": "runtime files found but all were empty after stripping",
            }

        memory_block = "\n\n---\n\n".join(sections)
        enriched = (
            "## Agent Memory (runtime)\n\n"
            + memory_block
            + "\n\n---\n\n"
            + prompt
        )

        audit: dict[str, Any] = {
            "injected": True,
            "files": used_files,
            "chars": total_chars,
            "truncated": truncated,
        }
        log.info(
            "[agent_memory_context] injected %d chars from %d file(s) for agent=%s truncated=%s",
            total_chars, len(used_files), agent_slug, truncated,
        )
        return enriched, audit

    except Exception as exc:
        log.error("[agent_memory_context] ERROR for agent=%s: %s", agent_slug, exc)
        return prompt, {"injected": False, "reason": str(exc)}


def inject_runtime_memory(agent_slug: str, prompt: str, max_chars: int = MAX_CHARS_DEFAULT) -> str:
    """Convenience wrapper for ADW opt-in — returns enriched prompt only (discards audit dict).

    Usage in ADW scripts (1 line):
        from agent_memory_context import inject_runtime_memory
        PROMPT = inject_runtime_memory("custom-jarvis", PROMPT)
    """
    enriched, _ = inject_into_prompt(agent_slug, prompt, max_chars=max_chars)
    return enriched


# ---------------------------------------------------------------------------
# Loop de auto-aprendizado — Item 3.3 do Plano Hermes
# ---------------------------------------------------------------------------
# Governança decidida pelo Fabio (14/06/2026):
#   - Baixo risco (preferências, estilo, atalhos) → persiste autonomamente
#   - Sensível (dinheiro, pessoas, regras de negócio) → retorna needs_confirmation=True
#   - Painel colegiado (becos sem saída) → Fase 4, fora deste escopo
#   - Ledger YAML → NUNCA escrito diretamente aqui; só retorna payload p/ upsert_resolution
# ---------------------------------------------------------------------------

import re as _re
import time as _time

_AGENT_SLUG_RE = _re.compile(r'^[a-z0-9_-]{1,64}$')


def _validate_agent_slug(slug: str) -> None:
    """Raises ValueError if slug could cause path traversal."""
    if not _AGENT_SLUG_RE.fullmatch(slug):
        raise ValueError(f"invalid agent_slug {slug!r} — must match [a-z0-9_-]{{1,64}}")
    # Resolve and assert containment
    resolved = (AGENT_MEMORY_DIR / slug).resolve()
    base = AGENT_MEMORY_DIR.resolve()
    if not str(resolved).startswith(str(base) + os.sep):
        raise ValueError(f"path escape detected for agent_slug {slug!r}")


# Padrões heurísticos — sem LLM, sem dependência nova
_MONETARY_PAT = _re.compile(
    r"(R\$|BRL|%|reais|salário|honorário|honorarios|pagamento|valor|parcela"
    r"|desconto|acréscimo|acrescimo|repasse|comissão|comissao)",
    _re.IGNORECASE,
)
_PERSON_FINANCIAL_PAT = _re.compile(
    r"(Dr\.|Dra\.|advogad|sócio|socio|membro|parceiro)\s+\w+.{0,60}"
    r"(pagar|receber|dever|deve|cobrar|transferir|repasse|pagamento)",
    _re.IGNORECASE | _re.DOTALL,
)
_BUSINESS_RULE_PAT = _re.compile(
    r"\b(sempre|nunca|regra|obrigatório|obrigatorio|proibido|não pode|nao pode"
    r"|deve ser|devem ser|política|politica)\b",
    _re.IGNORECASE,
)
_PREFERENCE_PAT = _re.compile(
    r"\b(prefiro|prefere|gosta|odeio|adora|costume|atalho|formato|estilo"
    r"|padrão|padrao|linguagem|tom|resposta curta|resposta longa"
    r"|não use|nao use|use sempre|sempre use)\b",
    _re.IGNORECASE,
)


def classify_memory_candidate(content: str, context: str = "") -> dict:
    """Classifica se algo vale ser persistido e em que nível de confirmação.

    Heurísticas puras (sem LLM). Ordem de prioridade: skip > confirm > auto.

    Retorna:
        {
            "durable":     bool,
            "sensitivity": "auto" | "confirm" | "skip",
            "reason":      str,
            "target":      "memory" | "ledger",
        }

    Fallback obrigatório: qualquer Exception → {"durable": False, "sensitivity": "skip", ...}
    """
    try:
        combined = (content + " " + context).strip()

        # --- skip: conteúdo vazio ou efêmero ---
        if len(content.strip()) < 50:
            return {
                "durable": False,
                "sensitivity": "skip",
                "reason": "conteúdo muito curto (<50 chars) — provavelmente efêmero",
                "target": "memory",
            }

        # --- confirm: sensível financeiro ---
        if _MONETARY_PAT.search(combined):
            return {
                "durable": True,
                "sensitivity": "confirm",
                "reason": "contém indicador monetário (R$, %, honorário, pagamento...)",
                "target": "ledger",
            }

        # --- confirm: pessoa + ação financeira ---
        if _PERSON_FINANCIAL_PAT.search(combined):
            return {
                "durable": True,
                "sensitivity": "confirm",
                "reason": "contém nome de pessoa + ação financeira",
                "target": "ledger",
            }

        # --- auto: preferência de estilo / workflow ---
        # Verificado ANTES de regras de negócio para que "Prefiro sempre que..."
        # não seja promovido a confirm só por conter "sempre".
        if _PREFERENCE_PAT.search(combined):
            return {
                "durable": True,
                "sensitivity": "auto",
                "reason": "contém preferência de estilo ou workflow (prefiro, atalho, formato...)",
                "target": "memory",
            }

        # --- confirm: regra de negócio explícita (sem marcador de preferência) ---
        if _BUSINESS_RULE_PAT.search(combined):
            return {
                "durable": True,
                "sensitivity": "confirm",
                "reason": "contém marcador de regra de negócio (sempre, nunca, regra, política...)",
                "target": "memory",
            }

        # --- skip: nenhum sinal de durabilidade ---
        return {
            "durable": False,
            "sensitivity": "skip",
            "reason": "nenhum padrão durável detectado — conteúdo parece efêmero",
            "target": "memory",
        }

    except Exception as exc:
        log.error("[agent_memory_context] classify_memory_candidate error: %s", exc)
        return {
            "durable": False,
            "sensitivity": "skip",
            "reason": f"erro interno no classificador: {exc}",
            "target": "memory",
        }


def persist_memory_candidate(
    agent_slug: str,
    content: str,
    sensitivity: str,
    target: str,
    source: str = "conversation",
) -> dict:
    """Persiste um candidato a memória conforme a sensibilidade classificada.

    Comportamento:
    - sensitivity='skip'    → retorna {"persisted": False, "reason": "skip"}
    - sensitivity='confirm' → retorna {"needs_confirmation": True, "payload": {...}}
                              NÃO grava nada; o chamador decide o que fazer com o payload.
    - sensitivity='auto'    → grava em .claude/agent-memory/{agent_slug}/learned_{ts}.md
                              com frontmatter runtime:true + retorna {"persisted": True, "path": ...}

    Nunca grava em ledger YAML diretamente — para ledger, retorna payload para
    o humano confirmar via upsert_resolution.

    Fallback obrigatório: qualquer Exception → {"persisted": False, "error": str(e)}
    """
    try:
        if sensitivity == "skip":
            return {"persisted": False, "reason": "sensitivity=skip — conteúdo efêmero"}

        if sensitivity == "confirm":
            # Monta payload descritivo para que o chamador possa apresentar ao usuário
            payload = {
                "agent_slug": agent_slug,
                "content": content,
                "target": target,
                "source": source,
                "sensitivity": sensitivity,
            }
            log.info(
                "[agent_memory_context] persist_memory_candidate: needs_confirmation "
                "agent=%s target=%s source=%s",
                agent_slug, target, source,
            )
            return {"needs_confirmation": True, "payload": payload}

        if sensitivity == "auto":
            # Grava em .claude/agent-memory/{agent_slug}/learned_{timestamp}.md
            _validate_agent_slug(agent_slug)
            memory_dir = AGENT_MEMORY_DIR / agent_slug
            memory_dir.mkdir(parents=True, exist_ok=True)

            ts = int(_time.time())
            filename = f"learned_{ts}.md"
            fpath = memory_dir / filename

            # Primeiro parágrafo do content como título implícito
            first_line = content.strip().splitlines()[0][:80] if content.strip() else "aprendizado"

            file_content = (
                "---\n"
                f"runtime: true\n"
                f"source: {source}\n"
                f"agent: {agent_slug}\n"
                f"sensitivity: auto\n"
                f"created_at: {_time.strftime('%Y-%m-%dT%H:%M:%S')}\n"
                "---\n\n"
                f"## Aprendizado: {first_line}\n\n"
                f"{content.strip()}\n"
            )

            fpath.write_text(file_content, encoding="utf-8")

            log.info(
                "[agent_memory_context] persist_memory_candidate: persisted auto "
                "agent=%s file=%s",
                agent_slug, filename,
            )
            return {"persisted": True, "path": str(fpath)}

        # sensitivity desconhecida → skip seguro
        return {
            "persisted": False,
            "reason": f"sensitivity desconhecida: {sensitivity!r}",
        }

    except Exception as exc:
        log.error("[agent_memory_context] persist_memory_candidate error: %s", exc)
        return {"persisted": False, "error": str(exc)}
