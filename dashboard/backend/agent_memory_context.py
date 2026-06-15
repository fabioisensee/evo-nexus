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
