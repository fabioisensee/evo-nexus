---
name: int-advbox
description: "Query and manage AdvBox (software jurídico) data via REST API v1. Use to list/search/create/update customers (clientes), lawsuits (processos), posts (tarefas/prazos), publications (publicações/diário), transactions (financeiro), last_movements, and read office settings (users/banks/categories/cost_centers). Respects rate limits (GET 30/min → 429, POST/PUT 500/dia), requires requests.Session() because of Cloudflare, enforces amount as BR string (\"82,80\"), blocks lawsuits_id without customers_id (V4) and PUT categories_id without entry_type (V7)."
metadata:
  openclaw:
    requires:
      env:
        - ADVBOX_TOKEN
      bins:
        - python3
    primaryEnv: ADVBOX_TOKEN
    files:
      - "scripts/*"
---

# AdvBox (jurídico)

Interact with AdvBox directly via the AdvBox REST API v1 (`https://app.advbox.com.br/api/v1`).

AdvBox is a Brazilian legal-practice-management SaaS — customers (clientes), lawsuits (processos), posts (tarefas/prazos), publications (publicações de diário), and financial transactions live under a single token. This skill wraps the 20 canonical endpoints with the guardrails already proven in production (controller_li escritório Lopes Isensee).

## Setup (one-time)

1. Log in to AdvBox → Configurações → Integrações e API, generate a token.
2. Add to `.env`:
   ```
   ADVBOX_TOKEN=eyJ0eXAi...
   ```
3. No sandbox — production only. The token scopes all calls to the logged-in office.

Auth header sent on every request:

```
Authorization: Bearer ${ADVBOX_TOKEN}
```

## Why `requests.Session()` is mandatory

AdvBox sits behind Cloudflare. A bare `requests.post(...)` call (no session cookies) returns `403 Forbidden`. The CLI uses `requests.Session()` exactly for this reason — do not rewrite to `urllib`.

## Rate limits (official)

| Method | Limit | On breach |
|---|---|---|
| GET | 30 req/min | **429 Too Many Requests** |
| POST | 500 req/day per route | **429** |
| PUT | 500 req/day | **429** |

Client enforces a simple 30 GET/min pacer. On 429, script exits with error and tells you to wait 60 seconds.

## Commands

All commands run the same script:

```bash
python3 .claude/skills/int-advbox/scripts/advbox_query.py <resource> <action> [args]
```

Add `--json` to any command to dump the raw JSON response.

### Customers (5)

```bash
# list
python3 ... customers list --limit 20
python3 ... customers list --name "João"
python3 ... customers list --identification 12345678901
python3 ... customers list --phone "51999999999"
python3 ... customers list --email "joao@ex.com"
python3 ... customers list --city "Porto Alegre" --state "RS"
python3 ... customers list --birthdays   # aniversariantes do mês
python3 ... customers list --created-start 2026-01-01 --created-end 2026-06-30

# get
python3 ... customers get 8736485

# birthdays (endpoint dedicado)
python3 ... customers birthdays --month 6

# create
python3 ... customers create --name "Maria Silva" --identification 12345678901 --email maria@ex.com

# update
python3 ... customers update 8736485 --email new@ex.com
```

### Lawsuits (8)

```bash
# list (17 filters disponíveis)
python3 ... lawsuits list --limit 20
python3 ... lawsuits list --process-number 0001234-56.2024.8.13.0024
python3 ... lawsuits list --customers-id 8736485 --status open
python3 ... lawsuits list --users-id 145428
python3 ... lawsuits list --stages-id 3 --type-lawsuits-id 12
python3 ... lawsuits list --created-start 2026-01-01 --created-end 2026-06-30
python3 ... lawsuits list --search "palavra-chave"

# get / create / update
python3 ... lawsuits get 1234
python3 ... lawsuits create \
  --customers-id 8736485 \
  --users-id 145428 \
  --stages-id 3 \
  --type-lawsuits-id 12 \
  --process-number "0001234-56.2024.8.13.0024" \
  --notes "Ação de cobrança"
python3 ... lawsuits update 1234 --notes "novo" --stages-id 4

# timeline + documents
python3 ... lawsuits timeline 1234
python3 ... lawsuits documents 1234

# histórico de movimentos de um processo
python3 ... lawsuits history 1234
python3 ... lawsuits history 1234 --status active --json

# criar movimentação manual
python3 ... lawsuits movement-create \
  --lawsuits-id 1234 \
  --description "Petição inicial protocolada" \
  --date 2026-06-14
```

**Campos obrigatórios para `lawsuits create`:** `--customers-id`, `--users-id`, `--stages-id`, `--type-lawsuits-id`.
Resolver IDs via `python3 ... settings --section lawsuits`.

### Posts / tarefas & prazos (3)

```bash
# prazos fatais num período
python3 ... posts list --deadline-start 2026-04-01 --deadline-end 2026-04-30

# produtividade — tarefas CONCLUÍDAS num período (relatório mensal)
python3 ... posts list --completed-start 2026-06-01 --completed-end 2026-06-30 --limit 100 --json

# tarefas pendentes de um usuário específico
python3 ... posts list --user-id 145428 --json

# tarefas criadas num período (auditoria)
python3 ... posts list --created-start 2026-06-01 --created-end 2026-06-14

# tarefas de um processo
python3 ... posts list --lawsuits-id 1234 --json

# get individual
python3 ... posts get 567

# criar tarefa
python3 ... posts create \
  --from-user 145428 \
  --tasks-id 5 \
  --start-date 2026-06-14 \
  --date-deadline 2026-06-30 \
  --lawsuits-id 1234 \
  --comments "Protocolar recurso" \
  --guests "145428,145430"
```

**Comportamentos de filtro críticos:**
- `--deadline-start/end` filtra pelo prazo da tarefa (prazo fatal). **Nunca usar `--date-start/--date-end`** — era o bug do handler antigo.
- `--completed-start/end` retorna **apenas tarefas concluídas** no período. Uso: produtividade mensal de membros.
- `--user-id` / `--user-name` retornam **apenas tarefas onde aquele usuário está pendente** (não concluiu). Não retorna tarefas que o usuário já concluiu.
- **Pares de datas sempre juntos** — passar só start ou só end faz o filtro ser ignorado pela API.

**Campos obrigatórios para `posts create`:** `--from-user` (ID do criador), `--tasks-id` (tipo de tarefa), `--start-date`.
`--guests` aceita IDs separados por vírgula; se omitido, assume o próprio `--from-user`.

**Estrutura do response (por item em `data[]`):**
- `id`, `task` (nome da tarefa), `date_deadline`, `date`, `created_at`, `reward`, `notes`, `local`, `lawsuits_id`
- `lawsuit{}`: `id`, `process_number`, `protocol_number`, `customers[]` → cada um com `customer_id`, `name`, `identification`, `customers_origins_id`
- `users[]`: `user_id`, `name`, `completed` (null = pendente, timestamp = concluído), `important`, `urgent`
- Envelope: `offset`, `limit`, `totalCount`, `data[]`

### Publications / diário (1)

```bash
# publicações de um processo (lawsuit_id é obrigatório — path param)
python3 ... publications 1234
python3 ... publications 1234 --start 2026-04-01 --end 2026-04-17
python3 ... publications 1234 --origin DOU --json
```

**Atenção:** `publications` requer o ID do processo como argumento posicional.
Diferente das outras rotas, não há paginação — a API retorna todas as publicações do processo no período.

### Transactions / financeiro (5)

```bash
# list (26 filtros disponíveis)
python3 ... transactions list --limit 20
python3 ... transactions list --entry-type expense --competence 04/2026
python3 ... transactions list --date-due-start 2026-04-01 --date-due-end 2026-04-30
python3 ... transactions list --date-payment-start 2026-06-01 --date-payment-end 2026-06-30
python3 ... transactions list --competence-start 01/2026 --competence-end 06/2026
python3 ... transactions list --customers-id 8736485
python3 ... transactions list --description "honorários" --responsible "Fabio"
python3 ... transactions list --process-number "0001234-56.2024.8.13.0024"

# get (extras: departments_id, created_at — use para verificar amount após POST)
python3 ... transactions get 12345678

# create — amount COMO STRING COM VÍRGULA, V4 enforced
python3 ... transactions create \
  --users-id 145428 --entry-type expense \
  --debit-account 108062 --categories-id 42 --cost-centers-id 33715 \
  --amount "82,80" --date-due 2026-04-30 \
  --customers-id 8736485 --description "Honorários"

# update — V7: alterar categories_id requer entry_type
python3 ... transactions update 12345678 --amount "99,90" --entry-type expense --categories-id 43

# delete
python3 ... transactions delete 12345678
```

### Last Movements (1) — movimentações recentes

```bash
python3 ... last_movements --limit 20 --json
```

Retorna as movimentações mais recentes de todos os processos do escritório.

### Settings (1) — ID resolver

```bash
python3 ... settings
python3 ... settings --section financial.categories
python3 ... settings --section lawsuits.type_lawsuits
python3 ... settings --section lawsuits.stages
```

Returns the office catalog: users, banks, categories (credit vs debit), cost centers, departments, type_lawsuits, stages, origins. **Call once per session** — cache locally before any POST/PUT.

## Guardrails the CLI enforces (copy of the controller_li rules)

| # | Rule | Failure if violated |
|---|---|---|
| V1 | `--amount` must match `^-?\d+,\d{2}$` (BR string with comma). `82.80` → rejected before the request | Prevents the known bug where AdvBox parses `.` as a thousands separator → value is 100× inflated |
| V2 | `--amount` must be > 0 | API returns HTTP 500 on amount=0 |
| V3 | `entry_type` must match category type (`income` ↔ credit category, `expense` ↔ debit category) | API returns 422 |
| V4 | `--lawsuits-id` **requires** `--customers-id` | API returns 422 |
| V5 | `--date-payment` cannot be in the future | API returns 422 |
| V6 | `--competence` must match `^(0[1-9]|1[0-2])/\d{4}$` | API returns 422 |
| V7 | PUT transactions with `--categories-id` **requires** `--entry-type` | API returns 422 ("Select the transaction type: credit or debit") |
| V10 | `requests.Session()` is used internally for every call | Bare POST → Cloudflare 403 |

## Error codes (API surface)

| Code | Meaning | Common cause |
|---|---|---|
| 200 | OK | — |
| 400 | Bad Request | malformed `customer_identification` |
| 401 | Unauthenticated | `ADVBOX_TOKEN` missing/expired |
| 403 | Forbidden (Cloudflare) | Session cookies missing (should not happen with this script) |
| **429** | **Too Many Requests** | **Rate limit: GET 30/min, POST/PUT 500/day** |
| 404 | Not Found | wrong ID — resolve via `settings` |
| 422 | Validation | entry_type mismatch, missing customers_id with lawsuits_id, etc. |
| 500 | Server | amount=0 (validated client-side), or true API failure |

## Canonical docs

- Authoritative source: `https://api.softwareadvbox.com.br/llms-full.txt` (never `/docs`)
- Reference used to build this skill (private): `controller_li/financial/skills/api-advbox-referencia/`
- Guardrails mirrored from: `controller_li/financial/advbox_api.py`

## Output

Tables for `list`, JSON for `get` / mutations. Add `--json` for raw response on any command.

## What this skill is NOT

- Not an ETL layer. For bulk imports of 120+ transactions use a dedicated pipeline (see controller_li `post_engine.py`).
- Not a full SDK — 20 endpoints are covered CLI-style; if agents need richer semantics (pagination across 2000+ items, circuit breaker, cross-process budget), use the `AdvboxAPI` class from controller_li.
- AdvBox **não tem endpoint para concluir/fechar tarefa** — isso é feito manualmente na interface web do AdvBox. A API registra o timestamp de conclusão via `users[].completed`, mas o write é exclusivo da interface.
