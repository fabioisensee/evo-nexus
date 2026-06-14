# Report Audit Gate — auditoria obrigatória antes de enviar qualquer relatório

Regra transversal. Vale para **todo agente, rotina (ADW), heartbeat ou skill que emite um relatório destinado a uma pessoa** (membro do escritório, sócio, cliente, time). Inclui tarefas/prazos, financeiro, produtividade, parcerias, community e social.

## Por que existe

Relatórios foram enviados com **tarefas concluídas aparecendo como pendentes**. Causa-raiz: o relatório lia um **cache defasado** (`advbox_master.db`) em vez da fonte canônica, e não filtrava o status real de conclusão. O mesmo risco vale para o financeiro (movements/transações stale). Um número não verificado contra a fonte é um número errado até prova em contrário.

> **Princípio:** nenhum relatório sai sem proveniência carimbada. Se o dado pode estar velho, ou se reconfirma na fonte, ou se sinaliza/bloqueia. Nunca enviar silenciosamente em cima de cache stale.

## O gate — 5 passos obrigatórios antes de enviar

Crie um TodoWrite com estes 5 itens em qualquer rotina/skill de relatório:

1. **Identificar a fonte canônica** de cada número do relatório (API ao vivo? banco? cache?). Cache nunca é fonte canônica para status que muda fora do sistema.
2. **Medir o frescor** (idade do dado) por entidade — ler o timestamp do último sync/coleta. Comparar com o threshold da tabela abaixo.
3. **Reconferir o status sensível na fonte ao vivo** — tudo que pode mudar entre a coleta e o envio (tarefa concluída, fatura paga, lançamento conciliado) é reconferido na fonte, não no cache.
4. **Aplicar o filtro de status correto** na origem (ex.: `status=pending`, `completed IS NULL`, `paid=false`). Filtrar na fonte, não depois.
4b. **Deduplicar na fonte antes de somar.** Ao totalizar `finances_advboxtransaction`, deduplicar por banda de origem — migração antiga (`advbox_id < 100000`) vs API ao vivo (`advbox_id >= 100000`): o MESMO evento gera `hash` diferente nas duas fontes (~40% overlap → R$ 1,45M infla para R$ 908k real). "Fresco" não implica "sem duplicata".
5. **Carimbar a proveniência + decidir o gate**: se o dado está dentro do threshold → carimba e envia. Se está stale → **força refresh** ou **bloqueia e sinaliza ao Fabio**. Nunca envia stale sem aviso explícito.

## Thresholds de frescor por classe de dado

| Classe | Fonte canônica | Tolerância | Se exceder |
|---|---|---|---|
| Tarefas / prazos (diário) | **API AdvBox ao vivo** (`GET /posts`) | 0 (sempre ao vivo) | sempre puxar ao vivo |
| Produtividade (mensal) | API AdvBox `GET /posts completed_start/end` | 12h | forçar refresh |
| Financeiro / parcerias (mensal) | API AdvBox transactions + OFX Bradesco | 12h | forçar refresh ou bloquear |
| Movements (processos) | sync semanal `li_movements_sync` | 7 dias | sinalizar idade no relatório |
| Community / social | coleta da rotina | 24h | sinalizar idade |

## Formato do carimbo (obrigatório no topo do relatório)

```
Dados verificados em DD/MM/AAAA HH:MM | fonte: <endpoint/origem> | idade: <Xh/Xd> | registros: <N>
```

Se houver qualquer dado fora do threshold, adicionar uma linha vermelha:
```
⚠️ ATENÇÃO: <entidade> com dados de DD/MM (idade Xd) — pode estar defasado.
```

## Regras específicas — AdvBox (tarefas/posts)

- A conclusão de tarefa acontece **manualmente na web do AdvBox** e é **por usuário responsável**: campo `users[].completed` = `null` (pendente) ou timestamp (`"2025-12-18 17:27:50"`, concluída).
- **Relatório de prazos/tarefas pendentes → SEMPRE ao vivo**: `GET /posts` com `status=pending` + `deadline_start/deadline_end`. Nunca ler de `advbox_master.db` para decidir pendência.
- **Produtividade (concluídas) → ao vivo**: `GET /posts` com `completed_start/completed_end`. Nunca `date_start/date_end` (filtram prazo, não conclusão).
- Rate limit: 30 GET/min, 500 GET/dia por rota — paginar com `limit=100`.

## Regras específicas — financeiro

- **Dedup cross-source obrigatório**: antes de qualquer SUM em `finances_advboxtransaction`, filtrar/deduplicar por banda de origem (`advbox_id < 100000` migração vs `>= 100000` API). Sem isso, agregados inflam ~40%.
- Antes de qualquer relatório financeiro, reconciliar transações AdvBox da competência com o OFX Bradesco mais recente (dedup por `FITID`).
- Pagamentos a membros: **encontro de contas é obrigatório** (skill `fin-li-encontro-contas-membro`) — nunca concluir overpay/underpay por transação isolada.
- **Folha mensal LI (fixo + produtividade + parcerias): seguir a skill `fin-li-apuracao-folha-mensal`** — cadastro membro vs parceiro externo, fórmula de produtividade (pontos ÷ 10 = R$ 0,10/ponto, resolvido 05/06/2026) + desconto de prazos fatais, dedup, e workflow de 8 etapas. `flux-finance` e `aria-hr` devem invocá-la antes de apurar/lançar/gerar demonstrativos.
- `date_payment` só conta como pago após débito confirmado no extrato.

## Aplicação por agente

| Agente | Onde o gate entra |
|---|---|
| `custom-li-ops` | Apresentação de tarefas/prazos → fonte ao vivo + carimbo |
| `flux-finance` | Todo relatório financeiro / parcerias / pulse / fechamento |
| `aria-hr` | Apuração de produtividade antes de fechar folha |
| `pulse-community` / `pixel-social-media` | Carimbar idade da coleta |

## Relacionado

- `integrations.md` — fontes e endpoints
- `routines.md` — rotinas que emitem relatório
- `heartbeats.md` — agentes proativos que reportam estado
