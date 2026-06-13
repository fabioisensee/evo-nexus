---
name: fin-li-conciliacao-mensal
description: Concilia o extrato Bradesco (conta 55262) com o AdvBox do escritório Lopes & Isensee e isola movimentações realizadas ainda não lançadas. Use SEMPRE que pedirem "conciliar", "movimentações não computadas", "fechar o mês", "o que falta lançar", "tem parceria?" no contexto financeiro do LI. Encapsula o harness reutilizável e os becos sem saída já mapeados (CLI de datas quebrado, cache stale, match só por valor). Roda gate de auditoria obrigatório.
---

# Conciliação mensal LI — Bradesco × AdvBox (com harness)

Workflow battle-tested (origem: fechamento 04/06/2026, quando 11 de 23 "faltantes" do cache já estavam lançados — o gate evitou 11 lançamentos duplicados). Segue o gate `report-audit.md`.

## Quando usar
- "concilia maio", "movimentações que ainda não foram computadas", "o que falta lançar no AdvBox", "fecha o mês", "tem parceria a pagar?", pulse/fechamento financeiro LI.

## Princípios inegociáveis (as lições)
1. **AdvBox é AO VIVO, paginado.** Cache (`financial.db`) só serve de apoio — status (pago/conciliado) muda fora do sistema. Reconferir sempre na fonte viva antes de afirmar "falta".
2. **Banco é AO VIVO** via MCP Bradesco Open Finance (sem esperar OFX manual).
3. **Match = valor + (nome OU data), nunca valor sozinho.** Valor isolado casa Fabio R$1.000 ↔ André R$1.000.
4. **Nenhum POST sem confirmação do Fabio** (regra global §5). O harness só *aponta* candidatos; lançar é decisão humana.
5. **Pagamento a membro/sócio/parceiro → encontro de contas** (skill `fin-li-encontro-contas-membro`) antes de concluir over/underpay.

---

## ⛔ O que NÃO funciona (becos sem saída — não repetir)

| Abordagem | Por que falha | Fazer em vez disso |
|---|---|---|
| `advbox_query.py transactions list --competence / --date-payment-min/max / --date-due-min/max` | **Filtros não são aplicados** — retorna lista geral (vi 2025-01 ao pedir 05/2026). | Usar `AdvboxAPI.get_transactions(filter_by_due_date=True)` (paginado, `date_due_start/end` reais). |
| `advbox_query.py ... --limit 2600` | **Capa em 1000** e ordenação instável → dataset incompleto. | `AdvboxAPI` pagina o período inteiro corretamente. |
| Conciliar contra `financial.db` (cache) | Sync defasado (em 04/06 tinha 3d): 11/23 "faltantes" já estavam lançados. | Pull AdvBox **ao vivo** no momento da conciliação. |
| Match só por valor | Falsos positivos (R$1.000 Fabio ↔ R$1.000 André). | valor + token de nome **ou** data (harness já faz). |
| `date_payment` preenchido antes do débito | Vira "pago" sem lastro bancário. | Setar `date_payment` só após o item aparecer no extrato ao vivo. |
| Parser OFX com regex de valor `[\d.]+` | Bradesco usa vírgula decimal (`1679,06`); trunca centavos. | Regex `-?[\d.]+,\d{2}` + conversão BR; ou usar o JSON do MCP (já numérico). |
| Assumir extrato pelo nome do arquivo | `EXTRATO_MENSAL_190526` cobria só até **15/05**, não 19/05. | Conferir `DTPOSTED`/`date` real, não o filename. |

---

## Workflow — 8 passos

> Crie um TodoWrite com estes passos. Carimbe a proveniência no fim (gate).

### 1. Delimitar o período e a fonte canônica
- Período do mês a conciliar. Fonte banco = MCP Bradesco; fonte AdvBox = `AdvboxAPI` ao vivo.

### 2. Puxar o extrato Bradesco AO VIVO (MCP)
```
openfinance_list_connections                     # confirmar Bradesco UPDATED (connector 609)
openfinance_list_accounts(item=609, type=BANK)   # conta principal = account_id 5c22e75e-8e37-41d5-b437-bf3415c30553 (55262 CHECKING)
openfinance_list_transactions(account_id=5c22e75e..., from, to, page_size=500)
```
Salvar o array `results` em `bank.json`. (A conta SAVINGS de mesma numeração fica zerada — ignorar.)

### 3. Rodar o harness
```bash
python3 .claude/skills/fin-li-conciliacao-mensal/scripts/reconcile_harness.py \
  --bank-json bank.json --from AAAA-MM-01 --to AAAA-MM-31 --out report.json
```
O harness puxa o AdvBox ao vivo (paginado), filtra ruído (Invest Fácil + tarifas), casa por valor+nome+data e devolve **CONCILIADOS / FALTANDO / ruído**.

### 4. Revisar os FALTANDO — separar 3 tipos
- **(a) Realmente não lançado** → candidato a POST.
- **(b) Banco consolidado vs AdvBox dividido (1:N)** → o harness não casa soma. Ex.: PIX único Agres R$3.828,61 = 4 parcelas no AdvBox; Priscila R$1.891,42 = R$1.135,93 + R$755,49. **Conferir agregado por processo/pessoa** (skill encontro-de-contas). NÃO é gap.
- **(c) Mesmo item, nome diferente** → ex.: "CONTATO DIÁRIO" no banco = "RECORTE SILAS" no AdvBox; tarifa/alvará. Conferir antes de lançar.

### 5. Verificar parcerias das receitas novas
Para cada receita realmente nova com `lawsuit_id`, aplicar `li_partnership_calc_rules`: base = recebido − repasse − 10,2% imposto; × % do parceiro; conferir se a parceria do mês+1 já está lançada. Cliente direto (ex.: Columinho/BTIA/Erlan proc 8245456) **não tem parceria**.

> **SEMPRE ler as `notes` do lawsuit (GET /lawsuits/{id}) antes de lançar receita** — trazem a divisão (repasse % ao cliente, parcerias, valores fixos). Não lançar acordo/alvará como receita simples. **Pagador ≠ cliente:** consultar memória `li_known_clients` (mapa de pagadores recorrentes: Ápice→Mariah cat 1; BTIA/Columinho→Erlan cat 5; Reinaldo→Vera/Pichetti acordo; Poli/Airton acordo 3×). Pagador desconhecido → acionar **@dex-data** para mapear o padrão antes de lançar. Acordos parcelados: não duplicar repasse já antecipado em parcela anterior.

### 6. Classificar os candidatos (categoria + CC)
Usar `li_advbox_catalogs`. Retirada André=54047/CC 48866; Plano Saúde=54218/GERAL; cartão=47335; Simples=50; tributo/DAJE=46/70265; alvará repasse=48561. Natureza desconhecida → perguntar ao Fabio (não chutar).

### 7. Lançar (com aprovação, um a um ou em lote confirmado)
`AdvboxAPI.create_transaction(...)` ou `int-advbox transactions create`. **amount string com vírgula**, `competence MM/AAAA`, `date_due` + `date_payment` (já debitado), `debit_account=108062`, `users_id=145428`. Confirmar com Fabio antes (§5). V4: `lawsuits_id` exige `customers_id`.

### 8. Carimbar proveniência (gate)
```
Dados verificados em DD/MM/AAAA HH:MM | fonte: Bradesco Open Finance ao vivo (0h) + AdvBox AdvboxAPI ao vivo (0h) | período: ... | registros: banco N / advbox M
```

---

## IDs de referência rápida
- Conta Bradesco MCP (CHECKING 55262): `account_id=5c22e75e-8e37-41d5-b437-bf3415c30553` · connector 609
- AdvBox: `debit_account=108062` (CONTA PRINCIPAL) · `users_id=145428` (Fabio) · `cost_centers GERAL=33715` · catálogo completo em memória `li_advbox_catalogs`.

## Saídas
- `bank.json` (extrato MCP), `report.json` (harness), e o relatório em `workspace/finance/li/[C]conciliacao-<mes>-<ano>-<data>.md`.

## Relacionado
- `.claude/rules/report-audit.md` (gate) · `fin-li-encontro-contas-membro` · `fin-li-apuracao-folha-mensal` · memórias `li_bradesco_openfinance_mcp`, `li_bradesco_pipeline`, `li_advbox_catalogs`, `li_partnership_calc_rules`.
