-- SQLite reference schema for Muthoot Delivery Tracker.
-- app.py creates and migrates this schema automatically on first run.
-- Managed PostgreSQL deployments create equivalent PostgreSQL-compatible tables.

PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  username TEXT UNIQUE NOT NULL,
  password_hash TEXT NOT NULL,
  role TEXT NOT NULL CHECK(role IN ('manager','ce')),
  full_name TEXT NOT NULL,
  active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS consignments (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ce_id TEXT UNIQUE NOT NULL,
  rvl_code TEXT NOT NULL UNIQUE,
  prc_code TEXT UNIQUE,
  customer_name TEXT NOT NULL,
  destination_branch TEXT NOT NULL,
  destination_address TEXT,
  courier_name TEXT DEFAULT 'Professional Courier',
  assigned_ce INTEGER REFERENCES users(id),
  status TEXT NOT NULL DEFAULT 'Registered',
  courier_booked_at TEXT,
  courier_delivered_at TEXT,
  ce_received_at TEXT,
  branch_handover_at TEXT,
  proof_path TEXT,
  proof_filename TEXT,
  proof_data BLOB,
  proof_uploaded_at TEXT,
  verified_at TEXT,
  verified_by INTEGER REFERENCES users(id),
  exception_reason TEXT,
  notes TEXT,
  deadline_at TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  consignment_id INTEGER NOT NULL REFERENCES consignments(id),
  actor_id INTEGER REFERENCES users(id),
  event_type TEXT NOT NULL,
  old_status TEXT,
  new_status TEXT,
  note TEXT,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reminders (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  consignment_id INTEGER NOT NULL REFERENCES consignments(id),
  recipient_id INTEGER REFERENCES users(id),
  reminder_type TEXT NOT NULL,
  message TEXT NOT NULL,
  created_at TEXT NOT NULL,
  acknowledged_at TEXT
);

CREATE TABLE IF NOT EXISTS login_attempts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  identity_hash TEXT NOT NULL,
  attempted_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS captcha_challenges (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  challenge_id TEXT UNIQUE NOT NULL,
  answer_hash TEXT NOT NULL,
  expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS assistant_requests (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  manager_id INTEGER NOT NULL REFERENCES users(id),
  requested_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_consignment_deadline ON consignments(deadline_at);
CREATE INDEX IF NOT EXISTS idx_consignment_assignment ON consignments(assigned_ce, status);
CREATE INDEX IF NOT EXISTS idx_reminders_recipient ON reminders(recipient_id, acknowledged_at);
CREATE INDEX IF NOT EXISTS idx_events_consignment ON events(consignment_id, created_at);
CREATE INDEX IF NOT EXISTS idx_assistant_requests_manager ON assistant_requests(manager_id, requested_at);
