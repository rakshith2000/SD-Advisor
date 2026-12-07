-- 011: per-user assignment-group navigation filter
--
-- Stores the user's current single assignment-group selection. NULL means
-- all assignment groups in their account scope.

SET @ata011_sql = IF(
    (SELECT COUNT(*) FROM information_schema.columns
      WHERE table_schema = DATABASE()
        AND table_name = 'advisor_user'
        AND column_name = 'group_filter') = 0,
    'ALTER TABLE advisor_user ADD COLUMN group_filter VARCHAR(150) NULL AFTER timezone',
    'SELECT 1');
PREPARE ata011_stmt FROM @ata011_sql;
EXECUTE ata011_stmt;
DEALLOCATE PREPARE ata011_stmt;
