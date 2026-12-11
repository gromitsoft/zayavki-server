-- 0.3: все деньги в условных единицах (у.е.) — Slava, 11.12.2026
ALTER TABLE material ALTER COLUMN currency SET DEFAULT 'у.е.';
ALTER TABLE tool ALTER COLUMN currency SET DEFAULT 'у.е.';
ALTER TABLE machine ALTER COLUMN rate_unit SET DEFAULT 'у.е./ч';
UPDATE material SET currency = 'у.е.' WHERE currency = 'тенге';
UPDATE tool SET currency = 'у.е.' WHERE currency = 'тенге';
UPDATE machine SET rate_unit = 'у.е./ч' WHERE rate_unit = 'усл. ед./ч';
INSERT INTO schema_version VALUES ('0.3') ON CONFLICT DO NOTHING;
