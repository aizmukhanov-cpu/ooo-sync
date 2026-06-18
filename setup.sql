-- ============================================================
-- Схема БД для сервиса синхронизации ООО (Minjust + Budget)
-- Все таблицы с префиксом ooo_ чтобы не конфликтовать с CLM
-- ============================================================

-- 1. Реестр компаний (из Minjust)
CREATE TABLE IF NOT EXISTS ooo_companies (
    tin                 VARCHAR(14)  PRIMARY KEY,
    registration_date   DATE,
    registration_number VARCHAR(50),
    legal_form          VARCHAR(100),
    name_ru             TEXT,
    name_ky             TEXT,
    name_en             TEXT,
    executive           TEXT,
    state               VARCHAR(50),
    stat_no             VARCHAR(50),
    region_code         VARCHAR(10),   -- первые 2 цифры ИНН (не для ООО — зарезервировано)
    first_seen_at       TIMESTAMPTZ  NOT NULL DEFAULT now(),
    last_updated_at     TIMESTAMPTZ  NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_ooo_companies_reg_date ON ooo_companies (registration_date);
CREATE INDEX IF NOT EXISTS idx_ooo_companies_state    ON ooo_companies (state);
CREATE INDEX IF NOT EXISTS idx_ooo_companies_legal_form ON ooo_companies (legal_form);

-- 2. Налоговые платежи (из budget.okmot.kg), по компании + год
CREATE TABLE IF NOT EXISTS ooo_tax_payments (
    tin                 VARCHAR(14)  NOT NULL,
    year                SMALLINT     NOT NULL,
    total_som           NUMERIC(18,2) NOT NULL DEFAULT 0,
    transaction_count   INT          NOT NULL DEFAULT 0,
    last_updated_at     TIMESTAMPTZ  NOT NULL DEFAULT now(),
    PRIMARY KEY (tin, year)
);

CREATE INDEX IF NOT EXISTS idx_ooo_tax_tin  ON ooo_tax_payments (tin);
CREATE INDEX IF NOT EXISTS idx_ooo_tax_year ON ooo_tax_payments (year);

-- 3. Лог синхронизаций
CREATE TABLE IF NOT EXISTS ooo_sync_log (
    id                  SERIAL       PRIMARY KEY,
    sync_date           DATE         NOT NULL DEFAULT CURRENT_DATE,
    sync_type           VARCHAR(20)  NOT NULL,  -- 'daily' | 'weekly' | 'monthly' | 'manual'
    date_from           DATE,
    date_to             DATE,
    new_companies       INT          DEFAULT 0,
    updated_companies   INT          DEFAULT 0,
    new_tax_records     INT          DEFAULT 0,
    updated_tax_records INT          DEFAULT 0,
    status              VARCHAR(20)  NOT NULL DEFAULT 'running',  -- 'running' | 'ok' | 'error'
    error_message       TEXT,
    duration_seconds    NUMERIC(8,2),
    created_at          TIMESTAMPTZ  NOT NULL DEFAULT now()
);

-- 4. История изменений реквизитов компаний
CREATE TABLE IF NOT EXISTS ooo_company_changes (
    id                  SERIAL       PRIMARY KEY,
    tin                 VARCHAR(14)  NOT NULL,
    change_date         DATE         NOT NULL DEFAULT CURRENT_DATE,
    field_changed       VARCHAR(50)  NOT NULL,
    old_value           TEXT,
    new_value           TEXT,
    created_at          TIMESTAMPTZ  NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_ooo_changes_tin  ON ooo_company_changes (tin);
CREATE INDEX IF NOT EXISTS idx_ooo_changes_date ON ooo_company_changes (change_date);

-- 5. Разбивка платежей по категориям (tin + year + category)
CREATE TABLE IF NOT EXISTS ooo_payment_categories (
    tin                 VARCHAR(14)  NOT NULL,
    year                SMALLINT     NOT NULL,
    category            VARCHAR(50)  NOT NULL,
    total_som           NUMERIC(18,2) NOT NULL DEFAULT 0,
    transaction_count   INT          NOT NULL DEFAULT 0,
    last_updated_at     TIMESTAMPTZ  NOT NULL DEFAULT now(),
    PRIMARY KEY (tin, year, category)
);

CREATE INDEX IF NOT EXISTS idx_ooo_paycat_tin  ON ooo_payment_categories (tin);
CREATE INDEX IF NOT EXISTS idx_ooo_paycat_year ON ooo_payment_categories (year);
CREATE INDEX IF NOT EXISTS idx_ooo_paycat_cat  ON ooo_payment_categories (category);

-- 6. Обогащённые регистрационные данные (из legal.forexkg.info — парсинг ПДФ Минюста)
CREATE TABLE IF NOT EXISTS ooo_registration_details (
    tin                       VARCHAR(14)  PRIMARY KEY,
    oked_code                 VARCHAR(20),
    main_activity             TEXT,
    address                   TEXT,
    region                    VARCHAR(100),
    district                  VARCHAR(100),
    phone                     VARCHAR(50),
    email                     VARCHAR(200),
    ownership_form            VARCHAR(100),
    has_foreign_participation BOOLEAN,
    founders_json             JSONB,
    fetched_at                TIMESTAMPTZ  NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_ooo_reg_region ON ooo_registration_details (region);
CREATE INDEX IF NOT EXISTS idx_ooo_reg_foreign ON ooo_registration_details (has_foreign_participation);
CREATE INDEX IF NOT EXISTS idx_ooo_reg_own ON ooo_registration_details (ownership_form);

-- 7. ГКЭД коды из открытого API Минюста (без авторизации)
CREATE TABLE IF NOT EXISTS ooo_gked_codes (
    tin         VARCHAR(14)  PRIMARY KEY,
    gked_code   VARCHAR(20)  NOT NULL,
    gked_name   TEXT,
    minjust_id  UUID,
    fetched_at  TIMESTAMPTZ  NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_ooo_gked_code ON ooo_gked_codes (gked_code);

-- ============================================================
-- Служебная таблица — checkpoint (последняя дата выгрузки)
-- ============================================================
CREATE TABLE IF NOT EXISTS ooo_sync_state (
    key                 VARCHAR(50)  PRIMARY KEY,
    value               TEXT         NOT NULL,
    updated_at          TIMESTAMPTZ  NOT NULL DEFAULT now()
);

-- Инициальный checkpoint (будет перезаписан при первом запуске)
INSERT INTO ooo_sync_state (key, value)
VALUES ('last_minjust_date', '2020-01-01')
ON CONFLICT (key) DO NOTHING;
