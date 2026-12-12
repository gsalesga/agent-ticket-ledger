-- agent-ticket-ledger: SQLite schema (schema version 1)
--
-- Applied once by "agent-ticket-ledger init". Nobody runs it by hand.
--
-- RULE: every table has exactly ONE writer role. The engine enforces it per
-- connection with sqlite3's set_authorizer (see agent_ticket_ledger/db.py):
--   ticket-writer    -> tickets, ticket_categories, tickets_log
--   auditable-writer -> auditable_types, ticket_auditables, attachments,
--                       signatures, alarms, auditables_log
--   template-writer  -> templates, categories, templates_log
--   gateway, admin   -> no tables (gateway delegates, admin only creates the schema)
--
-- Anything that depends on more than one table is NOT stored: the ticket status
-- and its last activity are computed on read by the v_tickets view, so no role
-- ever has to write into another role's table.
--
-- Timestamps are ISO 8601 UTC strings; calendar dates are YYYY-MM-DD.
-- Nothing is ever deleted: logs are append-only and hash-chained.

PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

-- 1. Auditable types catalogue (auditable-writer). Versioned by (code, version).
CREATE TABLE auditable_types (
  id             INTEGER PRIMARY KEY,
  code           TEXT NOT NULL CHECK (length(code) BETWEEN 2 AND 40
                      AND code GLOB '[a-z]*' AND code NOT GLOB '*[^a-z0-9_]*'),
  version        INTEGER NOT NULL CHECK (version >= 1),
  name           TEXT NOT NULL CHECK (length(name) BETWEEN 1 AND 80),
  description    TEXT NOT NULL DEFAULT '',
  data_schema    TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(data_schema) AND json_type(data_schema) = 'object'),
  allowed_states TEXT NOT NULL CHECK (json_valid(allowed_states) AND json_type(allowed_states) = 'array'),
  has_state      INTEGER NOT NULL DEFAULT 1 CHECK (has_state IN (0, 1)),
  status         TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('proposed', 'active', 'retired')),
  created_at     TEXT NOT NULL,
  updated_at     TEXT NOT NULL,
  UNIQUE (code, version)
);

-- 2. Templates (template-writer). Versioned by (name, version). Published = immutable.
CREATE TABLE templates (
  id          INTEGER PRIMARY KEY,
  name        TEXT NOT NULL CHECK (length(name) BETWEEN 2 AND 60
                   AND name GLOB '[a-z]*' AND name NOT GLOB '*[^a-z0-9_-]*'),
  version     INTEGER NOT NULL CHECK (version >= 1),
  title       TEXT NOT NULL DEFAULT '',
  description TEXT NOT NULL DEFAULT '',
  definition  TEXT NOT NULL CHECK (json_valid(definition) AND json_type(definition) = 'object'),
  status      TEXT NOT NULL CHECK (status IN ('draft', 'published', 'retired')),
  created_by  TEXT NOT NULL,
  created_at  TEXT NOT NULL,
  updated_at  TEXT NOT NULL,
  UNIQUE (name, version)
);

-- 3. Category tree (template-writer). Categories are deactivated, never deleted.
CREATE TABLE categories (
  id         INTEGER PRIMARY KEY,
  parent_id  INTEGER REFERENCES categories(id),
  name       TEXT NOT NULL CHECK (length(name) BETWEEN 1 AND 60 AND instr(name, '/') = 0 AND name = trim(name)),
  path       TEXT NOT NULL UNIQUE CHECK (length(path) BETWEEN 1 AND 400),
  active     INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  CHECK (parent_id IS NULL OR parent_id <> id)
);

-- 4. Tickets: common data only (ticket-writer). No status column: it is computed.
CREATE TABLE tickets (
  id             INTEGER PRIMARY KEY,
  code           TEXT NOT NULL UNIQUE CHECK (code GLOB 'TIX-[0-9][0-9][0-9][0-9][0-9][0-9]'),
  template_id    INTEGER NOT NULL REFERENCES templates(id),
  title          TEXT NOT NULL CHECK (length(title) BETWEEN 1 AND 200),
  description    TEXT NOT NULL DEFAULT '',
  assignee       TEXT,
  data           TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(data) AND json_type(data) = 'object'),
  requester_kind TEXT NOT NULL CHECK (requester_kind IN ('human', 'agent')),
  requester_id   TEXT NOT NULL,
  created_by     TEXT NOT NULL,
  created_at     TEXT NOT NULL,
  closed_at      TEXT,
  closed_by      TEXT,
  close_reason   TEXT,
  cancelled_at   TEXT,
  cancelled_by   TEXT,
  cancel_reason  TEXT,
  CHECK ((closed_at IS NULL AND closed_by IS NULL AND close_reason IS NULL)
      OR (closed_at IS NOT NULL AND closed_by IS NOT NULL AND close_reason IS NOT NULL)),
  CHECK ((cancelled_at IS NULL AND cancelled_by IS NULL AND cancel_reason IS NULL)
      OR (cancelled_at IS NOT NULL AND cancelled_by IS NOT NULL AND cancel_reason IS NOT NULL))
);

-- 5. Categories of each ticket (ticket-writer).
CREATE TABLE ticket_categories (
  ticket_id   INTEGER NOT NULL REFERENCES tickets(id),
  category_id INTEGER NOT NULL REFERENCES categories(id),
  created_at  TEXT NOT NULL,
  PRIMARY KEY (ticket_id, category_id)
);

-- 6. Auditables of each ticket (auditable-writer): tasks, comments, dates, files, signatures...
CREATE TABLE ticket_auditables (
  id                INTEGER PRIMARY KEY,
  ticket_id         INTEGER NOT NULL REFERENCES tickets(id),
  auditable_type_id INTEGER NOT NULL REFERENCES auditable_types(id),
  key               TEXT NOT NULL CHECK (length(key) BETWEEN 1 AND 40
                         AND key GLOB '[a-z]*' AND key NOT GLOB '*[^a-z0-9_]*'),
  title             TEXT NOT NULL,
  position          INTEGER NOT NULL,
  required          INTEGER NOT NULL DEFAULT 0 CHECK (required IN (0, 1)),
  has_state         INTEGER NOT NULL DEFAULT 1 CHECK (has_state IN (0, 1)),
  state             TEXT NOT NULL,
  allowed_states    TEXT NOT NULL CHECK (json_valid(allowed_states) AND json_type(allowed_states) = 'array'),
  data              TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(data) AND json_type(data) = 'object'),
  origin            TEXT NOT NULL DEFAULT 'template' CHECK (origin IN ('template', 'extra')),
  deleted           INTEGER NOT NULL DEFAULT 0 CHECK (deleted IN (0, 1)),
  deleted_at        TEXT,
  deleted_by        TEXT,
  created_at        TEXT NOT NULL,
  updated_at        TEXT NOT NULL,
  UNIQUE (ticket_id, key)
);

-- 7. Attachments (auditable-writer). Path is relative to the attachments directory. Immutable.
CREATE TABLE attachments (
  id                  INTEGER PRIMARY KEY,
  ticket_id           INTEGER NOT NULL REFERENCES tickets(id),
  ticket_auditable_id INTEGER REFERENCES ticket_auditables(id),
  name                TEXT NOT NULL,
  path                TEXT NOT NULL UNIQUE,
  sha256              TEXT NOT NULL CHECK (length(sha256) = 64),
  size                INTEGER NOT NULL CHECK (size >= 0),
  uploaded_by         TEXT NOT NULL,
  created_at          TEXT NOT NULL
);

-- 8. Signatures (auditable-writer). Append-only; a signature can be revoked exactly once.
CREATE TABLE signatures (
  id                  INTEGER PRIMARY KEY,
  ticket_id           INTEGER NOT NULL REFERENCES tickets(id),
  ticket_auditable_id INTEGER NOT NULL REFERENCES ticket_auditables(id),
  signer              TEXT NOT NULL CHECK (length(signer) BETWEEN 1 AND 120),
  signer_kind         TEXT NOT NULL CHECK (signer_kind IN ('human', 'agent')),
  note                TEXT NOT NULL DEFAULT '',
  signed_at           TEXT NOT NULL,
  recorded_by         TEXT NOT NULL,
  fingerprint         TEXT NOT NULL CHECK (length(fingerprint) = 64),
  revoked_at          TEXT,
  revoked_by          TEXT,
  revoke_reason       TEXT
);

-- 9. Due-date alarms of an auditable (auditable-writer). The daily report only READS them.
CREATE TABLE alarms (
  id                  INTEGER PRIMARY KEY,
  ticket_auditable_id INTEGER NOT NULL REFERENCES ticket_auditables(id),
  due_date            TEXT NOT NULL CHECK (due_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
  lead_days           INTEGER NOT NULL DEFAULT 1 CHECK (lead_days BETWEEN 0 AND 365),
  fire_from           TEXT NOT NULL CHECK (fire_from GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
  status              TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'notified', 'expired', 'cancelled')),
  created_by          TEXT NOT NULL,
  created_at          TEXT NOT NULL
);

-- 10-12. Append-only change logs: one per writer role, each with its OWN SHA-256 hash chain.
CREATE TABLE tickets_log (
  id INTEGER PRIMARY KEY, ts TEXT NOT NULL, request_id TEXT NOT NULL, actor TEXT NOT NULL,
  requester_kind TEXT NOT NULL CHECK (requester_kind IN ('human', 'agent', 'system')), requester_id TEXT NOT NULL,
  operation TEXT NOT NULL, table_name TEXT, entity_id INTEGER, ticket_id INTEGER,
  before_json TEXT CHECK (before_json IS NULL OR json_valid(before_json)),
  after_json  TEXT CHECK (after_json IS NULL OR json_valid(after_json)),
  hash_prev TEXT NOT NULL CHECK (length(hash_prev) = 64), hash TEXT NOT NULL UNIQUE CHECK (length(hash) = 64)
);
CREATE TABLE auditables_log (
  id INTEGER PRIMARY KEY, ts TEXT NOT NULL, request_id TEXT NOT NULL, actor TEXT NOT NULL,
  requester_kind TEXT NOT NULL CHECK (requester_kind IN ('human', 'agent', 'system')), requester_id TEXT NOT NULL,
  operation TEXT NOT NULL, table_name TEXT, entity_id INTEGER, ticket_id INTEGER,
  before_json TEXT CHECK (before_json IS NULL OR json_valid(before_json)),
  after_json  TEXT CHECK (after_json IS NULL OR json_valid(after_json)),
  hash_prev TEXT NOT NULL CHECK (length(hash_prev) = 64), hash TEXT NOT NULL UNIQUE CHECK (length(hash) = 64)
);
CREATE TABLE templates_log (
  id INTEGER PRIMARY KEY, ts TEXT NOT NULL, request_id TEXT NOT NULL, actor TEXT NOT NULL,
  requester_kind TEXT NOT NULL CHECK (requester_kind IN ('human', 'agent', 'system')), requester_id TEXT NOT NULL,
  operation TEXT NOT NULL, table_name TEXT, entity_id INTEGER, ticket_id INTEGER,
  before_json TEXT CHECK (before_json IS NULL OR json_valid(before_json)),
  after_json  TEXT CHECK (after_json IS NULL OR json_valid(after_json)),
  hash_prev TEXT NOT NULL CHECK (length(hash_prev) = 64), hash TEXT NOT NULL UNIQUE CHECK (length(hash) = 64)
);

-- Indexes
CREATE INDEX ix_tickets_assignee     ON tickets(assignee);
CREATE INDEX ix_tickets_template     ON tickets(template_id);
CREATE INDEX ix_categories_parent    ON categories(parent_id);
CREATE INDEX ix_tcategories_category ON ticket_categories(category_id);
CREATE INDEX ix_tauditables_ticket   ON ticket_auditables(ticket_id);
CREATE INDEX ix_attachments_ticket   ON attachments(ticket_id);
CREATE INDEX ix_signatures_ticket    ON signatures(ticket_id);
CREATE UNIQUE INDEX ux_signatures_active ON signatures(ticket_auditable_id) WHERE revoked_at IS NULL;
CREATE INDEX ix_alarms_pending       ON alarms(status, fire_from);
CREATE INDEX ix_tlog_ticket          ON tickets_log(ticket_id, ts);
CREATE INDEX ix_tlog_request         ON tickets_log(request_id);
CREATE INDEX ix_alog_ticket          ON auditables_log(ticket_id, ts);
CREATE INDEX ix_alog_request         ON auditables_log(request_id);
CREATE INDEX ix_plog_request         ON templates_log(request_id);
CREATE INDEX ix_templates_name       ON templates(name, status);
CREATE INDEX ix_types_code           ON auditable_types(code, status);

-- Read view: status, pending count and last activity are COMPUTED, never stored.
--   status: 'cancelled' and 'closed' are manual decisions of the ticket-writer.
--           'paused'         = at least one stateful auditable is paused and none is open.
--           'ready_to_close' = every stateful auditable is resolved or not applicable (and one is resolved).
--           'in_progress'    = anything else (the initial status).
--   Comments (has_state = 0) never count.
CREATE VIEW v_tickets AS
SELECT t.*,
  CASE
    WHEN t.cancelled_at IS NOT NULL THEN 'cancelled'
    WHEN t.closed_at    IS NOT NULL THEN 'closed'
    WHEN EXISTS (SELECT 1 FROM ticket_auditables a
                  WHERE a.ticket_id = t.id AND a.deleted = 0 AND a.has_state = 1 AND a.state = 'paused')
     AND NOT EXISTS (SELECT 1 FROM ticket_auditables a
                  WHERE a.ticket_id = t.id AND a.deleted = 0 AND a.has_state = 1 AND a.state = 'open')
      THEN 'paused'
    WHEN EXISTS (SELECT 1 FROM ticket_auditables a
                  WHERE a.ticket_id = t.id AND a.deleted = 0 AND a.has_state = 1 AND a.state = 'resolved')
     AND NOT EXISTS (SELECT 1 FROM ticket_auditables a
                  WHERE a.ticket_id = t.id AND a.deleted = 0 AND a.has_state = 1
                    AND a.state NOT IN ('resolved', 'not_applicable'))
      THEN 'ready_to_close'
    ELSE 'in_progress'
  END AS status,
  (SELECT count(*) FROM ticket_auditables a
    WHERE a.ticket_id = t.id AND a.deleted = 0 AND a.has_state = 1 AND a.state IN ('open', 'paused')) AS pending_auditables,
  max(t.created_at,
      COALESCE((SELECT max(l.ts) FROM tickets_log l    WHERE l.ticket_id = t.id), t.created_at),
      COALESCE((SELECT max(l.ts) FROM auditables_log l WHERE l.ticket_id = t.id), t.created_at)) AS last_activity
FROM tickets t;

-- Append-only guarantees: they hold even if someone opens the database without the engine.
CREATE TRIGGER tickets_log_no_update    BEFORE UPDATE ON tickets_log    BEGIN SELECT RAISE(ABORT, 'append-only: tickets_log rows cannot be updated'); END;
CREATE TRIGGER tickets_log_no_delete    BEFORE DELETE ON tickets_log    BEGIN SELECT RAISE(ABORT, 'append-only: tickets_log rows cannot be deleted'); END;
CREATE TRIGGER auditables_log_no_update BEFORE UPDATE ON auditables_log BEGIN SELECT RAISE(ABORT, 'append-only: auditables_log rows cannot be updated'); END;
CREATE TRIGGER auditables_log_no_delete BEFORE DELETE ON auditables_log BEGIN SELECT RAISE(ABORT, 'append-only: auditables_log rows cannot be deleted'); END;
CREATE TRIGGER templates_log_no_update  BEFORE UPDATE ON templates_log  BEGIN SELECT RAISE(ABORT, 'append-only: templates_log rows cannot be updated'); END;
CREATE TRIGGER templates_log_no_delete  BEFORE DELETE ON templates_log  BEGIN SELECT RAISE(ABORT, 'append-only: templates_log rows cannot be deleted'); END;

CREATE TRIGGER signatures_no_delete BEFORE DELETE ON signatures BEGIN SELECT RAISE(ABORT, 'signatures cannot be deleted'); END;
CREATE TRIGGER signatures_immutable BEFORE UPDATE OF id, ticket_id, ticket_auditable_id, signer, signer_kind, note, signed_at, recorded_by, fingerprint ON signatures
BEGIN SELECT RAISE(ABORT, 'signatures are immutable'); END;
CREATE TRIGGER signatures_revoke_once BEFORE UPDATE OF revoked_at, revoked_by, revoke_reason ON signatures
WHEN OLD.revoked_at IS NOT NULL OR NEW.revoked_at IS NULL OR NEW.revoked_by IS NULL OR NEW.revoke_reason IS NULL
BEGIN SELECT RAISE(ABORT, 'a signature is revoked exactly once, with date, author and reason'); END;

CREATE TRIGGER attachments_no_update BEFORE UPDATE ON attachments BEGIN SELECT RAISE(ABORT, 'attachments are immutable'); END;
CREATE TRIGGER attachments_no_delete BEFORE DELETE ON attachments BEGIN SELECT RAISE(ABORT, 'attachments cannot be deleted'); END;

CREATE TRIGGER tickets_no_delete      BEFORE DELETE ON tickets           BEGIN SELECT RAISE(ABORT, 'tickets cannot be deleted: cancel them instead'); END;
CREATE TRIGGER tauditables_no_delete  BEFORE DELETE ON ticket_auditables BEGIN SELECT RAISE(ABORT, 'auditables cannot be deleted: mark them as deleted'); END;
CREATE TRIGGER templates_no_delete    BEFORE DELETE ON templates         BEGIN SELECT RAISE(ABORT, 'templates cannot be deleted: retire them'); END;
CREATE TRIGGER types_no_delete        BEFORE DELETE ON auditable_types   BEGIN SELECT RAISE(ABORT, 'auditable types cannot be deleted: retire them'); END;
CREATE TRIGGER categories_no_delete   BEFORE DELETE ON categories        BEGIN SELECT RAISE(ABORT, 'categories cannot be deleted: deactivate them'); END;
CREATE TRIGGER alarms_no_delete       BEFORE DELETE ON alarms            BEGIN SELECT RAISE(ABORT, 'alarms cannot be deleted: cancel them'); END;

-- Origin data of a ticket never changes (code, template, requester, creator, creation time).
CREATE TRIGGER tickets_origin_immutable BEFORE UPDATE OF code, template_id, requester_kind, requester_id, created_by, created_at ON tickets
WHEN NEW.code IS NOT OLD.code OR NEW.template_id IS NOT OLD.template_id OR NEW.requester_kind IS NOT OLD.requester_kind
  OR NEW.requester_id IS NOT OLD.requester_id OR NEW.created_by IS NOT OLD.created_by OR NEW.created_at IS NOT OLD.created_at
BEGIN SELECT RAISE(ABORT, 'ticket origin data (code, template, requester, creator, creation time) is immutable'); END;

-- A published template is immutable: publish a new version instead. Retired is final.
CREATE TRIGGER templates_published_immutable BEFORE UPDATE OF name, version, title, description, definition, created_by, created_at ON templates
WHEN OLD.status <> 'draft'
BEGIN SELECT RAISE(ABORT, 'a published template is immutable: create a new version'); END;
CREATE TRIGGER templates_status_forward BEFORE UPDATE OF status ON templates
WHEN NOT ((OLD.status = 'draft' AND NEW.status IN ('draft', 'published'))
       OR (OLD.status = 'published' AND NEW.status IN ('published', 'retired'))
       OR (OLD.status = 'retired' AND NEW.status = 'retired'))
BEGIN SELECT RAISE(ABORT, 'template status only moves forward: draft -> published -> retired'); END;

-- An active auditable type is immutable in everything that defines behaviour.
CREATE TRIGGER types_active_immutable BEFORE UPDATE OF code, version, data_schema, allowed_states, has_state ON auditable_types
WHEN OLD.status IN ('active', 'retired')
BEGIN SELECT RAISE(ABORT, 'an active auditable type is immutable: create a new version'); END;

-- Auditable state must be one of its allowed states; stateless auditables (comments) stay 'active'.
CREATE TRIGGER tauditables_state_valid_ins BEFORE INSERT ON ticket_auditables
WHEN NOT EXISTS (SELECT 1 FROM json_each(NEW.allowed_states) WHERE value = NEW.state)
BEGIN SELECT RAISE(ABORT, 'state not allowed for this auditable'); END;
CREATE TRIGGER tauditables_state_valid_upd BEFORE UPDATE OF state, allowed_states ON ticket_auditables
WHEN NOT EXISTS (SELECT 1 FROM json_each(NEW.allowed_states) WHERE value = NEW.state)
BEGIN SELECT RAISE(ABORT, 'state not allowed for this auditable'); END;
CREATE TRIGGER tauditables_identity_immutable BEFORE UPDATE OF ticket_id, auditable_type_id, key, has_state, origin, created_at ON ticket_auditables
WHEN NEW.ticket_id IS NOT OLD.ticket_id OR NEW.auditable_type_id IS NOT OLD.auditable_type_id OR NEW.key IS NOT OLD.key
  OR NEW.has_state IS NOT OLD.has_state OR NEW.origin IS NOT OLD.origin OR NEW.created_at IS NOT OLD.created_at
BEGIN SELECT RAISE(ABORT, 'auditable identity (ticket, type, key, origin) is immutable'); END;
CREATE TRIGGER tauditables_required_not_deleted BEFORE UPDATE OF deleted ON ticket_auditables
WHEN NEW.deleted = 1 AND OLD.required = 1
BEGIN SELECT RAISE(ABORT, 'a required auditable cannot be deleted'); END;
CREATE TRIGGER tauditables_signed_not_deleted BEFORE UPDATE OF deleted ON ticket_auditables
WHEN NEW.deleted = 1 AND EXISTS (SELECT 1 FROM signatures WHERE ticket_auditable_id = OLD.id AND revoked_at IS NULL)
BEGIN SELECT RAISE(ABORT, 'a signed auditable cannot be deleted'); END;

PRAGMA user_version = 1;
