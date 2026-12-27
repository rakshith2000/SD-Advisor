-- 013: per-assignment-group mail recipients
--
-- Admin-edited rows override the corresponding defaults in conf.json.

SET @ata013_sql = IF(
    (SELECT COUNT(*) FROM information_schema.tables
      WHERE table_schema = DATABASE()
        AND table_name = 'assignment_group_delivery') = 0,
    'CREATE TABLE assignment_group_delivery (
        assignment_group VARCHAR(150) NOT NULL,
        lead_usernames JSON NOT NULL,
        cognizant_emails TEXT NULL,
        updated_by VARCHAR(100) NULL,
        updated_at DATETIME NOT NULL,
        PRIMARY KEY (assignment_group)
    ) ENGINE=InnoDB',
    'SELECT 1');
PREPARE ata013_stmt FROM @ata013_sql;
EXECUTE ata013_stmt;
DEALLOCATE PREPARE ata013_stmt;
