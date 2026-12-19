-- Durable history snapshots and a retryable, leased RPA work queue.
CREATE TABLE IF NOT EXISTS history_enrichment_job (
    incident_number    VARCHAR(50)  NOT NULL,
    sys_id             VARCHAR(64)  NOT NULL,
    status             VARCHAR(16)  NOT NULL DEFAULT 'PENDING',
    attempt_count      INT          NOT NULL DEFAULT 0,
    next_attempt_at    DATETIME     NULL,
    last_attempt_at    DATETIME     NULL,
    last_success_at    DATETIME     NULL,
    lease_until        DATETIME     NULL,
    last_error         TEXT         NULL,
    updated_at         DATETIME     NOT NULL,
    PRIMARY KEY (incident_number),
    KEY idx_history_job_due (status, next_attempt_at, last_success_at),
    KEY idx_history_job_lease (status, lease_until)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS incident_history_event (
    id                 BIGINT        NOT NULL AUTO_INCREMENT,
    incident_number    VARCHAR(50)   NOT NULL,
    fingerprint        CHAR(64)      NOT NULL,
    user_name          VARCHAR(150)  NOT NULL,
    update_time        DATETIME      NULL,
    field_name         VARCHAR(120)  NOT NULL,
    new_value          MEDIUMTEXT    NULL,
    old_value          MEDIUMTEXT    NULL,
    first_seen_at      DATETIME      NOT NULL,
    last_seen_at       DATETIME      NOT NULL,
    PRIMARY KEY (id),
    UNIQUE KEY uq_history_event (incident_number, fingerprint),
    KEY idx_history_event_time (incident_number, update_time)
) ENGINE=InnoDB;
