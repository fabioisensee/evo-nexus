-- =============================================================================
-- [C]schema.sql — Banco-espelho AdvBox (PostgreSQL 16)
-- Escritório Lopes & Isensee (LI) — controller_li
-- =============================================================================
-- Autor: Dex (agente de dados/BI)  |  Validado contra PG16 em 15/06/2026
-- Fonte do schema: API AdvBox v1 (https://app.advbox.com.br/api/v1)
--   GET /customers, /lawsuits, /posts, /transactions
-- Referência de campos: .claude/skills/int-advbox/SKILL.md
--
-- 4 entidades principais:
--   advbox_customers     — clientes
--   advbox_lawsuits      — processos
--   advbox_posts (+ advbox_post_users)  — tarefas e responsáveis (N:N)
--   advbox_transactions  — financeiro
--
-- IDs fixos LI usados nos exemplos das queries:
--   users_id (responsável principal) = 145428
--   cost_centers_id (LI)             = 33715
--
-- CONVENÇÕES OBRIGATÓRIAS (ver [C]README.md §Ingestão):
--   * amount: NUMERIC(12,2). Na ingestão: amount_text BR -> NUMERIC.
--             Cuidado com separador de milhar (ver README — replace simples quebra "1.234,56").
--   * competence: VARCHAR(7) "MM/AAAA" + coluna gerada competence_date DATE.
--   * users[].completed: TIMESTAMPTZ NULL=pendente / preenchido=concluído (POR USUÁRIO).
--   * advbox_id: BIGINT, chave natural. Banda de dedup: <100000 migração / >=100000 API ao vivo.
--   * hash: chave de negócio ESTÁVEL cross-source (definida na ingestão) p/ dedup correto.
--   * synced_at: rastreia frescor de cada linha.
--
-- Ordem de carga (FKs DEFERRABLE): customers -> lawsuits -> posts/post_users/transactions.
-- =============================================================================

-- -----------------------------------------------------------------------------
-- 1) advbox_customers — clientes
-- -----------------------------------------------------------------------------
CREATE TABLE advbox_customers (
    advbox_id       BIGINT       PRIMARY KEY,                 -- id nativo AdvBox
    name            TEXT         NOT NULL,
    identification  TEXT,                                     -- CPF/CNPJ (pode repetir; não é único)
    email           TEXT,
    phone           TEXT,
    cellphone       TEXT,                                     -- Fase 3.2: celular primário (priorizado sobre phone no ingest CRM para matching E.164)
    city            TEXT,
    state           CHAR(2),                                  -- UF
    birthdate       DATE,
    created_at      TIMESTAMPTZ,                              -- criação na origem
    synced_at       TIMESTAMPTZ  NOT NULL DEFAULT now()       -- frescor do espelho
);

COMMENT ON TABLE  advbox_customers              IS 'Espelho de GET /customers (AdvBox v1).';
COMMENT ON COLUMN advbox_customers.advbox_id    IS 'id nativo AdvBox (chave natural).';
COMMENT ON COLUMN advbox_customers.identification IS 'CPF/CNPJ. NÃO usar como chave: pode haver duplicidade/NULL.';
COMMENT ON COLUMN advbox_customers.synced_at    IS 'Timestamp do último sync desta linha — usado p/ gate de frescor.';

CREATE INDEX ix_customers_identification ON advbox_customers (identification);
CREATE INDEX ix_customers_name           ON advbox_customers (lower(name));

-- -----------------------------------------------------------------------------
-- 2) advbox_lawsuits — processos
-- -----------------------------------------------------------------------------
CREATE TABLE advbox_lawsuits (
    advbox_id         BIGINT      PRIMARY KEY,                -- id nativo AdvBox
    process_number    TEXT,                                   -- número CNJ
    protocol_number   TEXT,
    customers_id      BIGINT,                                 -- parte principal -> advbox_customers
    users_id          BIGINT,                                 -- responsável (ex.: 145428)
    status            TEXT,                                   -- open/closed/...
    stages_id         BIGINT,                                 -- fase processual
    type_lawsuits_id  BIGINT,
    competence        VARCHAR(7),                             -- "MM/AAAA"
    competence_date   DATE GENERATED ALWAYS AS (
                          CASE WHEN competence ~ '^[0-9]{2}/[0-9]{4}$'
                               THEN make_date(split_part(competence,'/',2)::int,
                                              split_part(competence,'/',1)::int, 1)
                          END
                      ) STORED,                               -- 1º dia do mês da competência
    notes             TEXT,
    created_at        TIMESTAMPTZ,
    synced_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    -- Fase 3.2: campos humanizados para o ingest CRM (GAP 2 do ADR)
    lawsuit_group     TEXT,                                   -- grupo de atuação (campo "group" da API — "CÍVEL", "ADMINISTRATIVO", etc.)
    lawsuit_type      TEXT,                                   -- tipo humanizado longo (campo "type" da API)
    stage             TEXT,                                   -- fase processual humanizada (campo "stage" da API)
    responsible       TEXT,                                   -- nome do responsável (campo "responsible" — diferente de users_id que é ID)
    status_closure    TIMESTAMPTZ,                            -- timestamp de encerramento (NULL=ativo). NÃO é booleano: é a data/hora do encerramento.
    CONSTRAINT fk_lawsuits_customer
        FOREIGN KEY (customers_id) REFERENCES advbox_customers (advbox_id)
        ON DELETE SET NULL DEFERRABLE INITIALLY DEFERRED
);

COMMENT ON TABLE  advbox_lawsuits                 IS 'Espelho de GET /lawsuits (AdvBox v1).';
COMMENT ON COLUMN advbox_lawsuits.competence_date IS 'Coluna gerada: make_date a partir de competence MM/AAAA (1º dia do mês). NULL se formato inválido.';
COMMENT ON COLUMN advbox_lawsuits.customers_id    IS 'FK -> advbox_customers.advbox_id (parte principal).';

CREATE INDEX ix_lawsuits_customer       ON advbox_lawsuits (customers_id);
CREATE INDEX ix_lawsuits_user           ON advbox_lawsuits (users_id);
CREATE INDEX ix_lawsuits_status         ON advbox_lawsuits (status);
CREATE INDEX ix_lawsuits_process_number ON advbox_lawsuits (process_number);

-- -----------------------------------------------------------------------------
-- 2b) advbox_lawsuit_customers — vínculo N:N processo↔cliente (litisconsórcio)
-- Tabela de junção: 1 processo pode ter N clientes e 1 cliente pode estar em N processos.
-- is_primary = 1º item do array customers[] da API /lawsuits = CONVENÇÃO de parte principal,
-- NÃO é verdade jurídica garantida (a ordem do array não é certificada pela API AdvBox).
-- A junção é a fonte canônica do vínculo; customers_id escalar em advbox_lawsuits é best-effort.
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS advbox_lawsuit_customers (
    lawsuit_advbox_id   BIGINT      NOT NULL,
    customer_advbox_id  BIGINT      NOT NULL,
    is_primary          BOOLEAN     NOT NULL DEFAULT false,  -- 1º do array customers[] = parte principal
    synced_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (lawsuit_advbox_id, customer_advbox_id),
    CONSTRAINT fk_lc_lawsuit
        FOREIGN KEY (lawsuit_advbox_id)  REFERENCES advbox_lawsuits  (advbox_id)
        ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED,
    CONSTRAINT fk_lc_customer
        FOREIGN KEY (customer_advbox_id) REFERENCES advbox_customers (advbox_id)
        ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED
);

COMMENT ON TABLE advbox_lawsuit_customers IS
'Vínculo N:N processo↔cliente (litisconsórcio). Fonte canônica do relacionamento cliente-processo. '
'is_primary = convenção (1º do array customers[] da API /lawsuits) — NÃO é verdade jurídica: '
'a ordem do array não é garantida pela API AdvBox. '
'O campo escalar advbox_lawsuits.customers_id é best-effort (customers[0] se espelhado) e pode '
'ficar NULL se a parte principal não estiver espelhada em advbox_customers.';

CREATE INDEX ix_lc_customer ON advbox_lawsuit_customers (customer_advbox_id);
CREATE INDEX ix_lc_lawsuit  ON advbox_lawsuit_customers (lawsuit_advbox_id);

-- -----------------------------------------------------------------------------
-- 3) advbox_posts — tarefas/prazos
-- -----------------------------------------------------------------------------
CREATE TABLE advbox_posts (
    advbox_id      BIGINT       PRIMARY KEY,                  -- id nativo AdvBox
    task           TEXT,                                      -- título/tipo da tarefa
    date_deadline  DATE,                                      -- prazo fatal (raro: ~3% dos posts)
    date_start     DATE,                                      -- campo "date" da API (agendada)
    created_at     TIMESTAMPTZ,
    reward         NUMERIC(10,2),                             -- pontuação da tarefa (do POST, não do usuário)
    notes          TEXT,
    local          TEXT,
    lawsuits_id    BIGINT,                                    -- FK processo
    synced_at      TIMESTAMPTZ  NOT NULL DEFAULT now(),
    CONSTRAINT fk_posts_lawsuit
        FOREIGN KEY (lawsuits_id) REFERENCES advbox_lawsuits (advbox_id)
        ON DELETE SET NULL DEFERRABLE INITIALLY DEFERRED
);

COMMENT ON TABLE  advbox_posts               IS 'Espelho de GET /posts (AdvBox v1) — nível do post. Responsáveis em advbox_post_users.';
COMMENT ON COLUMN advbox_posts.reward        IS 'Pontuação da tarefa. É do POST (não por usuário). Reward BRUTO != pagamento (ver README §Produtividade).';
COMMENT ON COLUMN advbox_posts.date_deadline IS 'Prazo fatal. Presente em ~3% dos posts; date_start cobre o resto.';

CREATE INDEX ix_posts_deadline ON advbox_posts (date_deadline);
CREATE INDEX ix_posts_lawsuit  ON advbox_posts (lawsuits_id);
CREATE INDEX ix_posts_date     ON advbox_posts (date_start);

-- -----------------------------------------------------------------------------
-- 3b) advbox_post_users — responsáveis (N:N). Conclusão é POR USUÁRIO.
-- -----------------------------------------------------------------------------
CREATE TABLE advbox_post_users (
    post_id    BIGINT      NOT NULL,                          -- -> advbox_posts.advbox_id
    user_id    BIGINT      NOT NULL,                          -- id do membro (match SEMPRE por id, nunca nome)
    name       TEXT,                                          -- nome no snapshot (pode variar entre syncs)
    completed  TIMESTAMPTZ,                                   -- NULL = pendente; preenchido = concluído
    important  BOOLEAN,                                       -- POR USUÁRIO
    urgent     BOOLEAN,                                       -- POR USUÁRIO
    synced_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (post_id, user_id),
    CONSTRAINT fk_postusers_post
        FOREIGN KEY (post_id) REFERENCES advbox_posts (advbox_id)
        ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED
);

COMMENT ON TABLE  advbox_post_users           IS 'Relação N:N post<->responsável. users[] do GET /posts. Conclusão por usuário.';
COMMENT ON COLUMN advbox_post_users.completed IS 'NULL=pendente / TIMESTAMPTZ=concluído. Granularidade por usuário (um post pode estar concluído p/ um e pendente p/ outro).';
COMMENT ON COLUMN advbox_post_users.user_id   IS 'Match SEMPRE por user_id (a API devolve user_id em users[]). Nome varia (acento/grafia) e causa órfão.';

-- Produtividade: tarefas concluídas por usuário num período
CREATE INDEX ix_postusers_completed ON advbox_post_users (user_id, completed)
    WHERE completed IS NOT NULL;
-- Prazos pendentes: quem ainda não concluiu
CREATE INDEX ix_postusers_pending   ON advbox_post_users (post_id)
    WHERE completed IS NULL;

-- -----------------------------------------------------------------------------
-- 4) advbox_transactions — financeiro
-- -----------------------------------------------------------------------------
CREATE TABLE advbox_transactions (
    advbox_id        BIGINT      PRIMARY KEY,                 -- id nativo AdvBox (único por LINHA, não por evento)
    hash             TEXT        NOT NULL,                    -- chave de negócio ESTÁVEL cross-source (ver README)
    entry_type       TEXT        NOT NULL
                                 CHECK (entry_type IN ('income','expense')),
    amount_text      TEXT,                                    -- string BR original da API ("82,80" / "1.234,56")
    amount           NUMERIC(12,2) NOT NULL                   -- convertido na ingestão
                                 CHECK (amount > 0),          -- AdvBox exige amount > 0
    date_due         DATE,                                    -- vencimento
    date_payment     DATE,                                    -- NULL = não pago (só conta como pago após débito no extrato)
    description      TEXT,
    categories_id    BIGINT,                                  -- natureza do lançamento
    cost_centers_id  BIGINT,                                  -- ORIGEM contábil (NÃO é o destinatário — ver README)
    customers_id     BIGINT,                                  -- FK cliente
    lawsuits_id      BIGINT,                                  -- FK processo (opcional)
    competence       VARCHAR(7),                              -- "MM/AAAA"
    competence_date  DATE GENERATED ALWAYS AS (
                         CASE WHEN competence ~ '^[0-9]{2}/[0-9]{4}$'
                              THEN make_date(split_part(competence,'/',2)::int,
                                             split_part(competence,'/',1)::int, 1)
                         END
                     ) STORED,
    departments_id   BIGINT,
    created_at       TIMESTAMPTZ,
    synced_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    -- Banda de origem para dedup (imutável -> ok em coluna gerada)
    source_band      TEXT GENERATED ALWAYS AS (
                         CASE WHEN advbox_id < 100000 THEN 'migration' ELSE 'live' END
                     ) STORED,
    CONSTRAINT fk_tx_customer
        FOREIGN KEY (customers_id) REFERENCES advbox_customers (advbox_id)
        ON DELETE SET NULL DEFERRABLE INITIALLY DEFERRED,
    CONSTRAINT fk_tx_lawsuit
        FOREIGN KEY (lawsuits_id) REFERENCES advbox_lawsuits (advbox_id)
        ON DELETE SET NULL DEFERRABLE INITIALLY DEFERRED
);

COMMENT ON TABLE  advbox_transactions                 IS 'Espelho de GET /transactions (AdvBox v1). FONTE ÚNICA: advbox_id é a chave única — NÃO deduplicar (somar TODAS as linhas). hash/source_band são vestigiais (contexto do banco legado finances_advboxtransaction), NÃO usar p/ dedup aqui.';
COMMENT ON COLUMN advbox_transactions.hash            IS 'VESTIGIAL — NÃO é chave de dedup neste espelho. A chave (date_payment|amount|description|categories_id|cost_centers_id) NÃO inclui date_due e COLIDE em parcelas legítimas (ex.: 11 cobranças mensais iguais). Dedup por hash apagaria recebíveis reais. Mantido só p/ eventual cenário cross-source futuro.';
COMMENT ON COLUMN advbox_transactions.amount          IS 'NUMERIC(12,2). Convertido de amount_text BR na ingestão (ver README — separador de milhar).';
COMMENT ON COLUMN advbox_transactions.source_band     IS 'VESTIGIAL — heurística do banco legado (<100000=migração). Numa carga só-API tudo é live; pode classificar id real pequeno como migração por engano. Não filtrar por isto.';
COMMENT ON COLUMN advbox_transactions.cost_centers_id IS 'ORIGEM contábil, NÃO o destinatário. Em transferências o beneficiário vem na description.';
COMMENT ON COLUMN advbox_transactions.competence_date IS 'Coluna gerada: 1º dia do mês de competence (MM/AAAA). NULL se inválida. AVISO: GET /transactions/{id} NÃO devolve competence — não validar competence pelo read-back da API.';
COMMENT ON COLUMN advbox_transactions.date_payment    IS 'NULL = não pago. Só preencher após débito confirmado no extrato.';

-- Fluxo de caixa por competência
CREATE INDEX ix_tx_competence_entry ON advbox_transactions (competence_date, entry_type);
-- ix_tx_hash INTENCIONALMENTE OMITIDO: hash colide em parcelas legítimas (11 cobranças
-- mensais idênticas geram o mesmo hash). Dedup canônico = advbox_id (único e imutável).
-- Ver conciliacao_2026_advbox_dup.md e ADR-012. Remova o índice se existir em produção:
--   DROP INDEX IF EXISTS advbox_mirror.ix_tx_hash;
CREATE INDEX ix_tx_band             ON advbox_transactions (source_band);
-- Aging de recebíveis (recebíveis em aberto)
CREATE INDEX ix_tx_aging_receivables ON advbox_transactions (date_due)
    WHERE date_payment IS NULL AND entry_type = 'income';
-- Joins/filtros comuns
CREATE INDEX ix_tx_customer   ON advbox_transactions (customers_id);
CREATE INDEX ix_tx_lawsuit    ON advbox_transactions (lawsuits_id);
CREATE INDEX ix_tx_costcenter ON advbox_transactions (cost_centers_id);
CREATE INDEX ix_tx_category   ON advbox_transactions (categories_id);

-- =============================================================================
-- VIEWS
-- =============================================================================

-- -----------------------------------------------------------------------------
-- vw_produtividade_mensal — encapsula a Query #1 (produtividade por membro/mês)
-- ATENÇÃO: total_reward_gross é VOLUME BRUTO de pontuação, NÃO é o valor da folha.
-- A folha aplica desconto por atraso e penalidade fatal (scoring.py / skill
-- fin-li-apuracao-folha-mensal). Use esta view p/ análise de volume, nunca p/ pagar.
-- -----------------------------------------------------------------------------
CREATE OR REPLACE VIEW vw_produtividade_mensal AS
SELECT
    date_trunc('month', pu.completed)::date    AS mes_competencia,   -- mês da conclusão
    pu.user_id,
    max(pu.name)                               AS member_name,       -- robusto a variação de nome
    count(*)                                   AS tasks_completed,
    coalesce(sum(p.reward), 0)::numeric(14,2)  AS total_reward_gross -- BRUTO (ver aviso acima)
FROM advbox_post_users pu
JOIN advbox_posts p ON p.advbox_id = pu.post_id
WHERE pu.completed IS NOT NULL
GROUP BY date_trunc('month', pu.completed)::date, pu.user_id;

COMMENT ON VIEW vw_produtividade_mensal IS
'Produtividade por membro/mês (match por user_id). total_reward_gross = pontuação BRUTA somada, NÃO o valor da folha (folha aplica desconto/penalidade fatal — skill fin-li-apuracao-folha-mensal). Uso: WHERE mes_competencia = ''2026-06-01''.';

-- -----------------------------------------------------------------------------
-- vw_aging_recebiveis — encapsula a Query #4 (aging de recebíveis em aberto)
-- SEM dedup: fonte única (advbox_id já é único). CURRENT_DATE avaliado a cada consulta.
-- -----------------------------------------------------------------------------
-- vw_aging_recebiveis: SOMENTE vencidos ou sem vencimento (não inclui a vencer).
-- Para recebíveis futuros, use vw_pipeline_recebiveis.
CREATE OR REPLACE VIEW vw_aging_recebiveis AS
SELECT
    advbox_id,
    customers_id,
    lawsuits_id,
    description,
    date_due,
    amount,
    (CURRENT_DATE - date_due)                AS days_overdue,
    CASE
        WHEN date_due IS NULL                          THEN '5 · sem vencimento'
        WHEN CURRENT_DATE - date_due BETWEEN 0  AND 30 THEN '1 · 0-30 dias'
        WHEN CURRENT_DATE - date_due BETWEEN 31 AND 60 THEN '2 · 31-60 dias'
        WHEN CURRENT_DATE - date_due BETWEEN 61 AND 90 THEN '3 · 61-90 dias'
        ELSE                                                '4 · >90 dias'
    END                                      AS aging_bucket
FROM advbox_transactions
WHERE entry_type = 'income'
  AND date_payment IS NULL
  AND (date_due IS NULL OR date_due <= CURRENT_DATE);  -- exclui a vencer

COMMENT ON VIEW vw_aging_recebiveis IS
'Recebíveis vencidos ou sem vencimento (income + date_payment IS NULL + date_due <= hoje ou NULL). SEM dedup. Para recebíveis futuros use vw_pipeline_recebiveis. Resumo: SELECT aging_bucket, count(*), sum(amount) FROM vw_aging_recebiveis GROUP BY 1 ORDER BY 1;';

-- -----------------------------------------------------------------------------
-- vw_pipeline_recebiveis — receitas futuras a receber (date_due > hoje)
-- Complementa vw_aging_recebiveis para visão de caixa projetado.
-- -----------------------------------------------------------------------------
CREATE OR REPLACE VIEW vw_pipeline_recebiveis AS
SELECT
    advbox_id,
    customers_id,
    lawsuits_id,
    description,
    date_due,
    amount,
    (date_due - CURRENT_DATE)               AS dias_para_vencer,
    competence
FROM advbox_transactions
WHERE entry_type = 'income'
  AND date_payment IS NULL
  AND date_due > CURRENT_DATE
ORDER BY date_due;

COMMENT ON VIEW vw_pipeline_recebiveis IS
'Receitas futuras a receber (income + date_payment IS NULL + date_due > hoje). Pipeline de caixa. NÃO entra no aging — são projeções, não inadimplência.';

-- -----------------------------------------------------------------------------
-- etl_alertas — alertas detectados durante o ETL (violações de regra de negócio)
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS etl_alertas (
    id           BIGSERIAL PRIMARY KEY,
    advbox_id    BIGINT,
    tipo         TEXT NOT NULL,   -- ex.: 'PARCERIA_DIA_IRREGULAR'
    detalhe      TEXT,
    detectado_em TIMESTAMPTZ DEFAULT now(),
    resolvido    BOOLEAN DEFAULT FALSE,
    resolucao    TEXT
);
CREATE INDEX IF NOT EXISTS ix_etl_alertas_tipo ON etl_alertas (tipo, resolvido);

COMMENT ON TABLE etl_alertas IS
'Violações de regra de negócio detectadas durante o ETL. Tipos: PARCERIA_DIA_IRREGULAR (cat=34, dia≠05). Revisar antes do fechamento mensal. Marcar resolvido=TRUE após tratar.';
