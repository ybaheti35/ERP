-- Safe additive migration for manual PO fields (run via po_db.migrate_po_schema).
ALTER TABLE po_headers ADD COLUMN IF NOT EXISTS terms_of_delivery TEXT;
ALTER TABLE po_line_items ADD COLUMN IF NOT EXISTS ci_name TEXT;
