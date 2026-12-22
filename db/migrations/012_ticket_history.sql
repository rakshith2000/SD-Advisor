-- 012: local incident history cache
--
-- Populated incrementally by sync and used by the ticket detail page.
-- History is deleted when a ticket retires from the board.

SET @ata012_sql = IF(
    (SELECT COUNT(*) FROM information_schema.tables
      WHERE table_schema = DATABASE()
        AND table_name = 'ticket_history') = 0,
    'CREATE TABLE ticket_history (
        id BIGINT NOT NULL AUTO_INCREMENT,
        incident_number VARCHAR(50) NOT NULL,
        event_hash CHAR(64) NOT NULL,
        update_time DATETIME NULL,
        user_name VARCHAR(150) NULL,
        field VARCHAR(150) NULL,
        old_value TEXT NULL,
        new_value TEXT NULL,
        synced_at DATETIME NOT NULL,
        PRIMARY KEY (id),
        UNIQUE KEY uq_ticket_history_event (incident_number, event_hash),
        KEY idx_ticket_history_time (incident_number, update_time)
    ) ENGINE=InnoDB',
    'SELECT 1');
PREPARE ata012_stmt FROM @ata012_sql;
EXECUTE ata012_stmt;
DEALLOCATE PREPARE ata012_stmt;
