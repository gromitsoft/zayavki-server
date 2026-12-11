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
