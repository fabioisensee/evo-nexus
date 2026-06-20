---
name: int-advbox-mirror
description: "Sincroniza os dados do AdvBox (clientes, processos, tarefas/prazos, financeiro) para o banco-espelho PostgreSQL `advbox_mirror` (controller_li) e roda análises sobre ele sem martelar a API. Use para: popular/atualizar o espelho (ETL extract→transform→UPSERT idempotente), (re)deployar o schema, ou rodar as queries operacionais (produtividade mensal, prazos fatais, fluxo de caixa por competência, aging de recebíveis). Mirror AdvBox → PG: ETL + schema + queries de BI."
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

# AdvBox Mirror (espelho PostgreSQL)

Mantém um banco-espelho **limpo** do AdvBox no schema `advbox_mirror` (banco `controller_li`, PG16) e fornece as queries de BI prontas. Complementa a skill `int-advbox` (que fala direto com a API REST): aqui o objetivo é **replicar** os dados para análise local rápida, sem estourar o rate limit da API a cada consulta.

> Owner: Dex (agente de dados/BI). Design/decisões: `workspace/development/features/advbox-pg-schema/` (`[C]README.md`, `etl/[C]ETL.md`). **Cópia canônica e runnable dos scripts vive AQUI** (`scripts/`).

## Pré-requisitos

- `ADVBOX_TOKEN` no `.env` do evonexus (mesmo token da skill `int-advbox`).
- Banco `controller_li` acessível (container `controller_li-db-1`, PG16). DSN default embutido; override via env `ADVBOX_MIRROR_DSN`.
- **Interpretador com `psycopg` + `requests`** — use o venv do controller_li (o python do evonexus NÃO tem psycopg):
  ```bash
  PY=/home/fabioisensee/Projetos/Ativos/controller_li/.venv/bin/python
  ```

## O schema (`advbox_mirror`)

5 tabelas + 2 views. Já **deployado** (15/06/2026). NÃO fica em `public` — lá existe um cluster `advbox_*` gerenciado pelo worker `apscheduler` (SQLAlchemy `create_all`) que recriaria tabelas dropadas; por isso o espelho é isolado em `advbox_mirror`.

| Objeto | O que é |
|---|---|
| `advbox_customers` | clientes |
| `advbox_lawsuits` | processos (FK → customers) |
| `advbox_posts` + `advbox_post_users` | tarefas e responsáveis (N:N; conclusão **por usuário**) |
| `advbox_transactions` | financeiro (`amount` NUMERIC, `competence_date` gerada, `hash` p/ dedup) |
| `vw_produtividade_mensal` | produtividade por membro/mês (encapsula a query #1) |
| `vw_aging_recebiveis` | recebíveis em aberto por faixa de atraso (encapsula a query #4) |

(Re)deploy idempotente e reversão:
```bash
{ echo "BEGIN; CREATE SCHEMA IF NOT EXISTS advbox_mirror; SET LOCAL search_path = advbox_mirror;"; \
  cat scripts/schema.sql; echo "COMMIT;"; } \
| docker exec -i controller_li-db-1 psql -U controller -d controller_li -v ON_ERROR_STOP=1 -f -
# reverter tudo:  DROP SCHEMA advbox_mirror CASCADE;
```

## O ETL (`scripts/advbox_etl.py`)

Pipeline: **Extract** (API paginada, Session+User-Agent, pacer 30/min) → **Transform** (puro) → **Load** (UPSERT idempotente) → **Validação** (gate de qualidade).

```bash
PY=/home/fabioisensee/Projetos/Ativos/controller_li/.venv/bin/python

$PY scripts/advbox_etl.py --selftest                 # 17 testes de transform offline (sem API/DB)
$PY scripts/advbox_etl.py --dry-run --entity customers --limit-pages 1   # preview, não grava
$PY scripts/advbox_etl.py --entity all               # CARGA COMPLETA, re-rodável (não duplica)
$PY scripts/advbox_etl.py --entity transactions \    # incremental por competência
     --tx-competence-start 06/2026 --tx-competence-end 06/2026
$PY scripts/advbox_etl.py --entity customers,lawsuits,posts \
     --created-start 2026-01-01 --created-end 2026-06-30
```

O que cada estágio garante (detalhe em `etl/[C]ETL.md` da feature):
- **Extract** para a paginação quando a página vem com <100 itens (não confia no `totalCount` super-reportado).
- **Transform**: `amount` BR→NUMERIC removendo milhar antes da vírgula; `hash` = chave de negócio estável; posts explodidos em post + post_users (`reward` do post, `urgent`/`important` por usuário); `completed` `TIMESTAMPTZ -03` (null=pendente); transação sem `entry_type`/`amount<=0` é **descartada e contada** (não fabrica dado).
- **Load**: `ON CONFLICT DO UPDATE` por chave; ordem de FK customers→lawsuits→posts→transactions; FK órfã é **anulada e contada** (não quebra).
- **Validação**: contagens, nulos críticos, hashes duplicados — impresso ao fim.

## Queries de BI (`scripts/queries.sql`)

Parametrizadas (`:start`/`:end`, intervalo `[start,end)`). Rodam após `SET search_path = advbox_mirror;`:
1. **Produtividade mensal por membro** — concluídas no período, por `user_id`, contagem + soma de `reward`.
2. **Prazos fatais do mês** — pendentes (`completed IS NULL`) com `date_deadline` no período.
3. **Fluxo de caixa por competência** — SUM por `entry_type`/competência, com dedup.
4. **Aging de recebíveis** — income em aberto por faixa de atraso vs `date_due`.

IDs fixos LI: `users_id` principal `145428`, `cost_centers_id` `33715`.

## Caveats (ler antes de reportar número)

- **Produtividade `reward` é BRUTA, não folha.** `total_reward_gross` mede volume; o valor a pagar aplica desconto por atraso + penalidade fatal — usar a skill `fin-li-apuracao-folha-mensal`. Nunca pagar a partir daqui.
- **NÃO deduplicar — `advbox_id` é único.** Espelho de fonte única (só API): somar TODAS as linhas. O `hash`/`source_band` são **vestigiais** e o `hash` **COLIDE em parcelas legítimas** (ex.: 11 cobranças mensais iguais com `date_due` diferente) — dedup por hash apagaria recebíveis reais (medido: R$ 51k a MENOS no aging em 15/06). As Q3/Q4 e `vw_aging_recebiveis` foram corrigidas p/ NÃO deduplicar. Os ~40% de inflação pertencem ao banco LEGADO `finances_advboxtransaction` (migração+API na mesma tabela), NÃO a este espelho.
- **`cost_centers_id` é origem contábil, não destinatário** (em transferências o beneficiário vem na description).
- **Prazos pendentes enviados a pessoa → reconfirme AO VIVO** na API (gate report-audit). O espelho é camada analítica.
- **Frescor:** cada linha tem `synced_at`. Rode `--entity all` diário (dentro de 500 GET/dia/rota) ou incremental por janela. Pode virar rotina (`create-routine`) ou heartbeat.
