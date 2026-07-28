-- Per-line packing type, label, and validated unit on Order Sheet (production_pi_details).
ALTER TABLE production_pi_details ADD COLUMN IF NOT EXISTS packing_type TEXT;
ALTER TABLE production_pi_details ADD COLUMN IF NOT EXISTS label TEXT;

-- Carry line fields through to production_sheet when a PI order is confirmed.
ALTER TABLE production_sheet ADD COLUMN IF NOT EXISTS packing_type TEXT;
ALTER TABLE production_sheet ADD COLUMN IF NOT EXISTS label TEXT;
