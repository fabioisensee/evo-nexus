---
name: gog-email-triage
description: Triage and prioritize inbox emails. Summarize unread messages, classify by urgency and category, propose actions (reply, archive, schedule, create task). Use when user wants to review inbox, process unread emails, or needs help prioritizing messages. Outputs structured summary with top priorities and suggested next actions.
compatibility: Requires gog CLI tool with email access
metadata:
  author: gog-skills
  version: "1.2"
  # FAPEX: emails chegam encaminhados de fisouza@fapex.org.br → fabioisensee@gmail.com
  # Filtro Gmail: "to:fisouza@fapex.org.br" captura os encaminhados pelo cabeçalho To: original
  fapex_filter: "to:fisouza@fapex.org.br"
  fapex_mode: read-only  # NUNCA responder, nunca agir — só ler e classificar
allowed-tools: Bash(gog:*) Read
---

# Email Triage & Prioritization

Efficiently review and prioritize your inbox by classifying emails and suggesting actions.

## When to Use

Use this skill when:
- User wants to "review my inbox" or "check my email"
- User asks to "triage emails" or "prioritize messages"
- User mentions "what's urgent" or "what needs my attention"
- User wants help deciding what to do with emails
- At the start of workday for inbox review

**Important**: This skill is READ-ONLY. It analyzes and proposes actions but NEVER sends, archives, or modifies emails.

## Dynamic Context

The following live data is available:

**Unread emails (caixa principal):**
```
!`gog gmail search "is:unread" --max 25 --json 2>/dev/null || echo "GOG_NOT_CONFIGURED"`
```

**Unread emails FAPEX (fisouza@fapex.org.br — read-only, nunca responder):**
```
!`gog gmail search "is:unread to:fisouza@fapex.org.br" --max 10 --json 2>/dev/null || echo "GOG_NOT_CONFIGURED"`
```

## Inputs You Need

Before triaging:
1. **User preferences** (ask if not known):
   - Categories of interest (work vs personal filter)
   - Urgency threshold (show only high/urgent, or include all)
   - Any auto-archive patterns (newsletters, notifications)

2. **Context clues** (extract from conversation):
   - Current projects or priorities
   - Upcoming deadlines
   - People user is waiting to hear from

## Workflow

### Step 1: Fetch Unread Emails

Buscar em paralelo: caixa principal + FAPEX (read-only).

**FAPEX — regra de ouro:** emails de `fisouza@fapex.org.br` são SEMPRE exibidos na seção
"PRECISA RESPONDER" se forem de pessoa real. NUNCA sugerir reply, draft ou qualquer ação de
envio para emails FAPEX — ação sugerida máxima: `create-task` ou `forward` (interno). Indicar
na coluna "Motivo" que é conta FAPEX (read-only).

If dynamic context shows `GOG_NOT_CONFIGURED`:
- Inform user that GOG is not configured
- Point to: `skills/gog/_shared/references/gog-interface.md`
- Offer to help with configuration
- STOP here until configured

If email list is empty:
- Inform user: "No unread emails! Inbox Zero achieved."
- Ask if they want to review recent emails instead
- If yes, fetch: `gog gmail search "is:inbox" --max 25 --json`

### Step 2: Analyze Each Email

For each email, determine:

**Regra conservadora de classificação (obrigatória):**
Na dúvida se um email precisa ou não de resposta, classificar como "PRECISA RESPONDER".
O erro seguro é marcar algo importante como pendente; nunca o contrário.
Só marcar "NÃO PRECISA RESPONDER" quando a evidência for clara (newsletter automatizada,
notificação de sistema sem pedido de ação, ou remetente sem histórico de interação humana).

**Urgency Level:**
- **urgente**: Atenção imediata (< 2 horas)
  - Palavras-chave: "urgente", "ASAP", "imediatamente", "emergência"
  - Remetente: sócios, clientes críticos, alertas de sistema bloqueador
  - Contexto: bloqueia trabalho seu ou de terceiros
- **alto**: Responder hoje
  - Ação necessária até fim do dia
  - Convites de reunião para breve
  - Pedidos de clientes, parceiros ou stakeholders
- **medio**: Pode responder em 2-3 dias
  - FYI com possível desdobramento
  - Pedidos não urgentes
  - Atualizações de time que podem requerer input
- **baixo**: Sem pressão de prazo
  - Newsletters, relatórios automáticos sem pedido de ação
  - Correspondência social sem pendência
  - Informativo puro (sem call-to-action)

**Classificação precisa-responder:**
- **PRECISA RESPONDER**: email de pessoa real com pedido de ação, decisão, confirmação,
  agendamento, dúvida, proposta, ou qualquer situação onde ignorar gera prejuízo. Na
  dúvida → PRECISA RESPONDER (regra conservadora).
- **NAO PRECISA RESPONDER**: newsletters, notificações automáticas de sistema sem pedido
  de ação humana, confirmações de entrega, recibos. Evidência clara é obrigatória.

**Category:**
- **action-required**: Requer decisão ou ação do Fabio
- **fyi**: Informativo, sem ação necessária
- **meeting**: Convite ou agendamento de reunião
- **social**: Correspondência pessoal
- **newsletter**: Newsletters/atualizações automáticas
- **spam**: Provável spam ou indesejado

**Suggested Action:**
- **reply**: Rascunhar resposta (skill gog-email-draft)
- **reply-all**: Responder para todos
- **forward**: Encaminhar para terceiro
- **archive**: Sem ação, remover da caixa
- **create-task**: Converter em tarefa (skill gog-tasks)
- **schedule-meeting**: Agendar reunião (skill gog-calendar)
- **block-sender**: Marcar como spam/bloquear
- **delete**: Lixo, deletar imediatamente

### Step 3: Generate Triage Summary

Produzir o output em PT-BR no seguinte formato.
Obedecer §3 do CLAUDE.md global: máximo 5 itens em bullets; mais → tabela.
A seção "PRECISA RESPONDER" é sempre apresentada primeiro e em destaque.

```markdown
# Triagem de Email — DD/MM/YYYY HH:MM

Total não lidos: [N] | Precisa responder: [N] | Nao precisa: [N]
Urgente: [N] | Alto: [N] | Medio: [N] | Baixo: [N]

---

## PRECISA RESPONDER ([N] emails)

| ID | De | Assunto | Urgencia | Acao sugerida | Motivo |
|----|----|---------|----------|---------------|--------|
| abc123 | fulano@exemplo.com | Aprovacao orcamento | urgente | reply | Bloqueia planejamento Q2 |
| def456 | cliente@acme.com | Demo amanha | alto | reply | Reuniao em < 24h |
| [...] | [...] | [...] | [...] | [...] | [...] |

## Prioridades (top 5)

1. **[Assunto]** — de [Remetente]
   Urgencia: [urgente/alto/medio/baixo] | Acao: [reply/create-task/schedule-meeting]
   Motivo: [1 linha]

2-5. [idem]

---

## NAO PRECISA RESPONDER ([N] emails)

| ID | De | Assunto | Categoria | Acao sugerida |
|----|----|---------|-----------|---------------|
| ghi789 | news@... | Weekly update | newsletter | archive |

---

## Proximas acoes

- Responder [N] emails urgentes/altos (IDs: ...)
- Criar tarefas para [N] pendencias (IDs: ...)
- Arquivar [N] newsletters/notificacoes
```

### Step 4: Save HTML Artifact

Read the template at `.claude/templates/html/custom/email-triage.html`, fill all `{{PLACEHOLDER}}` values with the data from Step 3 (email counts, priority groups, suggested actions), and save the completed HTML to `workspace/daily-logs/[C] YYYY-MM-DD-email-triage.html`.

Create the `workspace/daily-logs/` directory if it does not exist.

### Step 5: Offer Follow-Up

After presenting the triage:
- Ask: "Which email would you like to tackle first?"
- Or: "Would you like me to draft replies for the top priorities?"
- Or: "Should I create tasks for the action items?"

**Do NOT** proceed to take actions without user confirmation.

## Output Format (Strict)

O resumo de triagem DEVE conter (em PT-BR):

1. **Cabecalho**: Total nao lidos + contagem PRECISA RESPONDER vs NAO PRECISA + breakdown de urgencia
2. **Tabela PRECISA RESPONDER**: todos os emails que requerem acao, ordenados por urgencia decrescente
3. **Top 5 prioridades**: lista de bullets com assunto, remetente, urgencia, acao e motivo (1 linha)
4. **Tabela NAO PRECISA RESPONDER**: emails informacionais confirmados (newsletters, notificacoes auto)
5. **Proximas acoes**: checklist agrupado por tipo (maximo 5 bullets ou tabela se mais)

**Regra de ouro**: na duvida qual secao → PRECISA RESPONDER. Erro seguro = falso positivo.

**Colunas da tabela PRECISA RESPONDER** (em ordem):
1. ID (ultimos 6 chars)
2. De — email ou nome do remetente
3. Assunto (truncado em ~40 chars)
4. Urgencia — urgente/alto/medio/baixo
5. Acao sugerida — reply/create-task/schedule-meeting/forward
6. Motivo — 1 linha

**Colunas da tabela NAO PRECISA RESPONDER**:
1. ID | De | Assunto | Categoria | Acao sugerida (archive/delete/block-sender)

## Examples

### Example 1: Morning Inbox Review

**User**: "Review my inbox"

**Assistant**:
```
Let me triage your unread emails.

[Fetches emails...]

# Email Triage Summary

📧 **Total Unread**: 12 messages
⚠️  **Urgent**: 1 | 🔴 **High**: 3 | 🟡 **Medium**: 5 | 🟢 **Low**: 3

## Top 3 Priorities

1. **Budget approval needed** from sarah@company.com
   - Urgency: urgent
   - Reason: Blocks Q2 planning, needs approval by noon today
   - Suggested action: reply

2. **Client demo tomorrow** from client@acme.com
   - Urgency: high
   - Reason: Meeting in < 24h, needs confirmation of attendees
   - Suggested action: reply

3. **Code review request** from dev@company.com
   - Urgency: high
   - Reason: Blocking deployment, requested 2 days ago
   - Suggested action: create-task

## All Messages

| ID | From | Subject | Urgency | Category | Action | Rationale |
|----|------|---------|---------|----------|--------|-----------|
| 7a3f2e | sarah@company.com | Budget approval needed | urgent | action-required | reply | Blocks Q2 planning |
| 9b4c1d | client@acme.com | Client demo tomorrow | high | meeting | reply | Needs confirmation |
| 2e8f6a | dev@company.com | Code review request | high | action-required | create-task | Review needed |
| [...] | [...] | [...] | [...] | [...] | [...] | [...] |

## Suggested Next Actions

- [ ] **Reply to 4 urgent/high emails** (IDs: 7a3f2e, 9b4c1d, 5d7e3c, 8f1a9b)
- [ ] **Create task for code review** (ID: 2e8f6a)
- [ ] **Archive 3 newsletters** (IDs: 4c9e2f, 6a3d8b, 1f7c5e)

---

**Next Steps**: Which email would you like to tackle first? I can draft replies for the top priorities or create tasks for follow-up items.
```

### Example 2: Filtered Triage

**User**: "Show me only urgent and high priority emails"

**Assistant**:
```
Let me filter for urgent and high priority emails only.

[Fetches and filters...]

# Email Triage Summary (Urgent + High Only)

📧 **Total Unread**: 12 messages (showing 4 urgent/high)
⚠️  **Urgent**: 1 | 🔴 **High**: 3

## Top Priorities

1. **Budget approval needed** from sarah@company.com
   - Urgency: urgent
   - Action: reply
   [...]

[Table with only urgent/high priority emails]

The remaining 8 emails are medium/low priority. Want to see those too?
```

## Failure Modes / Troubleshooting

### GOG Not Configured

**Symptom**: Dynamic context shows `GOG_NOT_CONFIGURED`

**Resolution**:
1. Inform user: "GOG CLI is not configured. Let me help you set it up."
2. Point to: `skills/gog/_shared/references/gog-interface.md`
3. Suggest: "Run `gog auth login` to authenticate"
4. Do not proceed with triage until configured

### No Unread Emails

**Symptom**: Email list is empty `[]`

**Resolution**:
1. Celebrate: "Inbox Zero! No unread emails."
2. Ask: "Want to review recent emails instead?"
3. If yes, fetch last 25 emails without unread filter

### Invalid JSON from GOG

**Symptom**: `jq parse error` or non-JSON output

**Resolution**:
1. Try without `--json` flag
2. Parse human-readable output (less reliable)
3. Or inform user: "GOG output format unexpected. Please check GOG version."

### Too Many Emails (> 25)

**Symptom**: User has 100+ unread emails

**Resolution**:
1. Inform: "You have [N] unread emails. Showing top 25."
2. Suggest: "Want to filter by sender, date, or keyword?"
3. Or: "Let's focus on urgent/high priority only"
4. Consider batching: "Let's triage in batches of 25"

### Classification Uncertainty

**Symptom**: Can't determine urgency or category from email metadata

**Resolution**:
1. Fetch full email with `gog email get --id <id>`
2. Read first ~200 chars of body for context
3. Se ainda incerto: aplicar regra conservadora — classificar como PRECISA RESPONDER,
   urgencia "medio", categoria "action-required"
4. Registrar no motivo: "Incerto — classificado como pendente por seguranca"
5. Nunca classificar como "NAO PRECISA RESPONDER" sem evidencia clara de que e
   automatizado ou sem pedido de acao humana.

## Safety Rules

1. **Never send, archive, or delete emails** - This skill is READ-ONLY
2. **Never modify email labels or folders** - Only analyze and propose
3. **Always propose, never execute** - Present options, user decides
4. **Privacy-aware output** - Truncate email subjects in output if they appear sensitive
5. **No automation without consent** - Even for "obvious" spam, ask before suggesting block/delete

## Safe Test

To safely test this skill using only `user@example.com`:

**Read-only test (always safe):**
```bash
gog gmail search "is:unread (to:user@example.com OR from:user@example.com)" --max 10 --json
```

**In Claude Code**:
1. Load the gog-email-triage skill
2. Say: "Triage my inbox"
3. Skill will fetch unread emails
4. Verify output includes:
   - Email count and urgency breakdown
   - Top 3 priorities with rationale
   - Complete table with all emails
   - Suggested next actions checklist
5. Confirm NO emails are sent, archived, or modified

See `skills/gog/_shared/references/testing.md` for complete test plan.

## Notes

- This skill integrates with:
  - `gog-email-draft`: For drafting replies to prioritized emails
  - `gog-tasks`: For converting emails to tasks
  - `gog-calendar`: For scheduling meetings mentioned in emails
  - `gog-followups`: For tracking emails awaiting responses

- Consider user's timezone when assessing urgency (EOD means their EOD)

- If email subject/sender contains obvious credentials or secrets, redact in output

- For recurring newsletters, suggest creating a filter/rule rather than manual archiving
