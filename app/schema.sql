-- =====================================================================
-- База «Заявки» — схема PostgreSQL 16, черновик v0.1 (11.12.2026)
-- Источник правил: _система/CLAUDE.md (этапы 1–8, статус.md, правила 1–14)
-- Имена таблиц латиницей (удобно для кода), пояснения по-русски в COMMENT.
-- Представления для людей (v_*) отдают колонки по-русски.
-- =====================================================================

BEGIN;

CREATE EXTENSION IF NOT EXISTS citext;

-- ---------------------------------------------------------------------
-- 1. Люди и роли
-- ---------------------------------------------------------------------
CREATE TYPE role_t AS ENUM ('менеджер', 'технолог', 'экономист', 'куратор');

CREATE TABLE app_user (
    id            serial PRIMARY KEY,
    login         citext UNIQUE NOT NULL,
    full_name     text NOT NULL,
    role          role_t NOT NULL,
    password_hash text,                      -- argon2; пусто = вход закрыт
    active        boolean NOT NULL DEFAULT true,
    created_at    timestamptz NOT NULL DEFAULT now()
);
COMMENT ON TABLE app_user IS 'Сотрудники. Роль определяет, какие действия доступны через коннектор Claude.';

-- ---------------------------------------------------------------------
-- 2. Справочник этапов (из таблицы «Этапы» в CLAUDE.md)
-- ---------------------------------------------------------------------
CREATE TABLE stage (
    code        smallint PRIMARY KEY,        -- 1..8; 90 = закрыта, 99 = отказ
    name        text NOT NULL,
    turn_role   role_t,                      -- чей ход по умолчанию
    gate        text NOT NULL,               -- что переводит на следующий этап
    folder      text                         -- основной раздел файлов
);
INSERT INTO stage VALUES
 (1, 'Новая',                   'менеджер', 'менеджер: «передай технологу»',                  '01_сводка'),
 (2, 'Оценка технолога',        'технолог', 'технолог: «утверждаю»',                          '02_оценка'),
 (3, 'Расчёт экономиста',       'менеджер', 'скан листа с подписью экономиста',               '03_расчёт'),
 (4, 'КП',                      'менеджер', 'менеджер: «КП отправлено», затем ответ клиента', '04_КП'),
 (5, 'Подготовка производства', 'технолог', 'технолог: «утверждаю»',                          '05_техкарта'),
 (6, 'Программа и наладка',     'технолог', 'симуляция + «утверждаю, программа проверена»',   '06_программы'),
 (7, 'Изготовление',            'технолог', 'технолог: «изготовлено»',                        '07_отчёт'),
 (8, 'Отчёт по заказу',         'менеджер', 'закрыть',                                        '07_отчёт'),
 (90,'Закрыта',                 NULL,       '—',                                              NULL),
 (99,'Отказ',                   NULL,       '—',                                              NULL);

-- Разрешённые переходы. Всё остальное сервер отклоняет.
CREATE TABLE stage_transition (
    from_code  smallint REFERENCES stage,
    to_code    smallint REFERENCES stage,
    who        role_t NOT NULL,              -- кто имеет право перевести
    trigger_phrase text NOT NULL,
    PRIMARY KEY (from_code, to_code)
);
INSERT INTO stage_transition VALUES
 (1, 2, 'менеджер', 'передай технологу'),
 (2, 3, 'технолог', 'утверждаю'),
 (2, 1, 'технолог', 'вернуть менеджеру: не хватает данных'),
 (3, 4, 'менеджер', 'скан с подписью экономиста загружен'),
 (4, 5, 'менеджер', 'клиент согласовал'),
 (5, 6, 'технолог', 'утверждаю'),
 (6, 7, 'технолог', 'утверждаю, программа проверена'),
 (7, 8, 'технолог', 'изготовлено'),
 (8, 90,'менеджер', 'закрыть');
-- Отказ возможен с этапов 1–4 (решает менеджер).
INSERT INTO stage_transition SELECT c, 99, 'менеджер', 'отказ' FROM generate_series(1,4) c;

-- ---------------------------------------------------------------------
-- 3. Заказчики и заявки
-- ---------------------------------------------------------------------
CREATE TABLE customer (
    id         serial PRIMARY KEY,
    name       text NOT NULL,               -- «ТОО Пример-Механика»
    bin        text,                         -- БИН/ИИН
    contacts   text,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE request (
    id             serial PRIMARY KEY,
    number         text UNIQUE NOT NULL,     -- 2026-001
    customer_id    int NOT NULL REFERENCES customer,
    part_name      text NOT NULL,            -- «Втулка переходная ВП-60»
    quantity       text,                     -- «50 шт (и цена на 100)»
    material_text  text,
    client_due     date,
    client_due_text text,                    -- если клиент написал словами
    stage_code     smallint NOT NULL DEFAULT 1 REFERENCES stage,
    turn_role      role_t,                   -- чей ход сейчас; NULL = ждём клиента
    waiting_for    text,                     -- чего ждём, если ход не у нас
    stage_since    date NOT NULL DEFAULT current_date,
    todo           text,                     -- «Что сделать»
    rules_version  text NOT NULL DEFAULT 'v1.0',
    created_by     int REFERENCES app_user,
    created_at     timestamptz NOT NULL DEFAULT now(),
    is_training    boolean NOT NULL DEFAULT false   -- учебные заявки У-NNN
);
COMMENT ON TABLE request IS 'Заявка = бывший статус.md. Меняется только через функции сервера, каждое изменение пишет строку в request_history.';

-- Номер следующей заявки: ГГГГ-NNN по порядку внутри года.
CREATE FUNCTION next_request_number(p_year int DEFAULT extract(year FROM current_date)::int)
RETURNS text LANGUAGE sql AS $$
  SELECT p_year || '-' || lpad((coalesce(max(split_part(number,'-',2)::int),0)+1)::text, 3, '0')
  FROM request WHERE number LIKE p_year || '-%' AND NOT is_training;
$$;

-- История: только добавление (правило «строки истории не удаляй»).
CREATE TABLE request_history (
    id          bigserial PRIMARY KEY,
    request_id  int NOT NULL REFERENCES request,
    at          timestamptz NOT NULL DEFAULT now(),
    stage_code  smallint REFERENCES stage,
    user_id     int REFERENCES app_user,
    role        role_t,
    what        text NOT NULL,
    via         text NOT NULL DEFAULT 'claude'   -- claude / web / import
);

CREATE FUNCTION forbid_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'Таблица % только для добавления: изменять и удалять строки нельзя', TG_TABLE_NAME;
END $$;
CREATE TRIGGER request_history_append_only
  BEFORE UPDATE OR DELETE ON request_history
  FOR EACH ROW EXECUTE FUNCTION forbid_change();

-- ---------------------------------------------------------------------
-- 4. Файлы заявки (сами файлы — на диске сервера, здесь — учёт)
-- ---------------------------------------------------------------------
CREATE TABLE document (
    id          bigserial PRIMARY KEY,
    request_id  int NOT NULL REFERENCES request,
    section     text NOT NULL CHECK (section IN
                ('00_исходные','01_сводка','02_оценка','03_расчёт','04_КП',
                 '05_техкарта','06_программы','07_отчёт')),
    kind        text,                        -- чертёж, модель, письмо, лист_экономиста, скан_подписи, УП, КП…
    file_name   text NOT NULL,               -- имя как видит человек: лист_экономиста_2026-001.xlsx
    version     int  NOT NULL DEFAULT 1,     -- правило «ничего не перезаписывай»: новая версия = новая строка
    storage_path text NOT NULL UNIQUE,       -- путь на диске сервера
    size_bytes  bigint,
    sha256      text,
    mime        text,
    text_extract text,                       -- текст для поиска и чтения Claude (PDF, письмо, .nc)
    uploaded_by int REFERENCES app_user,
    uploaded_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (request_id, section, file_name, version)
);
CREATE TRIGGER document_no_delete
  BEFORE DELETE ON document FOR EACH ROW EXECUTE FUNCTION forbid_change();

-- ---------------------------------------------------------------------
-- 5. Справочники (бывшие CSV и станки.xlsx). У каждой строки: обновлено, кто, источник.
-- ---------------------------------------------------------------------
CREATE TABLE machine (
    code          text PRIMARY KEY,          -- Т-1, Ф-1, П-1…
    name          text NOT NULL,
    model         text,
    class         text,                      -- мехобработка, пилы, листовое, сварка, термо, окраска
    type          text,
    cnc           boolean,
    qty           int DEFAULT 1,
    status        text DEFAULT 'работает',
    rate_per_hour numeric(12,2),             -- норма-час, у.е./ч. Меняет только экономист (через куратора)
    rate_unit     text NOT NULL DEFAULT 'у.е./ч',
    capabilities  text,                      -- кратко: габариты, ходы
    specs         jsonb NOT NULL DEFAULT '{}',  -- подробные ТТХ с листов станки_мехобработка, пилы, …
    docs_path     text,
    updated_at    date, updated_by text, source text
);

CREATE TABLE postprocessor (
    id         serial PRIMARY KEY,
    machine_code text REFERENCES machine,
    mode       text,                         -- 3 оси / 4 оси / токарный
    gpp_file   text, controller text, vmid text,
    output_notes text, mismatches text,
    updated_at date
);

CREATE TABLE material (
    id          serial PRIMARY KEY,
    grade       text NOT NULL,               -- Сталь 45
    standard    text,                        -- ГОСТ 1050
    density     numeric(8,1),                -- кг/м3
    assortment  text,                        -- круг Ø20–Ø120
    price       numeric(12,2),               -- за кг
    currency    text NOT NULL DEFAULT 'у.е.',
    supplier    text,
    price_date  date,                        -- правило: старше 30 дней — предупреждать
    updated_at date, updated_by text, source text
);

CREATE TABLE time_norm (
    id           serial PRIMARY KEY,
    operation    text NOT NULL,
    machine_code text REFERENCES machine,
    setup_min    numeric(8,1),               -- Тпз на партию
    piece_min    numeric(8,2),               -- Тшт, если норма есть
    comment      text,
    updated_at date, updated_by text, source text
);

CREATE TABLE rate_param (
    key        text PRIMARY KEY,             -- накладные_расходы, прибыль_стандарт, НДС…
    value      text NOT NULL,                -- text: бывает «уточнить»
    unit       text,
    decided_by role_t NOT NULL DEFAULT 'экономист',
    updated_at date, updated_by text, source text
);
COMMENT ON TABLE rate_param IS 'Ставки. Через Claude только чтение. Меняет куратор на веб-странице по решению экономиста.';

CREATE TABLE tool (
    code        text PRIMARY KEY,            -- И-001, О-01
    kind        text NOT NULL,               -- пластина токарная, фреза концевая, оснастка…
    description text NOT NULL,
    maker text, article text,
    for_machines text, operation text, size_mm text,
    holder text, iso_materials text,
    vc numeric, feed text, life_min numeric, edges int,
    in_stock    numeric, min_stock numeric,
    price       numeric(12,2), currency text DEFAULT 'у.е.',
    supplier text, lead_days int, location text, note text,
    extra       jsonb NOT NULL DEFAULT '{}',
    updated_at date, updated_by text
);

CREATE TABLE tool_in_machine (
    machine_code text REFERENCES machine,
    position     text,                       -- T1, T0101
    tool_code    text REFERENCES tool,
    offset_mm    text, offset_no text,
    permanent    boolean, note text, updated_at date,
    PRIMARY KEY (machine_code, position)
);

-- Праздники РК для подсчёта рабочих дней (заполняет куратор раз в год).
CREATE TABLE holiday (day date PRIMARY KEY, name text);

CREATE FUNCTION workdays_between(d1 date, d2 date) RETURNS int LANGUAGE sql STABLE AS $$
  SELECT count(*)::int FROM generate_series(d1 + 1, d2, interval '1 day') g(d)
  WHERE extract(isodow FROM g.d) < 6 AND g.d::date NOT IN (SELECT day FROM holiday);
$$;

-- Журнал изменений справочников (кто, когда, было → стало)
CREATE TABLE ref_audit (
    id bigserial PRIMARY KEY, at timestamptz NOT NULL DEFAULT now(),
    table_name text, row_key text, old_row jsonb, new_row jsonb,
    changed_by text DEFAULT current_setting('app.user', true)
);
CREATE FUNCTION audit_ref() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  INSERT INTO ref_audit(table_name, row_key, old_row, new_row)
  VALUES (TG_TABLE_NAME,
          coalesce(to_jsonb(NEW), to_jsonb(OLD))->>TG_ARGV[0],
          CASE WHEN TG_OP <> 'INSERT' THEN to_jsonb(OLD) END,
          CASE WHEN TG_OP <> 'DELETE' THEN to_jsonb(NEW) END);
  RETURN coalesce(NEW, OLD);
END $$;
CREATE TRIGGER a_machine    AFTER INSERT OR UPDATE OR DELETE ON machine    FOR EACH ROW EXECUTE FUNCTION audit_ref('code');
CREATE TRIGGER a_material   AFTER INSERT OR UPDATE OR DELETE ON material   FOR EACH ROW EXECUTE FUNCTION audit_ref('id');
CREATE TRIGGER a_time_norm  AFTER INSERT OR UPDATE OR DELETE ON time_norm  FOR EACH ROW EXECUTE FUNCTION audit_ref('id');
CREATE TRIGGER a_rate_param AFTER INSERT OR UPDATE OR DELETE ON rate_param FOR EACH ROW EXECUTE FUNCTION audit_ref('key');
CREATE TRIGGER a_tool       AFTER INSERT OR UPDATE OR DELETE ON tool       FOR EACH ROW EXECUTE FUNCTION audit_ref('code');

-- ---------------------------------------------------------------------
-- 6. Работа по заявке: оценка, инструмент, утверждения, изготовление
-- ---------------------------------------------------------------------
CREATE TABLE estimate_op (                   -- этап 2: операции технолога
    id           serial PRIMARY KEY,
    request_id   int NOT NULL REFERENCES request,
    estimate_ver int NOT NULL DEFAULT 1,
    part         text,                       -- деталь, если в заявке несколько позиций
    op_no        text NOT NULL,              -- 005, 010… (в пределах детали)
    operation    text NOT NULL,
    machine_code text REFERENCES machine,
    setup_min    numeric(8,1),               -- Тпз
    piece_min    numeric(8,2),               -- Тшт
    source       text NOT NULL,              -- правило 2: у каждой цифры источник
    note         text
);
CREATE UNIQUE INDEX estimate_op_part_op ON estimate_op (request_id, estimate_ver, coalesce(part, ''), op_no);

CREATE TABLE estimate_material (             -- этап 2: материал на деталь
    id           serial PRIMARY KEY,
    request_id   int NOT NULL REFERENCES request,
    estimate_ver int NOT NULL DEFAULT 1,
    material_id  int REFERENCES material,
    description  text NOT NULL,              -- «круг Ø65 Сталь 45, L=82 мм»
    kg_per_piece numeric(10,3) NOT NULL,     -- норма расхода с учётом отрезки
    source       text NOT NULL
);

CREATE TABLE request_tool (                  -- инструмент и оснастка по заявке
    id          serial PRIMARY KEY,
    request_id  int NOT NULL REFERENCES request,
    phase       text NOT NULL CHECK (phase IN ('предварительно','подготовка')),  -- этап 2 / этап 5
    tool_code   text REFERENCES tool,
    description text,                        -- если позиции нет в справочнике
    action      text CHECK (action IN ('есть','купить','изготовить')),
    cost        numeric(12,2),
    source      text NOT NULL
);

CREATE TYPE approval_t AS ENUM ('оценка технолога','экономист','программа проверена','подготовка');
CREATE TABLE approval (
    id          serial PRIMARY KEY,
    request_id  int NOT NULL REFERENCES request,
    kind        approval_t NOT NULL,
    by_user     int REFERENCES app_user,     -- кто отметил (для экономиста — менеджер, загрузивший скан)
    signed_by   text,                        -- ФИО подписавшего на бумаге
    document_id bigint REFERENCES document,  -- скан с подписью
    price_text  text, due_text text,         -- цена и срок, как вписал экономист
    at          timestamptz NOT NULL DEFAULT now(),
    CHECK (kind <> 'экономист' OR document_id IS NOT NULL)   -- правило 6: без скана нет утверждения
);

CREATE TABLE production_log (                -- этап 7: журнал изготовления
    id           serial PRIMARY KEY,
    request_id   int NOT NULL REFERENCES request,
    day          date NOT NULL DEFAULT current_date,
    op_no        text, machine_code text REFERENCES machine,
    hours_fact   numeric(6,2),
    good_qty     int, scrap_qty int,
    note         text,
    by_user      int REFERENCES app_user,
    at           timestamptz NOT NULL DEFAULT now()
);

-- ---------------------------------------------------------------------
-- 7. Напоминания и замечания (бывшие напоминания.md, замечания.md)
-- ---------------------------------------------------------------------
CREATE TABLE reminder (
    id          serial PRIMARY KEY,
    created_at  timestamptz NOT NULL DEFAULT now(),
    for_role    role_t NOT NULL,
    remind_on   date NOT NULL,
    request_id  int REFERENCES request,
    text        text NOT NULL,
    status      text NOT NULL DEFAULT 'ждёт' CHECK (status IN ('ждёт','сделано')),
    created_by  int REFERENCES app_user,
    done_at     timestamptz
);

CREATE TABLE remark (
    id          serial PRIMARY KEY,
    at          timestamptz NOT NULL DEFAULT now(),
    user_id     int REFERENCES app_user,
    role        role_t,
    request_id  int REFERENCES request,
    text        text NOT NULL,
    resolved    boolean NOT NULL DEFAULT false
);

-- ---------------------------------------------------------------------
-- 8. Представления для «Мои задачи» и утренней сводки (правило 13)
-- ---------------------------------------------------------------------
CREATE VIEW v_request_status AS
SELECT r.number                         AS "Заявка",
       r.part_name                      AS "Деталь",
       r.quantity                       AS "Кол-во",
       c.name                           AS "Заказчик",
       s.code                           AS "Этап №",
       s.name                           AS "Этап",
       r.turn_role                      AS "Чей ход",
       r.waiting_for                    AS "Ждём",
       r.stage_since                    AS "На этапе с",
       workdays_between(r.stage_since, current_date) AS "Раб. дней на этапе",
       r.todo                           AS "Что сделать",
       coalesce(r.client_due::text, r.client_due_text) AS "Срок клиента",
       (workdays_between(r.stage_since, current_date) > 3)          AS "Застряла",
       (r.client_due IS NOT NULL AND s.code < 7
        AND workdays_between(current_date, r.client_due) < 10)       AS "Срок горит",
       r.is_training                    AS "Учебная"
FROM request r JOIN customer c ON c.id = r.customer_id JOIN stage s ON s.code = r.stage_code
WHERE s.code < 90;

CREATE VIEW v_reminders_due AS
SELECT rm.id, rm.for_role AS "Кому", rm.remind_on AS "Когда", r.number AS "Заявка",
       rm.text AS "Текст", (rm.remind_on < current_date) AS "Просрочено"
FROM reminder rm LEFT JOIN request r ON r.id = rm.request_id
WHERE rm.status = 'ждёт' AND rm.remind_on <= current_date;

-- ---------------------------------------------------------------------
-- 9. Вход: OAuth для коннектора Claude и сессии веб-страницы
-- ---------------------------------------------------------------------
CREATE TABLE oauth_client (
    client_id   text PRIMARY KEY,
    info        jsonb NOT NULL,              -- метаданные клиента (Claude регистрируется сам, DCR)
    created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE oauth_pending (                 -- запрос входа, ждущий логина/пароля
    id          text PRIMARY KEY,
    client_id   text NOT NULL,
    params      jsonb NOT NULL,
    expires_at  timestamptz NOT NULL
);
CREATE TABLE oauth_code (
    code        text PRIMARY KEY,
    client_id   text NOT NULL,
    user_id     int NOT NULL REFERENCES app_user,
    data        jsonb NOT NULL,
    expires_at  timestamptz NOT NULL
);
CREATE TABLE oauth_token (
    token       text PRIMARY KEY,            -- хранится sha256 токена, не сам токен
    kind        text NOT NULL CHECK (kind IN ('access','refresh')),
    client_id   text NOT NULL,
    user_id     int NOT NULL REFERENCES app_user,
    scopes      text[] NOT NULL DEFAULT '{}',
    resource    text,
    expires_at  timestamptz,
    revoked     boolean NOT NULL DEFAULT false,
    created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE web_session (
    id          text PRIMARY KEY,            -- sha256 cookie
    user_id     int NOT NULL REFERENCES app_user,
    expires_at  timestamptz NOT NULL
);

-- Версия схемы
CREATE TABLE schema_version (version text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now());
INSERT INTO schema_version VALUES ('0.1');

-- 0.2: библиотека документов по станкам (паспорта, фото, постпроцессоры, примеры УП)
CREATE TABLE IF NOT EXISTS machine_doc (
    id            serial PRIMARY KEY,
    rel_path      text UNIQUE NOT NULL,         -- путь внутри папки база-станков: документация/CKE6150Z/фото.jpg
    category      text NOT NULL,                -- документация, оснастка, стойки, постпроцессоры, программы, справочник
    machine_codes text[] NOT NULL DEFAULT '{}', -- к каким станкам относится (пусто = общее)
    file_name     text NOT NULL,
    size_bytes    bigint,
    sha256        text,
    mime          text,
    pages         int,
    text_extract  text,
    imported_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS machine_doc_codes ON machine_doc USING gin (machine_codes);
INSERT INTO schema_version VALUES ('0.2') ON CONFLICT DO NOTHING;
INSERT INTO schema_version VALUES ('0.3') ON CONFLICT DO NOTHING;
INSERT INTO schema_version VALUES ('0.4') ON CONFLICT DO NOTHING;

COMMIT;
