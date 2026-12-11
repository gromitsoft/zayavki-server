-- 0.4: несколько деталей в одной заявке — номер операции уникален в пределах детали
ALTER TABLE estimate_op ADD COLUMN IF NOT EXISTS part text;
ALTER TABLE estimate_op DROP CONSTRAINT IF EXISTS estimate_op_request_id_estimate_ver_op_no_key;
CREATE UNIQUE INDEX IF NOT EXISTS estimate_op_part_op ON estimate_op (request_id, estimate_ver, coalesce(part, ''), op_no);
INSERT INTO schema_version VALUES ('0.4') ON CONFLICT DO NOTHING;
