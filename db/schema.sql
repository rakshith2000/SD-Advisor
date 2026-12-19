-- BacklogLens AI - schema
-- Completely separate from itsm_analytics_db. No shared tables, no shared writes.
--   mysql -u root -p < db/schema.sql

CREATE DATABASE IF NOT EXISTS sd_advisor_db
    DEFAULT CHARACTER SET utf8mb4
    DEFAULT COLLATE utf8mb4_unicode_ci;

USE sd_advisor_db;


-- ---------------------------------------------------------------------------
-- Sync bookkeeping
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS sync_state (
    name            VARCHAR(64)  NOT NULL,
    watermark       DATETIME     NULL,
    last_run_at     DATETIME     NULL,
    last_status     VARCHAR(32)  NULL,
    detail          TEXT         NULL,
    PRIMARY KEY (name)
) ENGINE=InnoDB;

-- ---------------------------------------------------------------------------
-- Durable ServiceNow history snapshots and the bounded RPA work queue.
-- ---------------------------------------------------------------------------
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


-- ---------------------------------------------------------------------------
-- Ticket snapshot. One row per open in-scope incident, refreshed by delta sync.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS watched_ticket (
    incident_number     VARCHAR(50)  NOT NULL,
    sys_id              VARCHAR(64)  NOT NULL,
    short_description   TEXT         NULL,
    description         MEDIUMTEXT   NULL,
    caller_name         VARCHAR(150) NULL,
    caller_sys_id       VARCHAR(64)  NULL,
    assigned_to         VARCHAR(150) NULL,
    assignment_group    VARCHAR(150) NULL,
    state               VARCHAR(50)  NULL,
    hold_reason         VARCHAR(100) NULL,
    priority            VARCHAR(25)  NULL,
    impact              VARCHAR(25)  NULL,
    urgency             VARCHAR(25)  NULL,
    category            VARCHAR(100) NULL,
    subcategory         VARCHAR(100) NULL,
    ci                  VARCHAR(200) NULL,
    contact_type        VARCHAR(50)  NULL,
    rfc                 VARCHAR(50)  NULL,
    problem_id          VARCHAR(50)  NULL,
    opened_at           DATETIME     NULL,
    sys_updated_on      DATETIME     NULL,
    reassignment_count  INT          NOT NULL DEFAULT 0,
    reopen_count        INT          NOT NULL DEFAULT 0,
    active              TINYINT(1)   NOT NULL DEFAULT 1,
    content_hash        CHAR(64)     NULL,
    first_seen_at       DATETIME     NOT NULL,
    last_synced_at      DATETIME     NOT NULL,
    PRIMARY KEY (incident_number),
    KEY idx_wt_group   (assignment_group),
    KEY idx_wt_agent   (assigned_to),
    KEY idx_wt_updated (sys_updated_on),
    KEY idx_wt_active  (active, opened_at)
) ENGINE=InnoDB;


-- ---------------------------------------------------------------------------
-- Deterministic signals. Append-only so trends are queryable in Grafana.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ticket_signal (
    id                          BIGINT       NOT NULL AUTO_INCREMENT,
    incident_number             VARCHAR(50)  NOT NULL,
    computed_at                 DATETIME     NOT NULL,
    assignment_group            VARCHAR(150) NULL,

    age_days                    DECIMAL(8,2) NOT NULL DEFAULT 0,
    idle_days                   DECIMAL(8,2) NOT NULL DEFAULT 0,
    -- Exact whole minutes for display. age_days is kept because the score
    -- works in days, but two decimal places cannot resolve finer than about
    -- fifteen minutes, so it cannot drive a figure that names minutes.
    age_minutes                 INT          NOT NULL DEFAULT 0,
    idle_minutes                INT          NOT NULL DEFAULT 0,
    days_in_state               DECIMAL(8,2) NOT NULL DEFAULT 0,
    last_agent_action_at        DATETIME     NULL,
    last_caller_activity_at     DATETIME     NULL,

    pending_action_owner        VARCHAR(20)  NOT NULL DEFAULT 'SERVICE_DESK',
    caller_replied_unanswered   TINYINT(1)   NOT NULL DEFAULT 0,

    dependency_ref              VARCHAR(50)  NULL,
    dependency_state            VARCHAR(50)  NULL,
    dependency_resolved         TINYINT(1)   NOT NULL DEFAULT 0,

    followup_count              INT          NOT NULL DEFAULT 0,
    days_since_last_followup    DECIMAL(8,2) NULL,
    auto_close_candidate        TINYINT(1)   NOT NULL DEFAULT 0,

    sla_breached                TINYINT(1)   NOT NULL DEFAULT 0,
    sla_pct_consumed            DECIMAL(6,2) NULL,
    sla_time_left_mins          DECIMAL(12,2) NULL,
    projected_breach_at         DATETIME     NULL,

    expected_resolution_hours   DECIMAL(10,2) NULL,
    duration_overrun            TINYINT(1)   NOT NULL DEFAULT 0,

    kb_available                TINYINT(1)   NOT NULL DEFAULT 0,
    kb_attached                 TINYINT(1)   NOT NULL DEFAULT 0,

    attention_score             INT          NOT NULL DEFAULT 0,
    score_breakdown             JSON         NULL,
    risk_flags                  JSON         NULL,

    PRIMARY KEY (id),
    UNIQUE KEY uq_sig (incident_number, computed_at),
    KEY idx_sig_latest (incident_number, computed_at DESC),
    KEY idx_sig_score  (computed_at, attention_score DESC)
) ENGINE=InnoDB;


-- ---------------------------------------------------------------------------
-- LLM recommendation. Keyed on input_hash so an unchanged ticket is never
-- re-analysed - this is the main cost control.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS recommendation (
    id                      BIGINT        NOT NULL AUTO_INCREMENT,
    incident_number         VARCHAR(50)   NOT NULL,
    created_at              DATETIME      NOT NULL,
    model                   VARCHAR(100)  NULL,
    prompt_version          VARCHAR(20)   NULL,
    input_hash              CHAR(64)      NOT NULL,

    recommended_action      VARCHAR(40)   NOT NULL,
    confidence              DECIMAL(4,3)  NOT NULL DEFAULT 0,
    rationale               TEXT          NULL,
    suggested_target_group  VARCHAR(150)  NULL,
    draft_work_note         TEXT          NULL,
    draft_caller_message    TEXT          NULL,
    lead_feedback           TEXT          NULL,
    risk_flags              JSON          NULL,
    evidence                JSON          NULL,

    surfaced                TINYINT(1)    NOT NULL DEFAULT 1,
    superseded              TINYINT(1)    NOT NULL DEFAULT 0,
    latency_ms              INT           NULL,
    prompt_tokens           INT           NULL,
    completion_tokens       INT           NULL,

    PRIMARY KEY (id),
    UNIQUE KEY uq_rec_input (incident_number, input_hash),
    KEY idx_rec_inc (incident_number, created_at DESC),
    KEY idx_rec_action (recommended_action, created_at)
) ENGINE=InnoDB;


-- ---------------------------------------------------------------------------
-- Lead feedback. This table is what makes "good accuracy" measurable.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS recommendation_feedback (
    id                  BIGINT       NOT NULL AUTO_INCREMENT,
    recommendation_id   BIGINT       NULL,
    incident_number     VARCHAR(50)  NOT NULL,
    user_name           VARCHAR(100) NOT NULL,
    decision            ENUM('ACCEPTED','REJECTED','MODIFIED','NOT_APPLICABLE','DONE') NOT NULL,
    actual_action       VARCHAR(40)  NULL,
    comment             TEXT         NULL,
    created_at          DATETIME     NOT NULL,
    PRIMARY KEY (id),
    KEY idx_fb_rec (recommendation_id),
    KEY idx_fb_inc (incident_number, created_at DESC),
    KEY idx_fb_when (created_at)
) ENGINE=InnoDB;


-- ---------------------------------------------------------------------------
-- Snooze / suppression. Prevents repeated reporting of incidents already addressed.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS suppression (
    incident_number VARCHAR(50)  NOT NULL,
    snoozed_until   DATETIME     NOT NULL,
    reason          VARCHAR(255) NULL,
    created_by      VARCHAR(100) NULL,
    created_at      DATETIME     NOT NULL,
    PRIMARY KEY (incident_number),
    KEY idx_sup_until (snoozed_until)
) ENGINE=InnoDB;


-- ---------------------------------------------------------------------------
-- Tunable attention weights. Same "must sum to 100" convention as the
-- existing audit tool's compliance_weightage_table.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS attention_weightage (
    component   VARCHAR(50)  NOT NULL,
    weightage   INT          NOT NULL,
    description VARCHAR(255) NULL,
    enabled     TINYINT(1)   NOT NULL DEFAULT 1,
    PRIMARY KEY (component)
) ENGINE=InnoDB;

INSERT INTO attention_weightage (component, weightage, description) VALUES
    ('sla_risk',              25, 'Proximity of the resolution SLA to breach'),
    ('inactivity_duration',   25, 'Elapsed time since the last substantive action by the assigned team'),
    ('unactioned_delay',      15, 'Caller response unanswered, or dependency already closed'),
    ('ticket_age',            10, 'Age beyond the aged-after threshold'),
    ('business_priority',     10, 'Business priority and impact of the incident'),
    ('duration_overrun',      10, 'Beyond the 90th-percentile resolution time for comparable incidents'),
    ('reassignment_activity',  5, 'Reassignment and reopen frequency')
ON DUPLICATE KEY UPDATE description = VALUES(description);


-- ---------------------------------------------------------------------------
-- Delivery log
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS digest_run (
    id            BIGINT       NOT NULL AUTO_INCREMENT,
    run_type      VARCHAR(40)  NOT NULL,
    audience      VARCHAR(40)  NOT NULL,
    assignment_group VARCHAR(150) NULL,
    recipient     VARCHAR(200) NOT NULL,
    ticket_count  INT          NOT NULL DEFAULT 0,
    new_count     INT          NOT NULL DEFAULT 0,
    sent_at       DATETIME     NOT NULL,
    status        VARCHAR(20)  NOT NULL,
    error         TEXT         NULL,
    PRIMARY KEY (id),
    KEY idx_dr_when (sent_at)
) ENGINE=InnoDB;


-- ---------------------------------------------------------------------------
-- Alert dedupe - one alert per ticket per type per day
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS alert_log (
    id              BIGINT       NOT NULL AUTO_INCREMENT,
    incident_number VARCHAR(50)  NOT NULL,
    alert_type      VARCHAR(40)  NOT NULL,
    fired_on        DATE         NOT NULL,
    fired_at        DATETIME     NOT NULL,
    channel         VARCHAR(20)  NOT NULL,
    payload         JSON         NULL,
    PRIMARY KEY (id),
    UNIQUE KEY uq_alert (incident_number, alert_type, fired_on)
) ENGINE=InnoDB;


-- ---------------------------------------------------------------------------
-- Vector index for similar-incident and KB retrieval
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS embedding_store (
    id          BIGINT       NOT NULL AUTO_INCREMENT,
    entity_type ENUM('incident','kb') NOT NULL,
    entity_key  VARCHAR(100) NOT NULL,
    text_hash   CHAR(64)     NOT NULL,
    dims        INT          NOT NULL,
    vector      MEDIUMBLOB   NOT NULL,
    meta        JSON         NULL,
    updated_at  DATETIME     NOT NULL,
    PRIMARY KEY (id),
    UNIQUE KEY uq_emb (entity_type, entity_key),
    KEY idx_emb_type (entity_type)
) ENGINE=InnoDB;


-- ---------------------------------------------------------------------------
-- Resolution-time baselines, used for expected duration and p90 overrun
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS resolution_stat (
    scope_key   VARCHAR(255) NOT NULL,
    sample_size INT          NOT NULL,
    p50_hours   DECIMAL(10,2) NOT NULL,
    p90_hours   DECIMAL(10,2) NOT NULL,
    updated_at  DATETIME     NOT NULL,
    PRIMARY KEY (scope_key)
) ENGINE=InnoDB;


-- ---------------------------------------------------------------------------
-- UI users
-- ---------------------------------------------------------------------------
-- Authentication may come from Keycloak; authorisation never does. The three
-- roles live here and Keycloak is not told they exist, which is what keeps its
-- service account read-only on a realm shared with other applications.
--
-- This table is also the mail recipient directory - delivery.dispatch reads it
-- for leads_for() and _agent_directory(). An account removed from here stops
-- receiving the digest and risk alerts, which is the intended offboarding
-- mechanism, and also the reason rows are deactivated rather than deleted.
CREATE TABLE IF NOT EXISTS advisor_user (
    id                BIGINT       NOT NULL AUTO_INCREMENT,
    username          VARCHAR(100) NOT NULL,
    -- The Entra object ID. The real identity key: usernames change, and a JIT
    -- upsert keyed on one would orphan that person's feedback history.
    external_id       VARCHAR(100) NULL,
    full_name         VARCHAR(150) NULL,
    email             VARCHAR(200) NULL,
    -- NULL for SSO accounts, which have no password here.
    password_hash     VARCHAR(255) NULL,
    role              ENUM('ADMIN','LEAD','VIEWER') NOT NULL DEFAULT 'LEAD',
    auth_source       ENUM('LOCAL','OIDC') NOT NULL DEFAULT 'LOCAL',
    role_source       ENUM('MANUAL','REQUEST','RECONCILE') NOT NULL DEFAULT 'MANUAL',
    -- How the scope below was arrived at. Only SERVICENOW scopes are ever
    -- re-derived automatically; a scope an administrator set, or that came
    -- with an approved role request, is never overwritten by a sign-in.
    groups_source     ENUM('MANUAL','REQUEST','SERVICENOW') NOT NULL DEFAULT 'MANUAL',
    assignment_groups TEXT         NULL,
    -- Presentation only. NULL means "follow display.timezone in conf.json",
    -- which is why it is not backfilled: a row holding an explicit copy of
    -- today's default would silently stop following it. IANA names only -
    -- a fixed offset would be an hour out for eight months of the year.
    timezone          VARCHAR(64)  NULL,
    group_filter      VARCHAR(150)  NULL,
    active            TINYINT(1)   NOT NULL DEFAULT 1,
    role_changed_at   DATETIME     NULL,
    groups_synced_at  DATETIME     NULL,
    last_login_at     DATETIME     NULL,
    last_seen_idp_at  DATETIME     NULL,
    created_at        DATETIME     NOT NULL,
    PRIMARY KEY (id),
    UNIQUE KEY uq_user (username),
    UNIQUE KEY uq_external (external_id)
) ENGINE=InnoDB;


-- ---------------------------------------------------------------------------
-- Self-service role elevation
--
-- A VIEWER asks for LEAD, every administrator is emailed, one of them decides.
-- Rows are never deleted: this table is the access audit trail, and
-- recommendation_feedback.user_name references these people indefinitely.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS role_request (
    id               BIGINT       NOT NULL AUTO_INCREMENT,

    -- Denormalised deliberately: the decision page is read long after the
    -- fact and must show the request as it stood, not as the user reads today.
    username         VARCHAR(100) NOT NULL,
    external_id      VARCHAR(100) NULL,
    full_name        VARCHAR(150) NULL,
    email            VARCHAR(200) NULL,

    from_role        ENUM('ADMIN','LEAD','VIEWER') NOT NULL,
    to_role          ENUM('ADMIN','LEAD','VIEWER') NOT NULL,
    justification    TEXT         NOT NULL,

    -- What was asked for, and what was actually allowed - which may be
    -- narrower. Keeping both is what makes approval an auditable decision.
    requested_groups TEXT         NULL,
    granted_groups   TEXT         NULL,

    status           ENUM('PENDING','APPROVED','REJECTED','EXPIRED','CANCELLED')
                                  NOT NULL DEFAULT 'PENDING',
    decided_by       VARCHAR(100) NULL,
    decided_at       DATETIME     NULL,
    decision_note    TEXT         NULL,
    notified_at      DATETIME     NULL,
    expires_at       DATETIME     NOT NULL,
    created_at       DATETIME     NOT NULL,

    -- One open request per user per target role, enforced by the schema.
    -- NULL for anything not PENDING, and MySQL does not collide NULLs in a
    -- unique index - so open requests are constrained and history is not.
    -- A check-then-insert in Python would let two concurrent submissions
    -- both pass and both insert.
    pending_key      VARCHAR(160) GENERATED ALWAYS AS
                     (IF(status = 'PENDING', CONCAT(username, ':', to_role), NULL)) STORED,

    PRIMARY KEY (id),
    UNIQUE KEY uq_pending (pending_key),
    KEY idx_status (status, created_at),
    KEY idx_user (username, created_at)
) ENGINE=InnoDB;


-- ---------------------------------------------------------------------------
-- Which knowledge articles were put in front of the model, and which it used.
--
-- Citations were already stored, inside the `evidence` JSON on
-- `recommendation`, mixed in with similar incidents and signal names. That is
-- enough to display and not enough to measure.
--
-- Both halves are recorded, because the interesting failures live in the gap
-- between them: offered-but-never-cited across a category means retrieval is
-- pulling the wrong articles; cited-and-rated-irrelevant means the model is
-- reaching for anything with matching words. Neither shows up if only
-- citations are kept.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS recommendation_kb (
    id                 BIGINT        NOT NULL AUTO_INCREMENT,
    recommendation_id  BIGINT        NOT NULL,
    incident_number    VARCHAR(50)   NOT NULL,
    kb_number          VARCHAR(50)   NOT NULL,

    source             VARCHAR(20)   NOT NULL DEFAULT 'vector',
    similarity         DECIMAL(4,3)  NULL,

    offered            TINYINT(1)    NOT NULL DEFAULT 1,
    cited              TINYINT(1)    NOT NULL DEFAULT 0,
    cite_note          TEXT          NULL,

    -- A different question from whether the lead agreed with the action. An
    -- article can be the right one behind a judgement call they would have
    -- made differently, and a plausible wrong article can sit behind an
    -- action that happened to be correct.
    verdict            ENUM('UNRATED','RELEVANT','IRRELEVANT','OUTDATED')
                                     NOT NULL DEFAULT 'UNRATED',
    rated_by           VARCHAR(100)  NULL,
    rated_at           DATETIME      NULL,

    created_at         DATETIME      NOT NULL,

    PRIMARY KEY (id),
    UNIQUE KEY uq_rec_kb (recommendation_id, kb_number),
    KEY ix_rec_kb_incident (incident_number, created_at),
    KEY ix_rec_kb_article (kb_number, cited),
    KEY ix_rec_kb_verdict (verdict, rated_at)
) ENGINE=InnoDB;


-- ---------------------------------------------------------------------------
-- Settings an administrator changed from the UI.
--
-- Overrides on config/conf.json, not a replacement for it. The file holds the
-- Vault address, the database host and the OIDC registration - everything
-- that has to be correct before the service can report that anything is
-- wrong - and a web process that rewrites it can leave behind a file the
-- service will not start from, with no UI left to fix it. So the file stays
-- the bootstrap and these rows carry the operational keys.
--
-- Only keys in core/admin_settings.SPECS are read back. A row for anything
-- else is inert, which is how removing a key from that registry disables its
-- override without needing a migration.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS runtime_setting (
    setting_key   VARCHAR(120)  NOT NULL,
    value_json    TEXT          NOT NULL,
    updated_by    VARCHAR(100)  NOT NULL,
    updated_at    DATETIME      NOT NULL,
    PRIMARY KEY (setting_key)
) ENGINE=InnoDB;


-- Every settings change, kept. Turning runtime.shadow_mode off starts live
-- mail to every lead and viewer in the estate; "who did that, and when" has
-- to be answerable afterwards, and the current value cannot answer it.
-- Deliberately not pruned: a few rows a month, and the question it exists for
-- is always about something longer ago than anyone expected.
CREATE TABLE IF NOT EXISTS setting_audit (
    id            BIGINT        NOT NULL AUTO_INCREMENT,
    setting_key   VARCHAR(120)  NOT NULL,
    old_value     TEXT          NULL,
    new_value     TEXT          NULL,
    changed_by    VARCHAR(100)  NOT NULL,
    changed_at    DATETIME      NOT NULL,
    PRIMARY KEY (id),
    KEY ix_setting_audit_key (setting_key, changed_at),
    KEY ix_setting_audit_when (changed_at)
) ENGINE=InnoDB;


-- ---------------------------------------------------------------------------
-- Convenience view: latest signal per ticket, joined to latest recommendation.
-- Grafana and the UI board both read this.
-- ---------------------------------------------------------------------------
CREATE OR REPLACE VIEW v_current_board AS
SELECT
    w.incident_number,
    w.short_description,
    w.assignment_group,
    w.assigned_to,
    w.caller_name,
    w.state,
    w.hold_reason,
    w.priority,
    w.category,
    w.subcategory,
    w.opened_at,
    s.computed_at,
    s.age_days,
    s.idle_days,
    s.age_minutes,
    s.idle_minutes,
    s.pending_action_owner,
    s.caller_replied_unanswered,
    s.dependency_resolved,
    s.auto_close_candidate,
    s.sla_breached,
    s.sla_pct_consumed,
    s.projected_breach_at,
    s.duration_overrun,
    s.kb_available,
    s.kb_attached,
    s.attention_score,
    s.risk_flags,
    r.id                     AS recommendation_id,
    r.recommended_action,
    r.confidence,
    r.rationale,
    r.suggested_target_group,
    r.lead_feedback,
    (sup.incident_number IS NOT NULL AND sup.snoozed_until > UTC_TIMESTAMP()) AS snoozed
FROM watched_ticket w
JOIN ticket_signal s
      ON s.incident_number = w.incident_number
     AND s.id = (SELECT MAX(s2.id) FROM ticket_signal s2
                  WHERE s2.incident_number = w.incident_number)
LEFT JOIN recommendation r
      ON r.incident_number = w.incident_number
     AND r.superseded = 0
     AND r.id = (SELECT MAX(r2.id) FROM recommendation r2
                  WHERE r2.incident_number = w.incident_number AND r2.superseded = 0)
LEFT JOIN suppression sup
      ON sup.incident_number = w.incident_number
WHERE w.active = 1;
