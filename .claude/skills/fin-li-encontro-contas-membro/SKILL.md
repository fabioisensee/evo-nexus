---
name: fin-li-encontro-contas-membro
description: Avalia pagamentos a membros do escritório Lopes & Isensee (sócios, advogados associados, parceiros, prestadores, estagiários) SEMPRE pela perspectiva do somatório de lançamentos — agregação por processo para parcerias (% sobre receita do caso) ou por centro de custo para remuneração geral (pro-labore, reembolso, adiantamento). Use SEMPRE que for analisar suposto overpay, underpay, dívida pendente, ou validar pagamento isolado a membro. Substitui análise por transação isolada — vista isolada gera falsos positivos de overpay/underpay.
argument-hint: "<nome do membro> [--periodo YYYY-MM-DD:YYYY-MM-DD]"
---

# Encontro de Contas — Membro do Escritório LI

**Importante**: Esta skill é a abordagem obrigatória para qualquer análise de pagamento a membro do escritório. **Nunca avaliar valor isolado** — sempre o somatório agregado. Análises isoladas geraram falsos positivos no passado (caso 28/05/2026 com Priscila e Thiago Agres — vide [[project-li-financeiro]]).

## Quando usar (trigger)

Acionar SEMPRE que o pedido envolver:

- "Membro X recebeu a mais/a menos?" → overpay/underpay
- "Quanto devo a X?" → dívida pendente
- "Encontro de contas com X" → saldo final
- Validar um PIX/pagamento avulso a membro → contexto necessário
- Lista de despesas vencidas com beneficiário interno → agregar antes de pagar
- Análise de produtividade ou compensação variável

## Quem é "membro do escritório"

| Categoria | Exemplos | Regra de agregação |
|---|---|---|
| **Sócios** | André Isensee, Silas Lopes | por CC (pro-labore, retiradas, abatimentos) |
| **Controlador (sócio)** | Fabio Isensee | por CC + adiantamento separado |
| **Advogados associados** | Anna Luiza, Priscila Bastos, Láisla Sapucaia, Victoria Cortial | por CC (salário fixo) + por processo (parcerias %) |
| **Prestadores/estagiários (membros híbridos)** | Wesley Costa (prestador, CC 48868), Thiago Brentz (estagiário, CC 48867), Géian Silva (estagiário, CC 48869), Cleide Andrade, Luiz, Edmilson, Rafael (via CC GERAL 33715) | por CC (fixo + produtividade) + por processo (parcerias, quando houver) |
| **Parceiros externos (NÃO são membros)** | Thiago Agres, Jailson Miranda | por processo **apenas** — recibo de parceria, **sem folha nem produtividade**. CC exclusivo PARCERIA EXTERNA (52679) |

> ⚠️ **Correção 04/06/2026 (verificado ao vivo com Dex):** Wesley, Brentz e Géian **são membros** (têm CC próprio + fixo + produtividade) — versões antigas desta skill os listavam erroneamente como "parceiros externos". O único Thiago que é parceiro externo é o **Agres** (CC PARCERIA EXTERNA, só %). Nunca gerar demonstrativo de folha para parceiro externo — só recibo de parceria.

## Regra-mestre: 2 modos de agregação

### Modo A — AGREGAÇÃO POR PROCESSO (parcerias %)

Aplicar quando o pagamento for **comissão/parceria sobre receita de processo específico**.

Indicadores no AdvBox:
- `category_id = 34` (HONORÁRIOS DE PARCEIROS)
- `category_id = 33` (HONORÁRIOS DE ADVOGADOS ASSOCIADOS) **quando** vinculado a `lawsuit_id` específico
- Descrição contém "X% PARCERIA"

**Passos**:
1. Identificar TODOS os processos onde o membro tem participação (via `notes` do lawsuit, descrição de tx histórica, ou regra contratual conhecida)
2. Para cada processo, listar TODAS as receitas brutas (income) recebidas pelo escritório desde início da parceria
3. Calcular o devido ao membro por processo: `% acordado × valor bruto receita`
4. Listar TODOS os pagamentos efetivamente feitos ao membro **vinculados àquele processo** (transactions expense com `lawsuit_id` do processo + nome do membro, OU PIX/TED no OFX com beneficiário compatível)
5. Saldo por processo = devido − pago
6. Saldo total do membro = soma dos saldos de cada processo

### Modo B — AGREGAÇÃO POR CENTRO DE CUSTO (remuneração geral)

Aplicar quando o pagamento for **remuneração fixa, reembolso, adiantamento, ou abatimento** que NÃO se vincula a processo específico.

Indicadores no AdvBox:
- `category_id = 33` (HONORÁRIOS DE ADVOGADOS ASSOCIADOS) **sem** `lawsuit_id` específico (descrição "REMUNERAÇÃO FIXA")
- `category_id` de RETIRADA SÓCIO, REMUNERAÇÃO PRESTAÇÃO DE SERVIÇO, REMUNERAÇÃO ESTAGIÁRIO, ABONO PRODUTIVIDADE, REEMBOLSO DE DESPESAS, PRODUTIVIDADE - BÔNUS
- `cost_centers_id` do membro

**Passos**:
1. Listar TODAS as transactions com `cost_centers_id = CC do membro` desde início do período (ou desde a data do adiantamento, se houver)
2. Separar entradas (créditos recebidos pelo membro do escritório) e saídas (pagamentos do escritório ao membro)
3. Considerar abatimentos de adiantamento como conta paralela (não somar como pagamento ordinário)
4. Cruzar com OFX (PIX/TED para o membro) para validar
5. Saldo CC = total declarado − total pago + abatimentos pendentes

### Quando ambos os modos se aplicam (advogados associados)

Casos como Láisla, Anna Luiza, Priscila — recebem salário fixo via CC E têm parcerias por processo. **Aplicar os 2 modos separadamente** e apresentar **2 saldos** + 1 saldo consolidado:

- Saldo CC (remuneração geral)
- Saldo Processos (parcerias)
- Saldo Total = CC + Processos

## Procedimento de execução

### 1. Levantamento

```bash
cd /home/fabioisensee/evonexus

# Descobrir CC do membro
python3 .claude/skills/int-advbox/scripts/advbox_query.py settings --section financial.cost_centers \
  | jq '.[] | select(.cost_center | test("NOME"; "i"))'

# Listar transactions do CC
python3 .claude/skills/int-advbox/scripts/advbox_query.py transactions list \
  --cost-centers-id <ID> --json > /tmp/cc_member.json

# Listar transactions de parceria (descrição contém nome)
python3 .claude/skills/int-advbox/scripts/advbox_query.py transactions list \
  --categories-id 34 --json > /tmp/all_parcerias.json
```

### 2. Levantar OFX Bradesco

OFX disponíveis em `/home/fabioisensee/Projetos/Ativos/controller_li/financial/banc_extract/` e em uploads recentes. Deduplicar por `FITID` antes de somar (extratos sobrepõem).

### 3. Identificar processos do membro

Para cada processo onde aparece o nome do membro nas notes/description, registrar:
- `lawsuit_id`, `process_number`, `customer_id`, `cliente`
- % do membro nesse processo
- Base contratual (notes do lawsuit, ou regra padrão do escritório)

### 4. Calcular devido vs pago

Tabela por processo:
| Processo | Cliente | Receita bruta período | % membro | Devido | Pago (advbox) | Pago (OFX) | Saldo |
|---|---|---|---|---|---|---|---|

### 5. Calcular saldo CC (se aplicável)

Separadamente:
- Pro-labore declarado vs efetivamente pago
- Abatimentos contra adiantamentos
- Reembolsos pendentes
- Bônus produtividade

## Output esperado

Markdown estruturado:

```markdown
# Encontro de Contas — {NOME DO MEMBRO}
Período: {YYYY-MM-DD} a {YYYY-MM-DD}
Gerado em: {hoje}

## Resumo executivo
- Saldo total: {positivo = devemos / negativo = membro deve devolução}
- Saldo CC (remuneração geral): {X}
- Saldo Processos (parcerias): {Y}
- Adiantamentos pendentes: {Z}

## 1. Remuneração geral (CC)
{tabela mensal com declarado vs pago vs abatimentos}

## 2. Parcerias por processo
{tabela: processo | % | receita bruta | devido | pago | saldo}

## 3. Pagamentos efetivos (OFX validado)
{lista de PIX/TED ao membro com data, valor, processo associado (se identificável)}

## 4. Divergências e flags
{lançamentos sem cobertura OFX, PIX sem lançamento AdvBox, % incompatível}

## 5. Próximas ações sugeridas
{pagar X, criar lançamento Y, cobrar Z}
```

Salvar em: `/home/fabioisensee/evonexus/workspace/finance/li/encontros/[C]encontro-contas-{nome-membro}-{YYYY-MM-DD}.md`

## Anti-padrões — o que NÃO fazer

❌ Avaliar um único PIX e concluir "overpay" sem ver o histórico de parcerias do membro
❌ Somar todas as transactions sem separar parceria vs remuneração geral
❌ Esquecer adiantamentos (caso Fabio R$ 27.365 total / saldo R$ 18.865 + abatimento R$ 500/mês)
❌ Ignorar OFX e usar só AdvBox (PIX feitos sem lançamento ficam invisíveis)
❌ Ignorar AdvBox e usar só OFX (lançamentos sem PIX ficam invisíveis)
❌ Considerar lançamentos vencidos como "deve pagar" sem verificar se o pagamento já saiu fora do AdvBox

## Casos de uso registrados

### Caso 1 — Priscila Maia Bastos (28/05/2026)
Análise isolada do PIX R$ 1.891,42 (18/05) concluiu "overpay R$ 2.110,90". Análise agregada por processo (não executada) revelaria: Priscila tem 30% em vários processos — o "excedente" pode ser saldo de parceria de processos anteriores não distribuído ainda. Resolver: agregar por processo + verificar adiantamento paralelo.

### Caso 2 — Thiago Agres (28/05/2026)
Análise isolada das 4 vencidas (R$ 3.828,61) deu impressão de única dívida. Agregação por processo desde 01/2025 confirmou saldo real. Decisão de pagar virou cirúrgica.

### Caso 3 — Fabio Isensee (28/05/2026)
Análise inicial leu pro-labore R$ 1.500 em mai/2026 como "subiu". Conversação com Fabio revelou: continua R$ 1.000 líquido + reembolso Claude separado. Adiantamento R$ 27.365 total com abatimento R$ 500/mês ainda ativo (saldo R$ 18.865). **Modo B (CC) + tratar adiantamento como conta paralela é essencial.**

## Dados-chave do escritório (catálogo)

**Centros de custo principais**:
- `48866` ANDRÉ ISENSEE
- `33715` GERAL
- `48862` ANNA LUIZA
- `48863` LÁISLA SAPUCAIA
- `49567` CLEIDE ANDRADE
- (Fabio Isensee, Priscila Bastos, Wesley, Thiago Brentz, Géian Silva, Victoria Cortial — descobrir IDs via `settings --section financial.cost_centers`)

**Categorias relevantes**:
- `33` HONORÁRIOS DE ADVOGADOS ASSOCIADOS
- `34` HONORÁRIOS DE PARCEIROS
- `48561` REPASSE PARA O CLIENTE
- `4056` ALVARÁS (income — base de cálculo de parcerias)

**Adiantamentos conhecidos** (registrar e tratar como conta paralela):
- Fabio Isensee: R$ 27.365 total (origem 01/2025), saldo R$ 18.865, abatimento R$ 500/mês via pro-labore

## Limitações

- **AdvBox API não tem endpoint pra fechar tarefa** — após análise, fechamento de tasks é manual via web
- **OFX/extrato Bradesco é a fonte canônica do lado bancário** — pra períodos não cobertos pelo OFX em mãos, puxar o extrato AO VIVO via MCP Bradesco (Open Finance) ou pedir extrato atualizado. NUNCA usar advbox_master.db como fonte do lado bancário (cache stale — viola .claude/rules/report-audit.md)
- **PIX sem identificação de processo** — quando descrição PIX = só "Parcerias" sem CNJ, exige inferência via valor + beneficiário + datas próximas a lançamentos
- **Membros com CC ainda não cadastrado no AdvBox** — pode haver pagamento sem CC. Buscar via descrição/nome no extrato
