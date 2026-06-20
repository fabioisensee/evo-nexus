-- =============================================================================
-- [C]queries-operacionais.sql — Banco-espelho AdvBox (LI / controller_li)
-- =============================================================================
-- 4 queries parametrizadas. Validadas contra PG16 em 15/06/2026 (smoke test passou).
--
-- Parâmetros (psql): use -v ou \set. Ex.:
--   psql -v start="'2026-06-01'" -v end="'2026-07-01'" -f este_arquivo.sql
-- Em driver (psycopg/JDBC): troque :start/:end por %s ou $1/$2.
--
-- Convenção de intervalo: SEMPRE [start, end) — start inclusivo, end exclusivo.
--   Para "JUN/2026": start='2026-06-01', end='2026-07-01'.
--
-- IDs fixos LI: users_id principal = 145428 | cost_centers_id = 33715.
-- =============================================================================


-- -----------------------------------------------------------------------------
-- Q1 — PRODUTIVIDADE MENSAL POR MEMBRO
-- Tarefas concluídas no período, por user_id, com contagem e soma de reward.
--
-- ⚠️ total_reward_gross é PONTUAÇÃO BRUTA, NÃO o valor da folha. A folha aplica
--    desconto por atraso (fator 1−taxa×(dias//2)) e penalidade fatal (−200/−500),
--    conforme scoring.py / skill fin-li-apuracao-folha-mensal. Esta query mede
--    VOLUME, não pagamento.
-- Match SEMPRE por user_id (nunca por nome — a API varia acento/grafia).
-- -----------------------------------------------------------------------------
SELECT
    pu.user_id,
    max(pu.name)                               AS member_name,        -- robusto a variação de nome
    count(*)                                   AS tasks_completed,
    coalesce(sum(p.reward), 0)::numeric(14,2)  AS total_reward_gross   -- BRUTO (ver aviso)
FROM advbox_post_users pu
JOIN advbox_posts p ON p.advbox_id = pu.post_id
WHERE pu.completed >= :start          -- ex.: '2026-06-01'  (inclusivo)
  AND pu.completed <  :end            -- ex.: '2026-07-01'  (exclusivo)
GROUP BY pu.user_id
ORDER BY total_reward_gross DESC;

-- Variante: um único membro (responsável principal LI 145428)
-- ... WHERE pu.user_id = 145428 AND pu.completed >= :start AND pu.completed < :end ...


-- -----------------------------------------------------------------------------
-- Q2 — PRAZOS FATAIS DO MÊS (tarefas pendentes)
-- Posts com date_deadline no período que AINDA têm responsável sem concluir
-- (completed IS NULL). Grão por (post, responsável pendente). Ordena por prazo.
--
-- ⚠️ Gate de report-audit: relatório de prazos PENDENTES enviado a uma pessoa
--    deve ser reconferido AO VIVO (GET /posts status=pending + deadline_start/end).
--    Este espelho serve à camada analítica; para envio, reconfirme na fonte.
-- -----------------------------------------------------------------------------
SELECT
    p.advbox_id                       AS post_id,
    p.task,
    p.date_deadline,
    pu.user_id,
    pu.name                           AS responsavel,
    pu.urgent,
    pu.important,
    l.process_number,
    (p.date_deadline - CURRENT_DATE)  AS dias_para_prazo   -- negativo = vencido
FROM advbox_posts p
JOIN advbox_post_users pu ON pu.post_id = p.advbox_id
LEFT JOIN advbox_lawsuits l ON l.advbox_id = p.lawsuits_id
WHERE pu.completed IS NULL
  AND p.date_deadline >= :start       -- ex.: '2026-06-01'
  AND p.date_deadline <  :end         -- ex.: '2026-07-01'
ORDER BY p.date_deadline ASC, pu.urgent DESC, pu.important DESC;


-- -----------------------------------------------------------------------------
-- Q3 — FLUXO DE CAIXA POR COMPETÊNCIA
-- SUM(amount) por entry_type e competência. SEM dedup: fonte única (só API) —
-- advbox_id já é único, somar TODAS as linhas. (Dedup por hash apagaria parcelas
-- legítimas; ver Q4. O ~40% de inflação e o dedup eram do banco LEGADO
-- finances_advboxtransaction, NÃO deste espelho.)
-- -----------------------------------------------------------------------------
SELECT
    competence,
    competence_date,
    entry_type,
    count(*)                    AS n_transactions,
    sum(amount)::numeric(14,2)  AS total_amount
FROM advbox_transactions
WHERE competence_date >= :start   -- ex.: '2026-06-01' (1º dia da competência)
  AND competence_date <  :end     -- ex.: '2026-07-01'
GROUP BY competence, competence_date, entry_type
ORDER BY competence_date, entry_type;


-- -----------------------------------------------------------------------------
-- Q4 — AGING DE RECEBÍVEIS
-- Transações income com date_payment IS NULL, por faixa de atraso vs date_due.
-- SEM dedup: advbox_id é único. (Dedup por hash apagaria parcelas legítimas —
-- ex.: 11 cobranças mensais iguais colidem no hash porque date_due fica fora da
-- chave; mediria ~R$ 51k a MENOS no aging real. Ver [C]README.md.)
-- Faixas: 0-30 / 31-60 / 61-90 / >90 (+ a vencer / sem venc.).
-- (Encapsulado em vw_aging_recebiveis — ver schema.sql.)
-- -----------------------------------------------------------------------------
SELECT
    CASE
        WHEN date_due IS NULL                          THEN '5 · sem vencimento'
        WHEN CURRENT_DATE < date_due                   THEN '0 · a vencer'
        WHEN CURRENT_DATE - date_due BETWEEN 0  AND 30 THEN '1 · 0-30 dias'
        WHEN CURRENT_DATE - date_due BETWEEN 31 AND 60 THEN '2 · 31-60 dias'
        WHEN CURRENT_DATE - date_due BETWEEN 61 AND 90 THEN '3 · 61-90 dias'
        ELSE                                                '4 · >90 dias'
    END                          AS aging_bucket,
    count(*)                     AS n,
    sum(amount)::numeric(14,2)   AS total
FROM advbox_transactions
WHERE entry_type = 'income'
  AND date_payment IS NULL
GROUP BY aging_bucket
ORDER BY aging_bucket;

-- Detalhe linha-a-linha (quem deve, quanto, há quanto tempo):
--   SELECT * FROM vw_aging_recebiveis ORDER BY days_overdue DESC;


-- -----------------------------------------------------------------------------
-- Q5 — CANDIDATOS A PAR PROJEÇÃO × REALIZAÇÃO (mesmo mês de competência)
-- Detecta lançamentos que podem ser a "realização" de uma "projeção" já existente:
-- mesmo categories_id + cost_centers_id + customers_id + competence, onde um tem
-- date_payment IS NULL e outro tem date_payment NOT NULL.
--
-- RESULTADO: lista para revisão humana ANTES do fechamento — não auto-merge.
-- REGRA: ao realizar, AJUSTAR a projeção existente, NÃO criar novo lançamento.
-- Parâmetro: :month = '2026-06-01' (1º dia do mês de competência).
-- -----------------------------------------------------------------------------
SELECT
    p.advbox_id                          AS projecao_id,
    r.advbox_id                          AS realizacao_id,
    p.date_due                           AS projecao_vencimento,
    r.date_payment                       AS realizacao_pagamento,
    p.amount::numeric(14,2)              AS projecao_valor,
    r.amount::numeric(14,2)              AS realizacao_valor,
    abs(p.amount - r.amount)::numeric(14,2) AS diferenca,
    p.description                        AS projecao_descricao,
    r.description                        AS realizacao_descricao,
    p.competence,
    p.categories_id,
    p.cost_centers_id,
    p.customers_id
FROM advbox_mirror.advbox_transactions p
JOIN advbox_mirror.advbox_transactions r
    ON  p.categories_id   = r.categories_id
    AND p.cost_centers_id = r.cost_centers_id
    AND p.customers_id    = r.customers_id
    AND p.competence      = r.competence
    AND p.advbox_id       < r.advbox_id   -- evita par duplicado A-B e B-A
WHERE p.date_payment IS NULL
  AND r.date_payment IS NOT NULL
  AND p.competence_date = :month          -- ex.: '2026-06-01'
ORDER BY diferenca, p.categories_id, p.customers_id;
-- ⚠ Resultado > 0: revisar cada par manualmente. Se projeção e realização forem
--   o mesmo evento, manter apenas o com date_payment (ou ajustar a projeção)
--   e encerrar o par. Não deletar sem conferir no AdvBox web.
