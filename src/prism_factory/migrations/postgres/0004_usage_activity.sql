-- Activity metadata for imported session receipts.
ALTER TABLE usage ADD COLUMN activity TEXT;
ALTER TABLE usage ADD COLUMN provider TEXT;
ALTER TABLE usage ADD COLUMN pr_number INTEGER;
ALTER TABLE usage ADD COLUMN activity_breakdown TEXT;
